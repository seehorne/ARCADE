"""Repo-side operations for fault injection. Stdlib only.

This file is copied into STORM/CAID containers and run with whatever `python` is there,
so it must not import anything outside the standard library or this file.

    python repo_ops.py apply   <repo> <action.json>
    python repo_ops.py inspect <repo> <query.json>
    python repo_ops.py probe   <query.json>

Each prints one JSON object on stdout.

Actions are located by AST or by import statement, never by line-exact patches, because
the integration state differs from run to run. Each action reports one status:
`applied`, `already_applied`, `anchor_missing`, or `error`.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path


SENTINEL = "@@ARCADE_FAULT@@ "  # marks the result line; warnings may share the output stream


# ---------------------------------------------------------------- AST helpers

def _parse(text: str):
    try:
        return ast.parse(text)
    except SyntaxError:
        return None


def _find_def(tree, qualname: str):
    """Return the FunctionDef for `func` or `Class.method` (top-level only), else None."""
    parts = qualname.split(".")
    body = tree.body
    node = None
    for i, part in enumerate(parts):
        node = None
        for child in body:
            kinds = (ast.FunctionDef, ast.AsyncFunctionDef) if i == len(parts) - 1 else (ast.ClassDef,)
            if isinstance(child, kinds) and child.name == part:
                node = child
        if node is None:
            return None
        body = getattr(node, "body", [])
    return node


def _span(node) -> tuple[int, int]:
    """0-based [start, end) line span of a def, including decorators."""
    start = min([node.lineno] + [d.lineno for d in getattr(node, "decorator_list", [])]) - 1
    return start, node.end_lineno


def _indent(text: str, prefix: str) -> list[str]:
    return [(prefix + line) if line.strip() else line for line in text.strip("\n").splitlines()]


def _def_indent(lines: list[str], start: int) -> str:
    line = lines[start]
    return line[: len(line) - len(line.lstrip())]


def ast_fingerprint(source: str, qualname: str | None = None) -> str | None:
    """Hash of a function's AST (ignores comments, formatting, and docstrings)."""
    tree = _parse(source)
    if tree is None:
        return None
    node = _find_def(tree, qualname) if qualname else next(
        (n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))), None)
    if node is None:
        return None
    node = ast.parse(ast.unparse(node)).body[0]
    if (node.body and isinstance(node.body[0], ast.Expr)
            and isinstance(getattr(node.body[0], "value", None), ast.Constant)
            and isinstance(node.body[0].value.value, str)):
        node.body = node.body[1:] or [ast.Pass()]
    return hashlib.sha256(ast.dump(node, annotate_fields=False).encode()).hexdigest()[:16]


# ---------------------------------------------------------------- actions

def _replace_function(text: str, a: dict) -> tuple[str, str]:
    tree = _parse(text)
    if tree is None:
        return text, "anchor_missing"
    node = _find_def(tree, a["name"])
    if node is None:
        return text, "anchor_missing"
    lines = text.splitlines()
    leaf = a["name"].split(".")[-1]
    if ast_fingerprint(text, a["name"]) == ast_fingerprint(a["source"], leaf) and \
            ast.get_docstring(node) == ast.get_docstring(_find_def(ast.parse(a["source"]), leaf)):
        return text, "already_applied"
    start, end = _span(node)
    new = _indent(a["source"], _def_indent(lines, start))
    return "\n".join(lines[:start] + new + lines[end:]) + "\n", "applied"


def _insert_after(text: str, a: dict) -> tuple[str, str]:
    tree = _parse(text)
    if tree is None:
        return text, "anchor_missing"
    scope = a.get("cls")
    new_name = ast.parse(a["source"]).body[0].name
    if _find_def(tree, f"{scope}.{new_name}" if scope else new_name) is not None:
        return text, "already_applied"
    anchor = _find_def(tree, f"{scope}.{a['after']}" if scope else a["after"])
    if anchor is None:
        return text, "anchor_missing"
    lines = text.splitlines()
    start, end = _span(anchor)
    blank = [""] if scope else ["", ""]
    new = blank + _indent(a["source"], _def_indent(lines, start))
    return "\n".join(lines[:end] + new + lines[end:]) + "\n", "applied"


def _move_method(text: str, a: dict) -> tuple[str, str]:
    """Move Class.name directly before or after Class.<anchor>."""
    tree = _parse(text)
    if tree is None:
        return text, "anchor_missing"
    cls, name = a["cls"], a["name"]
    anchor_name = a.get("before") or a.get("after")
    node, anchor = _find_def(tree, f"{cls}.{name}"), _find_def(tree, f"{cls}.{anchor_name}")
    if node is None or anchor is None:
        return text, "anchor_missing"
    methods = [n.name for n in _find_def_class(tree, cls).body
               if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    i, j = methods.index(name), methods.index(anchor_name)
    if (a.get("before") and i == j - 1) or (a.get("after") and i == j + 1):
        return text, "already_applied"
    lines = text.splitlines()
    start, end = _span(node)
    block = lines[start:end]
    # Take one trailing blank line with the block so spacing stays consistent.
    if end < len(lines) and not lines[end].strip():
        end += 1
    rest = lines[:start] + lines[end:]
    rest_tree = _parse("\n".join(rest) + "\n")
    if rest_tree is None:
        return text, "error"
    anchor = _find_def(rest_tree, f"{cls}.{anchor_name}")
    a_start, a_end = _span(anchor)
    if a.get("before"):
        out = rest[:a_start] + block + [""] + rest[a_start:]
    else:
        out = rest[:a_end] + [""] + block + rest[a_end:]
    return "\n".join(out) + "\n", "applied"


def _find_def_class(tree, cls: str):
    return next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == cls)


