"""Git-backed file checkpoints for agent worktrees.

Every agent workspace is a ``git worktree`` of the testbed, so all of them share one object store. A
checkpoint is a commit built from a private index file. The agent's HEAD, its real index and its files
are not touched. The commit is kept alive by a ref under ``namespace``, which is scoped to one run so
that runs never collide. Unchanged files are deduplicated for free because git objects are
content-addressed.

Conversation state is not stored here. mini-swe-agent's ``messages`` list is append-only, so a
checkpoint only records ``msg_index`` (see ``controller.py``).
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

_GIT_ENV = {
    "GIT_AUTHOR_NAME": "arcade", "GIT_AUTHOR_EMAIL": "arcade@localhost",
    "GIT_COMMITTER_NAME": "arcade", "GIT_COMMITTER_EMAIL": "arcade@localhost",
}


def git_run(cwd: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, env=os.environ | _GIT_ENV | (env or {}),
                          capture_output=True, text=True)


def git(cwd: Path, *args: str, env: dict[str, str] | None = None) -> str:
    res = git_run(cwd, *args, env=env)
    if res.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed in {cwd}: {res.stderr.strip()}")
    return res.stdout.strip()


def snapshot_commit(worktree: Path, index_file: Path, message: str) -> str:
    """Commit the worktree's current files (tracked and untracked, not ignored) without touching HEAD."""
    env = {"GIT_INDEX_FILE": str(Path(index_file).resolve())}  # keep it outside the gitdir
    git(worktree, "read-tree", "HEAD", env=env)
    git(worktree, "add", "-A", env=env)
    tree = git(worktree, "write-tree", env=env)
    return git(worktree, "commit-tree", tree, "-p", "HEAD", "-m", message)


def commit_with_file(repo: Path, base: str, path: str, source: Path, index_file: Path, message: str) -> str:
    """A child of ``base`` whose tree is ``base``'s with ``path`` replaced by the contents of ``source``."""
    env = {"GIT_INDEX_FILE": str(Path(index_file).resolve())}
    blob = git(repo, "hash-object", "-w", str(Path(source).resolve()))
    git(repo, "read-tree", f"{base}^{{tree}}", env=env)
    git(repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},{path}", env=env)
    tree = git(repo, "write-tree", env=env)
    return git(repo, "commit-tree", tree, "-p", base, "-m", message)


def write_tree(worktree: Path, treeish: str) -> None:
    """Make the worktree's files match ``treeish`` exactly. HEAD and the real index end up as they were."""
    git(worktree, "read-tree", "--reset", "-u", f"{treeish}^{{tree}}")
    git(worktree, "clean", "-fdq")
    git(worktree, "read-tree", "HEAD")


@dataclass
class GitCheckpointStore:
    """``store_dir`` holds the private index files and archives of discarded conversation suffixes."""

    store_dir: Path
    namespace: str = "refs/arcade/ckpt"
    snapshot_ms: list[float] = field(default_factory=list)
    restore_ms: list[float] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.store_dir = Path(self.store_dir)
        self.store_dir.mkdir(parents=True, exist_ok=True)

    def ref(self, agent: str, ckpt_id: str) -> str:
        return f"{self.namespace}/{agent}/{ckpt_id}"

    def snapshot(self, agent: str, worktree: Path, ckpt_id: str) -> str:
        """Snapshot ``worktree`` and return the commit sha (kept alive by a private ref)."""
        t0 = time.perf_counter()
        commit = snapshot_commit(worktree, self.store_dir / f"index-ckpt-{agent}", f"arcade ckpt {agent}/{ckpt_id}")
        git(worktree, "update-ref", self.ref(agent, ckpt_id), commit)
        self.snapshot_ms.append((time.perf_counter() - t0) * 1000)
        return commit

    def restore(self, worktree: Path, commit: str) -> None:
        t0 = time.perf_counter()
        write_tree(worktree, commit)
        self.restore_ms.append((time.perf_counter() - t0) * 1000)

    def archive_discarded(self, agent: str, ckpt_id: str, messages: list[dict]) -> Path:
        """Persist the conversation suffix a rollback throws away (for metrics and audit)."""
        folder = self.store_dir / "discarded"
        folder.mkdir(parents=True, exist_ok=True)
        n = sum(1 for _ in folder.glob(f"{agent}-*.json"))
        path = folder / f"{agent}-{n:03d}-to-{ckpt_id}.json"
        path.write_text(json.dumps(messages, indent=1, default=str))
        return path


def delete_refs(repo: Path, namespace: str) -> int:
    """Delete every ref under ``namespace`` (a run's checkpoints or versions). Returns how many."""
    refs = git(repo, "for-each-ref", "--format=%(refname)", namespace).splitlines()
    for ref in refs:
        git(repo, "update-ref", "-d", ref)
    return len(refs)
