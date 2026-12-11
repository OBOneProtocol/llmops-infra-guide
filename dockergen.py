#!/usr/bin/env python3
"""Generate a Dockerfile with a local LLM and let `docker build` judge it.

The loop: inspect the project, ask the model for a Dockerfile, build it, and
if the build fails, send the model its previous Dockerfile plus the tail of the
build error and try again. A successful `docker build` is the only thing that
counts as success.

The model's RUN steps execute during `docker build`. Use this on projects you
trust, review the Dockerfile it prints, and prefer `--network none` or
`--dry-run` (see README, "Safety").

Usage:
    python3 dockergen.py samples/flask-app
    python3 dockergen.py path/to/app --model qwen2.5-coder:7b --attempts 3
    python3 dockergen.py path/to/app --network none
    python3 dockergen.py path/to/app --dry-run
    python3 dockergen.py path/to/app --smoke      # also start the built image, locked down
    python3 dockergen.py path/to/app --no-dockerignore   # do not write a .dockerignore
    python3 dockergen.py --replay fixtures/node-app-replay.json   # no model, no Docker

Exit codes: 0 a Dockerfile was built (or, with --dry-run, written);
1 every attempt failed or was refused (the last Dockerfile is left in place);
2 usage or setup error (bad arguments, Docker missing or its daemon unreachable,
Ollama unreachable or returning an empty or malformed reply, symlinked
Dockerfile, a .dockerignore that cannot be written, unreadable or malformed
replay fixture).
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

DEFAULT_URL = "http://localhost:11434/api/generate"
DEFAULT_MODEL = "qwen2.5-coder:7b"
DEPENDENCY_FILES = ["requirements.txt", "pyproject.toml", "package.json", "go.mod", "Cargo.toml", "Gemfile"]
MAX_DEPENDENCY_CHARS = 4000
MAX_ERROR_LINES = 40
IGNORED_NAMES = {".git", "node_modules", "__pycache__", ".venv", "venv", "Dockerfile"}
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
# Older and newer docker CLIs word an unreachable daemon differently.
DAEMON_DOWN = ("Cannot connect to the Docker daemon", "failed to connect to the docker API")
# Limits for the opt-in --smoke run of the built image.
SMOKE_PIDS_LIMIT = 64
SMOKE_MEMORY = "256m"

# Written as .dockerignore when the project has none, so `COPY . .` does not pull
# common secret files, VCS data, local environments or model weights into the image.
# Secret-type entries and weight formats also have a **/ form so nested copies are
# excluded; *.bin stays root-only because nested .bin files are often real build inputs.
# It narrows the build context; it does not make secrets safe.
DOCKERIGNORE = """\
# Written by dockergen because the project had no .dockerignore. Edit freely;
# dockergen never changes an existing .dockerignore.
.env
.env.*
.git
.gitignore
*.pem
*.key
id_rsa*
*.p12
*.pfx
.ssh/
.aws/
.netrc
.npmrc
.pypirc
credentials*
secrets/
*.tfstate*
.venv
venv
__pycache__
node_modules
.cache/huggingface
*.gguf
*.safetensors
*.bin
Dockerfile.bak-*
# Docker matches patterns from the context root; these catch the same files in subdirectories.
**/.env
**/.env.*
**/*.pem
**/*.key
**/id_rsa*
**/*.p12
**/*.pfx
**/credentials*
**/secrets/
**/*.tfstate*
**/.ssh/
**/.aws/
**/.netrc
**/.npmrc
**/.pypirc
**/*.gguf
**/*.safetensors
"""

SYSTEM_RULES = (
    "Reply with only the Dockerfile, no explanation. Use an official, pinned base image tag, "
    "install dependencies before copying the rest of the source so layers cache, run as a "
    "non-root user where the base image allows it, and set the command that starts the app."
)

# Dockerfile features that reach beyond a plain build: a custom frontend, extra
# mounts (secrets, SSH, host caches), network or security overrides on RUN, and
# remote downloads through ADD. A Dockerfile using any of them is never built.
REFUSED_PATTERNS = [
    (re.compile(r"^\s*#\s*syntax\s*=", re.I | re.M), "a '# syntax=' directive (custom BuildKit frontend)"),
    (re.compile(r"--mount\s*=", re.I), "a RUN --mount= flag"),
    (re.compile(r"--network\s*=", re.I), "a RUN --network= flag"),
    (re.compile(r"--security\s*=", re.I), "a RUN --security= flag"),
    (re.compile(r"^\s*ADD\b[^\n]*?https?://", re.I | re.M), "ADD from a remote URL"),
]

FENCE_RE = re.compile(r"```[^\n`]*\n(.*?)(?:```|\Z)", re.S)


@dataclass
class ProjectContext:
    files: list[str]
    dependency_file: str | None
    dependencies: str


def warn(message: str) -> None:
    print(f"warning: {message}", file=sys.stderr)


def _listed(name: str) -> bool:
    return name not in IGNORED_NAMES and not name.startswith("Dockerfile.bak-")


def inspect_project(path: Path) -> ProjectContext:
    """List the project's top-level files and read its first safe dependency manifest.

    A manifest that is a symlink, or that resolves outside the project, is skipped so
    that a link like requirements.txt -> ~/.ssh/id_rsa never ends up in the prompt.
    """
    root = path.resolve()
    files = sorted(p.name for p in path.iterdir() if _listed(p.name))
    for name in DEPENDENCY_FILES:
        manifest = path / name
        if manifest.is_symlink():
            warn(f"skipping {name}: it is a symlink")
            continue
        if not manifest.is_file():
            continue
        if not manifest.resolve().is_relative_to(root):
            warn(f"skipping {name}: it resolves outside the project")
            continue
        text = manifest.read_text(encoding="utf-8", errors="replace")
        return ProjectContext(files, name, text[:MAX_DEPENDENCY_CHARS])
    return ProjectContext(files, None, "")


def build_prompt(context: ProjectContext, previous: str | None = None, error: str | None = None) -> str:
    parts = [
        "Write a Dockerfile for this project.",
        f"Top-level files: {', '.join(context.files) or '(none)'}.",
    ]
    if context.dependency_file:
        parts.append(f"{context.dependency_file}:\n{context.dependencies}")
    parts.append(SYSTEM_RULES)
    if previous is not None and error is not None:
        parts.append(
            "Your previous Dockerfile failed.\n"
            f"Previous Dockerfile:\n{previous}\n\n"
            f"Reason or end of the docker build output:\n{error}\n\n"
            "Return a corrected Dockerfile."
        )
    return "\n\n".join(parts)


def extract_dockerfile(reply: str) -> str:
    """Take the first fenced code block if there is one, else the whole reply.

    Handles an unclosed fence, a fence without a language tag, and a one-line
    fence such as ```FROM x```. Returns "" when nothing usable is left.
    """
    start = reply.find("```")
    if start == -1:
        text = reply
    else:
        first_line = reply[start + 3:].split("\n", 1)[0]
        if "```" in first_line:  # one-line fence: ```FROM x``` or ```dockerfile FROM x```
            text = re.sub(r"^\s*dockerfile\s+", "", first_line.split("```", 1)[0], flags=re.I)
        else:
            match = FENCE_RE.search(reply, start)
            text = match.group(1) if match else reply[start + 3:]
    text = text.strip()
    return text + "\n" if text else ""


def check_dockerfile(text: str) -> str | None:
    """Return the reason a Dockerfile must not be built, or None if it may be."""
    for pattern, description in REFUSED_PATTERNS:
        if pattern.search(text):
            return (f"refused by dockergen: the Dockerfile uses {description}, which is not allowed. "
                    "Write a plain Dockerfile without it.")
    return None


def tail(text: str, lines: int = MAX_ERROR_LINES) -> str:
    return "\n".join(text.strip().splitlines()[-lines:])


def ollama_generate(prompt: str, model: str, url: str, timeout: float) -> str:
    body = json.dumps({"model": model, "prompt": prompt, "stream": False}).encode()
    request = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = json.load(response)
    except (OSError, ValueError, TimeoutError, http.client.HTTPException) as exc:
        # OSError covers URLError, refused/reset connections and socket timeouts;
        # ValueError covers a body that is not JSON.
        reason = getattr(exc, "reason", exc)
        raise RuntimeError(f"could not get a reply from Ollama at {url}: {reason}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("response"), str):
        raise RuntimeError(f"unexpected Ollama reply: {str(data)[:200]}")
    if not data["response"].strip():
        raise RuntimeError(f"Ollama returned an empty reply (model {model})")
    return data["response"]


def docker_build(path: Path, tag: str, timeout: float, network: str = "default") -> tuple[bool, str]:
    try:
        result = subprocess.run(["docker", "build", f"--network={network}", "-t", tag, str(path)],
                                capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, f"docker build timed out after {timeout:.0f}s"
    output = result.stdout + result.stderr
    if result.returncode != 0 and any(marker in output for marker in DAEMON_DOWN):
        raise RuntimeError(f"Docker daemon is not reachable: {tail(output, 1)}")
    return result.returncode == 0, output


def docker_daemon_error() -> str | None:
    """Return why the Docker daemon cannot be used, or None if `docker info` works."""
    try:
        result = subprocess.run(["docker", "info"], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return str(exc)
    if result.returncode != 0:
        return tail(result.stderr or result.stdout, 3) or f"docker info exited {result.returncode}"
    return None


def smoke_command(tag: str, name: str) -> list[str]:
    """The `docker run` argv for --smoke: no network, read-only root, no capabilities or
    privilege escalation, process and memory caps, removed on exit. It never mounts the
    Docker socket or any host path, and never pulls: only the image just built is run."""
    return [
        "docker", "run", "--rm", "--name", name,
        "--pull", "never",
        "--network", "none",
        "--read-only",
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--pids-limit", str(SMOKE_PIDS_LIMIT),
        "--memory", SMOKE_MEMORY,
        tag,
    ]


def docker_smoke(tag: str, timeout: float) -> tuple[bool, str]:
    """Start the built image briefly. Passing means it was still running after `timeout`
    seconds (a server that came up) or exited 0; any other exit is a failure."""
    name = f"dockergen-smoke-{os.getpid()}-{int(time.time())}"
    try:
        result = subprocess.run(smoke_command(tag, name), capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, text=True, timeout=60)
        return True, f"the container was still running after {timeout:.0f}s; stopped and removed"
    output = (result.stdout + result.stderr).strip()
    if result.returncode == 0:
        return True, "the container exited 0"
    return False, f"the image built but did not start cleanly: docker run exited {result.returncode}\n{tail(output)}"


def load_replay(path: Path) -> dict:
    """Read a replay fixture: a labeled list of recorded model replies and build results."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"cannot read replay fixture {path}: {exc}") from exc
    attempts = data.get("attempts") if isinstance(data, dict) else None
    if not isinstance(data, dict) or not str(data.get("label", "")).strip():
        raise RuntimeError(f"replay fixture {path} has no label")
    if not isinstance(attempts, list) or not attempts:
        raise RuntimeError(f"replay fixture {path} has no attempts")
    for i, attempt in enumerate(attempts, 1):
        build = attempt.get("build") if isinstance(attempt, dict) else None
        if not isinstance(attempt, dict) or not isinstance(attempt.get("reply"), str):
            raise RuntimeError(f"replay fixture {path}: attempt {i} has no model reply")
        if build is not None and not (isinstance(build, dict) and isinstance(build.get("ok"), bool)
                                      and isinstance(build.get("output", ""), str)):
            raise RuntimeError(f"replay fixture {path}: attempt {i} has a malformed build result")
    files = data.get("files", {})
    if not isinstance(files, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in files.items()):
        raise RuntimeError(f"replay fixture {path}: files must map names to text")
    if any(Path(name).name != name or name in ("", ".", "..") for name in files):
        raise RuntimeError(f"replay fixture {path}: file names must be plain names, not paths")
    return data


