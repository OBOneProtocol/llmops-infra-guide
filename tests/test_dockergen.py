"""Offline tests: no Ollama or Docker needed. The model and the build are fakes."""

import io
import json
import socket
import sys
import urllib.error
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import dockergen as dg  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
QUIET = {"log": lambda m: None}


def make_project(tmp_path, files):
    for name, text in files.items():
        (tmp_path / name).write_text(text)
    return tmp_path


class Calls:
    """Records docker builds; fails the test if a build happens when it must not."""

    def __init__(self, results):
        self.results = list(results)
        self.paths = []

    def __call__(self, path, *args, **kwargs):
        self.paths.append(path)
        return self.results.pop(0)


def fake_main_env(monkeypatch, replies, builds):
    """Patch the outside world for main(): Docker present and up, model and build faked."""
    replies = iter(replies)
    build = Calls(builds)
    monkeypatch.setattr(dg.shutil, "which", lambda name: "/usr/bin/docker")
    monkeypatch.setattr(dg, "docker_daemon_error", lambda: None)
    monkeypatch.setattr(dg, "ollama_generate", lambda prompt, model, url, timeout: next(replies))
    monkeypatch.setattr(dg, "docker_build", build)
    return build


# --- project inspection -----------------------------------------------------------

def test_inspect_reads_first_manifest_and_skips_noise(tmp_path):
    p = make_project(tmp_path, {"app.py": "", "requirements.txt": "flask==3.0.3\n",
                                "Dockerfile.bak-20261110-120000": "FROM old\n"})
    (tmp_path / "node_modules").mkdir()
    ctx = dg.inspect_project(p)
    assert ctx.dependency_file == "requirements.txt"
    assert "flask==3.0.3" in ctx.dependencies
    assert "node_modules" not in ctx.files
    assert not any(name.startswith("Dockerfile.bak-") for name in ctx.files)


def test_symlinked_manifest_is_skipped(tmp_path, capsys):
    secret = tmp_path / "secret_key"
    secret.write_text("PRIVATE KEY MATERIAL\n")
    project = tmp_path / "app"
    project.mkdir()
    (project / "requirements.txt").symlink_to(secret)
    (project / "package.json").write_text('{"name": "ok"}\n')
    ctx = dg.inspect_project(project)
    assert ctx.dependency_file == "package.json"
    assert "PRIVATE KEY" not in ctx.dependencies
    assert "PRIVATE KEY" not in dg.build_prompt(ctx)
    assert "symlink" in capsys.readouterr().err


# --- fence extraction ------------------------------------------------------------

@pytest.mark.parametrize("reply, expected", [
    ("Here:\n```dockerfile\nFROM python:3.12-slim\n```\nDone", "FROM python:3.12-slim\n"),
    ("FROM golang:1.22\n", "FROM golang:1.22\n"),
    ("```\nFROM alpine:3.20\nCMD [\"sh\"]\n```", "FROM alpine:3.20\nCMD [\"sh\"]\n"),          # no language tag
    ("```Dockerfile\nFROM alpine:3.20\nRUN true", "FROM alpine:3.20\nRUN true\n"),                # unclosed fence
    ("```FROM alpine:3.20```", "FROM alpine:3.20\n"),                                            # same-line fence
    ("Use this: ```dockerfile FROM alpine:3.20``` ok", "FROM alpine:3.20\n"),                     # same-line + tag
    ("```docker-file\nFROM alpine:3.20\n```", "FROM alpine:3.20\n"),                              # odd tag chars
])
def test_extract_dockerfile_fence_variants(reply, expected):
    assert dg.extract_dockerfile(reply) == expected


def test_extract_dockerfile_empty_block_is_empty():
    assert dg.extract_dockerfile("```dockerfile\n```") == ""
    assert dg.extract_dockerfile("   \n") == ""


# --- retry loop ------------------------------------------------------------------

def test_retry_prompt_includes_previous_dockerfile_and_error_tail(tmp_path):
    p = make_project(tmp_path, {"app.py": "", "requirements.txt": "flask\n"})
    prompts = []
    replies = iter(["FROM bad:tag\n", "FROM python:3.12-slim\n"])
    build = Calls([(False, "\n".join(f"line {i}" for i in range(100)) + "\nERROR: pull access denied"), (True, "")])

    ok = dg.run(p, 3, generate=lambda pr: (prompts.append(pr), next(replies))[1], build=build, **QUIET)
    assert ok
    assert len(prompts) == 2
    assert "FROM bad:tag" in prompts[1]
    assert "pull access denied" in prompts[1]
    # MAX_ERROR_LINES = 40: the last 40 lines are "line 61".."line 99" plus the ERROR line.
    assert "line 99" in prompts[1]
    assert "line 61" in prompts[1]
    assert "line 59" not in prompts[1]
    assert "line 0\n" not in prompts[1]
    assert (p / "Dockerfile").read_text() == "FROM python:3.12-slim\n"


