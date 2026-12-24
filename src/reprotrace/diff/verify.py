"""Check a suspected cause by re-running the failing command (``reprotrace verify``).

The ranking says what most likely caused a failure; this proves it for causes in the
environment. The failing side's command is re-run here with that side's own environment,
taken from its trace, to confirm the failure reproduces. Then it is re-run with the passing
side's values for the variables that differ, and delta debugging (ddmin) narrows them to
the smallest set of changes that still makes the command succeed.

Only the environment is changed: files, installed programs and the machine stay as they
are. So "not reproduced" or "the environment is not enough" are answers too: they point
to causes outside the environment.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from reprotrace.capture.redact import redact_env
from reprotrace.capture.runner import ProcessResult
from reprotrace.diff.compare import Side, compare_sides, root_env_event, without_envtrace
from reprotrace.errors import VerifyError
from reprotrace.models import DiffConfig, Event, NormalizationConfig, Run
from reprotrace.parse.run import parse_run
from reprotrace.parse.syscalls import execve_env_items
from reprotrace.store.db import connect, latest_comparison_id, load_comparison
from reprotrace.store.run_files import load_run

DEFAULT_MAX_RUNS = 40

Status = Literal["verified", "not_reproduced", "flaky", "env_not_enough", "nothing_to_try"]


@dataclass(frozen=True)
class Change:
    """Give one variable the passing side's value (``None``: unset it, as there)."""

    name: str
    value: str | None
    divergence_id: str

    def describe(self) -> str:
        if self.value is None:
            return f"unset {self.name}"
        # Values are printed only through the redaction function (Rules.md).
        return f"set {self.name}={redact_env({self.name: self.value})[self.name]}"


@dataclass
class Plan:
    """What ``verify`` will run, worked out from a saved comparison without running it."""

    comparison_id: str
    command: list[str]
    failing_label: str
    passing_label: str
    failing_exit: int | None
    expected_exit: int | None
    base_env: dict[str, str]
    changes: list[Change]
    notes: list[str] = field(default_factory=list)


@dataclass
class Trial:
    changes: tuple[str, ...]
    exits: list[int | None]
    fixed: bool


@dataclass
class Verification:
    plan: Plan
    status: Status
    fix: list[Change] = field(default_factory=list)
    minimal: bool = True
    trials: list[Trial] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def runs_used(self) -> int:
        return sum(len(t.exits) for t in self.trials)


# --- planning ----------------------------------------------------------------------------


def _root_env(events: list[Event]) -> dict[str, tuple[str, bool]]:
    event = root_env_event(events)
    if event is None:
        return {}
    env = {}
    for name, (value, truncated) in execve_env_items(event.args).items():
        kept = without_envtrace(name, value)
        if kept is not None:
            env[name] = (kept, truncated)
    return env


def _full_value(name: str, value: str, truncated: bool, current: dict[str, str]) -> str | None:
    """The real value of a variable whose trace value may be cut short (strace -s 200).

    A cut value is recovered from this shell when it starts the same way; otherwise it
    cannot be reproduced and None is returned.
    """
    if not truncated:
        return value
    here = current.get(name)
    return here if here is not None and here.startswith(value) else None


def plan_verification(
    base_dir: Path, comparison_id: str | None, current_env: dict[str, str]
) -> Plan:
    """Work out the command, the failing environment and the changes to try."""
    with connect(base_dir) as conn:
        stored = load_comparison(conn, comparison_id or latest_comparison_id(conn))
    details = stored.details
    sides: dict[str, tuple[str, list[Run], list[list[Event]]]] = {}
    for key in ("a", "b"):
        runs = [load_run(base_dir, run_id) for run_id in details[f"{key}_run_ids"]]
        events = [parse_run(base_dir, run.id).events for run in runs]
        sides[key] = (details[f"{key}_label"], runs, events)
    cmp = compare_sides(
        Side(sides["a"][0], sides["a"][2]),
        Side(sides["b"][0], sides["b"][2]),
        NormalizationConfig.model_validate(stored.config["normalization"]),
        DiffConfig.model_validate(stored.config["diff"]),
    )
    failing = cmp.failing_side
    if failing is None:
        raise VerifyError(
            "Nothing to verify: both sides ended the same way, so there is no failure to fix.",
            hint="verify needs one side that succeeded and one that failed.",
        )
    passing = "b" if failing == "a" else "a"
    fail_label, fail_runs, fail_events = sides[failing]
    pass_label, pass_runs, pass_events = sides[passing]
    if fail_runs[0].command != pass_runs[0].command:
        raise VerifyError("The two sides ran different commands, so there is no one to re-run.")

    notes: list[str] = []
    base_env: dict[str, str] = {}
    for name, (value, truncated) in _root_env(fail_events[0]).items():
        full = _full_value(name, value, truncated, current_env)
        if full is None:
            notes.append(f"{name} on {fail_label} is too long to read back from the trace, so "
                         "it is left out of the re-runs.")  # fmt: skip
        else:
            base_env[name] = full
    pass_env = _root_env(pass_events[0])

    changes: list[Change] = []
    for divergence in stored.divergences:  # best first
        if divergence.kind != "env_diff":
            continue
        evidence = cmp.evidence.get(divergence.id.rsplit(":", 1)[-1])
        name = evidence.env_key if evidence else None
        if name is None:
            continue
        if name not in pass_env:
            changes.append(Change(name, None, divergence.id))
            continue
        full = _full_value(name, *pass_env[name], current_env)
        if full is None:
            notes.append(f"{name} on {pass_label} is too long to read back from the trace, so "
                         "it cannot be tried.")  # fmt: skip
        else:
            changes.append(Change(name, full, divergence.id))
    return Plan(
        comparison_id=stored.id,
        command=fail_runs[0].command,
        failing_label=fail_label,
        passing_label=pass_label,
        failing_exit=fail_runs[0].exit_code,
        expected_exit=pass_runs[0].exit_code,
        base_env=base_env,
        changes=changes,
        notes=notes,
    )


