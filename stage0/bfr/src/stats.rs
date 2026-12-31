//! Runtime statistics and their human-readable / JSON output.
//!
//! Counts include steps (original BF character weights), dispatched and
//! optimized operations, folded operations, tape range and timing. The same
//! struct is printed to stderr by `main.rs` unless `--quiet` is set.
//! Word execution records actual plan dispatches and a separate estimate
//! of BF work. Keep exact BF fields unavailable on that path.

use std::io::Write;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum StopReason {
    Normal,
    Limit,
    Tape,
    Io,
    Other,
}

impl StopReason {
    pub fn as_str(self) -> &'static str {
        match self {
            StopReason::Normal => "normal",
            StopReason::Limit => "max_steps",
            StopReason::Tape => "tape",
            StopReason::Io => "io",
            StopReason::Other => "other",
        }
    }
}

#[derive(Clone, Debug)]
pub struct RunStats {
    pub steps: u64,
    pub estimated_bf_steps: u128,
    pub dispatched: u64,
    pub min_addr: i64,
    pub max_addr: i64,
    pub tape_cap: usize,
    pub output_bytes: u64,
    pub program_ops: usize,
    pub optimized_ops: usize,
    pub program_bytes: u64,
    pub folded: bool,
    pub program_cmds: u64,
    pub max_depth: u64,
    pub backend: &'static str,
    pub jit_chunks: usize,
    pub jit_code_bytes: usize,
    pub jit_entries: usize,
    /// JIT-mode native image (cached plus newly compiled hot regions) to be
    /// written back to `.bfr_cache`; not printed.
    pub jit_image: Option<Vec<u8>>,
    pub snapshots: u64,
    pub pixel_frames: u64,
    pub stop: StopReason,
    pub guest_exited: bool,
    pub guest_status: i32,
    pub load_seconds: f64,
    pub parse_seconds: f64,
    pub opt_seconds: f64,
    pub run_seconds: f64,
    pub total_seconds: f64,
}

impl Default for RunStats {
    fn default() -> Self {
        RunStats {
            steps: 0,
            estimated_bf_steps: 0,
            dispatched: 0,
            min_addr: 0,
            max_addr: 0,
            tape_cap: 0,
            output_bytes: 0,
            program_ops: 0,
            optimized_ops: 0,
            program_bytes: 0,
            folded: true,
            program_cmds: 0,
            max_depth: 0,
            backend: "interp",
            jit_chunks: 0,
            jit_code_bytes: 0,
            jit_entries: 0,
            jit_image: None,
            snapshots: 0,
            pixel_frames: 0,
            stop: StopReason::Normal,
            guest_exited: false,
            guest_status: 0,
            load_seconds: 0.0,
            parse_seconds: 0.0,
            opt_seconds: 0.0,
            run_seconds: 0.0,
            total_seconds: 0.0,
        }
    }
}

impl RunStats {
    /// Use execution time only. A negative rate marks a sub-100 µs run.
    fn rate(&self, count: u128) -> f64 {
        if self.run_seconds < 1e-4 {
            -1.0
        } else {
            count as f64 / self.run_seconds
        }
    }

    fn fmt_rate(rate: f64, unit: &str) -> String {
        if rate < 0.0 {
            "n/a (run too short to time reliably)".to_string()
        } else if rate >= 1e9 {
            format!("{:.2} G {unit}/s", rate / 1e9)
        } else if rate >= 1e6 {
            format!("{:.2} M {unit}/s", rate / 1e6)
        } else if rate >= 1e3 {
            format!("{:.2} K {unit}/s", rate / 1e3)
        } else {
            format!("{rate:.1} {unit}/s")
        }
    }

    fn tape_span(&self) -> u64 {
        if self.max_addr >= self.min_addr {
            (self.max_addr - self.min_addr + 1) as u64
        } else {
            0
        }
    }

    pub fn print_json<W: Write>(&self, w: &mut W) {
        // The compact word array has no raw BF pointer trace or step count.
        let word = self.backend == "word";
        let metric = |value: String| if word { "null".into() } else { value };
        let word_metrics = if word {
            format!(
                ",\"word_ops_per_second\":{:.0},\"estimated_bf_steps\":{},\"estimated_bf_steps_per_second\":{:.0}",
                self.rate(self.dispatched.into()),
                self.estimated_bf_steps,
                self.rate(self.estimated_bf_steps),
            )
        } else {
            String::new()
        };
        let _ = writeln!(
            w,
            "{{\"steps\":{},\"dispatched_ops\":{},\"program_ops\":{},\"program_commands\":{},\"program_bytes\":{},\"min_addr\":{},\"max_addr\":{},\"tape_span\":{},\"tape_capacity\":{},\"output_bytes\":{},\"snapshots\":{},\"pixel_frames\":{},\"jit_chunks\":{},\"jit_code_bytes\":{},\"jit_entries\":{},\"load_seconds\":{:.6},\"parse_seconds\":{:.6},\"run_seconds\":{:.6},\"wall_seconds\":{:.6},\"steps_per_second\":{}{word_metrics},\"stop\":\"{}\",\"optimized_ops\":{},\"max_depth\":{},\"opt_seconds\":{:.6},\"backend\":\"{}\",\"guest_exited\":{},\"guest_status\":{}}}",
            metric(self.steps.to_string()),
            self.dispatched,
            self.program_ops,
            self.program_cmds,
            self.program_bytes,
            metric(self.min_addr.to_string()),
            metric(self.max_addr.to_string()),
            metric(self.tape_span().to_string()),
            metric(self.tape_cap.to_string()),
            self.output_bytes,
            self.snapshots,
            self.pixel_frames,
            self.jit_chunks,
            self.jit_code_bytes,
            self.jit_entries,
            self.load_seconds,
            self.parse_seconds,
            self.run_seconds,
            self.total_seconds,
            metric(format!("{:.0}", self.rate(self.steps.into()))),
            self.stop.as_str(),
            self.optimized_ops,
            self.max_depth,
            self.opt_seconds,
            self.backend,
            if self.guest_exited { "true" } else { "false" },
            self.guest_status
        );
    }

