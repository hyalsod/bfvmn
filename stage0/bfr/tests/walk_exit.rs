//! Whole-program AOT calls a helper for WALK. A failed transfer must keep
//! both the completed iterations and the work done in the partial iteration.

#![cfg(target_arch = "x86_64")]

use std::path::Path;
use std::process::Command;

#[test]
fn walk_tape_error_preserves_progress() {
    let source = Path::new(env!("CARGO_TARGET_TMPDIR")).join("walk-exit.bf");
    for (program, low, high) in [("+[[->+<]>]", 0, 2), ("+[[-<+>]<]", -2, 0)] {
        std::fs::write(&source, program).unwrap();
        let output = Command::new(env!("CARGO_BIN_EXE_bfr"))
            .args([
                "--aot",
                "--no-cache",
                "--stats-json",
                "--allow-negative",
                "--max-tape",
                "5",
            ])
            .arg(&source)
            .output()
            .unwrap();
        let log = String::from_utf8_lossy(&output.stderr);
        assert_eq!(output.status.code(), Some(3), "{log}");
        assert!(
            log.contains("native: compiled whole") && log.contains("walk=1"),
            "{log}"
        );
        // The loop carries a one across two adjacent cells. The third
        // transfer reaches its decrement but cannot move to the next cell.
        assert!(log.contains(r#""steps":20,"#), "{log}");
        assert!(log.contains(&format!(r#""min_addr":{low},"#)), "{log}");
        assert!(log.contains(&format!(r#""max_addr":{high},"#)), "{log}");
        assert!(log.contains(r#""stop":"tape""#), "{log}");
    }
}