def test_empty_model_reply_raises_without_building(tmp_path):
    p = make_project(tmp_path, {"main.go": ""})
    build = Calls([])
    with pytest.raises(RuntimeError, match="no Dockerfile"):
        dg.run(p, 3, generate=lambda pr: "```dockerfile\n   \n```", build=build, **QUIET)
    assert build.paths == []


def test_dockerfile_is_printed_before_each_build(tmp_path):
    p = make_project(tmp_path, {"main.go": ""})
    events = []
    build = lambda path: (events.append("build"), (False, "boom"))[1]  # noqa: E731
    dg.run(p, 2, generate=lambda pr: "FROM golang:1.22\n", build=build, log=lambda m: events.append(m))
    first_build = events.index("build")
    assert any("--- Dockerfile, attempt 1 ---" in e and "FROM golang:1.22" in e for e in events[:first_build])
    assert sum(1 for e in events if e == "build") == 2


# --- backups ---------------------------------------------------------------------

def test_existing_dockerfile_is_backed_up_and_failure_returns_false(tmp_path):
    p = make_project(tmp_path, {"Dockerfile": "FROM mine\n", "main.go": ""})
    ok = dg.run(p, 2, generate=lambda pr: "FROM x\n", build=lambda path: (False, "boom"), **QUIET)
    assert not ok
    backups = list(p.glob("Dockerfile.bak-*"))
    assert len(backups) == 1 and backups[0].read_text() == "FROM mine\n"


def test_backup_never_overwrites_within_the_same_second(tmp_path, monkeypatch):
    monkeypatch.setattr(dg.time, "strftime", lambda fmt: "20261110-120000")
    p = make_project(tmp_path, {"main.go": ""})
    contents = ["FROM first\n", "FROM second\n", "FROM third\n"]
    for text in contents:
        (p / "Dockerfile").write_text(text)
        dg.run(p, 1, generate=lambda pr: "FROM new\n", build=lambda path: (True, ""), **QUIET)
    names = sorted(b.name for b in p.glob("Dockerfile.bak-*"))
    assert names == ["Dockerfile.bak-20261110-120000", "Dockerfile.bak-20261110-120000-1",
                     "Dockerfile.bak-20261110-120000-2"]
    assert sorted(b.read_text() for b in p.glob("Dockerfile.bak-*")) == sorted(contents)


# --- check_dockerfile refusals ---------------------------------------------------

REFUSED = {
    "syntax": "# syntax=docker/dockerfile:1\nFROM alpine:3.20\n",
    "syntax-spaced": "  #  SYNTAX = evil/frontend\nFROM alpine:3.20\n",
    "mount": "FROM alpine:3.20\nRUN --mount=type=secret,id=x cat /run/secrets/x\n",
    "network": "FROM alpine:3.20\nRUN --network=host wget http://10.0.0.1\n",
    "security": "FROM alpine:3.20\nRUN --security=insecure true\n",
    "add-url": "FROM alpine:3.20\nADD https://example.com/x.tgz /x\n",
    "add-url-flags": "FROM alpine:3.20\nadd --chown=1000 http://example.com/x /x\n",
}


@pytest.mark.parametrize("name", sorted(REFUSED))
def test_check_dockerfile_refuses(name):
    reason = dg.check_dockerfile(REFUSED[name])
    assert reason and reason.startswith("refused by dockergen")


def test_check_dockerfile_allows_plain_dockerfile():
    text = "FROM python:3.12-slim\nCOPY requirements.txt .\nRUN pip install -r requirements.txt\nADD app.tgz /app\n"
    assert dg.check_dockerfile(text) is None


@pytest.mark.parametrize("name", sorted(REFUSED))
def test_refused_dockerfile_is_never_built_and_reason_is_fed_back(tmp_path, name):
    p = make_project(tmp_path, {"main.go": ""})
    prompts = []
    build = Calls([])
    ok = dg.run(p, 2, generate=lambda pr: (prompts.append(pr), REFUSED[name])[1], build=build, **QUIET)
    assert not ok
    assert build.paths == []
    assert "refused by dockergen" in prompts[1]


def test_refused_then_clean_dockerfile_builds_only_the_clean_one(tmp_path):
    p = make_project(tmp_path, {"main.go": ""})
    replies = iter([REFUSED["mount"], "FROM golang:1.22\n"])
    build = Calls([(True, "")])
    assert dg.run(p, 3, generate=lambda pr: next(replies), build=build, **QUIET)
    assert len(build.paths) == 1
    assert (p / "Dockerfile").read_text() == "FROM golang:1.22\n"


