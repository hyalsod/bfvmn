//! Entry point for the `bfr` Brainfuck runner.
//!
//! Flow: parse CLI (`cli.rs`) -> load `.bf`/`.bfc` (`loader.rs`, `parse.rs`) ->
//! fold and optimize into `Program` (`optimizer.rs`) -> consult/update
//! `.bfr_cache` (`cache.rs`) -> execute with the interpreter (`interp.rs`),
//! JIT/AOT (`jit.rs`) or the heatmap trace backend (`heat.rs`) -> print
//! statistics (`stats.rs`). Linux syscall transport lives in `syscall*.rs`.
//! See `README.md` for options, cache format, heatmaps and exit codes.

mod cache;
mod cli;
mod heat;
mod interp;
mod io;
mod jit;
mod llvm;
mod loader;
mod op;
mod optimizer;
mod parse;
mod stats;
mod syscall;
mod syscall_impl;
mod tape;

use cli::Backend;
use heat::{run_trace, Heat};
use interp::{run_interp, run_interp_with_kernels};
use io::{InBuf, OutBuf};
use loader::{hash_file, load_program, LoadError};
use optimizer::{build_program, Program};
use stats::{RunStats, StopReason};
use std::io::Write;
use std::path::PathBuf;
use std::process::exit;
use std::time::Instant;
use syscall::LinuxIo;
use tape::Tape;

fn backend_name(b: Backend) -> &'static str {
    match b {
        Backend::Auto => "auto",
        Backend::Interp => "interp",
        Backend::Jit => "jit",
        Backend::Aot => "aot",
    }
}

fn load_error_exit(e: LoadError) -> ! {
    match e {
        LoadError::Io(msg) => {
            eprintln!("[bfr] error: {msg}");
            exit(1);
        }
        LoadError::Corrupt(msg) => {
            eprintln!("[bfr] error: {msg}");
            exit(2);
        }
        LoadError::Bracket(info) => {
            eprintln!("[bfr] parse error: {}", info.bracket_error_message());
            exit(2);
        }
    }
}