    pub fn print_human<W: Write>(&self, w: &mut W) {
        let _ = writeln!(
            w,
            "[bfr] program   : {} bytes, {} commands, {} folded ops ({})",
            self.program_bytes,
            self.program_cmds,
            self.program_ops,
            if self.folded { "folded" } else { "no-fold" }
        );
        if self.backend == "word" {
            let _ = writeln!(
                w,
                "[bfr] executed  : {} word ops dispatched, {} estimated BF steps",
                self.dispatched, self.estimated_bf_steps
            );
        } else {
            let _ = writeln!(
                w,
                "[bfr] executed  : {} ops dispatched, {} steps",
                self.dispatched, self.steps
            );
            let _ = writeln!(
                w,
                "[bfr] tape      : min={} max={} span={} cap={}",
                self.min_addr,
                self.max_addr,
                self.tape_span(),
                self.tape_cap
            );
        }
        let _ = writeln!(w, "[bfr] output    : {} bytes", self.output_bytes);
        let _ = writeln!(
            w,
            "[bfr] backend   : {}, {} optimized ops, max_depth={}",
            self.backend, self.optimized_ops, self.max_depth
        );
        if self.backend == "word" && self.jit_code_bytes > 0 {
            let _ = writeln!(
                w,
                "[bfr] word code : {} bytes (x86-64)",
                self.jit_code_bytes
            );
        } else if self.jit_chunks > 0 || self.jit_code_bytes > 0 {
            let _ = writeln!(
                w,
                "[bfr] jit       : {} chunks, {} bytes, {} entries",
                self.jit_chunks, self.jit_code_bytes, self.jit_entries
            );
        }
        if self.opt_seconds > 0.0005 {
            let _ = writeln!(
                w,
                "[bfr] time      : load={:.3} s parse={:.3} s opt={:.3} s run={:.3} s total={:.3} s",
                self.load_seconds,
                self.parse_seconds,
                self.opt_seconds,
                self.run_seconds,
                self.total_seconds
            );
        } else {
            let _ = writeln!(
                w,
                "[bfr] time      : load={:.3} s parse={:.3} s run={:.3} s total={:.3} s",
                self.load_seconds, self.parse_seconds, self.run_seconds, self.total_seconds
            );
        }
        if self.backend == "word" {
            let ops = Self::fmt_rate(self.rate(self.dispatched.into()), "word ops");
            let estimate = Self::fmt_rate(self.rate(self.estimated_bf_steps), "steps");
            let _ = writeln!(w, "[bfr] word speed: {ops}");
            let _ = writeln!(w, "[bfr] speed     : {estimate} (estimated BF)");
        } else {
            let speed = Self::fmt_rate(self.rate(self.steps.into()), "steps");
            let _ = writeln!(w, "[bfr] speed     : {speed}");
        }
        if self.stop != StopReason::Normal {
            let _ = writeln!(w, "[bfr] stop      : {}", self.stop.as_str());
        }
        if self.guest_exited {
            let _ = writeln!(w, "[bfr] guest     : exited, status={}", self.guest_status);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn word_rates_use_run_time_and_the_existing_units() {
        let mut stats = RunStats {
            backend: "word",
            dispatched: 1_250_000,
            estimated_bf_steps: 1_500_000_000,
            run_seconds: 0.5,
            total_seconds: 5.0,
            ..RunStats::default()
        };
        let mut text = Vec::new();
        stats.print_human(&mut text);
        let text = String::from_utf8(text).unwrap();
        assert!(text.contains("[bfr] word speed: 2.50 M word ops/s\n"));
        assert!(text.contains("[bfr] speed     : 3.00 G steps/s (estimated BF)\n"));
        let mut json = Vec::new();
        stats.print_json(&mut json);
        let json = String::from_utf8(json).unwrap();
        assert!(json.contains("\"word_ops_per_second\":2500000,"));
        assert!(json.contains("\"estimated_bf_steps_per_second\":3000000000,"));

        stats.run_seconds = 0.000099;
        let mut text = Vec::new();
        stats.print_human(&mut text);
        let text = String::from_utf8(text).unwrap();
        assert_eq!(
            text.matches("n/a (run too short to time reliably)").count(),
            2
        );
        let mut json = Vec::new();
        stats.print_json(&mut json);
        let json = String::from_utf8(json).unwrap();
        assert!(json.contains("\"word_ops_per_second\":-1,"));
        assert!(json.contains("\"estimated_bf_steps_per_second\":-1,"));
    }
}