# --- symlinked Dockerfile --------------------------------------------------------

def test_symlinked_dockerfile_exits_2_and_target_untouched(tmp_path, monkeypatch, capsys):
    target = tmp_path / "outside.txt"
    target.write_text("do not touch\n")
    project = tmp_path / "app"
    project.mkdir()
    (project / "Dockerfile").symlink_to(target)
    build = fake_main_env(monkeypatch, ["FROM x\n"], [(True, "")])
    assert dg.main([str(project)]) == 2
    assert target.read_text() == "do not touch\n"
    assert (project / "Dockerfile").is_symlink()
    assert build.paths == []
    assert "symlink" in capsys.readouterr().err


def test_run_refuses_symlinked_dockerfile_directly(tmp_path):
    target = tmp_path / "outside.txt"
    target.write_text("do not touch\n")
    project = tmp_path / "app"
    project.mkdir()
    (project / "Dockerfile").symlink_to(target)
    with pytest.raises(RuntimeError, match="symlink"):
        dg.run(project, 1, generate=lambda pr: "FROM x\n", build=lambda path: (True, ""), **QUIET)
    assert target.read_text() == "do not touch\n"


def test_write_dockerfile_does_not_follow_symlink(tmp_path):
    target = tmp_path / "outside.txt"
    target.write_text("do not touch\n")
    (tmp_path / "Dockerfile").symlink_to(target)
    with pytest.raises(RuntimeError):
        dg.write_dockerfile(tmp_path / "Dockerfile", "FROM x\n")
    assert target.read_text() == "do not touch\n"


# --- main() exit codes -----------------------------------------------------------

def test_main_rejects_bad_arguments(tmp_path):
    assert dg.main([str(tmp_path / "missing")]) == 2
    assert dg.main([str(tmp_path), "--attempts", "0"]) == 2


def test_main_exit_0_when_build_succeeds(tmp_path, monkeypatch, capsys):
    p = make_project(tmp_path, {"main.go": ""})
    build = fake_main_env(monkeypatch, ["```dockerfile\nFROM golang:1.22\n```"], [(True, "")])
    assert dg.main([str(p), "--network", "none"]) == 0
    assert len(build.paths) == 1
    assert (p / "Dockerfile").read_text() == "FROM golang:1.22\n"
    assert "FROM golang:1.22" in capsys.readouterr().out


def test_main_passes_network_to_docker_build(tmp_path, monkeypatch):
    p = make_project(tmp_path, {"main.go": ""})
    seen = []
    fake_main_env(monkeypatch, ["FROM golang:1.22\n"], [])
    monkeypatch.setattr(dg, "docker_build", lambda path, tag, timeout, network: (seen.append(network), (True, ""))[1])
    assert dg.main([str(p), "--network", "none"]) == 0
    assert seen == ["none"]


def test_docker_build_command_carries_network(monkeypatch, tmp_path):
    captured = {}

    class Result:
        returncode, stdout, stderr = 0, "ok", ""

    monkeypatch.setattr(dg.subprocess, "run", lambda cmd, **kw: (captured.setdefault("cmd", cmd), Result())[1])
    assert dg.docker_build(tmp_path, "t", 10, "none") == (True, "ok")
    assert "--network=none" in captured["cmd"]


def test_main_exit_1_when_every_attempt_fails(tmp_path, monkeypatch, capsys):
    p = make_project(tmp_path, {"main.go": ""})
    build = fake_main_env(monkeypatch, ["FROM a\n", "FROM b\n"], [(False, "err a"), (False, "err b")])
    assert dg.main([str(p), "--attempts", "2"]) == 1
    assert len(build.paths) == 2
    assert "No working Dockerfile after 2 attempts" in capsys.readouterr().out


def test_main_exit_2_when_docker_missing(tmp_path, monkeypatch):
    p = make_project(tmp_path, {"main.go": ""})
    fake_main_env(monkeypatch, [], [])
    monkeypatch.setattr(dg.shutil, "which", lambda name: None)
    assert dg.main([str(p)]) == 2


def test_main_exit_2_when_docker_daemon_down(tmp_path, monkeypatch, capsys):
    p = make_project(tmp_path, {"main.go": ""})
    build = fake_main_env(monkeypatch, ["FROM x\n"], [])
    monkeypatch.setattr(dg, "docker_daemon_error", lambda: "Cannot connect to the Docker daemon")
    assert dg.main([str(p)]) == 2
    assert build.paths == []
    assert "daemon" in capsys.readouterr().err


