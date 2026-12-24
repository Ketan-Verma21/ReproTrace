"""Phase S: recording which environment variables a program reads (capture --trace-env)."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import fixture_lines
from reprotrace import config
from reprotrace.capture import envtrace, envtrace_site, runner
from reprotrace.diff.compare import compare_sides, without_envtrace
from reprotrace.diff.env_reads import EnvReads, env_reads, is_glibc_internal
from reprotrace.diff.rank import rank_divergences, severity
from reprotrace.errors import EXIT_ENVIRONMENT_ERROR, CaptureError
from reprotrace.models import Event
from reprotrace.parse.strace_parser import parse_lines
from reprotrace.parse.syscalls import ENV_READ_SYSCALL, env_marker_name
from test_rank import position, side

needs_cc = pytest.mark.skipif(
    shutil.which("cc") is None and shutil.which("gcc") is None, reason="no C compiler"
)
needs_strace = pytest.mark.skipif(shutil.which("strace") is None, reason="strace not installed")


# --- markers ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("target", "name"),
    [
        ("/.reprotrace-env/API_BASE_URL", "API_BASE_URL"),
        ("/.reprotrace-env/=loaded", "=loaded"),
        ("/.reprotrace-env/A%2FB%25C", "A/B%C"),
        ("/.reprotrace-env/", None),
        ("/.reprotrace-env/a/b", None),
        ("/etc/hosts", None),
        (None, None),
    ],
)
def test_env_marker_name(target: str | None, name: str | None) -> None:
    assert env_marker_name(target) == name


def test_python_hook_encoding_round_trips() -> None:
    for name in ("PLAIN", "A/B", "50%", "%2F"):
        assert env_marker_name(config.ENV_MARKER_DIR + envtrace_site.encode(name)) == name
    assert envtrace_site.MARKER_DIR == config.ENV_MARKER_DIR


def test_importing_the_hook_patches_nothing() -> None:
    # Only "import sitecustomize" at interpreter start installs it.
    assert type(os.environ).__getitem__.__module__ == "os"


def test_markers_parse_as_env_events_without_signatures() -> None:
    events, stats = parse_lines(fixture_lines("envread_bad_1"), "r")
    assert stats.unparsed_count == 0
    reads = [e for e in events if e.kind == "env"]
    assert reads and all(e.syscall == ENV_READ_SYSCALL for e in reads)
    assert {"=loaded", "=python", "APP_MODE"} <= {e.target for e in reads}
    assert not any(e.target.startswith("/") for e in reads)


def test_untraced_fixture_has_no_env_events() -> None:
    events, _ = parse_lines(fixture_lines("envplain_bad_1"), "r")
    assert not [e for e in events if e.kind == "env"]


# --- capture side ----------------------------------------------------------------------


def test_strace_env_args_prepend_and_keep_existing_values() -> None:
    tracing = envtrace.EnvTracing(Path("/c/reprotrace-envtrace-x/lib.so"), Path("/c/x"))
    assert envtrace.strace_env_args(tracing, {}) == [
        "-E", "LD_PRELOAD=/c/reprotrace-envtrace-x/lib.so", "-E", "PYTHONPATH=/c/x",
    ]  # fmt: skip
    args = envtrace.strace_env_args(tracing, {"LD_PRELOAD": "/a.so", "PYTHONPATH": "/p"})
    assert args[1] == "LD_PRELOAD=/c/reprotrace-envtrace-x/lib.so /a.so"
    assert args[3] == f"PYTHONPATH=/c/x{os.pathsep}/p"


def test_strace_args_put_extra_options_before_the_command() -> None:
    args = runner.build_strace_args(Path("/usr/bin/strace"), Path("t"), ["prog"], ["-E", "A=1"])
    assert args[args.index("-E") + 1] == "A=1"
    assert args.index("-E") < args.index("--") < args.index("prog")


def test_compile_args_are_a_list() -> None:
    args = envtrace.build_compile_args(Path("/usr/bin/cc"), Path("s.c"), Path("o.so"))
    assert args[0] == "/usr/bin/cc" and "-shared" in args and "-fPIC" in args


def test_missing_compiler_is_an_environment_error() -> None:
    with pytest.raises(CaptureError) as error:
        envtrace.find_compiler({"PATH": ""})
    assert error.value.exit_code == EXIT_ENVIRONMENT_ERROR
    assert "apt install gcc" in (error.value.hint or "")


@needs_cc
def test_prepare_builds_once_and_caches(tmp_path: Path) -> None:
    env = {"XDG_CACHE_HOME": str(tmp_path), "PATH": os.environ["PATH"]}
    first = envtrace.prepare(env)
    assert first.shim.is_file() and (first.site_dir / "sitecustomize.py").is_file()
    assert config.ENVTRACE_DIR_PREFIX in str(first.shim)
    mtime = first.shim.stat().st_mtime_ns
    assert envtrace.prepare(env) == first
    assert first.shim.stat().st_mtime_ns == mtime


@needs_cc
def test_hook_chains_an_existing_sitecustomize(tmp_path: Path) -> None:
    tracing = envtrace.prepare({"XDG_CACHE_HOME": str(tmp_path), "PATH": os.environ["PATH"]})
    other = tmp_path / "other"
    other.mkdir()
    (other / "sitecustomize.py").write_text("import os\nos.environ['CHAINED'] = 'yes'\n")
    code = (
        "import os, sys, sitecustomize; print(os.environ.get('CHAINED'), "
        "sitecustomize.__file__.startswith(sys.argv[1]), sys.argv[2] in sys.path)"
    )
    env = {"PATH": os.environ["PATH"], "PYTHONPATH": f"{tracing.site_dir}:{other}"}
    done = subprocess.run(
        [sys.executable, "-c", code, str(other), str(tracing.site_dir)],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert done.stdout.split() == ["yes", "True", "False"]


@needs_cc
@needs_strace
def test_trace_env_capture_records_reads(tmp_path: Path) -> None:
    env = {
        "PATH": os.environ["PATH"],
        "XDG_CACHE_HOME": str(tmp_path / "cache"),
        "RT_SET": "1",
    }
    code = "import os, subprocess; os.environ.get('RT_SET'); os.getenv('RT_UNSET'); " \
           "subprocess.run(['date'], stdout=subprocess.DEVNULL)"  # fmt: skip
    runs = runner.capture_group(
        [sys.executable, "-c", code], "t", 1, tmp_path, 60.0, env, trace_env=True
    )
    raw = (config.data_dir(tmp_path) / runs[0].trace_path).read_text().splitlines()
    events, _ = parse_lines(raw, runs[0].id)
    reads = env_reads(events)
    assert {"RT_SET", "RT_UNSET"} <= set(reads.first_read)
    assert reads.complete, reads.gaps  # python (hook + shim) and date (shim), no shell
    # The stored environment is the user's, without the injected helpers.
    assert "LD_PRELOAD" not in runs[0].env_redacted


# --- comparison and ranking ------------------------------------------------------------


def test_injected_values_are_removed_before_comparing() -> None:
    lib = "/h/.cache/reprotrace/reprotrace-envtrace-1/lib.so"
    assert without_envtrace("LD_PRELOAD", lib) is None
    assert without_envtrace("LD_PRELOAD", f"{lib} /x.so") == "/x.so"
    assert without_envtrace("PYTHONPATH", "/h/reprotrace-envtrace-1:/src") == "/src"
    assert without_envtrace("PATH", "/reprotrace-envtrace-1/bin") == "/reprotrace-envtrace-1/bin"


@pytest.mark.parametrize("label", ["good", "bad"])
def test_traced_and_untraced_runs_of_one_environment_do_not_differ(label: str) -> None:
    cmp = compare_sides(side("plain", f"envplain_{label}"), side("traced", f"envread_{label}"))
    assert cmp.divergences == []


def test_fixture_coverage_is_complete() -> None:
    cmp = compare_sides(side("good", "envread_good"), side("bad", "envread_bad"))
    assert cmp.env_reads["a"].complete and cmp.env_reads["b"].complete
    assert "APP_MODE" in cmp.env_reads["b"].first_read
    assert any("--trace-env" in note and "never read rank lower" in note for note in cmp.notes)


def _event(seq: int, proc: str, kind: str, target: str, errno: str | None = None) -> Event:
    syscall = {"exec": "execve", "env": ENV_READ_SYSCALL}[kind]
    return Event(id=f"r:{seq}", run_id="r", proc=proc, seq=seq, kind=kind, syscall=syscall,
                 target=target, args=[], result="0" if errno is None else "-1", errno=errno,
                 raw="")  # fmt: skip


@pytest.mark.parametrize(
    ("events", "gap"),
    [
        ([("exec", "p0", "/bin/sh"), ("env", "p0", "=loaded")], "is a shell"),
        ([("exec", "p0", "/usr/bin/python3"), ("env", "p0", "=loaded")], "python -I"),
        ([("exec", "p0", "/app/static"), ("env", "p0", "A"), ("exec", "p0", "/bin/x")],
         "did not load"),
        ([("exec", "p0", "/bin/x"), ("env", "p0", "=loaded"), ("env", "p0", "=all")],
         "whole environment"),
    ],
)  # fmt: skip
def test_coverage_gaps(events: list[tuple[str, str, str]], gap: str) -> None:
    reads = env_reads([_event(i, p, k, t) for i, (k, p, t) in enumerate(events)])
    assert reads.traced and not reads.complete
    assert any(gap in text for text in reads.gaps), reads.gaps


def test_untraced_run_is_not_complete() -> None:
    assert not EnvReads().complete
    assert not env_reads([_event(0, "p0", "exec", "/bin/x")]).traced


def test_glibc_internal_variables() -> None:
    assert all(map(is_glibc_internal, ["TZ", "LANG", "LC_ALL", "LD_LIBRARY_PATH", "PATH"]))
    assert not is_glibc_internal("APP_MODE")


def test_exit_check_missing_variable_ranks_higher_with_trace_env() -> None:
    """Phase S exit check: APP_MODE (the cause) is missing on the failing side among 12
    differing variables. Without --trace-env it ties with all of them; with it, it is first
    on its own and the variables the program never read drop to INFO."""
    plain = rank_divergences(compare_sides(side("good", "envplain_good"),
                                           side("bad", "envplain_bad")))  # fmt: skip
    traced = rank_divergences(compare_sides(side("good", "envread_good"),
                                            side("bad", "envread_bad")))  # fmt: skip

    def app(ranked):  # noqa: ANN001, ANN202
        return next(d for d in ranked if "APP_MODE" in d.summary)

    assert app(traced).score > app(plain).score
    assert sum(d.score == app(plain).score for d in plain) > 3  # tied without the shim
    assert position(traced, "APP_MODE") == 1
    assert traced[0].score > traced[1].score  # first on its own
    assert severity(app(traced)) == "CRITICAL"
    assert any("the program read it" in r for r in app(traced).reasons)
    aws = next(d for d in traced if "AWS_PROFILE" in d.summary)
    assert severity(aws) == "INFO"
    assert any("never read by the program" in r for r in aws.reasons)
