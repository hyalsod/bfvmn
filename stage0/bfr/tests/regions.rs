//! Exercise the native entry map, cache ownership and guarded cell runs.
//!
//! A zero input skips a cold section large enough to select an indexed AOT
//! image. Two counters heat the JIT window before the first data byte.
//! Compare observable state with the interpreter, including partial runs.
//! Each case has its own program, input, tape dump and cache directory.

#![cfg(target_arch = "x86_64")]

use std::{
    fs,
    path::{Path, PathBuf},
    process::Command,
};

struct Case(PathBuf);

#[derive(Debug, PartialEq)]
struct State {
    status: i32,
    stop: String,
    tape_error: Option<String>,
    stats: [i64; 3],
    out: Vec<u8>,
    tape: Vec<u8>,
}

fn number(log: &str, key: &str) -> i64 {
    log.split_once(&format!(r#""{key}":"#))
        .unwrap()
        .1
        .split(',')
        .next()
        .unwrap()
        .parse()
        .unwrap()
}

impl Case {
    fn new(name: &str, program: &str, input: &[u8]) -> Self {
        let dir = Path::new(env!("CARGO_TARGET_TMPDIR"))
            .join(format!("regions-{}-{name}", std::process::id()));
        fs::create_dir(&dir).unwrap();
        fs::write(dir.join("program.bf"), program).unwrap();
        fs::write(dir.join("input.bin"), input).unwrap();
        Self(dir)
    }

    fn run(&self, backend: &str, options: &[&str]) -> (State, String) {
        let output = Command::new(env!("CARGO_BIN_EXE_bfr"))
            .current_dir(&self.0)
            .env("USERPROFILE", &self.0)
            .args([backend, "--stats-json", "--dump-tape", "dump.bin"])
            .args(options)
            .args(["program.bf", "input.bin"])
            .output()
            .unwrap();
        let log = String::from_utf8(output.stderr).unwrap();
        assert!(
            log.contains(&format!(r#""backend":"{}""#, &backend[2..])),
            "{log}"
        );
        let state = State {
            status: output.status.code().unwrap(),
            // Verify the faulting address and IR position as well as the
            // stop reason. A range guard may fail before the offending op.
            tape_error: log
                .lines()
                .find(|line| line.starts_with("[bfr] error: data pointer"))
                .map(str::to_owned),
            stop: log
                .split_once(r#""stop":""#)
                .unwrap()
                .1
                .split('"')
                .next()
                .unwrap()
                .to_owned(),
            stats: ["steps", "min_addr", "max_addr"].map(|k| number(&log, k)),
            out: output.stdout,
            tape: fs::read(self.0.join("dump.bin")).unwrap(),
        };
        (state, log)
    }

    fn check(&self, options: &[&str], stop: &str) -> State {
        let (reference, _) = self.run("--interp", options);
        assert_eq!(reference.stop, stop);
        assert_eq!(reference.tape_error.is_some(), stop == "tape");
        for backend in ["--aot", "--jit"] {
            let (actual, log) = self.run(backend, options);
            assert!(
                actual == reference,
                "{backend} differs from interpreter: {log}"
            );
            assert!(number(&log, "jit_code_bytes") > 0, "{log}");
        }
        reference
    }
}

impl Drop for Case {
    fn drop(&mut self) {
        fs::remove_dir_all(&self.0).unwrap();
    }
}

// A single output in the inner loop prevents loop result caching.
fn hot(body: &str) -> String {
    format!(",[{}]-[>-[->+.<]<-]>>[-]{body}", ".".repeat(1024))
}

#[test]
fn backend_switch_and_native_version_rebuild_only_the_image() {
    let case = Case::new("cache", &hot(",[->+<]>."), &[0, 211]);
    let (expected, _) = case.run("--interp", &["--no-cache"]);
    for (mode, marker) in [
        ("--jit", "cache: miss"),
        ("--jit", "jit: 1 cached regions"),
        ("--aot", "native: compiled whole"),
        ("--aot", "cache: hit"),
        ("--jit", "jit: 0 cached regions"),
    ] {
        let (actual, log) = case.run(mode, &[]);
        assert!(actual == expected && log.contains(marker), "{log}");
        assert!(number(&log, "jit_code_bytes") > 0);
        if marker == "cache: hit" {
            assert!(!log.contains("native: validate"));
        }
    }

    // Retain the exact IR and replace just the version in the LZ4 block.
    let path = case.0.join("program.bfr_cache");
    let mut cache = fs::read(&path).unwrap();
    let field = |i| u64::from_le_bytes(cache[i..i + 8].try_into().unwrap()) as usize;
    let start = 72 + field(48);
    let mut image = lz4_flex::block::decompress(&cache[start..], field(56)).unwrap();
    assert_eq!(&image[..4], b"BFRN");
    image[4..8].copy_from_slice(&12u32.to_le_bytes());
    let packed = lz4_flex::block::compress(&image);
    cache[64..72].copy_from_slice(&(packed.len() as u64).to_le_bytes());
    cache.truncate(start);
    cache.extend(packed);
    fs::write(path, cache).unwrap();
    let (actual, log) = case.run("--jit", &[]);
    assert!(
        actual == expected
            && log.contains("cache: hit")
            && log.contains("jit: 0 cached regions")
            && log.contains("hot region triggered"),
        "{log}"
    );

    let flags = ["--max-steps", "12345"];
    let (limited, _) = case.run("--interp", &flags);
    assert_eq!(limited.stop, "max_steps");
    for mode in ["--jit", "--aot"] {
        let (actual, log) = case.run(mode, &flags);
        assert!(
            actual == limited && number(&log, "jit_code_bytes") == 0,
            "{log}"
        );
    }
}

#[test]
fn nested_back_edges_cross_hot_windows() {
    // The outer back edge lands inside a window. All inner operations
    // terminate even after the source and destination have wrapped.
    let source = format!("++[>-[>{}.<-]<-]", "+[->+<]".repeat(1320));
    let case = Case::new("cross", &source, &[]);
    let expected = case.check(&["--no-cache"], "normal");
    let (actual, log) = case.run("--jit", &["--no-cache"]);
    assert!(
        actual == expected && number(&log, "jit_chunks") >= 3,
        "{log}"
    );
}

#[test]
fn grow_in_both_directions_and_preserve_the_origin() {
    let left = "<".repeat(36000);
    let right = ">".repeat(36000);
    let case = Case::new(
        "grow",
        &hot(&format!(",.{left}+.{right}.{right}++.{left}.")),
        &[0, 69],
    );
    let state = case.check(
        &["--no-cache", "--allow-negative", "--max-tape", "80000"],
        "normal",
    );
    assert_eq!(&state.out[state.out.len() - 5..], &[69, 1, 69, 2, 69]);
    assert_eq!(&state.stats[1..], &[-35998, 36002]);
}