# --- running -----------------------------------------------------------------------------


def apply_changes(env: dict[str, str], changes: Sequence[Change]) -> dict[str, str]:
    result = dict(env)
    for change in changes:
        if change.value is None:
            result.pop(change.name, None)
        else:
            result[change.name] = change.value
    return result


class _OutOfRunsError(Exception):
    pass


def ddmin(items: list[Change], fixes: Callable[[list[Change]], bool]) -> list[Change]:
    """Smallest subset of ``items`` that still ``fixes`` the failure (Zeller's ddmin).

    ``items`` itself must fix it. The result is 1-minimal: removing any one change from it
    makes the failure come back. One real cause among N changes takes about 2 log2(N) runs.
    """
    granularity = 2
    while len(items) >= 2:
        size = len(items)
        chunks = [items[i * size // granularity : (i + 1) * size // granularity]
                  for i in range(granularity)]  # fmt: skip
        chunks = [c for c in chunks if c]
        for chunk in chunks:
            if fixes(chunk):
                items, granularity = chunk, 2
                break
        else:
            for chunk in chunks:
                rest = [c for c in items if c not in chunk]
                if fixes(rest):
                    items, granularity = rest, max(granularity - 1, 2)
                    break
            else:
                if granularity >= len(items):
                    break
                granularity = min(len(items), granularity * 2)
    return items


Runner = Callable[[dict[str, str]], ProcessResult]


def run_verification(
    plan: Plan, runner: Runner, runs: int = 1, max_runs: int = DEFAULT_MAX_RUNS
) -> Verification:
    """Re-run the command as ``plan`` says; ``runner`` runs it once with an environment."""
    result = Verification(plan, "nothing_to_try")
    if not plan.changes:
        result.notes.append("No differing environment variables to try. verify only changes the "
                            "environment; check the file and program divergences.")  # fmt: skip
        return result
    cache: dict[frozenset[str], bool | None] = {}

    def outcome(changes: Sequence[Change]) -> bool | None:
        """True: fixed every time; False: failed every time; None: mixed."""
        key = frozenset(c.name for c in changes)
        if key in cache:
            return cache[key]
        if result.runs_used + runs > max_runs:
            raise _OutOfRunsError
        done = [runner(apply_changes(plan.base_env, changes)) for _ in range(runs)]
        ok = [not d.timed_out and d.exit_code == plan.expected_exit for d in done]
        verdict = True if all(ok) else False if not any(ok) else None
        result.trials.append(Trial(tuple(c.name for c in changes), [d.exit_code for d in done],
                                   verdict is True))  # fmt: skip
        cache[key] = verdict
        return verdict

    try:
        baseline = outcome([])
        if baseline is not False:
            result.status = "not_reproduced" if baseline else "flaky"
            return result
        everything = outcome(plan.changes)
        if everything is not True:
            result.status = "env_not_enough" if everything is False else "flaky"
            return result
    except _OutOfRunsError:
        result.status = "flaky"
        result.notes.append("--max-runs is too small to even start.")
        return result

    best = list(plan.changes)

    def fixes(changes: list[Change]) -> bool:
        nonlocal best
        verdict = outcome(changes)
        if verdict is None:
            result.notes.append("Some re-runs gave different results for the same change; "
                                "those were counted as not fixed (try --runs 3).")  # fmt: skip
        if verdict is True and len(changes) < len(best):
            best = list(changes)
        return verdict is True

    try:
        best = ddmin(best, fixes)
    except _OutOfRunsError:
        result.minimal = False
    result.status = "verified"
    result.fix = best
    result.notes = list(dict.fromkeys(result.notes))
    return result