fn write_cache_paths(
    cfg: &cli::Config,
    paths: &[PathBuf],
    hash: [u64; 3],
    prog: &Program,
    native: Option<&[u8]>,
) {
    let mut first_err: Option<(PathBuf, String)> = None;
    for (i, p) in paths.iter().enumerate() {
        match cache::write_cache(p, hash, cfg.fold, cfg.optimize, prog, native) {
            Ok(()) => {
                if i > 0 && !cfg.quiet {
                    if let Some((fp, fe)) = &first_err {
                        eprintln!(
                            "[bfr] warning: cannot write cache '{}': {}; cache written to '{}'",
                            fp.display(),
                            fe,
                            p.display()
                        );
                    }
                }
                return;
            }
            Err(e) => {
                if first_err.is_none() {
                    first_err = Some((p.clone(), e.to_string()));
                }
            }
        }
    }
    if !cfg.quiet {
        if let Some((fp, fe)) = first_err {
            eprintln!("[bfr] warning: cannot write cache '{}': {}", fp.display(), fe);
        }
    }
}

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let mut cfg = cli::parse_args(&args);
    cfg.prog_bytes = std::fs::metadata(&cfg.prog_path).map(|m| m.len()).unwrap_or(0);
    let t_all = Instant::now();
    let heat_on = cfg.heat_code.is_some()
        || cfg.heat_mem.is_some()
        || cfg.heat_ptr.is_some()
        || cfg.heat_data.is_some()
        || cfg.heat_region_map.is_some();
    if std::env::var_os("BFR_DEBUG").is_some() {
        cfg.debug = true;
    }
    if cfg.debug {
        eprintln!(
            "[bfr:debug] start: program={} bytes={} backend={} fold={} optimize={} cache={} heatmap={} max_steps={} max_tape={} linux_syscalls={}",
            cfg.prog_path,
            cfg.prog_bytes,
            backend_name(cfg.backend),
            cfg.fold,
            cfg.optimize,
            if cfg.no_cache { "off" } else { "on" },
            heat_on,
            cfg.max_steps,
            cfg.max_tape,
            cfg.linux_syscalls
        );
    }

    // Heatmap mode needs the original instruction mapping, so it cannot use the optimized cache.
    if heat_on {
        let loaded = match load_program(&cfg.prog_path, cfg.fold) {
            Ok(l) => l,
            Err(e) => load_error_exit(e),
        };
        if cfg.debug {
            eprintln!(
                "[bfr:debug] load: heatmap mode bypasses cache, load_seconds={:.3} program_ops={} program_cmds={} max_depth={}",
                loaded.load_seconds, loaded.info.n_ops, loaded.info.n_cmd, loaded.info.max_depth
            );
            eprintln!("[bfr:debug] mode: heatmap tracing backend");
        }
        if cfg.check_only {
            eprintln!(
                "[bfr] ok: program_ops={} program_cmds={} max_depth={} load_seconds={:.3}",
                loaded.info.n_ops, loaded.info.n_cmd, loaded.info.max_depth, loaded.load_seconds
            );
            return;
        }
        let mut tape = Tape::new(cfg.max_tape, cfg.allow_negative);
        let mut out = match OutBuf::new(cfg.output_path.as_deref()) {
            Ok(o) => o,
            Err(e) => {
                eprintln!("[bfr] error: cannot open output: {e}");
                exit(1);
            }
        };
        let mut input = match InBuf::new(cfg.input_path.as_deref(), !cfg.linux_syscalls) {
            Ok(i) => i,
            Err(e) => {
                eprintln!("[bfr] error: cannot open input: {e}");
                exit(1);
            }
        };
        let mut sys = if cfg.linux_syscalls {
            Some(LinuxIo::new(cfg.trace_syscalls))
        } else {
            None
        };
        let mut heat = Heat::new(
            cfg.heat_code.is_some() || cfg.heat_region_map.is_some(),
            cfg.heat_mem.is_some(),
            cfg.heat_ptr.is_some(),
            &loaded.ops,
            loaded.info.n_cmd,
        );
        let mut raw = loaded.ops;
        let mut stats = run_trace(
            &mut raw,
            &loaded.info,
            &cfg,
            &mut tape,
            &mut out,
            &mut input,
            &mut sys,
            &mut heat,
        );
        let amin = stats.min_addr;
        let amax = stats.max_addr;
        if let Err(e) = heat.write_outputs(&cfg, amin, amax) {
            eprintln!("[bfr] error: {e}");
            exit(1);
        }
        let parse_seconds = loaded.parse_seconds;
        stats.load_seconds = loaded.load_seconds;
        finish(&cfg, &mut stats, loaded.load_seconds, parse_seconds, 0.0, t_all, &mut tape, &mut out, &mut input, &mut sys);
    }

    let mut cache_hash: Option<[u64; 3]> = None;
    let cache_ok = cfg.optimize && cfg.fold && !cfg.no_cache;
    let mut cache_paths: Vec<PathBuf> = Vec::new();
    let mut native_from_cache: Vec<u8> = Vec::new();
    let prog: Program;
    let load_seconds: f64;
    let parse_seconds: f64;
    let opt_seconds: f64;

    if cfg.check_only {
        let loaded = match load_program(&cfg.prog_path, cfg.fold) {
            Ok(l) => l,
            Err(e) => load_error_exit(e),
        };
        eprintln!(
            "[bfr] ok: program_ops={} program_cmds={} max_depth={} load_seconds={:.3}",
            loaded.info.n_ops, loaded.info.n_cmd, loaded.info.max_depth, loaded.load_seconds
        );
        return;
    }

    if cache_ok {
        let t_hash = Instant::now();
        let hash = match hash_file(&cfg.prog_path) {
            Ok(h) => h,
            Err(e) => {
                eprintln!("[bfr] error: cannot read program file '{}': {e}", cfg.prog_path);
                exit(1);
            }
        };
        let _hash_time = t_hash.elapsed().as_secs_f64();
        cache_hash = Some(hash);
        cache_paths = cache::cache_candidates(&cfg.prog_path, hash);
        let t_cache = Instant::now();
        if let Some((cf, hit_path)) = cache::read_cache_any(&cache_paths, hash, cfg.fold, cfg.optimize) {
            prog = cf.program;
            native_from_cache = cf.native;
            load_seconds = t_cache.elapsed().as_secs_f64();
            parse_seconds = 0.0;
            opt_seconds = 0.0;
            if cfg.debug {
                eprintln!(
                    "[bfr:debug] load: cache hit path={} load_seconds={:.3} program_ops={} optimized_ops={} native_bytes={}",
                    hit_path.display(),
                    load_seconds,
                    prog.folded_ops,
                    prog.ops.len(),
                    native_from_cache.len()
                );
            }
        } else {
            if cfg.debug {
                eprintln!(
                    "[bfr:debug] load: cache miss (candidates: {}), parsing and optimizing",
                    cache_paths
                        .iter()
                        .map(|p| p.display().to_string())
                        .collect::<Vec<_>>()
                        .join(", ")
                );
            }
            let loaded = match load_program(&cfg.prog_path, cfg.fold) {
                Ok(l) => l,
                Err(e) => load_error_exit(e),
            };
            load_seconds = loaded.load_seconds;
            parse_seconds = loaded.parse_seconds;
            let t_opt = Instant::now();
            prog = build_program(loaded.ops, loaded.info, cfg.optimize, cfg.max_steps);
            opt_seconds = t_opt.elapsed().as_secs_f64();
            if cfg.debug {
                eprintln!(
                    "[bfr:debug] load: parsed+optimized program_ops={} optimized_ops={} parse_seconds={:.3} opt_seconds={:.3}",
                    prog.folded_ops,
                    prog.ops.len(),
                    parse_seconds,
                    opt_seconds
                );
            }
            write_cache_paths(&cfg, &cache_paths, hash, &prog, None);
        }
    } else {
        if cfg.debug {
            eprintln!("[bfr:debug] load: cache disabled (--no-cache), parsing and optimizing");
        }
        let loaded = match load_program(&cfg.prog_path, cfg.fold) {
            Ok(l) => l,
            Err(e) => load_error_exit(e),
        };
        load_seconds = loaded.load_seconds;
        parse_seconds = loaded.parse_seconds;
        let t_opt = Instant::now();
        prog = build_program(loaded.ops, loaded.info, cfg.optimize, cfg.max_steps);
        opt_seconds = t_opt.elapsed().as_secs_f64();
        if cfg.debug {
            eprintln!(
                "[bfr:debug] load: parsed+optimized program_ops={} optimized_ops={} parse_seconds={:.3} opt_seconds={:.3}",
                prog.folded_ops,
                prog.ops.len(),
                parse_seconds,
                opt_seconds
            );
        }
    }

    let mut tape = Tape::new(cfg.max_tape, cfg.allow_negative);
    let mut out = match OutBuf::new(cfg.output_path.as_deref()) {
        Ok(o) => o,
        Err(e) => {
            eprintln!("[bfr] error: cannot open output: {e}");
            exit(1);
        }
    };
    let mut input = match InBuf::new(cfg.input_path.as_deref(), !cfg.linux_syscalls) {
        Ok(i) => i,
        Err(e) => {
            eprintln!("[bfr] error: cannot open input: {e}");
            exit(1);
        }
    };
    let mut sys = if cfg.linux_syscalls {
        Some(LinuxIo::new(cfg.trace_syscalls))
    } else {
        None
    };

    let mut stats: RunStats = match cfg.backend {
        Backend::Interp | Backend::Auto => {
            if cfg.debug {
                eprintln!("[bfr:debug] mode: optimizing interpreter");
            }
            run_interp(&prog, &cfg, &mut tape, &mut out, &mut input, &mut sys)
        }
        Backend::Jit => {
            // Whole-program native code only: ignore cached LLVM loop kernels.
            let cached_whole = match llvm::decode_native(&native_from_cache) {
                Some((k, code)) if k != llvm::KIND_LLVM_KERNELS => Some(code.to_vec()),
                _ => None,
            };
            let native = if let Some(code) = cached_whole {
                if cfg.debug {
                    eprintln!(
                        "[bfr:debug] jit: using cached x86 native code ({} bytes)",
                        code.len()
                    );
                }
                code
            } else {
                if cfg.debug {
                    eprintln!("[bfr:debug] jit: compiling with built-in x86-64 emitter");
                }
                let code = jit::compile_program(&prog, &cfg).unwrap_or_default();
                if !code.is_empty() {
                    if cfg.debug {
                        eprintln!(
                            "[bfr:debug] jit: compiled {} bytes of x86-64 code",
                            code.len()
                        );
                    }
                    if let Some(h) = cache_hash {
                        let blob = llvm::encode_native(llvm::KIND_X86, &code);
                        write_cache_paths(&cfg, &cache_paths, h, &prog, Some(&blob));
                    }
                } else if cfg.debug {
                    eprintln!(
                        "[bfr:debug] jit: program not supported by x86 emitter (unsupported ops or code size cap)"
                    );
                }
                code
            };
            if !native.is_empty() {
                match jit::run_native(&native, &prog, &cfg, &mut tape, &mut out, &mut input, &mut sys) {
                    Some(s) => s,
                    None => {
                        if cfg.debug {
                            eprintln!("[bfr:debug] jit: native execution rejected, falling back to interpreter");
                        }
                        run_interp(&prog, &cfg, &mut tape, &mut out, &mut input, &mut sys)
                    }
                }
            } else {
                if cfg.debug {
                    eprintln!("[bfr:debug] mode: optimizing interpreter (jit fallback)");
                }
                run_interp(&prog, &cfg, &mut tape, &mut out, &mut input, &mut sys)
            }
        }
        Backend::Aot => {
            let mut stats: Option<RunStats> = None;
            if !native_from_cache.is_empty() && cfg.debug {
                eprintln!(
                    "[bfr:debug] aot: cached native payload {} bytes",
                    native_from_cache.len()
                );
            }
            if !native_from_cache.is_empty() {
                if let Some((kind, code)) = llvm::decode_native(&native_from_cache) {
                    if kind == llvm::KIND_LLVM_KERNELS {
                        if let Some(kr) = llvm::KernelRuntime::new(code, &prog) {
                            let supported = kr.supported.iter().filter(|&&b| b).count();
                            if cfg.debug {
                                eprintln!(
                                    "[bfr:debug] aot: loading cached LLVM kernels: shapes={} supported={} code_bytes={}",
                                    kr.supported.len(),
                                    supported,
                                    kr.code_bytes()
                                );
                            }
                            let mut s = run_interp_with_kernels(
                                &prog, &cfg, &mut tape, &mut out, &mut input, &mut sys, &kr,
                            );
                            if cfg.debug {
                                eprintln!(
                                    "[bfr:debug] aot: run finished, kernel_calls={}",
                                    kr.call_count()
                                );
                            }
                            s.jit_chunks = 1;
                            s.jit_code_bytes = kr.code_bytes();
                            s.jit_entries = supported;
                            stats = Some(s);
                        } else if cfg.debug {
                            eprintln!("[bfr:debug] aot: cached LLVM kernel blob rejected");
                        }
                    } else {
                        if cfg.debug {
                            eprintln!(
                                "[bfr:debug] aot: using cached x86 native code ({} bytes)",
                                code.len()
                            );
                        }
                        stats = jit::run_native(code, &prog, &cfg, &mut tape, &mut out, &mut input, &mut sys);
                        if cfg.debug {
                            eprintln!(
                                "[bfr:debug] aot: cached x86 run {}",
                                if stats.is_some() { "ok" } else { "rejected" }
                            );
                        }
                    }
                } else if cfg.debug {
                    eprintln!("[bfr:debug] aot: cached native payload is invalid");
                }
            }
            if stats.is_none() && native_from_cache.is_empty() {
                // No cached native code: compile with the LLVM backend when a
                // clang toolchain is available, otherwise use the x86 emitter.
                if cfg.debug {
                    eprintln!("[bfr:debug] aot: no cached native code, starting AOT compilation");
                }
                if let Some(clang) = llvm::find_clang() {
                    if cfg.debug {
                        eprintln!("[bfr:debug] aot: clang toolchain: {}", clang.display());
                    }
                    if let Some(blob) = llvm::compile_kernels(&prog, &clang, cfg.debug) {
                        if cfg.debug {
                            eprintln!(
                                "[bfr:debug] aot: storing kernel blob ({} bytes) in cache",
                                blob.len()
                            );
                        }
                        if let Some(h) = cache_hash {
                            write_cache_paths(&cfg, &cache_paths, h, &prog, Some(&blob));
                        }
                        if let Some((_, code)) = llvm::decode_native(&blob) {
                            if let Some(kr) = llvm::KernelRuntime::new(code, &prog) {
                                let supported = kr.supported.iter().filter(|&&b| b).count();
                                if cfg.debug {
                                    eprintln!(
                                        "[bfr:debug] aot: loaded fresh LLVM kernels: shapes={} supported={} code_bytes={}",
                                        kr.supported.len(),
                                        supported,
                                        kr.code_bytes()
                                    );
                                }
                                let mut s = run_interp_with_kernels(
                                    &prog, &cfg, &mut tape, &mut out, &mut input, &mut sys, &kr,
                                );
                                if cfg.debug {
                                    eprintln!(
                                        "[bfr:debug] aot: run finished, kernel_calls={}",
                                        kr.call_count()
                                    );
                                }
                                s.jit_chunks = 1;
                                s.jit_code_bytes = kr.code_bytes();
                                s.jit_entries = supported;
                                stats = Some(s);
                            }
                        }
                    } else if cfg.debug {
                        eprintln!("[bfr:debug] aot: LLVM kernel compilation unavailable");
                    }
                } else if cfg.debug {
                    eprintln!("[bfr:debug] aot: clang not found");
                }
                if stats.is_none() {
                    if cfg.debug {
                        eprintln!("[bfr:debug] aot: falling back to built-in x86-64 emitter");
                    }
                    let code = jit::compile_program(&prog, &cfg).unwrap_or_default();
                    if !code.is_empty() {
                        if cfg.debug {
                            eprintln!(
                                "[bfr:debug] aot: compiled {} bytes of x86-64 code",
                                code.len()
                            );
                        }
                        if let Some(h) = cache_hash {
                            let blob = llvm::encode_native(llvm::KIND_X86, &code);
                            write_cache_paths(&cfg, &cache_paths, h, &prog, Some(&blob));
                        }
                        stats = jit::run_native(&code, &prog, &cfg, &mut tape, &mut out, &mut input, &mut sys);
                    } else if cfg.debug {
                        eprintln!(
                            "[bfr:debug] aot: program not supported by x86 emitter (unsupported ops or code size cap)"
                        );
                    }
                }
            }
            match stats {
                Some(s) => s,
                None => {
                    if cfg.debug {
                        eprintln!("[bfr:debug] mode: optimizing interpreter (aot fallback)");
                    }
                    run_interp(&prog, &cfg, &mut tape, &mut out, &mut input, &mut sys)
                }
            }
        }
    };
    if stats.backend == "interp" && matches!(cfg.backend, Backend::Jit | Backend::Aot) {
        // Programs unsupported by the native backend fall back to the optimizing interpreter.
        stats.backend = if cfg.backend == Backend::Jit { "jit" } else { "aot" };
    }
    finish(&cfg, &mut stats, load_seconds, parse_seconds, opt_seconds, t_all, &mut tape, &mut out, &mut input, &mut sys);
}

