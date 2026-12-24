"""``reprotrace verify``: proving an environment cause by re-running the command."""

import shutil
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from reprotrace.capture.runner import ProcessResult
from reprotrace.cli import app
from reprotrace.diff.verify import (
    Change,
    Plan,
    _full_value,
    apply_changes,
    ddmin,
    run_verification,
)
from reprotrace.parse.syscalls import execve_env_items

cli = CliRunner()
needs_strace = pytest.mark.skipif(shutil.which("strace") is None, reason="strace not installed")


def _changes(names: str) -> list[Change]:
    return [Change(name, "1", f"d{i}") for i, name in enumerate(names.split(), start=1)]


def _plan(changes: list[Change], base: dict[str, str] | None = None) -> Plan:
    return Plan("cmp_x", ["prog"], "bad", "good", 1, 0, base or {}, changes)


def _runner(passes, calls: list[dict[str, str]] | None = None):  # noqa: ANN001, ANN202
    """A fake command: exit 0 when ``passes(env)``, else exit 1."""

    def run(env: dict[str, str]) -> ProcessResult:
        if calls is not None:
            calls.append(env)
        return ProcessResult(exit_code=0 if passes(env) else 1, timed_out=False, duration_ms=1)

    return run


# --- ddmin --------------------------------------------------------------------------------


def test_ddmin_finds_one_cause_among_many_in_few_tries() -> None:
    items = _changes(" ".join(f"V{i}" for i in range(16)))
    tried: list[list[str]] = []

    def fixes(subset: list[Change]) -> bool:
        tried.append([c.name for c in subset])
        return any(c.name == "V11" for c in subset)

    assert [c.name for c in ddmin(items, fixes)] == ["V11"]
    assert len(tried) <= 2 * 4 + 2  # about 2 log2(16)


def test_ddmin_keeps_causes_that_are_needed_together() -> None:
    items = _changes("A B C D E F")
    result = ddmin(items, lambda s: {"B", "E"} <= {c.name for c in s})
    assert sorted(c.name for c in result) == ["B", "E"]


def test_ddmin_keeps_everything_when_all_are_needed() -> None:
    items = _changes("A B C")
    assert ddmin(items, lambda s: len(s) == 3) == items


# --- the procedure -----------------------------------------------------------------------


def test_verified_minimal_fix() -> None:
    plan = _plan(_changes("EDITOR APP_MODE PAGER LANG"))
    result = run_verification(plan, _runner(lambda env: env.get("APP_MODE") == "1"))
    assert result.status == "verified" and result.minimal
    assert [c.name for c in result.fix] == ["APP_MODE"]
    assert result.trials[0].changes == () and not result.trials[0].fixed  # baseline first


def test_unset_change_removes_the_variable() -> None:
    plan = _plan([Change("LD_LIBRARY_PATH", None, "d1")], {"LD_LIBRARY_PATH": "/bad", "A": "x"})
    result = run_verification(plan, _runner(lambda env: "LD_LIBRARY_PATH" not in env))
    assert result.status == "verified"
    assert result.fix[0].describe() == "unset LD_LIBRARY_PATH"
    assert apply_changes(plan.base_env, result.fix) == {"A": "x"}


def test_not_reproduced_when_the_failing_environment_passes_here() -> None:
    result = run_verification(_plan(_changes("A")), _runner(lambda env: True))
    assert result.status == "not_reproduced" and result.runs_used == 1


def test_environment_not_enough() -> None:
    result = run_verification(_plan(_changes("A B")), _runner(lambda env: False))
    assert result.status == "env_not_enough" and result.runs_used == 2


def test_flaky_baseline_concludes_nothing() -> None:
    outcomes = iter([True, False])
    result = run_verification(_plan(_changes("A")), _runner(lambda env: next(outcomes)), runs=2)
    assert result.status == "flaky"


def test_nothing_to_try_runs_nothing() -> None:
    calls: list[dict[str, str]] = []
    result = run_verification(_plan([]), _runner(lambda env: True, calls))
    assert result.status == "nothing_to_try" and calls == []


def test_run_budget_gives_a_fix_that_may_not_be_minimal() -> None:
    plan = _plan(_changes(" ".join(f"V{i}" for i in range(16))))
    result = run_verification(plan, _runner(lambda env: "V3" in env), max_runs=4)
    assert result.status == "verified" and not result.minimal
    assert result.runs_used <= 4
    assert any(c.name == "V3" for c in result.fix)


def test_repeated_tries_are_not_run_twice() -> None:
    calls: list[dict[str, str]] = []
    plan = _plan(_changes("A B"))
    run_verification(plan, _runner(lambda env: "A" in env, calls))
    keys = [frozenset(env) for env in calls]
    assert len(keys) == len(set(keys))


def test_secret_values_are_redacted_when_printed() -> None:
    assert "hunter2" not in Change("API_TOKEN", "hunter2", "d1").describe()
    assert Change("APP_MODE", "prod", "d1").describe() == "set APP_MODE=prod"


# --- reading values back from a trace ------------------------------------------------------


def test_execve_env_items_marks_cut_values() -> None:
    args = ['"/bin/x"', '["x"]', '["A=1", "LONG=abc"...]']
    items = execve_env_items(args)
    assert items["A"] == ("1", False)


def test_cut_values_are_recovered_only_when_they_match() -> None:
    assert _full_value("P", "/a:/b", False, {}) == "/a:/b"
    assert _full_value("P", "/a:/b", True, {"P": "/a:/b:/c"}) == "/a:/b:/c"
    assert _full_value("P", "/a:/b", True, {"P": "/x"}) is None
    assert _full_value("P", "/a:/b", True, {}) is None


# --- end to end ----------------------------------------------------------------------------


@needs_strace
def test_verify_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Real captures: the passing side has APP_MODE and three unrelated extra variables."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "app.py").write_text("import os\nprint(os.environ['APP_MODE'])\n")
    command = ["--", sys.executable, "app.py"]
    for name, value in [("APP_MODE", "prod"), ("EDITOR", "vim"), ("PAGER", "less"),
                        ("NODE_ENV", "dev")]:  # fmt: skip
        monkeypatch.setenv(name, value)
    assert cli.invoke(app, ["capture", "--label", "good", "--runs", "2", *command]).exit_code == 0
    for name in ("APP_MODE", "EDITOR", "PAGER", "NODE_ENV"):
        monkeypatch.delenv(name)
    assert cli.invoke(app, ["capture", "--label", "bad", "--runs", "2", *command]).exit_code == 0
    assert cli.invoke(app, ["diff", "good", "bad"]).exit_code == 0

    refused = cli.invoke(app, ["--no-color", "verify"])  # no terminal to confirm on
    assert refused.exit_code == 1 and "--yes" in refused.output

    result = cli.invoke(app, ["--no-color", "verify", "--yes"])
    assert result.exit_code == 0, result.output
    assert "Verified: the failure goes away with this change:" in result.output
    assert "set APP_MODE=prod" in result.output
    assert "The other 3 differing variable(s) are not needed" in result.output


@needs_strace
def test_verify_without_a_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    for label in ("one", "two"):
        cli.invoke(app, ["capture", "--label", label, "--", "true"])
    cli.invoke(app, ["diff", "one", "two"])
    result = cli.invoke(app, ["verify", "--yes"])
    assert result.exit_code == 1
    assert "no failure to fix" in result.output
