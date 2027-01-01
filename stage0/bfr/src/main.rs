//! Entry point for the `bfr` Brainfuck runner.
//!
//! The interpreter and JIT/AOT use an optimized Program, loaded from
//! cache or built from the folded BF stream. Heatmaps and the optional
//! word backend need that stream before optimization and bypass the cache.
//! All paths share the same I/O setup, Linux syscall transport and exit
//! handling. A word plan must match in full before opening any user files
//! for output, so fallback can never repeat an I/O operation.
//! See `README.md` for options, cache format, heatmaps and exit codes.

mod cache;
mod cli;
mod heat;
mod interp;
mod io;
mod jit;
mod loader;
mod op;
mod optimizer;
mod parse;
mod stats;
mod syscall;
mod syscall_impl;
mod tape;
mod word;

use cli::Backend;
use heat::{run_trace, Heat};
use interp::run_interp;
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

/// Open program I/O once the backend is selected. The small initial byte
/// tape is unused by word plans, which never allow a raw tape dump.
fn open_runtime(cfg: &cli::Config) -> (Tape, OutBuf, InBuf, Option<LinuxIo>) {
    let tape = Tape::new(cfg.max_tape, cfg.allow_negative);
    let out = match OutBuf::new(cfg.output_path.as_deref()) {
        Ok(o) => o,
        Err(e) => {
            eprintln!("[bfr] error: cannot open output: {e}");
            exit(1);
        }
    };
    let input = match InBuf::new(cfg.input_path.as_deref(), !cfg.linux_syscalls) {
        Ok(i) => i,
        Err(e) => {
            eprintln!("[bfr] error: cannot open input: {e}");
            exit(1);
        }
    };
    let sys = if cfg.linux_syscalls {
        Some(LinuxIo::with_args(
            cfg.trace_syscalls,
            &cfg.prog_path,
            &cfg.guest_args,
        ))
    } else {
        None
    };
    (tape, out, input, sys)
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

    // Heatmap mode needs the original instruction mapping, so it cannot use the optimized cache.
    if heat_on {
        let loaded = match load_program(&cfg.prog_path, cfg.fold) {
            Ok(l) => l,
            Err(e) => load_error_exit(e),
        };
        if cfg.check_only {
            eprintln!(
                "[bfr] ok: program_ops={} program_cmds={} max_depth={} load_seconds={:.3}",
                loaded.info.n_ops, loaded.info.n_cmd, loaded.info.max_depth, loaded.load_seconds
            );
            return;
        }
        let (mut tape, mut out, mut input, mut sys) = open_runtime(&cfg);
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
    // Word matching requires the original folded operations, before
    // ordinary optimization or a cache hit has erased their structure.
    let cache_ok = cfg.optimize && cfg.fold && !cfg.no_cache && cfg.backend != Backend::Word;
    let use_native = jit::enabled(&cfg);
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
        if !cfg.quiet {
            eprintln!("[bfr] cache: lookup");
        }
        if let Some((cf, hit_path)) = cache::read_cache_any(
            &cache_paths, hash, cfg.fold, cfg.optimize, use_native,
        ) {
            prog = cf.program;
            native_from_cache = cf.native;
            load_seconds = t_cache.elapsed().as_secs_f64();
            parse_seconds = 0.0;
            opt_seconds = 0.0;
            if !cfg.quiet {
                eprintln!(
                    "[bfr] cache: hit '{}' optimized_ops={} native_bytes={}",
                    hit_path.display(),
                    prog.ops.len(),
                    native_from_cache.len()
                );
            }
        } else {
            if !cfg.quiet {
                eprintln!("[bfr] cache: miss, loading and optimizing");
            }
            let loaded = match load_program(&cfg.prog_path, cfg.fold) {
                Ok(l) => l,
                Err(e) => load_error_exit(e),
            };
            load_seconds = loaded.load_seconds;
            parse_seconds = loaded.parse_seconds;
            if !cfg.quiet {
                eprintln!(
                    "[bfr] load: folded_ops={} program_cmds={} ({:.3}s)",
                    loaded.info.n_ops, loaded.info.n_cmd, loaded.load_seconds
                );
            }
            let t_opt = Instant::now();
            prog = build_program(loaded.ops, loaded.info, cfg.optimize, !cfg.quiet);
            opt_seconds = t_opt.elapsed().as_secs_f64();
            write_cache_paths(&cfg, &cache_paths, hash, &prog, None);
        }
    } else {
        let loaded = match load_program(&cfg.prog_path, cfg.fold) {
            Ok(l) => l,
            Err(e) => load_error_exit(e),
        };
        load_seconds = loaded.load_seconds;
        parse_seconds = loaded.parse_seconds;
        let t_opt = Instant::now();
        if cfg.backend == Backend::Word {
            if let Some(plan) = word::Plan::compile(&loaded.ops, &cfg) {
                drop(loaded.ops);
                let opt = t_opt.elapsed().as_secs_f64();
                let (mut tape, mut out, mut input, mut sys) = open_runtime(&cfg);
                let mut stats = plan.run(&loaded.info, &mut out, &mut input, &mut sys);
                finish(&cfg, &mut stats, load_seconds, parse_seconds, opt, t_all,
                       &mut tape, &mut out, &mut input, &mut sys);
            }
            if !cfg.quiet {
                eprintln!("[bfr] word: falling back to interpreter");
            }
        }
        prog = build_program(loaded.ops, loaded.info, cfg.optimize, !cfg.quiet);
        opt_seconds = t_opt.elapsed().as_secs_f64();
    }

    let (mut tape, mut out, mut input, mut sys) = open_runtime(&cfg);
    let mut stats: RunStats = match cfg.backend {
        Backend::Interp | Backend::Auto | Backend::Word => {
            run_interp(&prog, &cfg, &mut tape, &mut out, &mut input, &mut sys, None)
        }
        Backend::Jit => {
            // True runtime JIT: load previously compiled hot regions from the
            // cache, compile new hot regions on demand, then write the updated
            // region image back. AOT images are ignored here.
            let cached = jit::decode_image(&native_from_cache, cfg.backend);
            let mut s = run_interp(&prog, &cfg, &mut tape, &mut out, &mut input, &mut sys, cached);
            if let Some(blob) = s.jit_image.take() {
                if let Some(h) = cache_hash {
                    write_cache_paths(&cfg, &cache_paths, h, &prog, Some(&blob));
                }
            }
            s
        }
        Backend::Aot => {
            // Native images have their own version. Reuse the cached IR when
            // the machine code needs to be regenerated for this runner.
            let compiled;
            let image = if !use_native {
                None
            } else if let Some(img) = jit::decode_image(&native_from_cache, cfg.backend) {
                Some(img)
            } else {
                compiled = jit::compile_program(&prog, &cfg);
                compiled.as_deref().and_then(|code| {
                    if let Some(h) = cache_hash {
                        write_cache_paths(&cfg, &cache_paths, h, &prog, Some(code));
                    }
                    jit::decode_image(code, cfg.backend)
                })
            };
            match image {
                Some(img) if img.whole => {
                    match jit::run_native(&img, &prog, &cfg, &mut tape, &mut out, &mut input, &mut sys) {
                        Some(s) => s,
                        None => run_interp(&prog, &cfg, &mut tape, &mut out, &mut input, &mut sys, None),
                    }
                }
                Some(img) => {
                    run_interp(&prog, &cfg, &mut tape, &mut out, &mut input, &mut sys, Some(img))
                }
                None => {
                    if cfg.max_steps == 0 && !native_from_cache.is_empty() && !cfg.quiet {
                        eprintln!("[bfr] native: invalid cached image; using interpreter");
                    }
                    run_interp(&prog, &cfg, &mut tape, &mut out, &mut input, &mut sys, None)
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
