//! Differential checks for native row loops. Each six-byte row has a
//! marker at offset zero and scratch at one. Input initializes the rows
//! at run time, so the optimizer cannot assume their values. The final
//! output also observes where a sweep leaves the data pointer.
//!
//! AOT starts at the first instruction. JIT runs a prefix in the same
//! window to trigger compilation before entering the test loop. Compare
//! each backend with the interpreter on the same input and prefix.

#![cfg(target_arch = "x86_64")]

use std::{fs, path::Path, process::Command};

const GROW: &str = "[[>>>>>>]+>[-]>[-]>[-]>[-]>[-]>[-]<<<<<<[<<<<<<]>>>>>>-]";
const SHRINK: &str = "[[>>>>>>]<<<<<<-<<<<<<[<<<<<<]>>>>>>-]";
const CLEAR: &str = "[>>[-]>[-]>>>]<<<<<<[<<<<<<]";
const SHIFT: &str = "[>>[-<<<<<<<<<<<<+>>>>>>>>>>>>]>>>>]<<<<<<[<<<<<<]";
const COPY: &str = "[>>>>[-<<<+>>>]<<<[->>>+>+<<<<]>>>>>]<<<<<<[<<<<<<]";
const FLIP: &str = "[>+>>[-<<->>]<<[->>+<<]>>>>>]";

// Multiply columns 4 and 2 into column 3. The right sentinel receives
// the shifted-out digits. Carry propagates in the opposite direction.
const MULTIPLY: &str = concat!(
    "[>->>>[-<<<+>>>]<<<[->>>+<<<<[->>[-<<+>>]<<[->>+>+<<<]+>>>>>>]<<<<<[<<<<<<]]",
    ">>>>>>[>>>>>>]<<<<<<[>[->>>>>>+<<<<<<]<<<<<<<]>[->>>>>>+<<<<<<]<+>>>>>]"
);
const CARRY: &str = "[>[-]<->>>[-<<<+>[-<-<<<+>>>>]<[->+<]>>>]<<[->>+<<]<+<<<<<<]";

// Compare columns 2 and 3, setting flag 4 or 5 on the left sentinel.
const COMPARE: &str = concat!(
    "[>>[-<<->>]+<<[->>->[-<<<+>>>]<<<[->>>+<<<<<<<<<[<<<<<<]>>>>[-]+>>[>>>>>>]>+<]]",
    "+>>>[-<<<->>>]+<<<[->>>-<[-<<+>>]<<[->>+<<<<<<<<[<<<<<<]>>>>>[-]+>[>>>>>>]>[-]+<]]",
    "+>[-<[>>>>>>]<<<<<]>>>>>]<<<<<<[<<<<<<]"
);

// Add columns 2 and 3 to column 4 with a carry in column 1.
const RIPPLE: &str = concat!(
    "[>[->>>+<<[->>-<<<<<<<<<+>>>>>>>>[->+<]<]>[->-<<<<<<<<<+>>>>>>>>]<<]",
    ">[->>+<[->-<<<<<<<<<+>>>>>>>>]<]>[->+<]<<<<<<<<<]"
);

