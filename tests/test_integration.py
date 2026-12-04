"""Opt-in end-to-end test against a real Ollama model and a real Docker daemon.

Skipped by default (pytest.ini adds `-m "not integration"`), so it never runs in CI.
Run it on a machine with both services up:

    python3 -m pytest -m integration
    DOCKERGEN_MODEL=qwen2.5-coder:1.5b DOCKERGEN_SAMPLE=flask-app python3 -m pytest -m integration

It builds a copy of one sample in a temporary directory, so samples/ is never touched.
To keep a dated record of the result, use scripts/retest.py instead.
"""

import json
import os
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import dockergen as dg  # noqa: E402

pytestmark = pytest.mark.integration


def ollama_has(model: str) -> bool:
    try:
        with urllib.request.urlopen("http://localhost:11434/api/tags", timeout=5) as response:
            names = {m.get("name") for m in json.load(response).get("models", [])}
    except (OSError, ValueError):
        return False
    return model in names


def docker_up() -> bool:
    if shutil.which("docker") is None:
        return False
    return subprocess.run(["docker", "info"], capture_output=True, timeout=60).returncode == 0


def test_sample_builds_with_real_model(tmp_path):
    model = os.environ.get("DOCKERGEN_MODEL", dg.DEFAULT_MODEL)
    sample = os.environ.get("DOCKERGEN_SAMPLE", "go-app")
    if not docker_up():
        pytest.skip("Docker is not available")
    if not ollama_has(model):
        pytest.skip(f"Ollama is not running at localhost:11434 or has no {model}")
    project = tmp_path / sample
    shutil.copytree(ROOT / "samples" / sample, project)
    args = [str(project), "--model", model, "--tag", "dockergen-integration"]
    if os.environ.get("DOCKERGEN_SMOKE"):
        args.append("--smoke")
    assert dg.main(args) == 0
    assert (project / "Dockerfile").is_file()
