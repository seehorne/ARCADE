"""Versioned code exchange between isolated agent worktrees: ``publish`` and ``pull``.

Neither baseline has this. In ``isolated`` mode no change ever crosses worktrees, and in ``shared`` mode
every write is visible at once, without versions. ARCADE sits in between, and the record of who pulled
which version is exactly the dependency input that the rollback planner needs.

* ``publish`` snapshots the producer's worktree into an immutable commit, version ``<agent>@v<n>``.
* ``pull`` three-way merges the producer's latest *unblocked* version into the consumer's worktree
  with ``git merge-tree``, which leaves HEAD and the index alone. Conflicts stay in the files as
  ``<<<<<<<`` markers and are reported back, so the agent resolves them as real work. On TinyDB, B and C
  both add methods at the same place in ``table.py``, so D gets a real conflict.

The merge base is the consumer's previous active pull of the same producer, or the shared base commit.
With that base, a re-pull applies only the producer's new changes. Changes that both sides already
contain (for example A's ``flatten``, which reaches D through both B and C) merge cleanly.

Callers must serialize calls, because the controller holds one lock around every exchange operation.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from .checkpoint import git, git_run, snapshot_commit, write_tree
from .events import AgentId, Publish, Pull, VersionId
from .log import EventLog


@dataclass(frozen=True)
class PullResult:
    pull: Pull
    conflicts: tuple[str, ...]  # files left with conflict markers
    changed: tuple[str, ...]  # files the pull changed in the consumer's worktree


class GitExchange:
    def __init__(self, log: EventLog, repo: Path, base_commit: str, store_dir: Path,
                 namespace: str = "refs/arcade/pub") -> None:
        self.log = log
        self.repo = Path(repo)
        self.base = git(self.repo, "rev-parse", f"{base_commit}^{{commit}}")
        self.store_dir = Path(store_dir)
        self.store_dir.mkdir(parents=True, exist_ok=True)
        self.namespace = namespace
        self.commits: dict[VersionId, str] = {}
        self._counter: dict[AgentId, int] = defaultdict(int)  # never decreases, so version ids stay unique

    def publish(self, agent: AgentId, worktree: Path) -> Publish:
        self._counter[agent] += 1
        vid = f"{agent}@v{self._counter[agent]}"
        commit = snapshot_commit(worktree, self.store_dir / f"index-pub-{agent}", f"arcade publish {vid}")
        git(self.repo, "update-ref", f"{self.namespace}/{agent}/v{self._counter[agent]}", commit)
        self.commits[vid] = commit
        paths = git(self.repo, "diff", "--name-only", self.base, commit).splitlines()
        return self.log.record_publish(agent, vid, paths)

    def available(self, producer: AgentId) -> Publish | None:
        return self.log.latest_unblocked_version(producer)

    def pull(self, agent: AgentId, producer: AgentId, worktree: Path) -> PullResult | None:
        """Merge the producer's latest unblocked version into ``worktree``; ``None`` if there is none."""
        pub = self.available(producer)
        if pub is None:
            return None
        changed, conflicts = self.merge_into(worktree, self._merge_base(agent, producer), self.commits[pub.version],
                                             f"index-pull-{agent}")
        return PullResult(self.log.record_pull(agent, pub.version, producer), conflicts, changed)

    def merge_into(self, worktree: Path, base: str, theirs: str, index: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Three-way merge ``theirs`` into the worktree's files against ``base``. Returns (changed, conflicts).

        Conflicts stay in the files as markers. HEAD and the index are not touched.
        """
        ours = snapshot_commit(worktree, self.store_dir / index, "arcade pre-merge")
        res = git_run(self.repo, "merge-tree", "--write-tree", "--name-only", "--no-messages",
                      f"--merge-base={base}", ours, theirs)
        if res.returncode not in (0, 1):  # 1 means "merged, with conflicts"
            raise RuntimeError(f"git merge-tree failed: {res.stderr.strip()}")
        tree, *rest = res.stdout.splitlines()
        conflicts = tuple(line for line in rest if line.strip())
        changed = tuple(git(self.repo, "diff", "--name-only", ours, tree).splitlines())
        write_tree(worktree, tree)
        return changed, conflicts

    def publish_commit(self, agent: AgentId, commit: str) -> Publish:
        """Record ``commit`` as ``agent``'s next version (a change made outside the agent's worktree)."""
        self._counter[agent] += 1
        vid = f"{agent}@v{self._counter[agent]}"
        git(self.repo, "update-ref", f"{self.namespace}/{agent}/v{self._counter[agent]}", commit)
        self.commits[vid] = commit
        paths = git(self.repo, "diff", "--name-only", self.base, commit).splitlines()
        return self.log.record_publish(agent, vid, paths)

    def _merge(self, ours: str, theirs: str, base: str) -> tuple[str, list[str]]:
        res = git_run(self.repo, "merge-tree", "--write-tree", "--name-only", "--no-messages",
                      f"--merge-base={base}", ours, theirs)
        if res.returncode not in (0, 1):
            raise RuntimeError(f"git merge-tree failed: {res.stderr.strip()}")
        tree, *rest = res.stdout.splitlines()
        commit = git(self.repo, "commit-tree", tree, "-p", self.base, "-m", "arcade integrate")
        return commit, [line for line in rest if line.strip()]

    def materialize(self, versions: list[VersionId], worktree: Path) -> tuple[str, ...]:
        """Write the merge of ``versions`` into ``worktree`` (each merged against the base; logs no pull)."""
        commit, conflicts = self.base, []
        for v in versions:
            commit, found = self._merge(commit, self.commits[v], self.base)
            conflicts += found
        write_tree(worktree, commit)
        return tuple(conflicts)

    def integrate(self, order: list[AgentId], sinks: list[AgentId], worktree: Path) -> dict:
        """The final product: every agent's latest unblocked work, merged.

        It starts from the sink tasks' latest versions. Then every upstream agent's latest version is merged
        in, relative to the version of that agent the result already contains (or the base). The effect is a
        last ``arcade-pull`` of every producer. A producer's fix therefore reaches the final product even if its
        consumers were never rolled back. That is fair to strategies that skip rollback: they fail only when a
        consumer's *own* work is wrong.
        """
        commit, info = self.integrate_commit(order, sinks, skip="refresh")
        write_tree(worktree, commit)
        return info

    def integrate_commit(self, order: list[AgentId], sinks: list[AgentId],
                         latest: dict[AgentId, VersionId] | None = None,
                         skip: str = "none") -> tuple[str, dict]:
        """:meth:`integrate` without a worktree. ``latest`` picks each agent's version (default: latest unblocked).

        ``skip`` leaves a version that does not merge cleanly out, instead of leaving conflict markers, and lists
        it under ``skipped``: ``"refresh"`` for the final pulls of producers, ``"all"`` for sink versions too.
        Nobody is left to resolve a conflict in a final pull, so the final integration uses ``"refresh"``: a
        producer's later version that conflicts with what its consumers built is reported, not merged half-way.
        The integration point of fault injection uses ``"all"`` (before D publishes, B's and C's ``table.py``
        changes conflict, and resolving them is D's task).
        """
        if skip not in ("none", "refresh", "all"):
            raise ValueError(f"skip must be none, refresh or all, not {skip!r}")
        if latest is None:
            latest = {a: p.version for a in order if (p := self.log.latest_unblocked_version(a)) is not None}
        conflicts: list[str] = []
        skipped: list[VersionId] = []

        def merge(commit: str, version: VersionId, base: str, refresh: bool) -> str:
            merged, found = self._merge(commit, self.commits[version], base)
            if found and (skip == "all" or (skip == "refresh" and refresh)):
                skipped.append(version)
                return commit
            conflicts.extend(found)
            return merged

        commit, start = self.base, []
        for v in (latest[s] for s in sinks if s in latest):
            commit = merge(commit, v, self.base, refresh=False)
            if v not in skipped:
                start.append(v)
        contained: dict[AgentId, Publish] = {}
        pubs = {p.version: p for p in self.log.events if isinstance(p, Publish)}
        for v in start:
            for dep in self.upstream_closure(v):
                p = pubs[dep]
                if p.agent not in contained or p.seq > contained[p.agent].seq:
                    contained[p.agent] = p
        refreshed = []
        for a in order:
            if a in sinks or a not in latest:
                continue
            have = contained.get(a)
            if have is not None and have.version == latest[a]:
                continue
            base = self.commits[have.version] if have is not None else self.base
            commit = merge(commit, latest[a], base, refresh=True)
            if latest[a] not in skipped:
                refreshed.append({"agent": a, "from": have.version if have else None, "to": latest[a]})
        info = {"policy": "sink versions, then every producer's latest version as a final pull"
                          + ("" if skip == "none" else f" (skipping {skip} versions that conflict)"),
                "versions": start, "refreshed": refreshed, "conflicts": sorted(set(conflicts))}
        if skip != "none":
            info["skipped"] = skipped
        return commit, info

    def to_state(self) -> dict:
        return {"commits": dict(self.commits), "counter": dict(self._counter)}

    def load_state(self, state: dict) -> None:
        self.commits = dict(state["commits"])
        self._counter = defaultdict(int, state["counter"])

    def _merge_base(self, agent: AgentId, producer: AgentId) -> str:
        previous = [p for p in self.log.pulls(agent) if p.producer == producer]
        return self.commits[max(previous, key=lambda p: p.seq).version] if previous else self.base

    def dependencies_of(self, version: VersionId) -> dict[AgentId, VersionId]:
        """The versions the producer had pulled (latest per producer) when it published ``version``."""
        pub = next(p for p in self.log.events if isinstance(p, Publish) and p.version == version)
        deps: dict[AgentId, VersionId] = {}
        for e in sorted(self.log.active(), key=lambda e: e.seq):
            if isinstance(e, Pull) and e.agent == pub.agent and e.seq < pub.seq:
                deps[e.producer] = e.version
        return deps

    def upstream_closure(self, version: VersionId) -> list[VersionId]:
        """Every version ``version`` was built on, transitively, upstream first (``version`` last)."""
        order: list[VersionId] = []

        def visit(v: VersionId) -> None:
            for dep in self.dependencies_of(v).values():
                if dep not in order:
                    visit(dep)
            if v not in order:
                order.append(v)

        visit(version)
        return order
