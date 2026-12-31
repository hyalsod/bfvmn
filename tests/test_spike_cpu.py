"""Compile the native Spike CPU checks without requiring a Linux image.

Run python tests/test_spike_cpu.py with host GCC on PATH. Each invocation
gets an independent CPU, RAM and device state. The C assertions check
architectural results and trap state directly, including the exact point
of an interrupt or a stop request.
"""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


@unittest.skipUnless(shutil.which("gcc"), "host GCC required")
class SpikeCPUTest(unittest.TestCase):
    def test_machine(self):
        with tempfile.TemporaryDirectory() as work:
            binary = Path(work) / "spike_cpu.exe"
            source = Path(__file__).with_name("spike_cpu.c")
            subprocess.run(["gcc", "-O2", "-Wall", "-Wextra", source, "-o", binary],
                           check=True, timeout=60)
            for case in ("remap", "permissions", "split_and_atomic", "execution", "poweroff"):
                with self.subTest(case=case):
                    subprocess.run([binary, case], check=True, timeout=10)


if __name__ == "__main__":
    unittest.main()