def replay(path: Path, log: Callable[[str], None] = print) -> bool:
    """Play a recorded run back through the real loop. The model replies and build results
    come from the fixture, so no model, Docker or network is used, and nothing is written
    outside a temporary directory."""
    data = load_replay(path)
    attempts = data["attempts"]
    replies = iter(a["reply"] for a in attempts)
    builds = iter((a["build"]["ok"], a["build"].get("output", "")) for a in attempts if a.get("build"))
    label = data["label"].strip()

    def generate(prompt: str) -> str:
        return next(replies)

    def build(project: Path) -> tuple[bool, str]:
        try:
            return next(builds)
        except StopIteration:
            raise RuntimeError(f"replay fixture {path} has fewer build results than built attempts") from None

    log(f"=== REPLAY ({label}): no model or Docker is used; replies and build output come from {path.name} ===")
    if data.get("note"):
        log(str(data["note"]).strip())
    with tempfile.TemporaryDirectory(prefix="dockergen-replay-") as tmp:
        project = Path(tmp)
        for name, text in data.get("files", {}).items():
            (project / name).write_text(text, encoding="utf-8")
        ok = run(project, len(attempts), generate=generate, build=build, log=log)
    log(f"=== END REPLAY ({label}); the temporary project directory has been removed ===")
    return ok


