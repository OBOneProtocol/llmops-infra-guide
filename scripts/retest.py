#!/usr/bin/env python3
"""Re-test dockergen against a real model and append a dated row to a results table.

Needs Ollama and Docker running locally. The sample is copied to a temporary
directory first, so samples/ is never modified. Every outcome is recorded,
failures included.

    python3 scripts/retest.py --model qwen2.5-coder:7b --sample go-app --network none
    python3 scripts/retest.py --model qwen2.5-coder:7b --sample node-app --smoke

The row goes to results/retest-log.md (created with a header on first use) and
carries the date, the dockergen commit SHA (with "-dirty" if dockergen.py has
uncommitted changes), the model, the sample, the flags, the exit code and the outcome.
"""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HEADER = ("| Date | dockergen commit | Model | Sample | Flags | Exit | Outcome |\n"
          "|---|---|---|---|---|---|---|\n")


def commit_sha() -> str:
    try:
        sha = subprocess.run(["git", "rev-parse", "--short=12", "HEAD"], cwd=ROOT,
                             capture_output=True, text=True, check=True).stdout.strip()
        dirty = subprocess.run(["git", "status", "--porcelain", "--", "dockergen.py"], cwd=ROOT,
                               capture_output=True, text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"
    return f"{sha}-dirty" if dirty else sha


def outcome(code: int, output: str) -> str:
    built = re.search(r"Build succeeded on attempt (\d+)", output)
    smoke = re.findall(r"Smoke check on attempt \d+: (passed|failed)", output)
    if code == 0 and built:
        text = f"built on attempt {built.group(1)}"
    elif code == 1:
        attempts = re.search(r"No working Dockerfile after (\d+) attempts", output)
        text = f"no working Dockerfile after {attempts.group(1)} attempts" if attempts else "failed"
    else:
        last = next((line for line in reversed(output.splitlines()) if line.startswith("error:")), "")
        text = f"setup error: {last[len('error:'):].strip()}" if last else f"exit {code}"
    if smoke:
        text += f"; smoke checks: {', '.join(smoke)}"
    return text.replace("|", "\\|")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--model", required=True)
    parser.add_argument("--sample", required=True, choices=sorted(p.name for p in (ROOT / "samples").iterdir()
                                                                   if p.is_dir()))
    parser.add_argument("--network", choices=["default", "none"], default="default")
    parser.add_argument("--attempts", type=int, default=3)
    parser.add_argument("--smoke", action="store_true")
    parser.add_argument("--results", type=Path, default=ROOT / "results" / "retest-log.md")
    args = parser.parse_args(argv)

    flags = [f"--network {args.network}", f"--attempts {args.attempts}"] + (["--smoke"] if args.smoke else [])
    with tempfile.TemporaryDirectory(prefix="dockergen-retest-") as tmp:
        project = Path(tmp) / args.sample
        shutil.copytree(ROOT / "samples" / args.sample, project)
        cmd = [sys.executable, str(ROOT / "dockergen.py"), str(project), "--model", args.model,
               "--network", args.network, "--attempts", str(args.attempts), "--tag", "dockergen-retest"]
        if args.smoke:
            cmd.append("--smoke")
        result = subprocess.run(cmd, capture_output=True, text=True)
    output = result.stdout + result.stderr
    print(output, end="")

    row = (f"| {date.today().isoformat()} | `{commit_sha()}` | `{args.model}` | {args.sample} | "
           f"`{' '.join(flags)}` | {result.returncode} | {outcome(result.returncode, output)} |\n")
    args.results.parent.mkdir(parents=True, exist_ok=True)
    new_file = not args.results.exists()
    with open(args.results, "a", encoding="utf-8") as fh:
        if new_file:
            fh.write("# dockergen re-test log\n\nAppended by scripts/retest.py. Failures stay in the table.\n\n"
                     + HEADER)
        fh.write(row)
    print(f"Appended to {args.results}:\n{row}", end="")
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