@pytest.mark.parametrize("stderr", [
    "ERROR: Cannot connect to the Docker daemon at unix:///var/run/docker.sock.",
    "ERROR: failed to connect to the docker API at unix:///var/run/docker.sock",
])
def test_docker_build_daemon_down_raises(monkeypatch, tmp_path, stderr):
    class Result:
        returncode, stdout = 1, ""

    Result.stderr = stderr

    monkeypatch.setattr(dg.subprocess, "run", lambda cmd, **kw: Result())
    with pytest.raises(RuntimeError, match="not reachable"):
        dg.docker_build(tmp_path, "t", 10)


def test_main_exit_2_when_model_reply_empty(tmp_path, monkeypatch):
    p = make_project(tmp_path, {"main.go": ""})
    build = fake_main_env(monkeypatch, [], [])

    def empty(*a):
        raise RuntimeError("Ollama returned an empty reply")

    monkeypatch.setattr(dg, "ollama_generate", empty)
    assert dg.main([str(p)]) == 2
    assert build.paths == []


def test_main_exit_2_when_reply_has_only_an_empty_fence(tmp_path, monkeypatch):
    p = make_project(tmp_path, {"main.go": ""})
    build = fake_main_env(monkeypatch, ["```dockerfile\n```"], [])
    assert dg.main([str(p)]) == 2
    assert build.paths == []


def test_main_exit_2_when_ollama_unreachable(tmp_path, monkeypatch, capsys):
    p = make_project(tmp_path, {"main.go": ""})
    build = Calls([])  # the real ollama_generate is used; only Docker is faked
    monkeypatch.setattr(dg.shutil, "which", lambda name: "/usr/bin/docker")
    monkeypatch.setattr(dg, "docker_daemon_error", lambda: None)
    monkeypatch.setattr(dg, "docker_build", build)
    with socket.socket() as s:  # a port nothing listens on
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    assert dg.main([str(p), "--url", f"http://127.0.0.1:{port}/api/generate", "--llm-timeout", "5"]) == 2
    assert build.paths == []
    assert "could not get a reply from Ollama" in capsys.readouterr().err


# --- ollama_generate error handling ----------------------------------------------

class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.mark.parametrize("error", [
    urllib.error.URLError("refused"),
    TimeoutError("timed out"),
    ConnectionResetError("reset by peer"),
    socket.timeout("read timed out"),
])
def test_ollama_generate_network_errors_become_runtime_error(monkeypatch, error):
    def boom(*a, **k):
        raise error
    monkeypatch.setattr(dg.urllib.request, "urlopen", boom)
    with pytest.raises(RuntimeError, match="could not get a reply"):
        dg.ollama_generate("p", "m", "http://localhost:1/api/generate", 1)


@pytest.mark.parametrize("body, message", [
    (b"<html>not json</html>", "could not get a reply"),
    (b'["a list"]', "unexpected Ollama reply"),
    (b'{"error": "model not found"}', "unexpected Ollama reply"),
    (b'{"response": 42}', "unexpected Ollama reply"),
    (b'{"response": "   \\n"}', "empty reply"),
])
def test_ollama_generate_bad_replies_become_runtime_error(monkeypatch, body, message):
    monkeypatch.setattr(dg.urllib.request, "urlopen", lambda *a, **k: FakeResponse(body))
    with pytest.raises(RuntimeError, match=message):
        dg.ollama_generate("p", "m", "http://localhost:1/api/generate", 1)


def test_ollama_generate_returns_response(monkeypatch):
    monkeypatch.setattr(dg.urllib.request, "urlopen",
                        lambda *a, **k: FakeResponse(json.dumps({"response": "FROM x"}).encode()))
    assert dg.ollama_generate("p", "m", "http://localhost:1/api/generate", 1) == "FROM x"


# --- dry run and --url warning ---------------------------------------------------

def test_dry_run_never_calls_build(tmp_path, monkeypatch, capsys):
    p = make_project(tmp_path, {"main.go": ""})
    build = fake_main_env(monkeypatch, ["FROM golang:1.22\n"], [])
    monkeypatch.setattr(dg, "docker_daemon_error", lambda: pytest.fail("dry run must not touch Docker"))
    assert dg.main([str(p), "--dry-run"]) == 0
    assert build.paths == []
    assert (p / "Dockerfile").read_text() == "FROM golang:1.22\n"
    out = capsys.readouterr().out
    assert "FROM golang:1.22" in out and "not built" in out


def test_dry_run_warns_on_refused_dockerfile_without_building(tmp_path, monkeypatch, capsys):
    p = make_project(tmp_path, {"main.go": ""})
    build = fake_main_env(monkeypatch, [REFUSED["network"]], [])
    assert dg.main([str(p), "--dry-run"]) == 1
    assert build.paths == []
    assert "refused by dockergen" in capsys.readouterr().err


