"""ReproTrace --trace-env hook for Python programs, installed as ``sitecustomize``.

Python copies the environment once at start-up, so ``os.environ[...]`` and ``os.getenv``
never call C ``getenv()`` and the LD_PRELOAD shim cannot see them. This module wraps the
environment mapping instead and reports each name the same way the shim does: as a
harmless ``access("/.reprotrace-env/<NAME>")`` system call that strace records.

Markers (``=`` never occurs in a variable name):

- ``=python``: the hook is active in this Python process.
- ``=all``: the program iterated over the whole environment (``os.environ.copy()``,
  ``dict(os.environ)``...), so any variable may have been used.

Nothing happens unless the module is imported as ``sitecustomize``, so importing it from
ReproTrace itself or from tests changes nothing. It must not import ReproTrace: it runs
inside the user's program.
"""

import os
import sys

MARKER_DIR = "/.reprotrace-env/"


def encode(name: object) -> str:
    """One path component per name: '/' and '%' are percent-encoded."""
    if isinstance(name, bytes):
        name = name.decode("utf-8", "surrogateescape")
    return str(name).replace("%", "%25").replace("/", "%2F")


def _report(name: object) -> None:
    try:
        os.access(MARKER_DIR + encode(name), os.F_OK)
    except (ValueError, TypeError, UnicodeError):
        # A name with a NUL byte or invalid text cannot be a real variable; skip it.
        return


def _install() -> None:
    environ_type = type(os.environ)
    original_getitem = environ_type.__getitem__
    original_iter = environ_type.__iter__
    iterated = False

    # Mapping.get, __contains__ and os.getenv all go through __getitem__.
    def __getitem__(self, key):  # noqa: N807 - the dunder being replaced
        _report(key)
        return original_getitem(self, key)

    def __iter__(self):  # noqa: N807
        nonlocal iterated
        if not iterated:
            iterated = True
            _report("=all")
        return original_iter(self)

    environ_type.__getitem__ = __getitem__
    environ_type.__iter__ = __iter__
    _report("=python")


def _chain_next_sitecustomize() -> None:
    """Import the sitecustomize this one shadows, if any, and leave sys.path as it was.

    Uses the import machinery that is already loaded at start-up (not ``importlib``), so
    a traced program opens no extra files compared with an untraced run.
    """
    import _frozen_importlib as bootstrap
    import _frozen_importlib_external as external

    here = os.path.dirname(os.path.abspath(__file__))
    sys.path[:] = [p for p in sys.path if os.path.abspath(p or ".") != here]
    del sys.modules["sitecustomize"]
    spec = external.PathFinder.find_spec("sitecustomize", sys.path)
    if spec is None or spec.loader is None:
        return
    module = bootstrap.module_from_spec(spec)
    sys.modules["sitecustomize"] = module
    spec.loader.exec_module(module)


if __name__ == "sitecustomize":
    _install()
    _chain_next_sitecustomize()
