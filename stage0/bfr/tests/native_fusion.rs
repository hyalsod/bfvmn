//! Exercise a single hot region at a time. The outer counters occupy cells
//! 0 and 1. Each body starts and ends at cell 2 and runs long enough for
//! the JIT to replace interpreted execution midway through the test.
//! Compare observable BF state, including the dynamic cost of the loops.
//! The number of dispatched IR operations may differ after fusion.

#![cfg(target_arch = "x86_64")]

use std::fs;
use std::path::Path;
use std::process::Command;

fn compare(name: &str, body: &str, classification: &str) {
    compare_with_input(name, body, classification, &[], "normal");
}

fn compare_with_input(name: &str, body: &str, classification: &str, bytes: &[u8], stop: &str) {
    let source = Path::new(env!("CARGO_TARGET_TMPDIR"))
        .join(format!("fusion-{}-{name}.bf", std::process::id()));
    let input = source.with_extension("bin");
    fs::write(&input, bytes).unwrap();
    fs::write(&source, format!("-[>-[>{body}<-]<-]")).unwrap();
    let run = |backend: &str| {
        let dump = source.with_extension("tape");
        let output = Command::new(env!("CARGO_BIN_EXE_bfr"))
            .args([
                backend,
                "--no-cache",
                "--stats-json",
                "--max-tape",
                "64",
                "--dump-tape",
            ])
            .arg(&dump)
            .arg(&source)
            .arg(&input)
            .output()
            .unwrap();
        let log = String::from_utf8_lossy(&output.stderr);
        assert_eq!(
            output.status.code(),
            Some(i32::from(stop == "tape")),
            "{log}"
        );
        assert!(log.contains(classification), "{log}");
        assert!(log.contains(&format!(r#""stop":"{stop}""#)), "{log}");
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
        if backend == "--jit" {
            assert!(log.contains("jit: hot region triggered"), "{log}");
            assert!(
                number("jit_entries") > 0 && number("jit_code_bytes") > 0,
                "{log}"
            );
        }
        let tape = fs::read(&dump).unwrap();
        fs::remove_file(dump).unwrap();
        let stats = ["steps", "min_addr", "max_addr"].map(number);
        (stats, tape, output.stdout)
    };
    let expected = run("--interp");
    let actual = run("--jit");
    fs::remove_file(source).unwrap();
    fs::remove_file(input).unwrap();
    assert_eq!(actual.0, expected.0);
    assert_eq!(actual.1, expected.1);
    assert!(actual.2 == expected.2, "{name} output differs");
}

#[test]
fn repeated_empty_transfer_preserves_cache_footprint() {
    // Only the last two iterations enter the counter loop. With y zero,
    // the first misses the cache and skips the destination. The second
    // hits and records the full shape, extending the dump by two cells.
    let mut input = vec![0; 255 * 255 - 2];
    input.extend([1, 1]);
    compare_with_input(
        "empty-transfer",
        ",[->[->>+<<]<]>[-]<",
        "cache=1 ",
        &input,
        "normal",
    );
}

#[test]
fn constant_byte_comparison() {
    // Layout: source, operand, flag, join, result. The operand gains three
    // and loses up to two, so wraparound exercises both comparison arms.
    let init = ">+++>[-]>[-]<<<[-]++>>>>[-]-<<<<";
    let less = "[->>[-]+<[->[-]]>[[-]<<[-]>>>>[-]+<]<<<]";
    compare("byte", &format!("{init}{less}>.>>>.<<<<"), "byte=1 ");
}

#[test]
fn counter_transfer_and_packed_clear() {
    // Take the inner transfer with x=2, y=255. Then skip it with x=0,
    // y=2. Observe the shared destination before draining four bytes.
    let pair = "[->>>+<<[->>-<<]<]>[->>+<<]<";
    let clear = "-->+>->++<<<[-]>[-]>[-]>[-]<<<";
    compare(
        "counter",
        &format!("++>-<{pair}>++<{pair}>>>.<<<{clear}"),
        "cache=1 ",
    );
}

#[test]
fn copy_four_bytes_and_clear_shared_target() {
    // The four source bytes are followed by four destinations and four
    // temporaries. Each pair of transfers leaves the source intact.
    let init = format!(">>>>{}[-]{}+>++>->---<<<", "[-]>".repeat(7), "<".repeat(11));
    let copy = "[->>>>+>>>>+<<<<<<<<]>>>>>>>>[-<<<<<<<<+>>>>>>>>]<<<<<<<";
    let mut body = format!("{init}{}.>.>.>.>++++<<<<", copy.repeat(4));
    // Each copied byte can clear the same target. Charge its old value once.
    for distance in (1..=4).rev() {
        body += &format!("[[-]{}[-]{}]>", ">".repeat(distance), "<".repeat(distance));
    }
    body += ".<<<<<<<<";
    compare("copy-clear", &body, "linear=2 ");
}

#[test]
fn walk_carries_control_scalars_and_word() {
    // Each eight-byte row holds a counter, six data bytes and a spacer.
    // Two seeded rows force wrapping additions. Carry the first two data
    // bytes separately from the final four and inspect all six on exit.
    let row = ">+>->++>-->+++>---";
    let transfer = "[->>>>>>>>+<<<<<<<<]";
    let lanes = format!(">{transfer}").repeat(6);
    let walk = format!("[-{lanes}<<<<<<{transfer}>>>>>>>>]");
    let init = format!("+++{row}>>{row}{}", "<".repeat(14));
    let inspect = format!("{}{}", ">.".repeat(6), "<".repeat(30));
    compare("walk", &format!("{init}{walk}{inspect}"), "walk=1 ");
}

#[test]
fn walk_transfers_control_before_arrival_marker() {
    // Each row holds the counter, four payload bytes and a marker at +5.
    // The first two walks mark three arrivals. The next two increment a
    // destination or source after its transfer. The last consumes the next
    // counter into the marker, so the walk must stop after just one row.
    let forward = "[->>>>>>>>+<<<<<<<<]";
    let backward = "[-<<<<<<<<+>>>>>>>>]";
    for (name, start, transfer, tail, end) in [
        ("walk-marker", 0, forward, ">>>>>>>>>+<<<<<", 24),
        ("walk-marker-back", 24, backward, "<<<<<<<+<<<<<", 0),
        ("walk-word-alias", 0, forward, ">>>>>>+<<", 24),
        ("walk-source-alias", 0, forward, "<<+>>>>>>", 24),
        ("walk-control-alias", 0, forward, ">>>>[->>>>>+<<<<<]", 8),
    ] {
        let init = format!("{}+++>+>->++>--<<<<", ">".repeat(start));
        let lanes = format!(">{transfer}").repeat(4);
        let walk = format!("[-{transfer}{lanes}{tail}]");
        let inspect = format!(">.>.>.>.>.{}", "<".repeat(end + 5));
        compare(name, &format!("{init}{walk}{inspect}"), "walk=1 ");
    }
}

#[test]
fn walk_retries_before_out_of_range_marker() {
    // Six eight-cell rows fit after cell 2. On the last invocation, a
    // seventh row fits through the last payload byte (cell 63), but the
    // arrival marker at 64 fails. The interpreter must see all six
    // completed rows and replay the seventh in the original order.
    let mut input = vec![6; 255 * 255];
    *input.last_mut().unwrap() = 8;
    let transfer = "[->>>>>>>>+<<<<<<<<]";
    let lanes = format!(">{transfer}").repeat(5);
    let walk = format!("[-{transfer}{lanes}>>>>>>>>>+<<<<<<]");
    let body = format!(",>+>->++>--->++++<<<<<{walk}{}", "<".repeat(48));
    compare_with_input("walk-retry", &body, "walk=1 ", &input, "tape");
}
