"""Version and git commit of the running bot.

The commit is resolved at image build time (see Dockerfile) by reading the
repo's .git directory directly, so no git binary is needed. It can also be
forced with the EMOJIFY_GIT_SHA environment variable or the GIT_SHA build arg.
Run as a script (`python version.py <repo-dir>`) it prints the commit hash.
"""

from __future__ import annotations

import os
import sys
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


def git_sha() -> str:
    sha = os.environ.get("EMOJIFY_GIT_SHA")
    if not sha:
        try:
            sha = SHA_FILE.read_text().strip()
        except OSError:
            sha = read_git_sha(Path(__file__).resolve().parent.parent)
    return (sha or "unknown")[:12]


if __name__ == "__main__":
    print(read_git_sha(Path(sys.argv[1] if len(sys.argv) > 1 else ".")) or "")
