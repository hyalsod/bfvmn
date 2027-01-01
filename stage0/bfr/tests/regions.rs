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

#[test]
fn zero_guard_and_failure_inside_a_run() {
    let source = hot(",>+>++>+++>++++<<<<[->>>>>>>>>+<<<<<<<<<]>.");
    for (x, stop) in [(0, "normal"), (2, "tape")] {
        let case = Case::new(&format!("fault-{x}"), &source, &[0, x]);
        let state = case.check(&["--no-cache", "--max-tape", "8"], stop);
        assert_eq!(state.stats[2], 6);
        assert_eq!(&state.tape[2..], &[x, 1, 2, 3, 4]);
    }
}

#[test]
fn seeded_byte_data_flow() {
    let mut seed = 123456789u32;
    let mut byte = || {
        seed = seed.wrapping_mul(1664525).wrapping_add(1013904223);
        (seed >> 24) as u8
    };
    let mut body = String::new();
    let mut input = vec![0];
    // All transfer loops have an odd source delta. No transfer writes
    // the control cell of a surrounding loop.
    for _ in 0..10 {
        body += &",>".repeat(12);
        body += &"<".repeat(12);
        input.extend((0..12).map(|_| byte()));
        let mut pos = 0;
        for _ in 0..51 {
            let next = usize::from(byte() % 10);
            if next > pos {
                body += &">".repeat(next - pos);
            } else {
                body += &"<".repeat(pos - next);
            }
            pos = next;
            body += [
                "+",
                "-",
                "[-]",
                "[->+<]",
                "[+++>---<]",
                "[[-]>[-]<]",
                "[->+>+<<]>>[-<<+>>]<<",
                "[->--<]",
            ][byte() as usize % 8];
        }
        body += &"<".repeat(pos);
        body += &".>".repeat(12);
        body += &"<".repeat(12);
    }
    let case = Case::new("seeded", &hot(&body), &input);
    case.check(&["--no-cache"], "normal");
}

#[test]
fn compare_halve_and_conditional_transfers() {
    let less = "[->>[-]+<[->[-]]>[[-]<<[-]>>>>[-]+<]<<<]";
    let half = "[->[-]+<[->>>+<<[-]]>[[-]>>>+<<]<<]";
    let mut body = String::new();
    let mut input = vec![0];
    for x in [0, 1, 2, 127, 254, 255] {
        input.extend([x, 127, 255, x, 255, 253, x]);
        body += &format!(",>,>>>,<<[-]>[-]<<<{less}>[-]>+>[-]<[-]<+>+>+>.<.<<<");
        body += &format!(",>>>,>,<<<[-]>[-]<<{half}>[-]>[-]>[->+<]>++<<<+>+<<.");
        body += ",[[-]>[-]>[-]>[-]>[->+<]>[-]<<<<<]>.>.<.<";
    }
    let case = Case::new("byte", &hot(&body), &input);
    case.check(&["--no-cache"], "normal");
}

#[test]
fn nonzero_byte_scratch_retries_before_any_write() {
    // Flag (+1) starts dirty. The original loop drains it before using
    // the flag. Skipping that work would give an incorrect step count.
    let half = "[->[-]+<[->>>+<<[-]]>[[-]>>>+<<]<<]";
    let source = hot(&format!(",>,<.{half}>.>.>.>."));
    let case = Case::new("scratch", &source, &[0, 137, 7]);
    let state = case.check(&["--no-cache"], "normal");
    assert_eq!(&state.out[state.out.len() - 5..], &[137, 0, 0, 68, 1]);
}

#[test]
fn register_pressure_preserves_every_update() {
    // Seven updated bytes are live until the second pass. The native
    // allocator has six registers, so no speculative stores may survive
    // when it retries the run with the ordinary emitter.
    let mut body = String::new();
    for pass in [",>", "+>", "++>", ".>"] {
        body += &pass.repeat(7);
        body += &"<".repeat(7);
    }
    let source = hot(&body);
    let case = Case::new("pressure", &source, &[0, 255, 8, 0, 254, 251, 7, 127]);
    let state = case.check(&["--no-cache"], "normal");
    assert_eq!(
        &state.out[state.out.len() - 7..],
        &[2, 11, 3, 1, 254, 10, 130]
    );
}

#[test]
fn skipped_conditional_does_not_expand_the_dump() {
    // The body clears its own test cell and always reaches the last
    // neighbor if entered. On a zero source the dump must end at the
    // test cell, even when the neighbors fit in the allocated tape.
    let source = hot(",[[-]>[-]+>[-]++>[-]+++<<<].");
    for x in [0, 1, 255] {
        let case = Case::new(&format!("once-{x}"), &source, &[0, x]);
        let state = case.check(&["--no-cache"], "normal");
        assert_eq!(state.stats[2], if x == 0 { 2 } else { 5 });
        assert_eq!(
            &state.tape[2..],
            if x == 0 { &[0][..] } else { &[0, 1, 2, 3] }
        );
        // On a nonzero input the interpreter checks the entire cache
        // footprint at the loop header, before clearing the test cell.
        let reason = if x == 0 { "normal" } else { "tape" };
        let limited = case.check(&["--no-cache", "--max-tape", "3"], reason);
        assert_eq!(&limited.tape[2..], &[x]);
    }
}

#[test]
fn transfer_back_into_test_cell_requires_a_second_iteration() {
    // Although the body starts with a clear, the nested transfer can
    // repopulate its test cell. A single conditional would leave 255.
    let source = hot(",>,<[[-]>[-<+>]<].>.");
    let case = Case::new("refill", &source, &[0, 3, 255]);
    let state = case.check(&["--no-cache"], "normal");
    assert_eq!(&state.out[state.out.len() - 2..], &[0, 0]);
}
