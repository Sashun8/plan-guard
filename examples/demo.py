"""Watch two invented plans with a fake reader and run one harmless queued job."""

import json
import subprocess
import sys
import tempfile
from pathlib import Path

folder = Path(tempfile.mkdtemp(prefix="plan-guard-"))
(folder / "queue").mkdir()
(folder / "queue" / "seed-list.md").write_text("List three beans that like shade.\n")

# Plan name -> percent used and hours until the reset.
(folder / "reader.py").write_text(
    "import json, sys, time\n"
    "used, left = {'alpha': (38, 20), 'beta': (52, 80)}[sys.argv[1]]\n"
    "at = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(time.time() + left * 3600))\n"
    "print(json.dumps({'used': used, 'resets_at': at}))\n"
)
# Stands in for an AI command: it reads the job on stdin and prints an answer.
(folder / "worker.py").write_text(
    "import sys\nprint('Pretend answer to:', sys.stdin.read().strip())\n"
)
(folder / "config.json").write_text(
    json.dumps(
        {
            "reader": [sys.executable, str(folder / "reader.py"), "{plan}"],
            "plans": {
                "alpha": {
                    "name": "Alpha",
                    "queue": "queue",
                    "run": [sys.executable, str(folder / "worker.py")],
                },
                "beta": {"name": "Beta"},
            },
        }
    )
)
script = Path(__file__).resolve().parents[1] / "scripts" / "plan_guard.py"
print("Sample folder", folder, flush=True)
for command in (["check"], ["run", "--once"]):
    print("\n$ plan_guard.py", *command, flush=True)
    subprocess.run(
        [
            sys.executable,
            str(script),
            *command,
            "--config",
            str(folder / "config.json"),
        ],
        check=True,
    )
print("\n" + next((folder / "queue" / "out").iterdir()).read_text(), end="")
