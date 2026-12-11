# dockergen

**The tool in this repo is dockergen. It writes Dockerfiles with a local model and checks them with `docker build`.**

**Who it's for:** developers containerizing a small service who want a first Dockerfile that has actually built, not one that only looks right.

[![tests](https://github.com/OBOneProtocol/llmops-infra-guide/actions/workflows/tests.yml/badge.svg)](https://github.com/OBOneProtocol/llmops-infra-guide/actions/workflows/tests.yml)
![Python 3.11 to 3.14](https://img.shields.io/badge/python-3.11_to_3.14-3776AB?style=flat&logo=python&logoColor=white)
![No dependencies](https://img.shields.io/badge/dependencies-standard_library_only-555?style=flat)
![Tests run offline](https://img.shields.io/badge/tests-offline%2C_no_Docker_needed-555?style=flat)
![Backend: Ollama](https://img.shields.io/badge/LLM-Ollama-555?style=flat)

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/loop-dark.svg">
    <img src="assets/loop-light.svg" alt="How dockergen works: inspect the project, the LLM writes a Dockerfile, safety checks refuse risky features, and docker build judges it. A refusal or a failed build sends the previous Dockerfile plus the refusal reason or the last 40 lines of build output back to the LLM, up to --attempts rounds; if every attempt fails it exits 1 and leaves the last Dockerfile for inspection." width="880">
  </picture>
</p>

## Why

A model can write a Dockerfile that reads well and still doesn't build.
dockergen doesn't take the model's word for it: `docker build` decides, and when
a build fails, the error goes back to the model for the next attempt. Nothing
counts as success until the build passes, and with `--smoke`, until the image
starts. The failures seen so far are logged in [FAILURES.md](FAILURES.md), and
the safety defaults are under [Safety](#safety).

## Requirements

- **Python 3.11 to 3.14**, the range the CI matrix covers. `dockergen.py` is one file and uses only the standard library.
- **Docker** with the daemon running (not needed for `--dry-run` or `--replay`).
- **[Ollama](https://ollama.com)** with a model pulled, `qwen2.5-coder:7b` by default (not needed for `--replay`).
- **For the tests only:** pytest 9.2.0 and its dependencies, pinned with hashes in [`requirements-dev.txt`](requirements-dev.txt).

## Quickstart

> [!WARNING]
> **Builds have network access by default.** The model writes the `RUN` steps, and
> `docker build` executes them on your machine with the network on, so a bad step can
> download or send data. Read each Dockerfile before it builds, start with `--dry-run`,
> and add `--network none` whenever the project doesn't install dependencies at build
> time. Only run dockergen on projects you trust. See [Safety](#safety).

```bash
git clone https://github.com/OBOneProtocol/llmops-infra-guide.git
cd llmops-infra-guide
python3 dockergen.py --replay fixtures/node-app-replay.json   # watch the loop: no model, no Docker
ollama pull qwen2.5-coder:7b          # needs Ollama; the build steps below also need Docker
python3 dockergen.py samples/flask-app --dry-run   # write and print, build nothing
python3 dockergen.py samples/flask-app             # generate, build, retry on failure
```

`--replay` plays a fail-then-fix run back through the real loop, with the model
replies and build results read from a fixture. The bundled
[`fixtures/node-app-replay.json`](fixtures/node-app-replay.json) is an
**illustrative fixture**, written by hand from the Node.js failure in
[FAILURES.md](FAILURES.md), not a captured transcript; the replay says so when it
starts.

## Sample results

| Run | Model | Project | Outcome |
|---|---|---|---|
| Sep 2026 | `qwen2.5-coder:7b` | Node.js sample | The first build copied `node_modules` into the context. The build error went back to the model, and the retry produced a multi-stage build that ignores local modules ([FAILURES.md](FAILURES.md)). |
| Nov 2026 | `qwen2.5-coder:1.5b` | Go sample, `--network none` | Built on the first attempt (exit 0). The image did not start: it set `USER go`, which the Alpine base doesn't have (`docker run` exit 125). See Limits. |
| Nov 2026 | `qwen2.5-coder:1.5b` | Go sample, `--dry-run` | Wrote and printed a Dockerfile, built nothing (exit 0). |

The default `qwen2.5-coder:7b` has not been re-tested with the current version.

## How it works

1. **Inspect** the project: top-level files and the first dependency manifest found (`requirements.txt`, `pyproject.toml`, `package.json`, `go.mod`, `Cargo.toml`, `Gemfile`).
2. **Generate** a Dockerfile with fixed rules in the prompt: pinned base image, dependencies installed before the source is copied, non-root user where possible, explicit start command.
3. **Build** it with `docker build`.
4. **Correct**: on failure, the next prompt carries the previous Dockerfile and the last 40 lines of build output. Repeat up to `--attempts` times.

Each Dockerfile is printed before it is built. Before building, `check_dockerfile` refuses features that reach beyond a plain build (see Safety); a refused Dockerfile is not built, and the refusal reason goes back to the model as a failed attempt.

An existing `Dockerfile` in the project is backed up (`Dockerfile.bak-<timestamp>`, with `-1`, `-2`… added if that name is taken) before anything is written; backups are never overwritten and are left out of the prompt.

## Usage

```bash
ollama pull qwen2.5-coder:7b
python3 dockergen.py samples/flask-app
python3 dockergen.py path/to/app --model qwen2.5-coder:1.5b --attempts 5
python3 dockergen.py path/to/app --network none   # RUN steps get no network
python3 dockergen.py path/to/app --dry-run        # write and print one Dockerfile, build nothing
python3 dockergen.py path/to/app --smoke          # after the build, start the image locked down
python3 dockergen.py --replay fixtures/node-app-replay.json   # play back a fixture, no model or Docker
```

| Option | Default | Meaning |
|---|---|---|
| `--model` | `qwen2.5-coder:7b` | Ollama model name |
| `--url` | `http://localhost:11434/api/generate` | Ollama endpoint |
| `--attempts` | `3` | generate/build rounds before giving up |
| `--tag` | `dockergen-test` | image tag for test builds |
| `--network` | `default` | network for `RUN` steps during the build: `default` or `none` |
| `--dry-run` | off | write and print one Dockerfile, do not build it |
| `--llm-timeout`, `--build-timeout` | `300`, `900` s | per-call limits |
| `--smoke` | off | after a successful build, start the image locked down (see Safety); a failed start goes back to the model as a failed attempt |
| `--smoke-timeout` | `10` s | how long the smoke run may last; still running at the limit counts as started, and the container is removed |
| `--no-dockerignore` | off | don't write a `.dockerignore` when the project has none (see Safety) |
| `--replay FIXTURE` | off | play back a recorded or illustrative run from a fixture; no project, model or Docker needed |

| Exit code | Meaning |
|---|---|
| `0` | a Dockerfile was written and built (with `--smoke`: and the image started; with `--dry-run`: written and printed, not built; with `--replay`: the replayed run ended in a build) |
| `1` | every attempt failed to build, failed the smoke check or was refused by `check_dockerfile` (with `--dry-run`: the one Dockerfile would be refused); the last Dockerfile is left for inspection |
| `2` | usage or setup error: not a directory, `--attempts` below 1, Docker not on PATH or its daemon unreachable, Ollama unreachable or its reply malformed or empty, `Dockerfile` is a symlink, a new `.dockerignore` can't be written, replay fixture missing or malformed |

## Safety

- **The model's `RUN` steps execute.** `docker build` runs every `RUN` line the model writes, on your machine, inside the build container. Use dockergen on projects you trust and read the Dockerfile it prints before each build.
- **`--network none`** gives `RUN` steps no network, so they cannot download or send anything. Base images are still pulled. Builds that install dependencies at build time (`pip install`, `npm install`, `go mod download` with real modules) will fail under it.
- **`--dry-run`** writes and prints one Dockerfile and builds nothing, so you can review it first.
- **`--smoke` is off by default.** When you turn it on, the built image is started once with `docker run --rm --pull never --network none --read-only --cap-drop ALL --security-opt no-new-privileges --pids-limit 64 --memory 256m`, for at most `--smoke-timeout` seconds. It never mounts the Docker socket or any host path and publishes no ports. Passing means the container was still running at the time limit (then it is removed) or exited 0; any other exit, such as `docker run` exit 125 for a missing user, fails the attempt.
- **Refused features.** A Dockerfile is not built if it uses a `# syntax=` directive (custom BuildKit frontend), `--mount=`, `--network=` or `--security=` flags, or `ADD` from an `http(s)://` URL.
- **Symlinks.** A `Dockerfile` that is a symlink stops the run (exit 2) and the file is written with `O_NOFOLLOW`. A dependency manifest that is a symlink or resolves outside the project is skipped, so it never reaches the prompt.
- **`.dockerignore`.** If the project has none, dockergen writes a conservative one before the first build. It excludes `.env` files, keys, credential files and `.gguf`/`.safetensors` weights at any depth, plus `.git`, virtualenvs, `node_modules`, the Hugging Face cache and `*.bin` at the project root (the full list is `DOCKERIGNORE` in `dockergen.py`). An existing `.dockerignore` is never changed; dockergen only warns if it doesn't exclude `.env` or `.git`, and a symlinked one is left alone with a warning. `--no-dockerignore` skips this. It does not make secrets safe: build args, an `env_file` in your compose setup, and any secret file not on the list still reach the image or container. Check the image before you push it anywhere.
- **Remote `--url`.** The prompt (top-level file names, one dependency manifest, and on retries the previous Dockerfile and build output) goes to whatever `--url` points at. dockergen warns when the host is not `localhost`, `127.0.0.1` or `::1`.

No third-party Python packages are needed; the tool uses only the standard library.

## Samples

`samples/` holds three minimal "hello" services to try it on: Flask (`flask==3.0.3`), Express (`express 4.18.2`) and Go's `net/http` (Go 1.21).

## Tests

```bash
python3 -m venv .venv && . .venv/bin/activate
python3 -m pip install --require-hashes -r requirements-dev.txt
python3 -m pytest -q
```

The tests run offline: the model and `docker build` are replaced by fakes, so they check the loop itself (retry prompt contents, error truncation, backups that never overwrite, exit codes 0/1/2 from `main()`), reply parsing (fence variants, empty and malformed Ollama replies), the safety checks (each refused pattern, refused Dockerfiles never built, symlinks, `--dry-run`, the remote `--url` warning, the generated `.dockerignore` on every sample), the sample manifests, `--replay` (no model, Docker, subprocess or URL is touched) and the `--smoke` command (every lockdown flag is in the argv, no mounts or published ports). CI runs them on every push on Python 3.11 to 3.14, with read-only permissions, SHA-pinned actions and hash-checked test dependencies.

One end-to-end test needs a real Ollama model and Docker, so it is skipped by default and in CI:

```bash
python3 -m pytest -m integration                      # builds a copy of samples/go-app
DOCKERGEN_MODEL=qwen2.5-coder:1.5b DOCKERGEN_SAMPLE=flask-app python3 -m pytest -m integration
```

To keep a record, `scripts/retest.py` runs dockergen on a copy of one sample and appends a dated row (with the dockergen commit SHA, model, flags, exit code and outcome) to `results/retest-log.md`, creating the folder and file on its first run. Failed runs are recorded too. No retest log is committed to this repo yet.

```bash
python3 scripts/retest.py --model qwen2.5-coder:7b --sample go-app --network none --smoke
```

## Limits

- One project directory at a time; monorepos need a path per service.
- By default, success means the image built; dockergen does not run the image. Build-time `RUN` steps do execute (see Safety), but the app's start command is not tried, so a build that succeeds can still produce an image that does not start. `--smoke` adds a short, locked-down start; it shows the container came up, not that the app works.
- The prompt sees file names and one manifest, not the source code.
