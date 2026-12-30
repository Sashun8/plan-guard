# plan-guard

Plan Guard watches the weekly limits of paid AI plans, warns when usage is about to reset unused, and can run your queued jobs first.

## Install

Use Python 3.10+ on macOS or Linux. No packages are required.

You also need a reader: any command that prints a plan's usage as JSON. The example config calls [CodexBar](https://github.com/steipete/CodexBar)'s command line tool, installed separately and signed in to your plans. A small script of your own works too if it prints

```json
{"used": 41, "resets_at": "2030-01-08T00:00:00Z"}
```

```sh
cp examples/config.example.json config.json
python3 scripts/plan_guard.py check
```

To use it as an agent skill, copy this whole folder into your agent's skills folder (for Claude Code, `~/.claude/skills/plan-guard`) and run the commands from there.

## Example

```sh
python3 examples/demo.py
```

The demo uses two invented plans, a fake reader and a harmless job.

```text
$ plan_guard.py check
Checked 2026-12-29 23:01
Alpha: 38% used, resets Wed 19:01, at risk (46 points behind pace, 20 h left), 1 queued
Beta: 52% used, resets Sat 07:01, ok (50% expected by now)

$ plan_guard.py run --once
Checked 2026-12-29 23:01
Alpha: 38% used, resets Wed 19:01, at risk (46 points behind pace, 20 h left), 1 queued
Beta: 52% used, resets Sat 07:01, ok (50% expected by now)
Alpha: seed-list.md finished
```

`check` never starts a job. `run` keeps checking and starts jobs, `run --once` does one round for cron, and `status` prints the last result.

## Config

Each plan has a `target` percent and the number of `hours` after the week opens to reach it. Plan Guard draws a straight line between the two. More than 15 points under the line is `behind`, and `at risk` when under 30 hours remain.

Warnings use any command you like. `{message}` is replaced by the text. On Linux:

```json
"notify": ["notify-send", "Plan Guard", "{message}"]
```

On macOS:

```json
"notify": ["osascript", "-e", "on run a", "-e", "display notification (item 1 of a) with title \"Plan Guard\"", "-e", "end run", "{message}"]
```

Jobs are off until a plan has both a `queue` folder and a `run` command. Put one `.md` or `.txt` prompt per job in the folder. The prompt arrives on standard input, and `{file}` in the command becomes its path.

```json
"claude": {"name": "Claude", "target": 90, "queue": "queue/claude", "run": ["claude", "-p"], "timeout_minutes": 25}
```

Jobs run one at a time, only while the plan is below its line (plus 8 points) and its target, and only after a fresh reading. Answers go to `out`, finished prompts to `done`, and a prompt that fails three times to `failed`.

Everything else is in `.plan-guard` beside the config: every reading, and `resets.csv` with how much of each week was left unused.

## Limits

- Weekly windows only. Shorter windows and pay-per-use billing are ignored.
- Plan Guard makes no network calls and reads no logins. The reader and job commands do whatever they do, with your permissions. Give job commands their own tool limits and review prompts before queueing them.
- Jobs can overshoot the line, because usage is only read between them and the figure can lag. `run` waits a minute after each job. If paid extra usage is on for a plan, set the target well under 100.
- The unused figure comes from the last reading before a reset. If the computer slept, it can be old, so the age is recorded too.
- Nothing starts at login by itself. Use cron, launchd or systemd if you want that.

## Similar projects

[spare-quota](https://github.com/naw103/spare-quota) paces work inside Claude Code and Codex sessions, and [Chompyy](https://github.com/BranchWork-HQ/Chompyy) is a full Mac app for Claude Code. Plan Guard is one file that stays outside the AI tools, so it works with any plan a command can read.

## Tests

`python3 -m unittest discover -s tests` uses temporary folders, a fake reader and fake jobs. No AI plan is touched.

Built with AI coding tools. MIT licence.
