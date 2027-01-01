"""Relay only opaque job IDs into a fixed user-owned Dagu workflow."""

import json
import os
import re
import subprocess as sp
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
DATA = BASE / "data"
KEY = re.compile("[0-9a-f]{32}")


def dispatch() -> None:
    ci = Path(os.environ["CI_DIR"])
    os.environ["DAGU_HOME"] = str(ci / "dagu")
    mounted = {}
    root = Path(os.environ["MODEL_DIR"]).resolve()
    containers = sp.check_output(["docker", "ps", "-aq"], text=True).split()
    if containers:
        lines = sp.check_output(
            [
                "docker",
                "inspect",
                "--format",
                "{{.Name}} {{json .Mounts}}",
                *containers,
            ],
            text=True,
        )
        for line in lines.splitlines():
            name, mounts = line.split(" ", 1)
            if name == "/ayahub":
                continue
            for mount in json.loads(mounts):
                src = Path(mount.get("Source", "")).resolve()
                if src.is_relative_to(root):
                    mounted.setdefault(str(src.relative_to(root)), []).append(name[1:])
                elif root.is_relative_to(src):
                    mounted.setdefault(".", []).append(name[1:])
    tmp = BASE / "mounts.tmp"
    tmp.write_text(json.dumps(mounted))
    tmp.replace(DATA / "mounts.json")
    sent = BASE / "sent"
    sent.mkdir(exist_ok=True)
    for path in sorted((DATA / "jobs").iterdir(), key=lambda p: p.stat().st_mtime):
        if not KEY.fullmatch(path.name) or path.is_symlink():
            continue
        job = json.loads(path.read_text())
        if job["state"] != "queued":
            continue
        stamp = str(job["created"])
        marker = sent / path.name
        if marker.exists() and marker.read_text() == stamp:
            continue
        sp.run(
            [
                ci / "bin/dagu",
                "enqueue",
                "--run-id",
                "hub-" + path.name + "-" + str(path.stat().st_mtime_ns),
                ci / "dagu/dags/ayahub.yaml",
                "--",
                "JOB=" + path.name,
            ],
            check=True,
        )
        marker.write_text(stamp)


if __name__ == "__main__":
    if sys.argv[1:] == ["run"]:
        key = os.environ["JOB"]
        if not KEY.fullmatch(key):
            sys.exit("Submit a task from AyaHub")
        os.execvp(
            "docker",
            ["docker", "exec", "ayahub", "python", "-m", "modellocker.aya_jobs", key],
        )
    else:
        dispatch()
