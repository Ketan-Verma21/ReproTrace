"""Command-line entry point. Argument handling only; logic lives in package modules."""

import os
import traceback
from pathlib import Path
from typing import Annotated

import typer
from rich.text import Text

from reprotrace import __version__, config
from reprotrace.ai.explain import explain_saved
from reprotrace.ai.gemini import GeminiProvider
from reprotrace.ai.redact import DEFAULT_TOP
from reprotrace.capture.runner import (
    ProcessResult,
    capture_group,
    check_command_exists,
    run_with_timeout,
)
from reprotrace.diff.compare import compare_saved
from reprotrace.diff.rank import rank_divergences
from reprotrace.diff.record import record_comparison
from reprotrace.diff.verify import DEFAULT_MAX_RUNS, plan_verification, run_verification
from reprotrace.errors import ReproTraceError, VerifyError
from reprotrace.models import DiffConfig, NormalizationConfig, RankConfig, Run
from reprotrace.parse.run import parse_run
from reprotrace.report.diff_text import DEFAULT_LIMIT, render_comparison
from reprotrace.report.explain_text import render_explanation
from reprotrace.report.markdown import write_report
from reprotrace.report.run_summary import build_run_summary, outcome_text, render_run_summary
from reprotrace.report.runs_text import render_runs
from reprotrace.report.terminal import make_console, print_lines, styled
from reprotrace.report.verify_text import render_plan, render_verification
from reprotrace.store.db import connect, list_runs, sync_runs

app = typer.Typer(
    name="reprotrace",
    help=(
        "ReproTrace compares how a command behaves on two machines and reports "
        "likely causes of the difference."
    ),
    no_args_is_help=True,
    add_completion=False,
    pretty_exceptions_enable=False,
)


@app.callback()
def main(
    ctx: typer.Context,
    debug: Annotated[bool, typer.Option("--debug", help="Show stack traces on errors.")] = False,
    no_color: Annotated[
        bool, typer.Option("--no-color", help="Plain output without colors.")
    ] = False,
) -> None:
    """Turn a mysterious CI failure into evidence."""
    ctx.obj = {"debug": debug, "no_color": no_color}


def _out(ctx: typer.Context, lines: list[Text]) -> None:
    print_lines(make_console(no_color=bool(ctx.obj and ctx.obj.get("no_color"))), lines)


def _fail(ctx: typer.Context, error: ReproTraceError) -> typer.Exit:
    """Print a short error (and a hint) on stderr; return the exit to raise."""
    no_color = bool(ctx.obj and ctx.obj.get("no_color"))
    console = make_console(no_color=no_color, stderr=True)
    lines: list[Text] = []
    if ctx.obj and ctx.obj.get("debug"):
        lines.append(Text(traceback.format_exc()))
    lines.append(styled(f"Error: {error.message}", "critical"))
    if error.hint:
        lines.append(Text(error.hint))
    print_lines(console, lines)
    return typer.Exit(code=error.exit_code)


@app.command()
def version() -> None:
    """Print the installed ReproTrace version."""
    typer.echo(f"reprotrace {__version__}")


def _describe(run: Run) -> Text:
    trace = Path(config.DATA_DIR_NAME) / run.trace_path
    return Text.assemble(
        "  ",
        styled(run.id, "muted"),
        "  ",
        outcome_text(run),
        f"  {run.duration_ms} ms  ",
        styled(str(trace), "muted"),
    )


@app.command(context_settings={"ignore_unknown_options": True})
def capture(
    ctx: typer.Context,
    command: Annotated[
        list[str], typer.Argument(help="Command to trace. Put it after '--'.", show_default=False)
    ],
    label: Annotated[str, typer.Option(help="Name for this environment, e.g. local or ci.")],
    runs: Annotated[int, typer.Option(min=1, help="How many times to run the command.")] = (
        config.DEFAULT_RUNS
    ),
    timeout: Annotated[
        float, typer.Option(min=0.001, help="Timeout per run, in seconds.")
    ] = config.DEFAULT_TIMEOUT_S,
    trace_env: Annotated[
        bool,
        typer.Option(
            "--trace-env",
            help="Also record which environment variables the program reads (needs a C "
            "compiler once).",
        ),
    ] = False,
) -> None:
    """Run a command under strace and save the trace: reprotrace capture --label X -- CMD"""
    try:
        captured = capture_group(
            command=command,
            label=label,
            runs=runs,
            base_dir=Path.cwd(),
            timeout_s=timeout,
            env=dict(os.environ),
            trace_env=trace_env,
        )
    except ReproTraceError as error:
        raise _fail(ctx, error) from error
    header = Text.assemble(
        f"Captured {len(captured)} run(s), label {label}, group ",
        styled(captured[0].group_id, "accent"),
    )
    _out(ctx, [header, *(_describe(run) for run in captured)])


@app.command()
def show(
    ctx: typer.Context,
    run_id: Annotated[str, typer.Argument(help="Run id printed by 'reprotrace capture'.")],
    show_all: Annotated[bool, typer.Option("--all", help="Show every item.")] = False,
) -> None:
    """Parse a run and summarize failed opens, programs, and connections."""
    try:
        parsed = parse_run(Path.cwd(), run_id)
    except ReproTraceError as error:
        raise _fail(ctx, error) from error
    summary = build_run_summary(parsed.run, parsed.events, parsed.stats)
    _out(ctx, render_run_summary(summary, limit=None if show_all else 10))


