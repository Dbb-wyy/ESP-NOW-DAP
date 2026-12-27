"""Offline regression tests. Run with python3 -B tools/perf/test_bench.py."""

import contextlib
import hashlib
import io
import json
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from unittest import mock

if __package__:
    from . import bench
else:
    import bench


def run(out="", rc=0, timeout=False, wall=1):
    return {"out": out, "rc": rc, "timed_out": timeout, "wall_s": wall}


def rtt(*values, **kwargs):
    return run("TARGET_OK\n" + "".join(f"RTT_US={v}\n" for v in values), **kwargs)


def dump_files(*values):
    def invoke(cmd, *_):
        paths = [re.search(r"\{(.+?)\}", arg)[1] for arg in cmd if arg.startswith("dump_image ")]
        for path, data in zip(paths, values):
            Path(path).write_bytes(data)
        return run("TARGET_OK\n" + "dumped 4 bytes in 0.1s (40.2 KiB/s)\n" * len(paths))
    return invoke


class BenchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.base = self.repo / bench.BASELINE
        self.output = self.repo / "reports"
        self.stdout = io.StringIO()
        self.enterContext(contextlib.redirect_stdout(self.stdout))
        self.enterContext(contextlib.redirect_stderr(io.StringIO()))
        self.enterContext(mock.patch.object(bench, "REPO", self.repo))
        self.enterContext(mock.patch.object(bench, "snapshot", return_value={"when": "test"}))
        self.enterContext(mock.patch.object(bench, "boards", return_value={"serial_by_id": {}}))
        self.enterContext(mock.patch.object(bench, "BY_ID_DIR", self.repo / "serial"))
        self.recover = self.enterContext(mock.patch.object(bench, "pulse_rts", return_value="reset"))
        self.sleep = self.enterContext(mock.patch.object(bench.time, "sleep"))

    def measure(self, case, responses, *args, reps=2, retries=0, expected=2):
        before = set(self.output.glob("*.json"))
        with mock.patch.object(bench, "run_oc", side_effect=responses) as execute:
            code = bench.main([case, "--out-dir", "reports", "--reps", str(reps),
                               "--retries", str(retries), "--len", "4", *args])
        self.assertEqual(code, expected, self.stdout.getvalue())
        report, = set(self.output.glob("*.json")) - before
        result = json.loads(report.read_text())
        self.assertIn(result["status"], report.with_suffix(".md").read_text())
        self.assertEqual(result["attempts"], execute.call_count)
        return result

    def test_audit_one_sample_then_timeout(self):
        result = self.measure("rtt", [rtt(731, timeout=True)], "--save-baseline", reps=100)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["stats"]["n"], 0)
        self.assertEqual(result["failures"][0]["status"], "hang_after_target")
        self.assertEqual(result["runs"][0]["observed"], [731])
        self.assertFalse(self.base.exists())

    def test_bad_sessions(self):
        cases = [(rtt(), "sample_count"), (rtt(1), "sample_count"), (rtt(1, 2, 3), "sample_count"),
                 (rtt(1, 2, rc=1), "error"), (rtt(1, 2, timeout=True), "hang_after_target"),
                 (rtt(1, 0), "invalid_sample"), (run("RTT_US=2\nRTT_US=1"), "target_not_ready"),
                 (run("TARGET_OK\nRTT_US=1\nRTT_US=2\nError: fault"), "error")]
        for response, failure in cases:
            with self.subTest(failure=failure):
                result = self.measure("rtt", [response], "--gate")
                self.assertEqual(result["failures"][0]["status"], failure)
                self.assertEqual(result["gate"][0]["status"], "FAIL")
                self.assertEqual(result["ok"], 0)

    def test_retry_preserves_failures_and_does_not_overwrite(self):
        self.measure("rtt", [rtt(500, 600)], "--save-baseline", expected=0)
        original = self.base.read_bytes()
        result = self.measure("rtt", [run(timeout=True), rtt(42), rtt(1, 2)],
                              "--recover", "--host-console", "mock", "--save-baseline", retries=2)
        self.assertEqual(result["status"], "recovered")
        self.assertEqual(result["samples"], [1, 2])
        self.assertEqual(result["sessions"]["first_rate"], 0)
        self.assertEqual(result["sessions"]["final_rate"], 1)
        self.assertEqual(result["longest_failed_attempts"], 2)
        self.assertEqual(len(result["failures"]), 2)
        self.assertEqual(original, self.base.read_bytes())
        self.recover.assert_called_once_with("mock")
        self.sleep.assert_called_once_with(3)

    def test_gates_check_original_baseline(self):
        res = self.measure("rtt", [rtt(1, 2)], "--gate", "--save-baseline")
        self.assertEqual(res["gate"][-1]["status"], "NO_BASELINE")
        self.assertFalse(self.base.exists())
        self.measure("rtt", [rtt(1000, 2000)], "--save-baseline", expected=0)
        original = self.base.read_bytes()
        self.measure("rtt", [rtt(1000, 1600)], "--gate", expected=0)
        self.measure("rtt", [rtt(1000, 1601)], "--gate", "--save-baseline")
        self.assertEqual(original, self.base.read_bytes())
        incompatible = self.measure("rtt", [rtt(1, 2)], "--target", "f1x", "--gate")
        self.assertEqual(incompatible["gate"][-1]["status"], "NO_BASELINE")
        self.base.write_text("invalid")
        self.measure("rtt", [rtt(1, 2)], "--save-baseline")
        self.assertEqual(self.base.read_text(), "invalid")

    def test_dump_length_digest_and_missing_files(self):
        for files, error in [([b"1234", b"2345"], "verify_failed"),
                             ([b"1234", b"123"], "bad_dump_length"),
                             ([b"1234"], "bad_dump_length")]:
            with self.subTest(files=files):
                result = self.measure("bulk-read", dump_files(*files))
                self.assertEqual(result["failures"][0]["status"], error)
                self.assertEqual(result["verified_bytes"], 0)
        good = dump_files(b"1234", b"1234")
        result = self.measure("bulk-read", good, "--expect-sha256", "0" * 64)
        self.assertEqual(result["failures"][0]["status"], "verify_failed")
        digest = hashlib.sha256(b"1234").hexdigest()
        result = self.measure("bulk-read", good, "--expect-sha256", digest, expected=0)
        self.assertEqual(result["runs"][0]["sha256"], [digest, digest])
        self.assertEqual(result["verified_bytes"], 8)
        result = self.measure("bulk-read", good, "--gate")
        self.assertEqual(result["gate"][0]["status"], "NO_BASELINE")

    def test_retry_cannot_use_stale_dump(self):
        attempts = iter([dump_files(b"1234", b"2345"), dump_files(b"1234")])
        result = self.measure("bulk-read", lambda *a: next(attempts)(*a), retries=1)
        self.assertEqual([f["status"] for f in result["failures"]],
                         ["verify_failed", "bad_dump_length"])

    def test_single_read_needs_explicit_verification(self):
        def verified_read(*args):
            response = dump_files(b"1234")(*args)
            response["out"] += "verified 4 bytes in 0.1s (4.2 KiB/s)\n"
            return response
        res = self.measure("bulk-read", dump_files(b"1234"), reps=1)
        self.assertEqual(res["failures"][0]["status"], "missing_verification")
        self.measure("bulk-read", verified_read, reps=1, expected=0)

    def test_interval_is_outside_the_timed_read(self):
        def interval(cmd, *_):
            line = next(arg for arg in cmd if arg.startswith("for "))
            self.assertIn("if {$i > 0} {sleep 400}", line)
            self.assertLess(line.index("sleep 400"), line.index("[time"))
            return rtt(21, 22)
        self.measure("rtt", interval, "--interval-ms", "400", expected=0)

    def test_ram_verification_and_effective_rate(self):
        log = "TARGET_OK\ndownloaded 4 bytes in 0.2s (5.0 KiB/s)\n"
        verify = "verified 4 bytes in 0.1s (40.0 KiB/s)\n"
        self.measure("bulk-write-ram", [run(log)], reps=1)
        self.measure("bulk-write-ram", [run(log + verify.replace("4 bytes", "1 bytes"))], reps=1)
        self.measure("bulk-write-ram", [run(log.replace("4 bytes", "3 bytes") + verify)], reps=1)
        with mock.patch.object(bench.time, "monotonic", side_effect=[1, 5]):
            result = self.measure("bulk-write-ram", [run(log + verify)], reps=1, expected=0)
        self.assertEqual(result["effective_kibs"], round(4 / 1024 / 4, 3))
        self.assertEqual(result["samples"], [5])

    def test_flash_partial_recovered_and_absolute_only_gate(self):
        ok = run("Programming Finished\nVerified OK", wall=4)
        bad = run("Programming Finished")
        args = ("--elf", "mock.elf", "--gate")
        partial = self.measure("flash-program", [ok, bad], *args)
        self.assertEqual(partial["status"], "partial")
        self.assertEqual(partial["failures"][0]["status"], "missing_verification")
        self.assertEqual(partial["sessions"]["final_rate"], 0.5)
        recovered = self.measure("flash-program", [ok, bad, ok], *args, retries=1)
        self.assertEqual(recovered["status"], "recovered")
        self.assertEqual(recovered["sessions"]["first_rate"], 0.5)
        self.assertEqual(recovered["sessions"]["final_rate"], 1)
        self.measure("flash-program", [ok, ok], *args, expected=0)

    def test_process_timeout_kills_stuck_child(self):
        with mock.patch.object(bench.subprocess, "Popen") as launch:
            proc = launch.return_value
            proc.communicate.side_effect = [subprocess.TimeoutExpired("openocd", 1),
                                            subprocess.TimeoutExpired("openocd", 5),
                                            ("TARGET_OK\nRTT_US=2", None)]
            proc.returncode = -9
            result = bench.run_oc([], 1)
            self.assertTrue(result["timed_out"])
            proc.terminate.assert_called_once()
            proc.kill.assert_called_once()


if __name__ == "__main__":
    unittest.main()
