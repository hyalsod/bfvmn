//! Command-line options and validation.
//!
//! `parse` turns argv into `Config`; backend aliases (`--interp`, `--jit`,
//! `--word`, `--fast`, `--aot`, `--backend ...`) are normalised to `Backend`.
//! `--no-fold` also disables optimizer passes, matching the README.

use std::path::PathBuf;

pub const MAX_GUEST_ARGC: usize = 61;
pub const MAX_GUEST_ARG_BYTES: usize = 4096;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Backend {
    Auto,
    Interp,
    Word,
    Jit,
    Aot,
}

#[derive(Clone, Debug)]
pub struct Config {
    pub prog_path: String,
    pub input_path: Option<String>,
    pub output_path: Option<String>,
    pub dump_path: Option<String>,
    pub max_steps: u64,
    pub max_tape: usize,
    pub allow_negative: bool,
    pub fold: bool,
    pub optimize: bool,
    pub no_cache: bool,
    pub backend: Backend,
    pub quiet: bool,
    pub stats_json: bool,
    pub check_only: bool,
    pub linux_syscalls: bool,
    pub guest_args: Vec<String>,
    pub trace_syscalls: bool,
    pub heatmap_all: bool,
    pub heat_code: Option<String>,
    pub heat_mem: Option<String>,
    pub heat_ptr: Option<String>,
    pub heat_data: Option<String>,
    pub heat_region_map: Option<String>,
    pub heat_region_data: Option<String>,
    pub heat_width: usize,
    pub heat_dir: Option<String>,
    pub prog_bytes: u64,
}

impl Default for Config {
    fn default() -> Self {
        Config {
            prog_path: String::new(),
            input_path: None,
            output_path: None,
            dump_path: None,
            max_steps: 0,
            max_tape: 1 << 26,
            allow_negative: false,
            fold: true,
            optimize: true,
            no_cache: false,
            backend: Backend::Auto,
            quiet: false,
            stats_json: false,
            check_only: false,
            linux_syscalls: false,
            guest_args: Vec::new(),
            trace_syscalls: false,
            heatmap_all: false,
            heat_code: None,
            heat_mem: None,
            heat_ptr: None,
            heat_data: None,
            heat_region_map: None,
            heat_region_data: None,
            heat_width: 0,
            heat_dir: None,
            prog_bytes: 0,
        }
    }
}

pub fn usage() -> String {
    "\
bfr - optimizing standard Brainfuck executor (Rust)\n\
\n\
Usage:\n\
  bfr [options] program.(bf|bfc) [input-file] [-- guest-argument ...]\n\
\n\
Options:\n\
  -o, --output FILE       write program output to FILE\n\
  -i, --input FILE        read ',' input from FILE\n\
      --max-steps N       abort (exit 3) after N steps (0 = unlimited)\n\
      --max-tape N        tape span limit in bytes (default 67108864, 0 = unlimited)\n\
      --allow-negative    allow the data pointer below address 0\n\
      --no-fold           disable run-length folding\n\
      --no-opt            skip optimizer passes (default: optimize)\n\
      --no-cache          do not read or write .bfr_cache\n\
      --backend NAME      interp | word | jit | aot | auto (default auto)\n\
      --word              fuse recognized BF word operations without BF step counts\n\
      --interp            use the optimizing interpreter\n\
      --jit, --fast       use the runtime hot-region x86-64 JIT backend\n\
      --aot               use the AOT backend (build/load native .bfr_cache)\n\
      --dump-tape FILE    write tape [min..max] as raw bytes at exit\n\
      --heatmap           enable code + memory + pointer heatmaps\n\
      --heatmap-code FILE code execution-count BMP\n\
      --heatmap-mem FILE  memory access-count BMP\n\
      --heatmap-ptr FILE  pointer-position BMP\n\
      --heatmap-width N   cells per heatmap row\n\
      --heatmap-data FILE raw counts TSV\n\
      --heatmap-region-map FILE   BF range -> region map TSV\n\
      --heatmap-region-data FILE  per-region counts TSV\n\
      --linux-syscalls    enable Linux RV32 syscall transport (BFSC1/BFSC2)\n\
      --                  end bfr options; following values become guest argv\n\
      --trace-syscalls    trace syscall requests/replies on stderr\n\
      --stats-json        print statistics as JSON on stderr\n\
      --quiet             suppress human-readable statistics\n\
      --check             parse and validate only\n\
  -h, --help              show this help\n\
\n\
Exit codes: 0 ok, 1 runtime/IO error, 2 parse error, 3 --max-steps exceeded\n"
        .to_string()
}

fn die(msg: &str) -> ! {
    eprintln!("[bfr] error: {msg}");
    std::process::exit(1);
}

fn opt_value(arg: &str, name: &str, args: &[String], i: &mut usize) -> Option<String> {
    if !arg.starts_with(name) {
        return None;
    }
    let rest = &arg[name.len()..];
    if rest.is_empty() {
        if *i + 1 >= args.len() {
            die(&format!("option {name} requires a value"));
        }
        *i += 1;
        return Some(args[*i].clone());
    }
    if let Some(v) = rest.strip_prefix('=') {
        return Some(v.to_string());
    }
    None
}