@app.command("runs")
def list_saved_runs(ctx: typer.Context) -> None:
    """List saved runs, grouped by capture group, newest first."""
    try:
        with connect(Path.cwd()) as conn:
            synced = sync_runs(conn, Path.cwd())
            rows = list_runs(conn)
    except ReproTraceError as error:
        raise _fail(ctx, error) from error
    _out(ctx, render_runs(rows, synced.skipped))


@app.command()
def diff(
    ctx: typer.Context,
    a: Annotated[
        str, typer.Argument(help="First side: label (newest group), group id grp_..., or run id.")
    ],
    b: Annotated[
        str, typer.Argument(help="Second side: label (newest group), group id grp_..., or run id.")
    ],
    show_all: Annotated[bool, typer.Option("--all", help="Show every divergence.")] = False,
) -> None:
    """Compare two runs or capture groups and rank where their behavior diverges."""
    norm_config, diff_config, rank_config = NormalizationConfig(), DiffConfig(), RankConfig()
    try:
        saved = compare_saved(Path.cwd(), a, b, norm_config, diff_config)
        ranked = rank_divergences(saved.comparison, rank_config)
        comparison_id = record_comparison(
            Path.cwd(), saved, ranked, norm_config, diff_config, rank_config
        )
    except ReproTraceError as error:
        raise _fail(ctx, error) from error
    lines = render_comparison(saved, ranked, None if show_all else DEFAULT_LIMIT, rank_config)
    lines += [
        Text(),
        Text.assemble("Saved as ", styled(comparison_id, "accent"), ". Write a report with:"),
        Text("  reprotrace report"),
    ]
    _out(ctx, lines)


@app.command()
def report(
    ctx: typer.Context,
    comparison_id: Annotated[
        str | None,
        typer.Argument(help="Comparison id printed by 'reprotrace diff' (default: the latest)."),
    ] = None,
    out: Annotated[
        Path | None, typer.Option("--out", help="Write the report here instead.")
    ] = None,
    html: Annotated[
        bool, typer.Option("--html", help="Write a standalone HTML page instead of Markdown.")
    ] = False,
) -> None:
    """Write a Markdown (or HTML) report of a saved comparison."""
    try:
        path = write_report(Path.cwd(), comparison_id, out, html=html)
    except ReproTraceError as error:
        raise _fail(ctx, error) from error
    _out(ctx, [Text.assemble("Report written to ", styled(str(path), "accent"))])


@app.command()
def verify(
    ctx: typer.Context,
    comparison_id: Annotated[
        str | None,
        typer.Argument(help="Comparison id printed by 'reprotrace diff' (default: the latest)."),
    ] = None,
    runs: Annotated[
        int, typer.Option("--runs", min=1, max=10, help="Runs per try (more for flaky commands).")
    ] = 1,
    max_runs: Annotated[
        int, typer.Option("--max-runs", min=2, help="Stop after this many runs in all.")
    ] = DEFAULT_MAX_RUNS,
    timeout: Annotated[
        float, typer.Option("--timeout", min=1.0, help="Seconds before one run is stopped.")
    ] = config.DEFAULT_TIMEOUT_S,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Do not ask before running.")] = False,
) -> None:
    """Prove an environment cause by re-running the failing command with changes.

    Re-runs the command with the failing side's environment, then narrows the passing
    side's differing variables down to the smallest set that makes it succeed.
    """
    cwd = Path.cwd()
    try:
        plan = plan_verification(cwd, comparison_id, dict(os.environ))
        check_command_exists(plan.command, plan.base_env)
    except ReproTraceError as error:
        raise _fail(ctx, error) from error
    _out(ctx, render_plan(plan, runs, max_runs))
    if plan.changes and not yes:
        if not os.isatty(0):
            error = VerifyError("verify runs your command again; confirm with --yes.")
            raise _fail(ctx, error)
        if not typer.confirm("Run it?", default=False):
            raise typer.Exit(code=1)

    def run_once(env: dict[str, str]) -> ProcessResult:
        return run_with_timeout(plan.command, timeout, env, cwd, quiet=True)

    result = run_verification(plan, run_once, runs=runs, max_runs=max_runs)
    _out(ctx, render_verification(result))


@app.command()
def explain(
    ctx: typer.Context,
    comparison_id: Annotated[
        str | None,
        typer.Argument(help="Comparison id printed by 'reprotrace diff' (default: the latest)."),
    ] = None,
    model: Annotated[
        str | None,
        typer.Option(
            "--model",
            help="Gemini model (default: REPROTRACE_GEMINI_MODEL or gemini-flash-latest).",
        ),
    ] = None,
    top: Annotated[
        int, typer.Option("--top", min=1, max=20, help="How many top divergences to send.")
    ] = DEFAULT_TOP,
) -> None:
    """Optional: AI hypotheses about a saved comparison, citing its evidence.

    Needs GEMINI_API_KEY. Sends only the top divergences, never raw traces or the environment.
    """
    try:
        provider = GeminiProvider.from_env(model)
        explanation, bundle, path = explain_saved(Path.cwd(), comparison_id, provider, top=top)
    except ReproTraceError as error:
        raise _fail(ctx, error) from error
    total = bundle.data["divergences_total"]
    _out(ctx, render_explanation(explanation, len(bundle.divergence_ids), total, path))
