"""Which environment variables a traced program read (``capture --trace-env``, Phase S).

The capture helpers record each read as a ``kind="env"`` event (see
``capture/envtrace_shim.c``). This module turns those events into, per side, the names read
and whether the recording is complete enough to say that an unread variable was not used.

Completeness is strict, because "never read" lowers a divergence's rank:

- every process that ran a program must show the C shim's ``=loaded`` marker after its
  exec (statically linked and setuid programs ignore LD_PRELOAD);
- every Python process must show the ``=python`` marker (``python -I``/``-E``/``-S`` skip
  the hook);
- no shell ran (shells expand ``$VAR`` from their own copy, without getenv);
- the program never iterated the whole environment (``=all``).
"""

from dataclasses import dataclass, field
from pathlib import PurePosixPath

from reprotrace.models import Event
from reprotrace.parse.syscalls import ENV_ALL, ENV_LOADED, ENV_PYTHON

SHELLS = frozenset({"sh", "bash", "dash", "zsh", "ksh", "mksh", "ash", "busybox", "fish"})

# Read inside glibc without going through the getenv symbol (tzset, setlocale, execvp,
# the resolver, malloc, the dynamic loader), so --trace-env cannot see them. They are
# never called "unread".
GLIBC_INTERNAL_ENV = frozenset({
    "TZ", "TZDIR", "LANG", "LANGUAGE", "LOCPATH", "NLSPATH", "GCONV_PATH", "PATH",
    "HOSTALIASES", "LOCALDOMAIN", "RES_OPTIONS", "GLIBC_TUNABLES", "POSIXLY_CORRECT",
    "TMPDIR", "LC_ALL", "LC_CTYPE", "LC_NUMERIC", "LC_TIME", "LC_COLLATE", "LC_MONETARY",
    "LC_MESSAGES", "LC_PAPER", "LC_NAME", "LC_ADDRESS", "LC_TELEPHONE", "LC_MEASUREMENT",
    "LC_IDENTIFICATION",
})  # fmt: skip
GLIBC_INTERNAL_PREFIXES = ("LD_", "MALLOC_", "LC_")


def is_glibc_internal(name: str) -> bool:
    """True for variables glibc may read internally, out of --trace-env's sight."""
    return name in GLIBC_INTERNAL_ENV or name.startswith(GLIBC_INTERNAL_PREFIXES)


@dataclass
class EnvReads:
    """Environment reads of one run. ``complete`` means an unread name was really unused."""

    traced: bool = False
    first_read: dict[str, Event] = field(default_factory=dict)
    gaps: list[str] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        return self.traced and not self.gaps


def _program(event: Event) -> str:
    return PurePosixPath(event.target or "").name


def env_reads(events: list[Event]) -> EnvReads:
    """Collect the reads of one run and check its coverage (see the module docstring)."""
    reads = EnvReads()
    # Per process: the program of each successful exec and the markers seen after it.
    segments: dict[str, list[tuple[str, set[str]]]] = {}
    iterated = False
    for event in events:
        if event.kind == "exec" and event.errno is None and event.result is not None:
            segments.setdefault(event.proc, []).append((_program(event), set()))
            continue
        if event.kind != "env" or event.target is None:
            continue
        reads.traced = True
        name = event.target
        if name.startswith("="):
            if name == ENV_ALL:
                iterated = True
            if event.proc in segments:
                segments[event.proc][-1][1].add(name)
            continue
        reads.first_read.setdefault(name, event)
    if not reads.traced:
        return reads
    if iterated:
        reads.gaps.append("the program read the whole environment (os.environ was iterated)")
    for proc, runs in segments.items():
        for program, markers in runs:
            if program in SHELLS:
                reads.gaps.append(f"process {proc} is a shell ({program}), which reads "
                                  "variables without getenv()")  # fmt: skip
            elif ENV_LOADED not in markers:
                reads.gaps.append(f"process {proc} ({program}) did not load the getenv() "
                                  "shim (statically linked or setuid?)")  # fmt: skip
            elif program.startswith("python") and ENV_PYTHON not in markers:
                reads.gaps.append(f"process {proc} ({program}) ran without the os.environ "
                                  "hook (python -I, -E or -S?)")  # fmt: skip
    return reads
