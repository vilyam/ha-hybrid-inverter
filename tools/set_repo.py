"""Put the GitHub repository (OWNER/REPO) everywhere the project spells it, or check that every spelling agrees.

Usage: python tools/set_repo.py OWNER/REPO              replace the current repository by OWNER/REPO
       python tools/set_repo.py --check [OWNER/REPO]    exit 1 when a reference names another repository

The current repository is the one in the manifest's documentation URL. The managed files are the manifest
(documentation, issue_tracker, codeowners), REPOSITORY in const.py, and the repository links and badges of the
README pair and the CHANGELOG: github.com links, the same links URL-encoded inside My Home Assistant links, and the
owner=…&repository=… query of the Marketplace link. Nothing else is read or written, and a GitHub link in these
files names this repository only (third-party sources are cited in NOTICE). A replacement first checks that every
reference agrees with the manifest and writes nothing otherwise, so a second run changes nothing.
Exit 0: done or consistent; 1: a reference disagrees or is missing; 2: a malformed OWNER/REPO.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Iterator
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = "custom_components/hybrid_inverter/manifest.json"
CONSTANTS = "custom_components/hybrid_inverter/const.py"
MANAGED = (MANIFEST, CONSTANTS, "README.md", "README.uk.md", "CHANGELOG.md")
OWNER = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?")
REPO = re.compile(r"[A-Za-z0-9._-]{1,100}")
# a name runs as far as its characters do (a reference must not run on into a full stop)
_OWNER, _REPO = r"(?P<owner>[A-Za-z0-9-]+)", r"(?P<repo>[A-Za-z0-9._-]+)"
# every spelling of a repository reference; each names the owner and the repository
FORMS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("link", re.compile(rf"github\.com/{_OWNER}/{_REPO}", re.IGNORECASE)),
    ("encoded link", re.compile(rf"github\.com%2F{_OWNER}%2F{_REPO}", re.IGNORECASE)),
    ("query", re.compile(rf"owner={_OWNER}&(?:amp;)?repository={_REPO}")),
    ("constant", re.compile(rf'^REPOSITORY = "{_OWNER}/{_REPO}"$', re.MULTILINE)),
)

type Repository = tuple[str, str]


def parse_repository(text: str) -> Repository:
    """`owner/repository` as a pair; ValueError for anything GitHub would not take as one (a URL, a path…)."""
    owner, slash, repo = text.partition("/")
    if not (slash and OWNER.fullmatch(owner) and REPO.fullmatch(repo) and repo not in (".", "..")):
        raise ValueError(f"not an OWNER/REPO pair: {text!r}")
    return owner, repo


def references(text: str) -> Iterator[tuple[int, str, Repository]]:
    """(line, form, repository) of every repository reference in a text."""
    for form, pattern in FORMS:
        for match in pattern.finditer(text):
            yield text.count("\n", 0, match.start()) + 1, form, (match["owner"], match["repo"])


def current(root: Path) -> Repository:
    """The repository of the manifest's documentation URL."""
    documentation = json.loads((root / MANIFEST).read_text(encoding="utf-8")).get("documentation", "")
    found = [repository for _, form, repository in references(str(documentation)) if form == "link"]
    if not found:
        raise ValueError(f"{MANIFEST}: the documentation URL names no GitHub repository")
    return found[0]


def _manifest_problems(text: str, expected: Repository) -> list[str]:
    owner, repo = expected
    wanted = {"documentation": f"https://github.com/{owner}/{repo}",
              "issue_tracker": f"https://github.com/{owner}/{repo}/issues", "codeowners": [f"@{owner}"]}
    manifest = json.loads(text)
    return [f"{MANIFEST}: {key} is {manifest.get(key)!r}, expected {value!r}"
            for key, value in wanted.items() if manifest.get(key) != value]


def problems(root: Path, expected: Repository) -> list[str]:
    """Every reference of the managed files that names another repository, and every required one missing."""
    found: list[str] = []
    for name in MANAGED:
        if not (root / name).is_file():
            found.append(f"{name}: missing")
            continue
        text = (root / name).read_text(encoding="utf-8")
        found += [f"{name}:{line}: the {form} names {'/'.join(repository)}, not {'/'.join(expected)}"
                  for line, form, repository in references(text) if repository != expected]
        if name == MANIFEST:
            found += _manifest_problems(text, expected)
        if name == CONSTANTS and not any(form == "constant" for _, form, _ in references(text)):
            found.append(f"{name}: no REPOSITORY constant")
    return found


def substitute(text: str, old: Repository, new: Repository) -> str:
    """The text with every reference to `old` naming `new` instead, and a codeowner `@old` as `@new`."""
    def swap(match: re.Match[str]) -> str:
        if (match["owner"], match["repo"]) != old:
            return match[0]
        start, end = match.start(), match.end()
        return (match.string[start:match.start("owner")] + new[0]
                + match.string[match.end("owner"):match.start("repo")] + new[1] + match.string[match.end("repo"):end])

    for _, pattern in FORMS:
        text = pattern.sub(swap, text)
    return text.replace(f'"@{old[0]}"', f'"@{new[0]}"')


def main(argv: list[str] | None = None) -> int:
    """Replace or check the repository; return the exit code."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("repository", nargs="?", help="OWNER/REPO (with --check: the expected one)")
    parser.add_argument("--check", action="store_true", help="only report references to another repository")
    args = parser.parse_args(argv)
    if args.repository is None and not args.check:
        parser.error("name the repository as OWNER/REPO")
    try:
        wanted = None if args.repository is None else parse_repository(args.repository)
    except ValueError as err:
        print(err, file=sys.stderr)
        return 2
    try:
        present = current(ROOT)
        found = problems(ROOT, wanted if args.check and wanted is not None else present)
    except (OSError, ValueError) as err:
        print(err, file=sys.stderr)
        return 1
    for problem in found:
        print(problem)
    if found:
        print("run: python tools/set_repo.py OWNER/REPO" if args.check else "nothing written")
        return 1
    if wanted is None or args.check:
        print(f"repository references: every one names {'/'.join(wanted or present)}")
        return 0
    changed = []
    for name in MANAGED:
        text = (ROOT / name).read_text(encoding="utf-8")
        if (new_text := substitute(text, present, wanted)) != text:
            (ROOT / name).write_text(new_text, encoding="utf-8")
            changed.append(name)
    print(f"repository {'/'.join(wanted)}: {len(changed)} files changed{': ' if changed else ''}{', '.join(changed)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
