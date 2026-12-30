#!/usr/bin/env python3
"""Watch weekly AI plan limits, warn when usage will reset unused, and optionally run queued jobs.

  plan_guard.py check       one check: record readings, warn if needed, print the status. Never starts a job
  plan_guard.py run         keep checking, and start queued jobs for plans that have a "run" command
  plan_guard.py run --once  one check and at most one job per plan, for cron
  plan_guard.py status      print the last status without checking

Standard library only. No network calls of its own: the "reader" command in the config reports usage."""

import argparse
import csv
import datetime as dt
import fcntl
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

HOUR = 3600
WEEK = 168 * HOUR
BEHIND = 15  # points under pace before it counts as behind
AHEAD = 8  # jobs may run this many points past the pace line
LAST_HOURS = 30  # behind with less time than this is "at risk"
NOTIFY_EVERY = 12 * HOUR
REST = 60  # seconds after a finished job, so the usage figure can catch up
MAX_TRIES = 3
JOB_TYPES = (".md", ".txt")


class ConfigError(Exception):
    pass


def argv(value, where, needs=None):
    if (
        not isinstance(value, list)
        or not value
        or not all(isinstance(x, str) for x in value)
    ):
        raise ConfigError(f'{where} must be a list of strings, such as ["cmd", "arg"]')
    if needs and not any(needs in x for x in value):
        raise ConfigError(f"{where} must contain {needs}")
    return value


def number(value, where, low, high):
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not low <= value <= high
    ):
        raise ConfigError(f"{where} must be a number from {low} to {high}")
    return value


def load(path):
    """Read and check the config. Relative folders start at the config file."""
    path = Path(path).expanduser().resolve()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except OSError as e:
        raise ConfigError(f"can't open {path}: {e.strerror}") from e
    except ValueError as e:
        raise ConfigError(f"{path.name} is not valid JSON: {e}") from e
    if not isinstance(raw, dict) or not isinstance(raw.get("plans"), dict):
        raise ConfigError('the config needs a "plans" object')
    if not raw["plans"]:
        raise ConfigError("add at least one plan")

    def folder(value):
        return path.parent / Path(value).expanduser()

    quiet = raw.get("quiet_hours", [0, 0])
    if not isinstance(quiet, list) or len(quiet) != 2:
        raise ConfigError("quiet_hours must be two hours, such as [22, 8]")
    cfg = {
        "state": folder(raw.get("state_dir", ".plan-guard")),
        "every": number(raw.get("check_minutes", 10), "check_minutes", 1, 1440) * 60,
        "quiet": [number(h, "quiet_hours", 0, 24) for h in quiet],
        "notify": argv(raw["notify"], "notify", "{message}")
        if raw.get("notify")
        else None,
        "plans": {},
    }
    for key, p in raw["plans"].items():
        if not isinstance(p, dict):
            raise ConfigError(f"plan {key} must be an object")
        reader = p.get("reader", raw.get("reader"))
        run = argv(p["run"], f"{key}.run") if p.get("run") else None
        if run and not p.get("queue"):
            raise ConfigError(f'{key} has "run" but no "queue" folder')
        cfg["plans"][key] = {
            "name": str(p.get("name", key)),
            "reader": [x.replace("{plan}", key) for x in argv(reader, f"{key}.reader")],
            "target": number(p.get("target", 95), f"{key}.target", 1, 100),
            "hours": number(p.get("hours", 168), f"{key}.hours", 1, 168),
            "queue": folder(p["queue"]) if p.get("queue") else None,
            "run": run,
            "cwd": folder(p["cwd"]) if p.get("cwd") else None,
            "timeout": number(
                p.get("timeout_minutes", 25), f"{key}.timeout_minutes", 0.01, 1440
            )
            * 60,
        }
    return cfg


def epoch(text):
    when = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    return (when if when.tzinfo else when.replace(tzinfo=dt.timezone.utc)).timestamp()


def parse(data):
    """(used percent, reset time) for the weekly window, or None.

    Accepts {"used": 41, "resets_at": "...Z"} or a CodexBar-style document whose
    usage windows carry usedPercent, resetsAt and windowMinutes."""
    if isinstance(data, list):
        data = data[0] if data else None
    if not isinstance(data, dict):
        return None
    try:
        if "used" in data:
            return round(float(data["used"]), 1), epoch(data["resets_at"])
        usage = data.get("usage") or {}
        for slot in ("secondary", "primary"):
            w = usage.get(slot) or {}
            if w.get("windowMinutes") == 10080 and w.get("usedPercent") is not None:
                return round(float(w["usedPercent"]), 1), epoch(w["resetsAt"])
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    return None


