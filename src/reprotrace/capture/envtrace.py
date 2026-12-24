"""Build and inject the ``--trace-env`` helpers: a C shim and a Python start-up hook.

Both report every environment variable read as a marker system call that strace records
(see ``envtrace_shim.c``). The shim is compiled once per version into a cache folder whose
name contains ``reprotrace-envtrace``, so the comparison can recognise and remove the
``LD_PRELOAD`` and ``PYTHONPATH`` entries it adds.
"""

import hashlib
import logging
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from reprotrace import config
from reprotrace.errors import EXIT_ENVIRONMENT_ERROR, CaptureError

log = logging.getLogger(__name__)

SHIM_SOURCE = Path(__file__).with_name("envtrace_shim.c")
SITE_SOURCE = Path(__file__).with_name("envtrace_site.py")
SHIM_NAME = "libreprotrace_envtrace.so"
COMPILE_TIMEOUT_S = 120.0


@dataclass(frozen=True)
class EnvTracing:
    """Where the built helpers live: the shim library and the folder holding sitecustomize."""

    shim: Path
    site_dir: Path


def cache_root(env: dict[str, str]) -> Path:
    """``$XDG_CACHE_HOME/reprotrace``, else ``~/.cache/reprotrace``."""
    base = env.get("XDG_CACHE_HOME") or str(Path(env.get("HOME", "~")).expanduser() / ".cache")
    return Path(base) / "reprotrace"


def _version_tag() -> str:
    digest = hashlib.sha256(SHIM_SOURCE.read_bytes() + SITE_SOURCE.read_bytes())
    return digest.hexdigest()[:12]


def find_compiler(env: dict[str, str]) -> Path:
    """Return a C compiler (cc or gcc), or raise CaptureError with an install hint."""
    for name in ("cc", "gcc"):
        found = shutil.which(name, path=env.get("PATH"))
        if found:
            return Path(found)
    raise CaptureError(
        "--trace-env needs a C compiler to build its getenv() shim, and none was found.",
        hint="Install one with: sudo apt install gcc (needed once; the result is cached).",
        exit_code=EXIT_ENVIRONMENT_ERROR,
    )


def build_compile_args(compiler: Path, source: Path, output: Path) -> list[str]:
    """Compiler arguments for the shim. Never a shell string."""
    return [str(compiler), "-shared", "-fPIC", "-O2", "-o", str(output), str(source), "-ldl"]


def prepare(env: dict[str, str]) -> EnvTracing:
    """Return the helpers for this version, compiling the shim on first use.

    Files are written under a temporary name and renamed, so two captures starting at once
    cannot see a half-written library.
    """
    folder = cache_root(env) / f"{config.ENVTRACE_DIR_PREFIX}-{_version_tag()}"
    shim = folder / SHIM_NAME
    site = folder / "sitecustomize.py"
    if shim.is_file() and site.is_file():
        return EnvTracing(shim, folder)
    folder.mkdir(parents=True, exist_ok=True)
    compiler = find_compiler(env)
    partial = folder / f"{SHIM_NAME}.{os.getpid()}.tmp"
    try:
        done = subprocess.run(
            build_compile_args(compiler, SHIM_SOURCE, partial),
            capture_output=True,
            text=True,
            timeout=COMPILE_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise CaptureError("Building the --trace-env shim timed out.") from error
    if done.returncode != 0:
        raise CaptureError(
            "Building the --trace-env shim failed.",
            hint=f"{compiler} said: {done.stderr.strip()[:300]}",
            exit_code=EXIT_ENVIRONMENT_ERROR,
        )
    partial.replace(shim)
    site_partial = folder / f"sitecustomize.py.{os.getpid()}.tmp"
    shutil.copyfile(SITE_SOURCE, site_partial)
    site_partial.replace(site)
    log.debug("built --trace-env helpers in %s", folder)
    return EnvTracing(shim, folder)


def _prepend(entry: str, existing: str | None, separator: str) -> str:
    return entry if not existing else f"{entry}{separator}{existing}"


def strace_env_args(tracing: EnvTracing, env: dict[str, str]) -> list[str]:
    """strace ``-E`` options that inject the helpers into the traced command only.

    Existing LD_PRELOAD and PYTHONPATH values are kept after ours; strace itself is not
    affected, because ``-E`` changes only the traced command's environment.
    """
    preload = _prepend(str(tracing.shim), env.get("LD_PRELOAD"), " ")
    pythonpath = _prepend(str(tracing.site_dir), env.get("PYTHONPATH"), os.pathsep)
    return ["-E", f"LD_PRELOAD={preload}", "-E", f"PYTHONPATH={pythonpath}"]
