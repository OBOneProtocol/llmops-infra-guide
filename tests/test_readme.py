"""Every repo path the README cites must exist, or be created by a named script."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
README = (ROOT / "README.md").read_text(encoding="utf-8")

# Paths the README mentions that are created at run time, mapped to the script that creates them.
CREATED_BY = {
    "results/retest-log.md": "scripts/retest.py",
}
# Code spans that look like paths but are not repo files.
NOT_PATHS = {"net/http"}  # Go's standard library package


def cited_paths():
    # `dir/file` style code spans, plus relative Markdown link and image targets.
    spans = re.findall(r"`([\w.-]+/[\w./-]*)`", README)
    links = re.findall(r"\]\(([^)#\s]+)\)", README) + re.findall(r'srcset="([^"]+)"|src="([^"]+)"', README)
    flat = [x for item in links for x in (item if isinstance(item, tuple) else (item,)) if x]
    return sorted({p for p in spans + flat if "://" not in p and p not in NOT_PATHS})


def test_readme_cites_some_paths():
    paths = cited_paths()
    assert "scripts/retest.py" in paths and "fixtures/node-app-replay.json" in paths


def test_every_cited_path_exists_or_is_created_by_a_script():
    missing = []
    for path in cited_paths():
        if (ROOT / path).exists():
            continue
        script = CREATED_BY.get(path)
        if script is None:
            missing.append(path)
            continue
        source = (ROOT / script).read_text(encoding="utf-8")
        assert all(part in source for part in Path(path).parts), f"{script} does not create {path}"
    assert not missing, f"README cites paths that do not exist: {missing}"