@pytest.mark.parametrize("url, warned", [
    ("http://localhost:11434/api/generate", False),
    ("http://127.0.0.1:11434/api/generate", False),
    ("http://[::1]:11434/api/generate", False),
    ("http://gpu-box.example.com:11434/api/generate", True),
])
def test_remote_url_warns(tmp_path, monkeypatch, capsys, url, warned):
    p = make_project(tmp_path, {"main.go": ""})
    fake_main_env(monkeypatch, ["FROM x\n"], [])
    assert dg.main([str(p), "--dry-run", "--url", url]) == 0
    assert ("is not local" in capsys.readouterr().err) is warned


# --- samples ---------------------------------------------------------------------

def test_samples_have_valid_manifests():
    go_mod = (ROOT / "samples/go-app/go.mod").read_text().splitlines()
    assert go_mod[0] == "module go-app" and "go 1.21" in go_mod
    assert "express" in json.loads((ROOT / "samples/node-app/package.json").read_text())["dependencies"]


def test_dry_run_with_refused_dockerfile_returns_false_and_never_builds(tmp_path):
    p = make_project(tmp_path, {"main.go": ""})
    built = []
    ok = dg.run(p, 3, generate=lambda pr: "# syntax=evil/frontend\nFROM x\n",
                build=lambda path: (built.append(1), (True, ""))[1], log=lambda m: None, dry_run=True)
    assert ok is False and not built


# --- --replay --------------------------------------------------------------------

FIXTURE = ROOT / "fixtures/node-app-replay.json"


def no_outside_world(monkeypatch):
    """Fail the test if replay reaches for the model, Docker or the network."""
    for name in ("ollama_generate", "docker_build", "docker_daemon_error", "docker_smoke"):
        monkeypatch.setattr(dg, name, lambda *a, _n=name, **k: pytest.fail(f"replay called {_n}"))
    monkeypatch.setattr(dg.subprocess, "run", lambda *a, **k: pytest.fail("replay ran a subprocess"))
    monkeypatch.setattr(dg.urllib.request, "urlopen", lambda *a, **k: pytest.fail("replay opened a URL"))


def test_bundled_fixture_is_labeled_and_fails_then_fixes():
    data = json.loads(FIXTURE.read_text())
    assert data["label"] == "illustrative fixture"
    assert "not a captured transcript" in data["note"]
    builds = [a["build"]["ok"] for a in data["attempts"]]
    assert builds == [False, True]
    for attempt in data["attempts"]:
        assert "illustrative" in attempt["build"]["output"]
    assert set(data["files"]) == {"package.json", "index.js"}


def test_replay_plays_fail_then_fix_without_model_or_docker(monkeypatch, capsys, tmp_path):
    no_outside_world(monkeypatch)
    monkeypatch.chdir(tmp_path)
    assert dg.main(["--replay", str(FIXTURE)]) == 0
    out = capsys.readouterr().out
    assert out.startswith("=== REPLAY (illustrative fixture)")
    assert "not a captured transcript" in out
    assert "Attempt 1 failed" in out and "Build succeeded on attempt 2" in out
    assert out.index("--- Dockerfile, attempt 1 ---") < out.index("Attempt 1 failed") < out.index(
        "--- Dockerfile, attempt 2 ---")
    assert out.rstrip().endswith("has been removed ===")
    assert list(tmp_path.iterdir()) == []


def test_replay_retry_prompt_carries_recorded_failure(monkeypatch):
    prompts = []
    real_run = dg.run

    def spy_run(path, attempts, generate, build, **kw):
        return real_run(path, attempts, lambda pr: (prompts.append(pr), generate(pr))[1], build, **kw)

    monkeypatch.setattr(dg, "run", spy_run)
    assert dg.replay(FIXTURE, log=lambda m: None)
    assert len(prompts) == 2
    assert "express" in prompts[0]  # the fixture's package.json reaches the prompt
    assert "COPY . ." in prompts[1] and "permission errors" in prompts[1]


def test_replay_all_failures_exits_1(tmp_path, monkeypatch):
    no_outside_world(monkeypatch)
    fixture = tmp_path / "f.json"
    fixture.write_text(json.dumps({"label": "test", "attempts": [
        {"reply": "FROM a\n", "build": {"ok": False, "output": "boom"}}]}))
    assert dg.main(["--replay", str(fixture)]) == 1


def test_replay_refused_attempt_needs_no_build_result(tmp_path, monkeypatch):
    no_outside_world(monkeypatch)
    fixture = tmp_path / "f.json"
    fixture.write_text(json.dumps({"label": "test", "attempts": [
        {"reply": REFUSED["mount"]},
        {"reply": "FROM golang:1.22\n", "build": {"ok": True, "output": ""}}]}))
    assert dg.main(["--replay", str(fixture)]) == 0


