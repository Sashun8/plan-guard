---
name: plan-guard
description: Check weekly AI plan usage against a pace line and warn before it resets unused.
---

Run `python3 scripts/plan_guard.py check --config CONFIG` and report each plan's percent used, reset time and verdict. Use `status` if another guard is running. `check` never starts a job. Ask before using `run`, adding a `run` command to the config, or queueing a prompt, because those spend the user's plan. If a plan can't be read, say so and do not guess.
