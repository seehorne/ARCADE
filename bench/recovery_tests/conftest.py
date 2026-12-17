import os
import uuid
from pathlib import Path

# mini-swe-agent creates a global config directory when it is imported (by default in the user's home).
# Keep it inside the repo's venv so the tests leave nothing outside the project.
os.environ.setdefault("MSWEA_GLOBAL_CONFIG_DIR", str(Path(__file__).resolve().parents[2] / ".venv" / "mswea-config"))
os.environ.setdefault("MSWEA_SILENT_STARTUP", "1")

import pytest  # noqa: E402

from arcade_bench import TESTBED  # noqa: E402
from arcade_bench.recovery.checkpoint import delete_refs  # noqa: E402
from arcade_bench.tasks import TaskSet, create_worktree, remove_worktree  # noqa: E402


def pytest_collection_modifyitems(config, items):
    if (TESTBED / ".git").exists():
        return
    skip = pytest.mark.skip(reason="TinyDB testbed missing: run bench/setup_testbed.sh")
    for item in items:
        if "testbed" in item.keywords:
            item.add_marker(skip)


def pytest_configure(config):
    config.addinivalue_line("markers", "testbed: needs the TinyDB testbed from bench/setup_testbed.sh")


@pytest.fixture
def ts() -> TaskSet:
    return TaskSet.load()


@pytest.fixture
def worktrees(tmp_path, ts):
    made: list[Path] = []

    def make(name: str, commit: str | None = None) -> Path:
        wd = create_worktree(tmp_path / "wt" / name, commit or ts.base_commit)
        made.append(wd)
        return wd

    yield make
    for wd in reversed(made):
        remove_worktree(wd)


@pytest.fixture
def namespace():
    ns = f"refs/arcade/test-{uuid.uuid4().hex[:8]}"
    yield ns
    delete_refs(TESTBED, ns)