@pytest.mark.parametrize("content", [
    "not json",
    json.dumps({"attempts": [{"reply": "FROM a\n"}]}),                                   # no label
    json.dumps({"label": "  ", "attempts": [{"reply": "FROM a\n"}]}),                    # blank label
    json.dumps({"label": "x", "attempts": []}),                                          # no attempts
    json.dumps({"label": "x", "attempts": [{"build": {"ok": True}}]}),                   # no reply
    json.dumps({"label": "x", "attempts": [{"reply": "FROM a\n", "build": {"ok": "yes"}}]}),
    json.dumps({"label": "x", "files": {"../escape": "x"}, "attempts": [{"reply": "FROM a\n"}]}),
    json.dumps({"label": "x", "files": {"sub/app.py": "x"}, "attempts": [{"reply": "FROM a\n"}]}),
    json.dumps({"label": "x", "attempts": [{"reply": "FROM a\n"}]}),                     # built, no result
])
def test_replay_malformed_fixture_exits_2(tmp_path, monkeypatch, capsys, content):
    no_outside_world(monkeypatch)
    fixture = tmp_path / "f.json"
    fixture.write_text(content)
    assert dg.main(["--replay", str(fixture)]) == 2
    assert "error:" in capsys.readouterr().err
    assert not (tmp_path / "escape").exists()


def test_replay_missing_fixture_exits_2(tmp_path):
    assert dg.main(["--replay", str(tmp_path / "missing.json")]) == 2


@pytest.mark.parametrize("extra", [["somedir"], ["--dry-run"], ["--smoke"]])
def test_replay_rejects_other_modes(extra):
    assert dg.main(["--replay", str(FIXTURE), *extra]) == 2


def test_project_required_without_replay(capsys):
    assert dg.main([]) == 2
    assert "--replay" in capsys.readouterr().err


# --- --smoke ---------------------------------------------------------------------

def test_smoke_command_is_locked_down():
    cmd = dg.smoke_command("dockergen-test", "dockergen-smoke-1")
    assert cmd[:2] == ["docker", "run"]
    assert "--rm" in cmd
    assert cmd[cmd.index("--network") + 1] == "none"
    assert "--read-only" in cmd
    assert cmd[cmd.index("--cap-drop") + 1] == "ALL"
    assert cmd[cmd.index("--security-opt") + 1] == "no-new-privileges"
    assert cmd[cmd.index("--pids-limit") + 1] == str(dg.SMOKE_PIDS_LIMIT)
    assert cmd[cmd.index("--memory") + 1] == dg.SMOKE_MEMORY
    assert cmd[cmd.index("--pull") + 1] == "never"
    assert cmd[-1] == "dockergen-test"


def test_smoke_command_never_mounts_or_publishes():
    cmd = dg.smoke_command("dockergen-test", "n")
    joined = " ".join(cmd)
    for flag in ("-v", "--volume", "--mount", "-p", "--publish", "-P", "--privileged",
                 "--cap-add", "--device", "--volumes-from", "--network=host", "--ipc", "--pid", "--userns"):
        assert flag not in cmd
    assert "docker.sock" not in joined
    assert not any(part.startswith("/") or ":/" in part for part in cmd)


def test_docker_smoke_runs_the_locked_down_argv_with_a_time_limit(monkeypatch):
    calls = []

    class Result:
        returncode, stdout, stderr = 0, "hello\n", ""

    monkeypatch.setattr(dg.subprocess, "run", lambda cmd, **kw: (calls.append((cmd, kw)), Result())[1])
    assert dg.docker_smoke("t", 7) == (True, "the container exited 0")
    cmd, kw = calls[0]
    assert kw["timeout"] == 7
    for flag in ("--rm", "--read-only", "--network", "--cap-drop", "--security-opt", "--pids-limit", "--memory"):
        assert flag in cmd


def test_docker_smoke_still_running_at_timeout_passes_and_is_removed(monkeypatch):
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        if cmd[:2] == ["docker", "run"]:
            raise dg.subprocess.TimeoutExpired(cmd, kw["timeout"])
        return None

    monkeypatch.setattr(dg.subprocess, "run", fake_run)
    ok, message = dg.docker_smoke("t", 5)
    assert ok and "still running" in message
    name = calls[0][calls[0].index("--name") + 1]
    assert calls[1] == ["docker", "rm", "-f", name]


def test_docker_smoke_failed_start_fails(monkeypatch):
    class Result:
        returncode, stdout = 125, ""
        stderr = "docker: Error response from daemon: unable to find user go: no matching entries in passwd file."

    monkeypatch.setattr(dg.subprocess, "run", lambda cmd, **kw: Result())
    ok, message = dg.docker_smoke("t", 5)
    assert not ok
    assert "exited 125" in message and "unable to find user go" in message


