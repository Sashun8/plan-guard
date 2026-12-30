import csv
import fcntl
import io
import json
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import plan_guard as pg

NOW = 1_900_000_000
H = pg.HOUR
PLAN = {"target": 95, "hours": 80, "run": ["x"]}


def stamp(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


class Rules(unittest.TestCase):
    def test_parse_both_shapes(self):
        reset = stamp(NOW)
        self.assertEqual(pg.parse({"used": 41, "resets_at": reset}), (41.0, NOW))
        window = {"usedPercent": 8, "resetsAt": reset, "windowMinutes": 10080}
        for slot in ("primary", "secondary"):
            self.assertEqual(pg.parse([{"usage": {slot: window}}]), (8.0, NOW))

    def test_parse_rejects_other_windows_and_junk(self):
        short = {"usedPercent": 8, "resetsAt": stamp(NOW), "windowMinutes": 300}
        for bad in (None, [], "x", {}, {"usage": {"primary": short}}, {"used": 3}):
            self.assertIsNone(pg.parse(bad))

    def test_offset_times(self):
        self.assertEqual(
            pg.epoch("2030-01-01T02:00:00+02:00"), pg.epoch("2030-01-01T00:00:00Z")
        )

    def test_pace_line(self):
        reset = NOW + pg.WEEK
        self.assertEqual(pg.expected(PLAN, reset, NOW), 0)
        self.assertEqual(pg.expected(PLAN, reset, NOW + 40 * H), 47.5)
        self.assertEqual(pg.expected(PLAN, reset, NOW + 160 * H), 95)

    def test_verdicts(self):
        reset = NOW + pg.WEEK

        def word(used, hours):
            return pg.verdict(PLAN, used, reset, NOW + hours * H)[0]

        self.assertEqual(word(0, 1), "ok")
        self.assertEqual(word(40, 60), "behind")
        self.assertEqual(word(40, 150), "at risk")
        self.assertEqual(word(96, 150), "used up")
        self.assertEqual(word(40, 169), "waiting")

    def test_jobs_only_below_pace_and_target(self):
        reset = NOW + pg.WEEK
        self.assertTrue(pg.job_due(PLAN, 40, reset, NOW + 60 * H))
        self.assertFalse(pg.job_due(PLAN, 60, reset, NOW + 40 * H))
        self.assertFalse(pg.job_due(PLAN, 95, reset, NOW + 150 * H))
        self.assertFalse(pg.job_due(PLAN, 40, reset, reset + 1))
        self.assertFalse(pg.job_due({**PLAN, "run": None}, 0, reset, NOW + 60 * H))

    def test_reset_detection(self):
        old = {"used": 40, "reset": NOW, "at": NOW}
        self.assertTrue(pg.was_reset(old, NOW + 5 * 24 * H))
        self.assertFalse(pg.was_reset(old, NOW + 60))
        self.assertFalse(pg.was_reset(None, NOW))

    def test_quiet_hours(self):
        self.assertTrue(pg.quiet_now([22, 8], 23))
        self.assertTrue(pg.quiet_now([22, 8], 3))
        self.assertFalse(pg.quiet_now([22, 8], 12))
        self.assertFalse(pg.quiet_now([0, 0], 0))


class Guard(unittest.TestCase):
    """Everything runs in a temporary folder with a fake reader and fake jobs."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.queue = self.root / "queue"
        self.queue.mkdir()
        self.usage(40, 20)
        (self.root / "notify.py").write_text(
            "import sys\nopen(sys.argv[1], 'a').write(sys.argv[2] + '\\n')\n"
        )
        self.config = {
            "reader": [
                sys.executable,
                "-c",
                "import sys; print(open(sys.argv[1]).read())",
                str(self.root / "usage.json"),
            ],
            "notify": [
                sys.executable,
                str(self.root / "notify.py"),
                str(self.root / "sent.txt"),
                "{message}",
            ],
            "plans": {"alpha": {"queue": "queue"}},
        }

    def usage(self, used, hours_left):
        (self.root / "usage.json").write_text(
            json.dumps({"used": used, "resets_at": stamp(time.time() + hours_left * H)})
        )

    def job(self, code, name="one.md", **extra):
        (self.queue / name).write_text("invented job\n")
        self.config["plans"]["alpha"].update(run=[sys.executable, "-c", code], **extra)

    def go(self, *args):
        path = self.root / "config.json"
        path.write_text(json.dumps(self.config))
        out = io.StringIO()
        with redirect_stdout(out):
            pg.main([*args, "--config", str(path)])
        return out.getvalue()

    def sent(self):
        path = self.root / "sent.txt"
        return path.read_text().splitlines() if path.exists() else []

    def test_check_warns_once_and_never_runs_a_job(self):
        self.job("print('ran')")
        self.assertIn("at risk", self.go("check"))
        self.go("check")
        self.assertEqual(len(self.sent()), 1)
        self.assertIn("60% of the week is unused", self.sent()[0])
        self.assertTrue((self.queue / "one.md").exists())
        self.assertFalse((self.queue / "out").exists())

    def test_quiet_hours_hold_the_warning(self):
        self.config["quiet_hours"] = [0, 24]
        self.go("check")
        self.assertEqual(self.sent(), [])

    def test_failed_warning_is_tried_again(self):
        good = self.config["notify"]
        self.config["notify"] = [
            sys.executable,
            "-c",
            "raise SystemExit(1)",
            "{message}",
        ]
        self.go("check")
        self.config["notify"] = good
        self.go("check")
        self.assertEqual(len(self.sent()), 1)

    def test_behind_with_empty_queue_warns(self):
        self.usage(10, 80)
        self.go("check")
        self.assertIn("queue empty", self.sent()[0])

    def test_run_moves_finished_job_and_keeps_output(self):
        self.job("import sys; print(sys.stdin.read().upper())")
        self.job("import sys; print(sys.stdin.read().upper())", name="two.md")
        self.go("run", "--once")
        self.assertTrue((self.queue / "done" / "one.md").exists())
        self.assertTrue((self.queue / "two.md").exists())
        out = list((self.queue / "out").iterdir())
        self.assertIn("INVENTED JOB", out[0].read_text())

    def test_file_placeholder_is_not_a_shell(self):
        self.job("pass", name="a; echo b.md")
        self.config["plans"]["alpha"]["run"] = [
            sys.executable,
            "-c",
            "import sys; print(open(sys.argv[1]).read())",
            "{file}",
        ]
        self.go("run", "--once")
        self.assertTrue((self.queue / "done" / "a; echo b.md").exists())

    def test_no_job_when_on_pace(self):
        self.job("print('ran')")
        self.usage(95, 20)
        self.go("run", "--once")
        self.assertTrue((self.queue / "one.md").exists())

    def test_no_job_without_a_reading(self):
        self.job("print('ran')")
        self.go("check")
        (self.root / "usage.json").write_text("not json")
        self.assertIn("can't read usage", self.go("run", "--once"))
        self.assertTrue((self.queue / "one.md").exists())

    def test_three_failures_set_the_job_aside(self):
        self.job("raise SystemExit(1)")
        for _ in range(3):
            self.assertTrue((self.queue / "one.md").exists())
            self.go("run", "--once")
        self.assertTrue((self.queue / "failed" / "one.md").exists())

    def test_time_limit_stops_the_job_and_its_children(self):
        mark = self.root / "late.txt"
        child = f"import time; time.sleep(3); open({str(mark)!r}, 'w').write('x')"
        self.job(
            f"import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', {child!r}]); time.sleep(30)",
            timeout_minutes=0.02,
        )
        start = time.time()
        self.assertIn("failed", self.go("run", "--once"))
        self.assertLess(time.time() - start, 15)
        time.sleep(3)
        self.assertFalse(mark.exists())

    def test_finished_names_are_not_replaced(self):
        for _ in range(2):
            self.job("print('ok')")
            self.go("run", "--once")
        done = sorted(p.name for p in (self.queue / "done").iterdir())
        self.assertEqual(done, ["one (2).md", "one.md"])

    def test_loop_rests_then_takes_the_next_job(self):
        self.job("print('ok')")
        self.job("print('ok')", name="two.md")
        rests, sleep = [], time.sleep

        def rest(seconds):
            if seconds < 60:  # subprocess polls with short sleeps of its own
                return sleep(seconds)
            rests.append(seconds)
            if len(rests) == 3:
                raise KeyboardInterrupt

        with mock.patch.object(pg.time, "sleep", rest):
            with self.assertRaises(KeyboardInterrupt):
                self.go("run")
        self.assertEqual(rests, [60, 60, 600])
        self.assertEqual(len(list((self.queue / "done").iterdir())), 2)

    def test_reset_records_what_was_unused(self):
        self.go("check")
        self.usage(1, 160)
        self.go("check")
        with open(self.root / ".plan-guard" / "resets.csv", newline="") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual([r["unused_percent"] for r in rows], ["60"])

    def test_second_guard_is_refused(self):
        self.go("check")
        with open(self.root / ".plan-guard" / "lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with self.assertRaises(SystemExit):
                self.go("check")
            self.assertIn("at risk", self.go("status"))

    def test_bad_configs(self):
        path = self.root / "bad.json"
        for bad in (
            {},
            {"plans": {}},
            {"plans": {"a": {}}},
            {"plans": {"a": {"reader": "echo hi"}}},
            {"plans": {"a": {"reader": ["x"], "run": ["y"]}}},
            {"plans": {"a": {"reader": ["x"], "target": 0}}},
            {"plans": {"a": {"reader": ["x"]}}, "notify": ["no placeholder"]},
        ):
            path.write_text(json.dumps(bad))
            with self.assertRaises(pg.ConfigError):
                pg.load(path)

    def test_example_config_loads(self):
        example = Path(__file__).resolve().parents[1] / "examples/config.example.json"
        cfg = pg.load(example)
        self.assertIn("codex", cfg["plans"]["codex"]["reader"])
        self.assertFalse(any(p["run"] for p in cfg["plans"].values()))


if __name__ == "__main__":
    unittest.main()
