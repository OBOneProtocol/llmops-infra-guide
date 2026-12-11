# Security

## Reporting a security problem

Please report security problems privately, not in a public issue. Open the
**Security** tab of this repository and use the private reporting button there. That
sends the report to me through GitHub's private reporting.

Include what you ran (the command and any flags), the Dockerfile or project
that triggered it, what you expected, and what happened. A minimal project that
reproduces it helps most.

## What counts

In scope, for example:

- A Dockerfile that gets past `check_dockerfile` while using a refused feature
  (a `# syntax=` directive, `--mount=`, `--network=` or `--security=` flags, or
  `ADD` from a URL).
- A way around the symlink handling for `Dockerfile` or the dependency manifest.
- A `--smoke` run that gets network access, a host mount, published ports or
  extra privileges.
- Project contents reaching a remote `--url` without the warning.
- dockergen changing an existing `.dockerignore`, or following a symlink when it
  writes one.

Out of scope, because the README documents them as how the tool works:

- `RUN` steps executing during `docker build`, with network access unless you
  pass `--network none`.
- A model writing a Dockerfile that builds but is a poor or unsafe image.
- Files reaching the image because neither your `.dockerignore` nor the one
  dockergen writes excludes them, and secrets passed through build args or an
  `env_file`. The generated `.dockerignore` narrows the build context; it does
  not make secrets safe.

Problems in Docker, Ollama or a model belong with those projects.

## Supported versions

There are no releases yet. Fixes land on `main`.