def test_smoke_is_off_by_default(tmp_path, monkeypatch):
    p = make_project(tmp_path, {"main.go": ""})
    fake_main_env(monkeypatch, ["FROM golang:1.22\n"], [(True, "")])
    monkeypatch.setattr(dg, "docker_smoke", lambda *a: pytest.fail("smoke ran without --smoke"))
    assert dg.main([str(p)]) == 0


def test_smoke_failure_goes_back_to_the_model(tmp_path, monkeypatch):
    p = make_project(tmp_path, {"main.go": ""})
    prompts = []
    replies = iter(["FROM golang:1.22\nUSER go\n", "FROM golang:1.22\n"])
    fake_main_env(monkeypatch, [], [(True, ""), (True, "")])
    monkeypatch.setattr(dg, "ollama_generate", lambda prompt, *a: (prompts.append(prompt), next(replies))[1])
    smokes = iter([(False, "docker run exited 125\nunable to find user go"), (True, "the container exited 0")])
    seen = []
    monkeypatch.setattr(dg, "docker_smoke", lambda tag, timeout: (seen.append((tag, timeout)), next(smokes))[1])
    assert dg.main([str(p), "--smoke", "--smoke-timeout", "4"]) == 0
    assert seen == [("dockergen-test", 4), ("dockergen-test", 4)]
    assert "unable to find user go" in prompts[1] and "USER go" in prompts[1]


def test_smoke_failing_every_attempt_exits_1(tmp_path, monkeypatch):
    p = make_project(tmp_path, {"main.go": ""})
    fake_main_env(monkeypatch, ["FROM a\n", "FROM b\n"], [(True, ""), (True, "")])
    monkeypatch.setattr(dg, "docker_smoke", lambda tag, timeout: (False, "exited 1"))
    assert dg.main([str(p), "--smoke", "--attempts", "2"]) == 1


def test_smoke_not_run_after_failed_build(tmp_path, monkeypatch):
    p = make_project(tmp_path, {"main.go": ""})
    fake_main_env(monkeypatch, ["FROM a\n"], [(False, "boom")])
    monkeypatch.setattr(dg, "docker_smoke", lambda *a: pytest.fail("smoke ran after a failed build"))
    assert dg.main([str(p), "--smoke", "--attempts", "1"]) == 1


@pytest.mark.parametrize("args", [["--smoke", "--dry-run"], ["--smoke", "--smoke-timeout", "0"]])
def test_smoke_bad_combinations_exit_2(tmp_path, args):
    assert dg.main([str(tmp_path), *args]) == 2


# --- .dockerignore ---------------------------------------------------------------

SAMPLES = sorted(p.name for p in (ROOT / "samples").iterdir() if p.is_dir())
REQUIRED_IGNORES = [".env", ".env.*", ".git", ".gitignore", "*.pem", "*.key", "id_rsa*", "*.p12", "*.pfx",
                    ".ssh/", ".aws/", ".netrc", ".npmrc", ".pypirc", "credentials*", "secrets/",
                    "*.tfstate*", ".venv", "venv", "__pycache__", "node_modules", ".cache/huggingface",
                    "*.gguf", "*.safetensors", "*.bin"]


def copy_sample(tmp_path, name):
    import shutil
    project = tmp_path / name
    shutil.copytree(ROOT / "samples" / name, project)
    return project


def ignore_lines(text):
    return {line.strip() for line in text.splitlines() if line.strip() and not line.startswith("#")}


def test_default_dockerignore_has_every_required_entry():
    assert set(REQUIRED_IGNORES) <= ignore_lines(dg.DOCKERIGNORE)


NESTED_SECRETS = [".env", ".env.*", "*.pem", "*.key", "id_rsa*", "*.p12", "*.pfx", "credentials*", "secrets/",
                  "*.tfstate*", ".ssh/", ".aws/", ".netrc", ".npmrc", ".pypirc", "*.gguf", "*.safetensors"]


def test_default_dockerignore_covers_nested_secrets():
    # Docker anchors patterns at the context root, so app/.env needs **/.env as well as .env.
    lines = ignore_lines(dg.DOCKERIGNORE)
    for entry in NESTED_SECRETS:
        assert entry in lines and f"**/{entry}" in lines, entry


@pytest.mark.parametrize("nested", ["app/.env", "config/server.key", "deploy/certs/tls.pem",
                                    "infra/terraform.tfstate.backup", "home/.ssh/", "models/q4.gguf"])