fn compare(name: &str, cells: &[u8], start: usize, body: &str, flags: &[&str], fused: bool) {
    let path = Path::new(env!("CARGO_TARGET_TMPDIR"))
        .join(format!("rows-{}-{name}.bf", std::process::id()));
    let input = path.with_extension("bin");
    let dump = path.with_extension("tape");
    fs::write(&input, cells).unwrap();
    let init = ",>".repeat(cells.len()) + &"<".repeat(cells.len() - 6 * start);
    for (backend, prefix) in [("--aot", ""), ("--jit", "-[>-[->+.<]<-]>>[-]<<")] {
        fs::write(&path, format!("{prefix}{init}{body}.")).unwrap();
        let run = |mode| {
            let output = Command::new(env!("CARGO_BIN_EXE_bfr"))
                .args([mode, "--no-cache", "--stats-json", "--dump-tape"])
                .arg(&dump)
                .args(flags)
                .arg(&path)
                .arg(&input)
                .output()
                .unwrap();
            let log = String::from_utf8_lossy(&output.stderr);
            let number = |key: &str| {
                log.split_once(&format!(r#""{key}":"#))
                    .unwrap()
                    .1
                    .split(',')
                    .next()
                    .unwrap()
                    .parse::<i64>()
                    .unwrap()
            };
            let stop = if flags.contains(&"--max-tape") {
                "tape"
            } else {
                "normal"
            };
            assert_eq!(
                output.status.code(),
                Some(i32::from(stop == "tape")),
                "{name} {log}"
            );
            assert!(log.contains(&format!(r#""stop":"{stop}""#)), "{name} {log}");
            if mode != "--interp" {
                assert!(number("jit_entries") > 0, "{name} {log}");
            }
            if mode == "--aot" && fused {
                // All input operations, one move, one reduction and one output.
                assert_eq!(
                    number("dispatched_ops"),
                    cells.len() as i64 + 3,
                    "{name} {log}"
                );
            }
            let stats = ["steps", "min_addr", "max_addr"].map(number);
            (stats, fs::read(&dump).unwrap(), output.stdout)
        };
        let expected = run("--interp");
        let actual = run(backend);
        assert_eq!(actual.0, expected.0, "{backend} {name}");
        assert_eq!(actual.1, expected.1, "{backend} {name}");
        assert!(actual.2 == expected.2, "{backend} {name} output");
    }
    for file in [dump, path, input] {
        fs::remove_file(file).unwrap();
    }
}

fn digits() -> Vec<u8> {
    [
        [0, 0, 0, 0, 17, 23],
        [1, 0, 1, 1, 0, 0],
        [1, 0, 0, 1, 1, 0],
        [1, 0, 1, 0, 1, 0],
    ]
    .concat()
}

#[test]
fn compare_and_ripple() {
    let mut t = digits();
    compare("less", &t, 1, COMPARE, &[], true);
    t.swap(14, 15);
    compare("greater", &t, 1, COMPARE, &[], true);
    t[14] = 0;
    t[21] = 1;
    compare("equal", &t, 1, COMPARE, &[], true);
    t[19] = 3;
    t[15] = 255;
    t[16] = 254;
    compare("wrapping", &t, 3, RIPPLE, &[], true);
}

#[test]
fn multiplication_and_carry_guards() {
    let mut t = digits();
    let product = format!("[>+>>>>>]<<<<<<[<<<<<<]>>>>>>{MULTIPLY}<<<<<<{CARRY}");
    compare("product", &t, 1, &product, &[], true);
    t[14] = 2;
    compare("nonbinary", &t, 1, &product, &[], false);
    t[14] = 1;
    for i in [7, 13, 19] {
        t[i] = 1;
    }
    compare("multiply", &t, 1, MULTIPLY, &[], true);
    t[21] = 255;
    compare("carry", &t, 3, CARRY, &[], true);
    t.truncate(12);
    compare("single", &t, 1, MULTIPLY, &[], false);
}

#[test]
fn product_width_and_cross_window_exit() {
    // The JIT prefix and input put the end of the fused loop in the
    // next window. Include the spill byte in the observable result.
    let product = format!("[>+>>>>>]<<<<<<[<<<<<<]>>>>>>{MULTIPLY}<<<<<<{CARRY}");
    let mut t = vec![0; 6];
    for i in 0..32 {
        t.extend([1, 0, 1, 255, u8::from(i % 3 != 1), 0]);
    }
    t.extend([0, 0, 250, 0, 0, 0]);
    compare("full-width", &t, 1, &product, &[], true);
    t[33 * 6..].copy_from_slice(&[1, 0, 1, 255, 1, 0]);
    compare("too-wide", &t, 1, &product, &[], false);
}

#[test]
fn resize_clears_dirty_rows_and_rejects_nonunit_markers() {
    let mut t = digits();
    t[6] = 2;
    t.extend([0, 3, 255, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14]);
    compare("grow", &t, 1, GROW, &[], true);
    compare("shrink", &t, 1, SHRINK, &[], true);
    t[18] = 2;
    compare("repeat", &t, 1, SHRINK, &[], false);
}

#[test]
fn sweeps_and_partial_retries() {
    let mut t = digits();
    t[7] = 255;
    t[10] = 1;
    compare("copy", &t, 1, COPY, &[], true);
    t[9] = 254;
    compare("flip", &t, 1, FLIP, &[], true);
    compare(
        "flip-partial",
        &t[..20],
        1,
        FLIP,
        &["--max-tape", "23"],
        false,
    );
    compare("clear", &t, 1, CLEAR, &[], true);
    t[8] = 0;
    compare("empty-left", &t, 1, SHIFT, &[], true);
    t[8] = 1;
    compare("left", &t, 1, SHIFT, &["--allow-negative"], true);
    compare("left-error", &t, 1, SHIFT, &["--max-tape", "32"], false);
    compare("partial", &t[..20], 1, CLEAR, &["--max-tape", "22"], false);
    compare(
        "scan-error",
        &t[..20],
        1,
        GROW,
        &["--max-tape", "23"],
        false,
    );
}

#[test]
fn scans_stop_at_the_last_valid_marker() {
    // Without a row loop AOT uses its scan helper. A hot JIT window
    // emits the payload-free walk and retries the failing stride.
    let mut t = digits();
    compare(
        "scan-forward",
        &t,
        1,
        "[>>>>>>]",
        &["--max-tape", "24"],
        false,
    );
    t[0] = 1;
    compare("scan-back", &t, 3, "[<<<<<<]", &["--max-tape", "24"], false);
}
