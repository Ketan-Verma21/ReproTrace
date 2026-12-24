"""Paths and default settings."""

from pathlib import Path

DATA_DIR_NAME = ".reprotrace"
RUNS_DIR_NAME = "runs"
RAW_TRACE_FILE = "raw.strace"
META_FILE = "meta.json"
EVENTS_FILE = "events.jsonl"
DB_FILE = "reprotrace.db"
REPORTS_DIR_NAME = "reports"
EXPLANATIONS_DIR_NAME = "explanations"

DEFAULT_TIMEOUT_S = 300.0
DEFAULT_RUNS = 1
# Grace period between SIGTERM and SIGKILL when a traced command times out.
KILL_GRACE_S = 5.0

# Flags fixed by Architecture.md 3.2. -s 200 keeps strings long enough for paths while
# bounding trace size; -v keeps full execve environments for environment diffs.
STRACE_FLAGS: tuple[str, ...] = ("-f", "-ttt", "-y", "-s", "200", "-v")

# --trace-env (Phase S). Each environment variable read is reported as a failing access()
# of ENV_MARKER_DIR + name, which strace records; names starting with "=" are markers.
ENV_MARKER_DIR = "/.reprotrace-env/"
# Folder name of the built helpers; LD_PRELOAD/PYTHONPATH entries containing it are ours.
ENVTRACE_DIR_PREFIX = "reprotrace-envtrace"


def data_dir(base: Path) -> Path:
    """Return the ReproTrace data directory for a project rooted at ``base``."""
    return base / DATA_DIR_NAME


def run_dir(base: Path, run_id: str) -> Path:
    """Return the folder that holds one run's files."""
    return data_dir(base) / RUNS_DIR_NAME / run_id


def db_path(base: Path) -> Path:
    """Return the SQLite database path for a project rooted at ``base``."""
    return data_dir(base) / DB_FILE


def report_path(base: Path, comparison_id: str, suffix: str = ".md") -> Path:
    """Return the default report path for a comparison (``.md`` or ``.html``)."""
    return data_dir(base) / REPORTS_DIR_NAME / f"{comparison_id}{suffix}"


def explanation_path(base: Path, comparison_id: str) -> Path:
    """Return where the AI explanation of a comparison is stored."""
    return data_dir(base) / EXPLANATIONS_DIR_NAME / f"{comparison_id}.json"
