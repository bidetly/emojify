"""Version and git commit of the running bot.

The commit is resolved at image build time (see Dockerfile) by reading the
repo's .git directory directly, so no git binary is needed. It can also be
forced with the EMOJIFY_GIT_SHA environment variable or the GIT_SHA build arg.
Arcane's git sync doesn't keep .git, so when there is none the build asks
GitHub for the newest commit on main (what Arcane just pulled).
Run as a script (`python version.py <repo-dir>`) it prints the commit hash.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.request
from pathlib import Path

SHA_FILE = Path(__file__).with_name("GIT_SHA")


def read_git_sha(repo: Path) -> str | None:
    """Resolve HEAD from a .git directory without calling git."""
    git = repo / ".git"
    try:
        head = (git / "HEAD").read_text().strip()
    except OSError:
        return None
    if not head.startswith("ref: "):
        return head or None  # detached HEAD
    ref = head[5:]
    try:
        return (git / ref).read_text().strip()
    except OSError:
        pass
    try:  # refs may only exist in packed-refs
        for line in (git / "packed-refs").read_text().splitlines():
            if line.endswith(" " + ref):
                return line.split()[0]
    except OSError:
        pass
    return None


GITHUB_REPO = "bidetly/emojify"
GITHUB_BRANCH = "main"


def github_sha(repo: str = GITHUB_REPO, branch: str = GITHUB_BRANCH) -> str | None:
    """Newest commit on the branch, from GitHub's public API. Best effort."""
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/commits/{branch}",
        headers={"Accept": "application/vnd.github+json", "User-Agent": "emojify-build"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.load(r).get("sha") or None
    except Exception:
        return None


def git_sha() -> str:
    sha = os.environ.get("EMOJIFY_GIT_SHA")
    if not sha:
        try:
            sha = SHA_FILE.read_text().strip()
        except OSError:
            sha = read_git_sha(Path(__file__).resolve().parent.parent)
    return (sha or "unknown")[:12]


if __name__ == "__main__":
    print(read_git_sha(Path(sys.argv[1] if len(sys.argv) > 1 else ".")) or github_sha() or "")
