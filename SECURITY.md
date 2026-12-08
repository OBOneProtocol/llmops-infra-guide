# Security

## Reporting a vulnerability

Please report security problems privately, not in a public issue. Open the
**Security** tab of this repository and click **Report a vulnerability**. That
sends the report to me through GitHub's private vulnerability reporting.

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

Out of scope, because the README documents them as how the tool works:

- `RUN` steps executing during `docker build`, with network access unless you
  pass `--network none`.
- A model writing a Dockerfile that builds but is a poor or unsafe image.
- `COPY . .` including files that no `.dockerignore` excludes.

Problems in Docker, Ollama or a model belong with those projects.

## Supported versions

There are no releases yet. Fixes land on `main`.