def test_nested_secret_paths_match_a_recursive_pattern(nested):
    import fnmatch
    recursive = [line[3:] for line in ignore_lines(dg.DOCKERIGNORE) if line.startswith("**/")]
    name = nested.rstrip("/").rsplit("/", 1)[-1]
    assert any(fnmatch.fnmatchcase(name, pat.rstrip("/")) for pat in recursive), nested


@pytest.mark.parametrize("sample", SAMPLES)
def test_dockerignore_created_when_absent(tmp_path, monkeypatch, sample):
    p = copy_sample(tmp_path, sample)
    assert not (p / ".dockerignore").exists()
    fake_main_env(monkeypatch, ["FROM x\n"], [])
    assert dg.main([str(p), "--dry-run"]) == 0
    written = (p / ".dockerignore").read_text()
    assert written == dg.DOCKERIGNORE and ".env" in ignore_lines(written)
    assert not list(p.glob(".dockerignore.*.tmp"))
    assert not (ROOT / "samples" / sample / ".dockerignore").exists()  # the real sample is untouched


@pytest.mark.parametrize("sample", SAMPLES)
def test_existing_dockerignore_is_never_modified(tmp_path, monkeypatch, capsys, sample):
    p = copy_sample(tmp_path, sample)
    (p / ".dockerignore").write_text(".env\n.git\nbuild/\n")
    fake_main_env(monkeypatch, ["FROM x\n"], [(True, "")])
    assert dg.main([str(p)]) == 0
    assert (p / ".dockerignore").read_text() == ".env\n.git\nbuild/\n"
    assert "does not exclude" not in capsys.readouterr().err


@pytest.mark.parametrize("sample", SAMPLES)
@pytest.mark.parametrize("content, missing", [
    ("build/\n", ".env or .git"),
    (".env\n", ".git"),
    ("# .git\n.git/\n", ".env"),
])
def test_existing_dockerignore_without_env_or_git_warns(tmp_path, monkeypatch, capsys, sample, content, missing):
    p = copy_sample(tmp_path, sample)
    (p / ".dockerignore").write_text(content)
    fake_main_env(monkeypatch, ["FROM x\n"], [])
    assert dg.main([str(p), "--dry-run"]) == 0
    assert (p / ".dockerignore").read_text() == content
    assert f"does not exclude {missing};" in capsys.readouterr().err


@pytest.mark.parametrize("sample", SAMPLES)
def test_symlinked_dockerignore_is_left_alone(tmp_path, monkeypatch, capsys, sample):
    target = tmp_path / "outside.txt"
    target.write_text("keep me\n")
    p = copy_sample(tmp_path, sample)
    (p / ".dockerignore").symlink_to(target)
    fake_main_env(monkeypatch, ["FROM x\n"], [])
    assert dg.main([str(p), "--dry-run"]) == 0
    assert (p / ".dockerignore").is_symlink() and target.read_text() == "keep me\n"
    assert ".dockerignore is a symlink" in capsys.readouterr().err


def test_dangling_symlinked_dockerignore_is_not_followed(tmp_path, monkeypatch):
    target = tmp_path / "would-be-created.txt"
    p = copy_sample(tmp_path, "go-app")
    (p / ".dockerignore").symlink_to(target)
    fake_main_env(monkeypatch, ["FROM x\n"], [])
    assert dg.main([str(p), "--dry-run"]) == 0
    assert not target.exists()


@pytest.mark.parametrize("sample", SAMPLES)
def test_no_dockerignore_flag_skips_it(tmp_path, monkeypatch, sample):
    p = copy_sample(tmp_path, sample)
    fake_main_env(monkeypatch, ["FROM x\n"], [])
    assert dg.main([str(p), "--dry-run", "--no-dockerignore"]) == 0
    assert not (p / ".dockerignore").exists()


def test_dockerignore_race_never_replaces_a_new_file(tmp_path, monkeypatch, capsys):
    p = make_project(tmp_path, {"main.go": ""})
    real_link = dg.os.link

    def link_after_someone_else(src, dst):
        Path(dst).write_text("theirs\n")
        return real_link(src, dst)

    monkeypatch.setattr(dg.os, "link", link_after_someone_else)
    dg.ensure_dockerignore(p, log=lambda m: None)
    assert (p / ".dockerignore").read_text() == "theirs\n"
    assert not list(p.glob(".dockerignore.*.tmp"))
    assert "leaving it alone" in capsys.readouterr().err


def test_dockerignore_written_before_the_first_build(tmp_path):
    p = make_project(tmp_path, {"main.go": ""})
    seen = []
    dg.run(p, 1, generate=lambda pr: "FROM x\n",
           build=lambda path: (seen.append((path / ".dockerignore").exists()), (True, ""))[1], **QUIET)
    assert seen == [True]
