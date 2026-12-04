"""Offline tests for scripts/retest.py: the real dockergen run and git are faked."""

import datetime
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("retest", ROOT / "scripts" / "retest.py")
retest = importlib.util.module_from_spec(spec)
spec.loader.exec_module(retest)


@pytest.mark.parametrize("code, output, expected", [
    (0, "Build succeeded on attempt 2. Dockerfile written", "built on attempt 2"),
    (1, "No working Dockerfile after 3 attempts; the last", "no working Dockerfile after 3 attempts"),
    (2, "error: could not get a reply from Ollama at http://x: refused",
     "setup error: could not get a reply from Ollama at http://x: refused"),
    (0, "Smoke check on attempt 1: failed: x\nSmoke check on attempt 2: passed: y\n"
        "Build succeeded on attempt 2.", "built on attempt 2; smoke checks: failed, passed"),
    (1, "error: a | b", "failed"),
])
def test_outcome(code, output, expected):
    assert retest.outcome(code, output) == expected


class FixedDate:
    @staticmethod
    def today():
        return datetime.date(2026, 12, 4)


class Done:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


def test_appends_dated_row_with_sha_and_keeps_failures(tmp_path, monkeypatch, capsys):
    runs = []

    def fake_run(cmd, **kw):
        runs.append(cmd)
        if cmd[:2] == ["git", "rev-parse"]:
            return Done(stdout="abc123def456\n")
        if cmd[:2] == ["git", "status"]:
            return Done(stdout="")
        assert Path(cmd[2]).parent != ROOT / "samples"  # a temporary copy, never samples/
        return Done(1, "No working Dockerfile after 3 attempts; the last one is left\n")

    monkeypatch.setattr(retest.subprocess, "run", fake_run)
    monkeypatch.setattr(retest, "date", FixedDate)
    results = tmp_path / "log.md"
    for _ in range(2):
        assert retest.main(["--model", "m:1", "--sample", "go-app", "--network", "none",
                            "--results", str(results)]) == 1
    text = results.read_text()
    assert text.count("| Date |") == 1
    row = "| 2026-12-04 | `abc123def456` | `m:1` | go-app | `--network none --attempts 3` | 1 | " \
          "no working Dockerfile after 3 attempts |"
    assert text.count(row) == 2


def test_dirty_dockergen_is_marked(monkeypatch):
    monkeypatch.setattr(retest.subprocess, "run", lambda cmd, **kw: Done(
        stdout="abc\n" if cmd[1] == "rev-parse" else " M dockergen.py\n"))
    assert retest.commit_sha() == "abc-dirty"
