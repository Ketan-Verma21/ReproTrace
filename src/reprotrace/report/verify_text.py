"""Terminal output of ``reprotrace verify``."""

import shlex

from rich.text import Text

from reprotrace.diff.verify import Plan, Trial, Verification
from reprotrace.report.terminal import styled


def _exit(code: int | None) -> str:
    return "a timeout" if code is None else f"exit {code}"


def render_plan(plan: Plan, runs: int, max_runs: int) -> list[Text]:
    """What is about to happen, shown before asking for confirmation."""
    count = len(plan.changes)
    lines = [
        Text.assemble("Command: ", styled(shlex.join(plan.command), "accent")),
        Text(
            f"verify re-runs it in this folder with the environment of {plan.failing_label} "
            f"(from its trace), then with {plan.passing_label}'s values for up to {count} "
            f"differing variable(s), {runs} time(s) per try and at most {max_runs} runs in all. "
            "Its output is hidden. Only the environment is changed."
        ),
    ]
    lines += [styled(note, "muted") for note in plan.notes]
    return lines


def _verified(result: Verification, baseline: Trial) -> list[Text]:
    plan = result.plan
    noun = "this change" if len(result.fix) == 1 else f"these {len(result.fix)} changes"
    lines = [styled(f"Verified: the failure goes away with {noun}:", "success")]
    lines += [Text(f"  {c.describe()}  ({c.divergence_id})") for c in result.fix]
    names = {c.name for c in result.fix}
    fixed = next(t for t in result.trials if set(t.changes) == names)
    runs = len(baseline.exits)
    lines.append(
        Text(
            f"Unchanged, the command ended with {_exit(baseline.exits[0])} ({runs} of {runs} "
            f"run(s)); with the change, {_exit(fixed.exits[0])}, as on {plan.passing_label}."
        )
    )
    if not result.minimal:
        lines.append(
            styled(
                "The search stopped at --max-runs: this set fixes it, but it may still include "
                "changes that are not needed.",
                "warning",
            )
        )
    elif len(plan.changes) > len(result.fix):
        others = len(plan.changes) - len(result.fix)
        lines.append(
            styled(f"The other {others} differing variable(s) are not needed for the fix.", "muted")
        )
    return lines


def render_verification(result: Verification) -> list[Text]:
    plan = result.plan
    lines: list[Text] = [Text()]
    baseline = result.trials[0] if result.trials else None
    if result.status == "verified" and baseline is not None:
        lines += _verified(result, baseline)
    elif result.status == "not_reproduced" and baseline is not None:
        lines += [
            styled("Not reproduced here.", "warning"),
            Text(
                f"With {plan.failing_label}'s environment the command ended with "
                f"{_exit(baseline.exits[0])} on this machine, so the failure depends on more "
                "than the environment (files, installed programs, the machine itself). Run "
                f"verify where {plan.failing_label} was captured, or look at the file and "
                "program divergences."
            ),
        ]
    elif result.status == "env_not_enough":
        lines += [
            styled("The environment alone does not fix it.", "warning"),
            Text(
                f"Even with all {len(plan.changes)} differing variable(s) set as on "
                f"{plan.passing_label}, the command still failed. Look at the file and program "
                "divergences."
            ),
        ]
    elif result.status == "flaky":
        lines += [
            styled("Inconsistent results.", "warning"),
            Text(
                "The same environment gave different outcomes on different runs, so nothing "
                "could be concluded. Try again with --runs 3."
            ),
        ]
    else:
        lines.append(styled("Nothing to try.", "muted"))
    lines += [styled(note, "muted") for note in result.notes]
    lines.append(styled(f"{result.runs_used} run(s) used.", "muted"))
    return lines