fn finish(
    cfg: &cli::Config,
    stats: &mut RunStats,
    load_seconds: f64,
    parse_seconds: f64,
    opt_seconds: f64,
    t_all: Instant,
    tape: &mut Tape,
    out: &mut OutBuf,
    input: &mut InBuf,
    sys: &mut Option<LinuxIo>,
) -> ! {
    if let Some(ls) = sys.as_mut() {
        if ls.exited {
            stats.guest_exited = true;
            stats.guest_status = ls.exit_status;
        }
        ls.close();
    }
    let _ = input;
    if out.flush().is_err() {
        eprintln!("[bfr] error: failed to flush output");
        exit(1);
    }
    if let Some(p) = cfg.dump_path.as_deref() {
        if let Err(e) = tape.dump(p) {
            eprintln!("[bfr] error: {e}");
            exit(1);
        }
    }
    stats.load_seconds = load_seconds;
    stats.parse_seconds = parse_seconds;
    stats.opt_seconds = opt_seconds;
    stats.total_seconds = t_all.elapsed().as_secs_f64();
    stats.output_bytes = out.total;
    stats.program_bytes = cfg.prog_bytes;
    stats.folded = cfg.fold;
    if cfg.debug {
        eprintln!(
            "[bfr:debug] run: backend={} steps={} dispatched_ops={} run_seconds={:.3} total_seconds={:.3} load_seconds={:.3} parse_seconds={:.3} opt_seconds={:.3} stop={}",
            stats.backend,
            stats.steps,
            stats.dispatched,
            stats.run_seconds,
            stats.total_seconds,
            stats.load_seconds,
            stats.parse_seconds,
            stats.opt_seconds,
            stats.stop.as_str()
        );
    }
    if cfg.stats_json {
        let mut err = std::io::stderr();
        stats.print_json(&mut err);
    } else if !cfg.quiet {
        let mut err = std::io::stderr();
        stats.print_human(&mut err);
    }
    let code = match stats.stop {
        StopReason::Normal => {
            if stats.guest_exited {
                stats.guest_status & 0xff
            } else {
                0
            }
        }
        StopReason::Limit => 3,
        StopReason::Tape => {
            if cfg.allow_negative {
                3
            } else {
                1
            }
        }
        StopReason::Io | StopReason::Other => 1,
    };
    let _ = std::io::stderr().flush();
    exit(code);
}