def read(plan):
    """Ask the reader command. Returns (reading, None) or (None, reason)."""
    try:
        done = subprocess.run(
            plan["reader"],
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        return None, "the reader took over 60 s"
    except OSError as e:
        return None, f"the reader did not start ({e.strerror})"
    if done.returncode:
        return None, f"the reader exited with {done.returncode}"
    try:
        got = parse(json.loads(done.stdout))
    except ValueError:
        got = None
    return (got, None) if got else (None, "no weekly window in the reader's output")


def expected(plan, reset, now):
    """Percent that should be used by now: a straight line to target over `hours`."""
    since_open = max(0, now - (reset - WEEK)) / HOUR
    return min(plan["target"], plan["target"] * since_open / plan["hours"])


def was_reset(old, reset):
    return bool(old) and reset - old["reset"] > 6 * HOUR


def verdict(plan, used, reset, now):
    pace = expected(plan, reset, now)
    if now >= reset:
        return "waiting", "the reset time has passed, no new week reported yet"
    if used >= plan["target"]:
        return "used up", "target reached"
    if pace - used > BEHIND:
        left = (reset - now) / HOUR
        word = "at risk" if left < LAST_HOURS else "behind"
        return word, f"{pace - used:.0f} points behind pace, {left:.0f} h left"
    return "ok", f"{pace:.0f}% expected by now"


def job_due(plan, used, reset, now):
    limit = min(plan["target"], expected(plan, reset, now) + AHEAD)
    return bool(plan["run"]) and now < reset and used < limit


def waiting(plan):
    if not plan["queue"] or not plan["queue"].is_dir():
        return []
    return sorted(
        f
        for f in plan["queue"].iterdir()
        if f.is_file() and f.suffix in JOB_TYPES and not f.name.startswith(".")
    )


def quiet_now(quiet, hour):
    start, end = quiet
    if start <= end:
        return start <= hour < end
    return hour >= start or hour < end


def log(cfg, text):
    with open(cfg["state"] / "guard.log", "a", encoding="utf-8") as f:
        f.write(time.strftime("%Y-%m-%d %H:%M ") + text + "\n")


def add_row(path, header, row):
    new = not path.exists()
    with open(path, "a", newline="", encoding="utf-8") as f:
        out = csv.writer(f)
        if new:
            out.writerow(header)
        out.writerow(row)


def notify(cfg, message):
    command = [x.replace("{message}", message) for x in cfg["notify"]]
    try:
        done = subprocess.run(
            command,
            check=False,
            capture_output=True,
            timeout=30,
            stdin=subprocess.DEVNULL,
        )
        return done.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def check(cfg, state, now):
    """Read every plan once. Returns the keys that want a job right now."""
    lines, due = [], []
    stamp = dt.datetime.fromtimestamp(now).isoformat(timespec="minutes")
    for key, plan in cfg["plans"].items():
        got, problem = read(plan)
        if not got:
            lines.append(f"{plan['name']}: can't read usage, {problem}")
            log(cfg, f"{key}: {problem}")
            continue
        used, reset = got
        old = state.setdefault("plans", {}).get(key)
        if was_reset(old, reset):
            unused = max(0, 100 - old["used"])
            age = (now - old["at"]) / 60
            add_row(
                cfg["state"] / "resets.csv",
                ["seen", "plan", "unused_percent", "last_reading_minutes_before"],
                [stamp, key, f"{unused:.0f}", f"{age:.0f}"],
            )
            log(cfg, f"{key}: reset with {unused:.0f}% unused")
        state["plans"][key] = {"used": used, "reset": reset, "at": now}
        add_row(
            cfg["state"] / "readings.csv",
            ["seen", "plan", "used_percent"],
            [stamp, key, used],
        )

        word, why = verdict(plan, used, reset, now)
        jobs = len(waiting(plan))
        when = time.strftime("%a %H:%M", time.localtime(reset))
        line = f"{plan['name']}: {used:.0f}% used, resets {when}, {word} ({why})"
        lines.append(line + (f", {jobs} queued" if plan["queue"] else ""))
        if jobs and job_due(plan, used, reset, now):
            due.append(key)

        empty = word == "behind" and plan["queue"] and not jobs
        told = state.setdefault("notified", {})
        if (
            cfg["notify"]
            and (word == "at risk" or empty)
            and now - told.get(key, 0) >= NOTIFY_EVERY
            and not quiet_now(cfg["quiet"], time.localtime(now).tm_hour)
        ):
            message = f"{plan['name']}: {100 - used:.0f}% of the week is unused, {why}"
            if notify(cfg, message + (", queue empty" if empty else "")):
                told[key] = now
            else:
                log(cfg, "the notify command failed")
    text = f"Checked {stamp.replace('T', ' ')}\n" + "\n".join(lines) + "\n"
    (cfg["state"] / "status.txt").write_text(text, encoding="utf-8")
    save(cfg, state)
    print(text, end="", flush=True)
    return due


def save(cfg, state):
    part = cfg["state"] / "state.json.part"
    part.write_text(json.dumps(state, indent=1), encoding="utf-8")
    part.replace(cfg["state"] / "state.json")


def restore(cfg):
    try:
        state = json.loads((cfg["state"] / "state.json").read_text(encoding="utf-8"))
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def stop(process):
    """End the job and anything it started."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            continue


def put(source, folder):
    """Move a finished job without replacing an earlier one of the same name."""
    folder.mkdir(exist_ok=True)
    target, n = folder / source.name, 2
    while target.exists():
        target, n = folder / f"{source.stem} ({n}){source.suffix}", n + 1
    source.rename(target)


def run_job(cfg, state, key):
    """Run the first queued job of one plan and wait for it. True if it worked."""
    plan = cfg["plans"][key]
    job = waiting(plan)[0]
    out_dir = plan["queue"] / "out"
    out_dir.mkdir(exist_ok=True)
    out = out_dir / f"{time.strftime('%Y%m%d-%H%M%S')} {job.stem}.txt"
    cwd = plan["cwd"] or cfg["state"] / "work"
    if not plan["cwd"]:
        cwd.mkdir(exist_ok=True)
    command = [x.replace("{file}", str(job.resolve())) for x in plan["run"]]
    log(cfg, f"{key}: start {job.name}")
    code = None
    with (
        open(job, "rb") as given,
        open(out, "wb") as answer,
        open(cfg["state"] / "last-error.txt", "wb") as err,
    ):
        try:
            p = subprocess.Popen(
                command,
                cwd=cwd,
                stdin=given,
                stdout=answer,
                stderr=err,
                start_new_session=True,
            )
        except OSError as e:
            log(cfg, f"{key}: the run command did not start ({e.strerror})")
        else:
            try:
                code = p.wait(timeout=plan["timeout"])
            except subprocess.TimeoutExpired:
                log(cfg, f"{key}: {job.name} hit the time limit")
            finally:
                if code is None:
                    stop(p)
    ok = code == 0 and out.stat().st_size > 0
    tries = state.setdefault("tries", {})
    name = f"{key}/{job.name}"
    if ok:
        tries.pop(name, None)
        put(job, plan["queue"] / "done")
    else:
        tries[name] = tries.get(name, 0) + 1
        if tries[name] >= MAX_TRIES:
            tries.pop(name)
            put(job, plan["queue"] / "failed")
    save(cfg, state)
    log(cfg, f"{key}: {'finished' if ok else 'FAILED'} {job.name}")
    print(f"{plan['name']}: {job.name} {'finished' if ok else 'failed'}", flush=True)
    return ok


def main(args=None):
    ap = argparse.ArgumentParser(
        description="Warn about, or use, weekly AI plan usage before it resets."
    )
    ap.add_argument("command", choices=("check", "run", "status"))
    ap.add_argument("--config", default="config.json")
    ap.add_argument(
        "--once", action="store_true", help="with run: one round, then exit"
    )
    x = ap.parse_args(args)
    try:
        cfg = load(x.config)
    except ConfigError as e:
        sys.exit(f"Config: {e}")
    if x.command == "status":
        try:
            print((cfg["state"] / "status.txt").read_text(encoding="utf-8"), end="")
        except OSError:
            sys.exit("No status yet. Run check first.")
        return
    cfg["state"].mkdir(parents=True, exist_ok=True)
    with open(cfg["state"] / "lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            sys.exit("Another plan guard uses this state folder. Try status.")
        state = restore(cfg)
        while True:
            due = check(cfg, state, time.time())
            if x.command == "check":
                return
            worked = [run_job(cfg, state, key) for key in due]
            if x.once:
                return
            # Look again soon after a job: the new reading decides whether more may run.
            done = worked and all(worked)
            time.sleep(min(REST, cfg["every"]) if done else cfg["every"])


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