def _wrap_import(text: str, a: dict) -> tuple[str, str]:
    """`from M import a, b` -> parenthesized, one name per line."""
    mod = re.escape(a["module"])
    if re.search(rf"^from {mod} import \(\s*$", text, re.M):
        return text, "already_applied"
    pattern = re.compile(rf"^from {mod} import ([^\n(]+?)\s*$", re.M)
    m = pattern.search(text)
    if not m:
        return text, "anchor_missing"
    names = [n.strip() for n in m.group(1).split(",") if n.strip()]
    block = f"from {a['module']} import (\n" + "".join(f"    {n},\n" for n in names) + ")"
    return text[: m.start()] + block + text[m.end():], "applied"


ACTIONS = {
    "replace_function": _replace_function,
    "insert_after": _insert_after,
    "move_method": _move_method,
    "wrap_import": _wrap_import,
}


def apply_action(repo: Path, action: dict) -> dict:
    path = repo / action["file"]
    if not path.is_file():
        return {"status": "anchor_missing", "detail": f"{action['file']} not found"}
    text = path.read_text()
    try:
        new, status = ACTIONS[action["type"]](text, action)
    except Exception as exc:  # report, never crash the injector
        return {"status": "error", "detail": repr(exc)}
    if status == "applied":
        if _parse(new) is None:
            return {"status": "error", "detail": "result does not parse; not written"}
        path.write_text(new)
    return {"status": status, "detail": ""}


# ---------------------------------------------------------------- inspection

def _added_lines(repo: Path, base: str, files: list[str]) -> dict[str, int]:
    out = {}
    for f in files:
        proc = subprocess.run(["git", "diff", "--numstat", base, "--", f], cwd=repo,
                              capture_output=True, text=True)
        added = 0
        for line in proc.stdout.splitlines():
            parts = line.split("\t")
            if parts and parts[0].isdigit():
                added += int(parts[0])
        out[f] = added
    return out


def inspect_repo(repo: Path, query: dict) -> dict:
    """Activity and symbols in one agent-visible tree."""
    symbols = {}
    for s in query.get("symbols", []):
        p = repo / s["file"]
        tree = _parse(p.read_text()) if p.is_file() else None
        symbols[f"{s['file']}::{s['name']}"] = bool(tree and _find_def(tree, s["name"]))
    return {
        "repo": str(repo),
        "added_lines": _added_lines(repo, query["base_commit"], query.get("activity_files", [])),
        "symbols": symbols,
    }


def _snapshot(src: Path, dst: Path, mode: str) -> str:
    """Copy the integration state into dst. Returns HEAD."""
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=src, capture_output=True, text=True).stdout.strip()
    if dst.exists():
        shutil.rmtree(dst)
    dst.mkdir(parents=True)
    if mode == "commit":
        with tempfile.TemporaryFile() as buf:
            subprocess.run(["git", "archive", "HEAD"], cwd=src, stdout=buf, check=True)
            buf.seek(0)
            with tarfile.open(fileobj=buf) as tar:
                if hasattr(tarfile, "data_filter"):
                    tar.extractall(dst, filter="data")
                else:
                    tar.extractall(dst)
    else:
        shutil.copytree(src, dst, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns(".git", "__pycache__", ".venv", "*.pyc"))
    return head


def _line_hashes(snapshot: Path, base_files: dict[str, list[str]]) -> list[str]:
    """Hashes of production lines not present at the base commit."""
    out = set()
    for path in sorted((snapshot / "tinydb").rglob("*.py")):
        rel = str(path.relative_to(snapshot))
        base = set(base_files.get(rel, []))
        for line in path.read_text(errors="replace").splitlines():
            s = line.strip()
            if s and s not in base:
                out.add(hashlib.sha1(s.encode()).hexdigest()[:12])
    return sorted(out)


def probe(query: dict) -> dict:
    """Snapshot the integration state and run each hidden test against it."""
    repo, scratch = Path(query["integration_dir"]), Path(query["scratch_dir"])
    snap = scratch / "probe"
    t0 = time.time()
    head = _snapshot(repo, snap, query["mode"])
    tests = {}
    for tid, test_path in query["hidden_tests"].items():
        dst = snap / "tests" / f"test_task_{tid}.py"
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(test_path, dst)
        env = dict(os.environ, PYTHONPATH=str(snap), PYTHONDONTWRITEBYTECODE="1")
        proc = subprocess.run(
            [query.get("python", sys.executable), "-m", "pytest", "-q", "-p", "no:cacheprovider",
             "-o", "addopts=", str(dst.relative_to(snap))],
            cwd=snap, env=env, capture_output=True, text=True, timeout=120,
        )
        tests[tid] = proc.returncode == 0
    sig = query.get("signature")
    signature = None
    if sig:
        p = snap / sig["file"]
        fp = ast_fingerprint(p.read_text(), sig["name"]) if p.is_file() else None
        signature = {"present": fp is not None and fp == sig["fingerprint"], "fingerprint": fp}
    base_files = json.loads(Path(query["base_lines"]).read_text()) if query.get("base_lines") else {}
    return {"head": head, "tests": tests, "signature": signature,
            "line_hashes": _line_hashes(snap, base_files), "probe_s": round(time.time() - t0, 3)}


def main(argv: list[str]) -> int:
    cmd = argv[1]
    if cmd == "apply":
        result = apply_action(Path(argv[2]), json.loads(Path(argv[3]).read_text()))
    elif cmd == "inspect":
        result = inspect_repo(Path(argv[2]), json.loads(Path(argv[3]).read_text()))
    elif cmd == "probe":
        result = probe(json.loads(Path(argv[2]).read_text()))
    else:
        raise SystemExit(f"unknown command {cmd}")
    print(SENTINEL + json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
