"""ARCADE benchmarking harness."""

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BENCH = ROOT / "bench"
TESTBED = BENCH / "testbed" / "tinydb"
TASKS_DIR = BENCH / "tasks"
RUNS_DIR = BENCH / "runs"
VENV_BIN = ROOT / ".venv" / "bin"


def _load_dotenv(path: Path) -> None:
    """Load KEY=VALUE lines from bench/.env; variables already set in the shell win."""
    if not path.is_file():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip().strip("'\"")
        if value:  # skip the blank placeholders from .env.example
            os.environ.setdefault(key.strip(), value)


_load_dotenv(BENCH / ".env")
os.environ.setdefault("MSWEA_SILENT_STARTUP", "1")