def backup_path(path: Path) -> Path:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    candidate = path / f"Dockerfile.bak-{stamp}"
    n = 0
    while candidate.exists() or candidate.is_symlink():
        n += 1
        candidate = path / f"Dockerfile.bak-{stamp}-{n}"
    return candidate


def back_up(dockerfile_path: Path) -> Path:
    """Copy the existing Dockerfile to a new, never-overwritten backup file."""
    data = dockerfile_path.read_bytes()
    while True:
        target = backup_path(dockerfile_path.parent)
        try:
            with open(target, "xb") as fh:  # O_EXCL: fails instead of overwriting
                fh.write(data)
            return target
        except FileExistsError:
            continue


def write_dockerfile(dockerfile_path: Path, text: str) -> None:
    """Write without following a symlink (O_NOFOLLOW), so a link cannot redirect the write."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(dockerfile_path, flags, 0o644)
    except OSError as exc:
        raise RuntimeError(f"cannot write {dockerfile_path}: {exc}") from exc
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)


def _ignore_covers(lines: set[str], name: str) -> bool:
    """True if a .dockerignore line plainly excludes `name` at the context root."""
    return bool(lines & {name, f"{name}*", f"/{name}", f"**/{name}", f"{name}/", "*"})


def ensure_dockerignore(path: Path, log: Callable[[str], None] = print) -> None:
    """Write DOCKERIGNORE to path/.dockerignore if there is none.

    An existing .dockerignore is never modified: dockergen only warns if it does not
    exclude .env or .git. A symlinked one is left alone with a warning. The new file
    is written to a temporary file in the same directory and then linked into place,
    which fails rather than replacing anything that appeared in the meantime.
    """
    target = path / ".dockerignore"
    if target.is_symlink():
        warn(f"{target} is a symlink; leaving it alone and not checking it")
        return
    if target.exists():
        try:
            fd = os.open(target, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(fd, encoding="utf-8", errors="replace") as fh:
                lines = {line.strip() for line in fh if line.strip() and not line.lstrip().startswith("#")}
        except OSError as exc:
            warn(f"cannot read {target}: {exc}")
            return
        missing = [name for name in (".env", ".git") if not _ignore_covers(lines, name)]
        if missing:
            warn(f"{target} does not exclude {' or '.join(missing)}; `COPY . .` may copy them into the image")
        return
    fd, tmp = tempfile.mkstemp(prefix=".dockerignore.", suffix=".tmp", dir=path)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(DOCKERIGNORE)
        os.chmod(tmp, 0o644)
        try:
            os.link(tmp, target)  # never replaces an existing file or link
        except FileExistsError:
            warn(f"{target} appeared while dockergen was writing one; leaving it alone")
            return
        except OSError:
            if os.path.lexists(target):
                warn(f"{target} appeared while dockergen was writing one; leaving it alone")
                return
            os.rename(tmp, target)  # filesystems without hard links
            tmp = None
    except OSError as exc:
        raise RuntimeError(f"cannot write {target}: {exc}") from exc
    finally:
        if tmp is not None and os.path.lexists(tmp):
            os.unlink(tmp)
    log(f"Wrote {target} (the project had none); it narrows what `COPY . .` picks up, "
        "it does not make secrets safe")


def run(path: Path, attempts: int, generate: Callable[[str], str],
        build: Callable[[Path], tuple[bool, str]], log: Callable[[str], None] = print,
        dry_run: bool = False, smoke: Callable[[], tuple[bool, str]] | None = None,
        dockerignore: bool = True) -> bool:
    dockerfile_path = path / "Dockerfile"
    if dockerfile_path.is_symlink():
        raise RuntimeError(f"{dockerfile_path} is a symlink; refusing to read or overwrite it")
    if dockerfile_path.exists():
        backup = back_up(dockerfile_path)
        log(f"Existing Dockerfile backed up to {backup.name}")

    context = inspect_project(path)
    if dockerignore:
        ensure_dockerignore(path, log)
    previous: str | None = None
    error: str | None = None
    for attempt in range(1, attempts + 1):
        dockerfile = extract_dockerfile(generate(build_prompt(context, previous, error)))
        if not dockerfile:
            raise RuntimeError("the model reply contained no Dockerfile")
        write_dockerfile(dockerfile_path, dockerfile)
        refusal = check_dockerfile(dockerfile)
        log(f"--- Dockerfile, attempt {attempt} ---\n{dockerfile.rstrip()}\n--- end Dockerfile ---")
        if dry_run:
            if refusal:
                warn(refusal)
                log(f"Dry run: Dockerfile written to {dockerfile_path}; it would be refused, not built.")
                return False
            log(f"Dry run: Dockerfile written to {dockerfile_path}; not built.")
            return True
        if refusal:
            previous, error = dockerfile, refusal
            log(f"Attempt {attempt} not built: {refusal}")
            continue
        ok, output = build(path)
        if ok and smoke is not None:
            started, smoke_output = smoke()
            log(f"Smoke check on attempt {attempt}: {'passed' if started else 'failed'}: {tail(smoke_output, 5)}")
            if not started:
                previous, error = dockerfile, tail(smoke_output)
                continue
        if ok:
            log(f"Build succeeded on attempt {attempt}. Dockerfile written to {dockerfile_path}")
            return True
        previous, error = dockerfile, tail(output)
        log(f"Attempt {attempt} failed:\n{tail(output, 5)}")
    log(f"No working Dockerfile after {attempts} attempts; the last one is left at {dockerfile_path}")
    return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("project", type=Path, nargs="?", help="project directory to containerize")
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--url", default=DEFAULT_URL,
                        help="Ollama generate endpoint; a remote host receives file names and the manifest")
    parser.add_argument("--attempts", type=int, default=3)
    parser.add_argument("--tag", default="dockergen-test", help="image tag used for test builds")
    parser.add_argument("--network", choices=["default", "none"], default="default",
                        help="network for RUN steps during docker build (none blocks downloads)")
    parser.add_argument("--dry-run", action="store_true",
                        help="write and print one Dockerfile, do not build it")
    parser.add_argument("--llm-timeout", type=float, default=300)
    parser.add_argument("--build-timeout", type=float, default=900)
    parser.add_argument("--smoke", action="store_true",
                        help="after a build, start the image locked down (no network, read-only, "
                             "no capabilities) for --smoke-timeout seconds; a failed start is retried")
    parser.add_argument("--smoke-timeout", type=float, default=10)
    parser.add_argument("--no-dockerignore", action="store_true",
                        help="do not write a .dockerignore when the project has none")
    parser.add_argument("--replay", type=Path, metavar="FIXTURE",
                        help="play back a recorded run from a fixture file; no model or Docker needed")
    args = parser.parse_args(argv)

    if args.replay is not None:
        if args.project is not None or args.dry_run or args.smoke:
            print("error: --replay takes no project, --dry-run or --smoke", file=sys.stderr)
            return 2
        try:
            return 0 if replay(args.replay) else 1
        except RuntimeError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
    if args.project is None:
        print("error: a project directory is required (or use --replay FIXTURE)", file=sys.stderr)
        return 2
    if args.smoke and args.dry_run:
        print("error: --smoke needs a build and cannot be combined with --dry-run", file=sys.stderr)
        return 2
    if args.smoke_timeout <= 0:
        print("error: --smoke-timeout must be positive", file=sys.stderr)
        return 2
    if not args.project.is_dir():
        print(f"error: {args.project} is not a directory", file=sys.stderr)
        return 2
    if args.attempts < 1:
        print("error: --attempts must be at least 1", file=sys.stderr)
        return 2
    if (args.project / "Dockerfile").is_symlink():
        print(f"error: {args.project / 'Dockerfile'} is a symlink; refusing to read or overwrite it",
              file=sys.stderr)
        return 2
    host = urllib.parse.urlparse(args.url).hostname
    if host not in LOCAL_HOSTS:
        warn(f"--url host {host!r} is not local; file names and the dependency manifest will be sent there")
    if not args.dry_run:
        if shutil.which("docker") is None:
            print("error: docker is not on PATH", file=sys.stderr)
            return 2
        daemon_error = docker_daemon_error()
        if daemon_error:
            print(f"error: Docker daemon is not reachable: {daemon_error}", file=sys.stderr)
            return 2

    try:
        ok = run(
            args.project.resolve(), args.attempts,
            generate=lambda prompt: ollama_generate(prompt, args.model, args.url, args.llm_timeout),
            build=lambda path: docker_build(path, args.tag, args.build_timeout, args.network),
            dry_run=args.dry_run,
            smoke=(lambda: docker_smoke(args.tag, args.smoke_timeout)) if args.smoke else None,
            dockerignore=not args.no_dockerignore,
        )
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
