"""Fault and crash injection that works in every mode (isolated, shared, arcade) and with real models.

Semantic faults are *mutations* of a producer's source, applied once:

* ``drop_separator``: ``flatten`` joins nested keys without ``sep`` (``'addresscity'``). Every task that
  reads dotted fields breaks: A, B, C and D's hidden tests, and any golden snapshot taken meanwhile.
* ``drop_empty_mappings``: ``flatten`` drops empty nested mappings instead of keeping them as leaves.
  Only A's own hidden test notices. Consumers' work is unaffected, which makes it the over-rollback case.

A mutation first tries to edit the function precisely. If the code looks different (a real model wrote
it), it falls back to wrapping ``flatten`` with the same wrong behaviour.

:class:`FaultInjector` fires either right before the producer's n-th ``arcade-publish`` (arcade mode) or
at a step boundary once the target function exists (any mode, through ``step_hooks``).
:class:`CrashInjector` raises an exception at a step boundary, like an API failure, or kills the whole
process (``os._exit``), like a machine or OOM crash.

Both persist a "fired" flag in ``state_file``. A rollback replay or a resumed process therefore never
injects the same fault twice.
"""

from __future__ import annotations

import ast
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

TARGET = "tinydb/utils.py"


def _function_span(src: str, name: str) -> tuple[int, int] | None:
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return None
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node.lineno - 1, node.end_lineno
    return None


def _edit_function(src: str, name: str, edits: list[tuple[str, str]]) -> str | None:
    span = _function_span(src, name)
    if span is None:
        return None
    lines = src.splitlines(keepends=True)
    body = "".join(lines[span[0]:span[1]])
    for pattern, repl in edits:
        new_body, n = re.subn(pattern, repl, body)
        if n:
            return "".join(lines[:span[0]]) + new_body + "".join(lines[span[1]:])
    return None


_WRAPPER = '''

_arcade_original_flatten = flatten


def flatten(doc, sep='.'):
    return {body}
'''


def drop_separator(src: str) -> str | None:
    if _function_span(src, "flatten") is None:
        return None
    return _edit_function(src, "flatten", [
        (r"\{sep\}", ""),  # f'{prefix}{sep}{k}'
        (r"\bsep\.join\(", "''.join("),
        (r"\+\s*sep\s*\+", "+"),
    ]) or src + _WRAPPER.format(body="{k.replace(sep, ''): v for k, v in _arcade_original_flatten(doc, sep).items()}")


def drop_empty_mappings(src: str) -> str | None:
    if _function_span(src, "flatten") is None:
        return None
    return _edit_function(src, "flatten", [
        (r"(isinstance\(\s*(\w+)\s*,\s*[\w.]*Mapping\s*\))\s+and\s+\2\b", r"\1"),
    ]) or src + _WRAPPER.format(body="{k: v for k, v in _arcade_original_flatten(doc, sep).items() if v != {}}")


MUTATIONS = {"drop_separator": drop_separator, "drop_empty_mappings": drop_empty_mappings}


@dataclass
class _Persisted:
    state_file: Path | None = None
    fired: bool = False
    record: dict = field(default_factory=dict)

    def _load(self) -> None:
        if self.state_file is not None and Path(self.state_file).is_file():
            data = json.loads(Path(self.state_file).read_text())
            self.fired, self.record = bool(data.get("fired")), dict(data.get("record", {}))

    def _save(self) -> None:
        if self.state_file is not None:
            Path(self.state_file).parent.mkdir(parents=True, exist_ok=True)
            Path(self.state_file).write_text(json.dumps({"fired": self.fired, "record": self.record}, indent=1))


@dataclass
class FaultInjector(_Persisted):
    agent: str = "A"
    mutation: str = "drop_separator"
    path: str = TARGET
    at_publish: int | None = None  # arcade: right before the agent's n-th publish
    after_steps: int | None = None  # any mode: this many step boundaries after the function first exists

    def __post_init__(self) -> None:
        if self.mutation not in MUTATIONS:
            raise ValueError(f"unknown mutation {self.mutation!r}; choose from {sorted(MUTATIONS)}")
        self._load()
        self._seen = 0

    def _fire(self, worktree: Path, trigger: str) -> bool:
        target = Path(worktree) / self.path
        if self.fired or not target.is_file():
            return False
        src = target.read_text()
        new = MUTATIONS[self.mutation](src)
        if new is None or new == src:
            return False
        target.write_text(new)
        self.fired = True
        self.record = {"agent": self.agent, "mutation": self.mutation, "trigger": trigger,
                       "wrapped": "_arcade_original_flatten" in new}
        self._save()
        return True

    def before_publish(self, agent_id: str, n: int, worktree: Path) -> bool:
        """Controller publish hook: ``n`` is the agent's 1-based publish count."""
        if agent_id == self.agent and self.at_publish == n:
            return self._fire(worktree, f"publish {n}")
        return False

    def step_hook(self, worktree: Path):
        """A ``step_hooks`` entry for the producer's agent, for modes without publishes."""
        def hook(agent, step: int) -> None:
            if self.fired or self.after_steps is None:
                return
            target = Path(worktree) / self.path
            if target.is_file() and _function_span(target.read_text(), "flatten") is not None:
                if self._seen >= self.after_steps:
                    self._fire(worktree, f"step {step}")
                self._seen += 1
        return hook


@dataclass
class CrashInjector(_Persisted):
    agent: str = "B"
    at_step: int = 1
    kind: str = "exception"  # "exception" (recoverable in-process) or "kill" (the whole process dies)

    def __post_init__(self) -> None:
        if self.kind not in ("exception", "kill"):
            raise ValueError(f"unknown crash kind {self.kind!r}")
        self._load()

    def hook(self, agent, step: int) -> None:
        if self.fired or step != self.at_step:
            return
        self.fired = True
        self.record = {"agent": self.agent, "step": step, "kind": self.kind}
        self._save()
        if self.kind == "kill":
            os._exit(137)  # no cleanup, no finally blocks: like a machine crash
        raise RuntimeError(f"injected crash of agent {self.agent} at step {step}")