fn parse_u64(s: &str, what: &str) -> u64 {
    if s.starts_with('-') || s.starts_with('+') {
        die(&format!(
            "invalid value for {what}: '{s}' (must be a non-negative integer)"
        ));
    }
    let t = s.trim();
    let r = if let Some(h) = t.strip_prefix("0x").or_else(|| t.strip_prefix("0X")) {
        u64::from_str_radix(h, 16)
    } else {
        t.parse::<u64>()
    };
    match r {
        Ok(v) => v,
        Err(_) => die(&format!("invalid value for {what}: '{s}'")),
    }
}

fn is_option(s: &str) -> bool {
    s.starts_with('-') && s.len() > 1
}

pub fn parse_args(args: &[String]) -> Config {
    let mut cfg = Config::default();
    let mut pos: Vec<String> = Vec::new();
    let mut guest_args: Vec<String> = Vec::new();
    let mut after_separator = false;
    let mut i = 0usize;
    while i < args.len() {
        let arg = &args[i];
        if after_separator {
            guest_args.push(arg.clone());
            i += 1;
            continue;
        }
        if arg == "--" {
            after_separator = true;
            i += 1;
            continue;
        }
        if arg == "--help" || arg == "-h" {
            print!("{}", usage());
            std::process::exit(0);
        }
        if arg == "--check" {
            cfg.check_only = true;
            i += 1;
            continue;
        }
        if arg == "--no-fold" {
            cfg.fold = false;
            cfg.optimize = false;
            i += 1;
            continue;
        }
        if arg == "--no-opt" || arg == "--no-optimize" {
            cfg.optimize = false;
            i += 1;
            continue;
        }
        if arg == "--no-cache" {
            cfg.no_cache = true;
            i += 1;
            continue;
        }
        if arg == "--fast" || arg == "--jit" {
            cfg.backend = Backend::Jit;
            i += 1;
            continue;
        }
        if arg == "--word" {
            cfg.backend = Backend::Word;
            i += 1;
            continue;
        }
        if arg == "--interp" {
            cfg.backend = Backend::Interp;
            i += 1;
            continue;
        }
        if arg == "--aot" {
            cfg.backend = Backend::Aot;
            i += 1;
            continue;
        }
        if arg == "--quiet" {
            cfg.quiet = true;
            i += 1;
            continue;
        }
        if arg == "--linux-syscalls" {
            cfg.linux_syscalls = true;
            i += 1;
            continue;
        }
        if arg == "--trace-syscalls" {
            cfg.trace_syscalls = true;
            i += 1;
            continue;
        }
        if arg == "--stats-json" {
            cfg.stats_json = true;
            i += 1;
            continue;
        }
        if arg == "--allow-negative" {
            cfg.allow_negative = true;
            i += 1;
            continue;
        }
        if arg == "--heatmap" {
            cfg.heatmap_all = true;
            i += 1;
            continue;
        }
        if let Some(v) = opt_value(arg, "--backend", args, &mut i) {
            cfg.backend = match v.as_str() {
                "auto" => Backend::Auto,
                "word" => Backend::Word,
                "interp" | "interpreter" => Backend::Interp,
                "jit" => Backend::Jit,
                "aot" => Backend::Aot,
                _ => die(&format!("unknown backend '{v}'")),
            };
            i += 1;
            continue;
        }
        if let Some(v) = opt_value(arg, "--heatmap-code", args, &mut i) {
            cfg.heat_code = Some(v);
            i += 1;
            continue;
        }
        if let Some(v) = opt_value(arg, "--heatmap-mem", args, &mut i) {
            cfg.heat_mem = Some(v);
            i += 1;
            continue;
        }
        if let Some(v) = opt_value(arg, "--heatmap-ptr", args, &mut i) {
            cfg.heat_ptr = Some(v);
            i += 1;
            continue;
        }
        if let Some(v) = opt_value(arg, "--heatmap-data", args, &mut i) {
            cfg.heat_data = Some(v);
            i += 1;
            continue;
        }
        if let Some(v) = opt_value(arg, "--heatmap-region-map", args, &mut i) {
            cfg.heat_region_map = Some(v);
            i += 1;
            continue;
        }
        if let Some(v) = opt_value(arg, "--heatmap-region-data", args, &mut i) {
            cfg.heat_region_data = Some(v);
            i += 1;
            continue;
        }
        if let Some(v) = opt_value(arg, "--heatmap-width", args, &mut i) {
            let n = parse_u64(&v, "--heatmap-width");
            if n == 0 || n > 1_000_000 {
                die(&format!("--heatmap-width must be in 1..1000000 (got {n})"));
            }
            cfg.heat_width = n as usize;
            i += 1;
            continue;
        }
        if let Some(v) = opt_value(arg, "-o", args, &mut i)
            .or_else(|| opt_value(arg, "--output", args, &mut i))
        {
            cfg.output_path = Some(v);
            i += 1;
            continue;
        }
        if let Some(v) = opt_value(arg, "-i", args, &mut i)
            .or_else(|| opt_value(arg, "--input", args, &mut i))
        {
            cfg.input_path = Some(v);
            i += 1;
            continue;
        }
        if let Some(v) = opt_value(arg, "--max-steps", args, &mut i) {
            cfg.max_steps = parse_u64(&v, "--max-steps");
            i += 1;
            continue;
        }
        if let Some(v) = opt_value(arg, "--max-tape", args, &mut i) {
            let n = parse_u64(&v, "--max-tape");
            cfg.max_tape = n as usize;
            i += 1;
            continue;
        }
        if let Some(v) = opt_value(arg, "--dump-tape", args, &mut i) {
            cfg.dump_path = Some(v);
            i += 1;
            continue;
        }
        if is_option(arg) {
            die(&format!("unknown option '{arg}' (try --help)"));
        }
        if pos.len() >= 2 {
            die(&format!("too many positional arguments: '{arg}'"));
        }
        pos.push(arg.clone());
        i += 1;
    }
    if pos.is_empty() {
        eprint!("{}", usage());
        die("no program file given");
    }
    cfg.prog_path = pos[0].clone();
    if after_separator && !cfg.linux_syscalls {
        die("-- guest arguments require --linux-syscalls");
    }
    if guest_args.len() + 1 > MAX_GUEST_ARGC {
        die(&format!(
            "too many guest arguments (maximum argc is {})",
            MAX_GUEST_ARGC
        ));
    }
    if cfg.linux_syscalls {
        let guest_bytes: usize = cfg.prog_path.as_bytes().len()
            + guest_args.iter().map(|s| s.as_bytes().len()).sum::<usize>()
            + guest_args.len() + 1;
        if guest_bytes > MAX_GUEST_ARG_BYTES {
            die(&format!(
                "guest arguments exceed the {}-byte startup area",
                MAX_GUEST_ARG_BYTES
            ));
        }
    }
    cfg.guest_args = guest_args;
    if pos.len() == 2 {
        if cfg.input_path.is_some() {
            die("input file given twice");
        }
        cfg.input_path = Some(pos[1].clone());
    }
    if cfg.heatmap_all {
        let p = PathBuf::from(&cfg.prog_path);
        let dir = p.with_file_name(format!(
            "{}_heatmap",
            p.file_stem().and_then(|s| s.to_str()).unwrap_or("program")
        ));
        let ds = dir.to_string_lossy().to_string();
        cfg.heat_dir = Some(ds.clone());
        if cfg.heat_code.is_none() {
            cfg.heat_code = Some(format!("{ds}/code.bmp"));
        }
        if cfg.heat_mem.is_none() {
            cfg.heat_mem = Some(format!("{ds}/memory.bmp"));
        }
        if cfg.heat_ptr.is_none() {
            cfg.heat_ptr = Some(format!("{ds}/pointer.bmp"));
        }
    }
    for (name, value) in [
        ("--heatmap-code", &cfg.heat_code),
        ("--heatmap-mem", &cfg.heat_mem),
        ("--heatmap-ptr", &cfg.heat_ptr),
        ("--heatmap-data", &cfg.heat_data),
        ("--heatmap-region-map", &cfg.heat_region_map),
        ("--heatmap-region-data", &cfg.heat_region_data),
    ] {
        if value.as_deref() == Some("") {
            die(&format!("{name} path must not be empty"));
        }
    }
    if cfg.trace_syscalls && !cfg.linux_syscalls {
        die("--trace-syscalls requires --linux-syscalls");
    }
    if cfg.heat_data.is_some()
        && cfg.heat_code.is_none()
        && cfg.heat_mem.is_none()
        && cfg.heat_ptr.is_none()
    {
        die("--heatmap-data requires at least one of --heatmap-code, --heatmap-mem, --heatmap-ptr");
    }
    if cfg.heat_region_map.is_some() != cfg.heat_region_data.is_some() {
        die("--heatmap-region-map and --heatmap-region-data must be given together");
    }
    cfg
}

#[cfg(test)]
mod tests {
    use super::{parse_args, Backend};

    #[test]
    fn guest_arguments_follow_separator() {
        let args = [
            "--linux-syscalls".to_string(),
            "guest.bfc".to_string(),
            "--".to_string(),
            "-x".to_string(),
            "two words".to_string(),
        ];
        let cfg = parse_args(&args);
        assert_eq!(cfg.prog_path, "guest.bfc");
        assert_eq!(cfg.guest_args, ["-x", "two words"]);
        assert!(cfg.linux_syscalls);
        assert_eq!(cfg.backend, Backend::Auto);
    }

    #[test]
    fn no_separator_keeps_guest_arguments_empty() {
        let args = ["guest.bf".to_string()];
        let cfg = parse_args(&args);
        assert!(cfg.guest_args.is_empty());
        assert!(!cfg.linux_syscalls);
    }
}
