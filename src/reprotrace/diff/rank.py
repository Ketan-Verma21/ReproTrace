"""Score and order divergences so the most likely cause comes first.

The score is a weighted average of six signals, each between 0 and 1. It is a heuristic,
not proof of cause; every score carries the human-readable reasons behind it.

Signals:
- failed_one_side: the same call failed on one side and succeeded on the other (1.0), or
  a failing call appears on one side only (weaker).
- category: how telling this kind of divergence usually is (RankConfig.category_weights).
- earliest_in_process: earlier divergences within a process rank higher; later ones are
  often consequences of earlier ones.
- stability: confirmed by repeated runs on both sides (noise already filtered).
- proximity_to_failing_exit: how close the evidence is to the failing side's exit.
- not_failure_consequence: 0 for divergences that follow from another one: the exit-status
  difference itself (the symptom being explained); one-sided paths that contain the value
  of a differing environment variable (zoneinfo/<TZ>, locale/<LANG>); events seen on one
  side only after that
  side's process stopped matching the other (error handling such as a traceback, or the
  normal work the passing side went on to do); and one-sided events inside the install
  folder of a program that differs between the sides (a different Python lays out its
  files differently). Else 1.

Search-path probing is not counted as a failure: a failed lookup of a file name that the
same side found at another path (the dynamic loader and Python's import system try many
locations) gets no ``failed_one_side`` credit.
"""

from collections import defaultdict
from pathlib import PurePosixPath

from reprotrace.diff.compare import Comparison, Evidence
from reprotrace.diff.env_reads import is_glibc_internal
from reprotrace.models import Divergence, Event, RankConfig, SignalName


def _ordinal(n: int) -> str:
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def _side_name(cmp: Comparison, side: str) -> str:
    return cmp.a_label if side == "a" else cmp.b_label


def category_value(kind: str, config: RankConfig) -> float:
    """Value of the ``category`` signal for a divergence kind."""
    base = kind.removesuffix("_in_a").removesuffix("_in_b")
    return config.category_weights.get(
        kind, config.category_weights.get(base, config.default_category_weight)
    )


def _is_platform_var(key: str, config: RankConfig) -> bool:
    return key in config.env_platform_names or any(
        key.startswith(prefix) for prefix in config.env_platform_prefixes
    )


def _is_session_var(key: str, config: RankConfig) -> bool:
    return key in config.env_session_names or any(
        key.startswith(prefix) for prefix in config.env_session_prefixes
    )


def _category(
    d: Divergence, ev: Evidence, cmp: Comparison, config: RankConfig
) -> tuple[float, str]:
    """Value and reason of the ``category`` signal; environment differences are graded."""
    value = category_value(d.kind, config)
    default = (value, f"{d.kind} (category weight {value:.1f})")
    if d.kind != "env_diff" or ev.env_key is None:
        return default
    key = ev.env_key
    if _is_platform_var(key, config):
        return (
            config.env_platform_value,
            f"{key} is a CI platform variable (weight {config.env_platform_value:.1f})",
        )
    if _is_session_var(key, config):
        return (
            config.env_platform_value,
            f"{key} is specific to the machine or terminal session "
            f"(weight {config.env_platform_value:.1f})",
        )
    side = cmp.failing_side
    if side is not None:
        own = ev.env_values[0] if side == "a" else ev.env_values[1]
        other = ev.env_values[1] if side == "a" else ev.env_values[0]
        if own is not None and other is None:
            weight = config.env_only_on_failing_side_value
            return weight, (
                f"{key} is set only on the failing side {_side_name(cmp, side)}; extra variables "
                f"rarely cause failures (weight {weight:.1f})"
            )
        if own is None and other is not None:
            return (
                value,
                f"{key} is missing on the failing side {_side_name(cmp, side)} "
                f"(weight {value:.1f})",
            )
    return default


# Full failure credit for at most this many suspicious variables. Two machines set up by
# different people (a developer's shell vs CI) differ in dozens of variables; each one is
# then much weaker evidence than a single differing variable, so the credit is shared.
ENV_FULL_CREDIT_UP_TO = 3
# A call that failed on the side whose command succeeded rarely explains the failure.
PASSING_SIDE_FAILURE_VALUE = 0.0
# Category credit kept by a differing variable the program provably never read (Phase S).
UNREAD_ENV_FACTOR = 0.5


def _is_path_value(value: str | None) -> bool:
    """A filesystem path or a list of paths (/usr/bin, ~/x, a:b/c), not just any text with "/"
    (TZ=Asia/Kolkata is a name)."""
    if not value:
        return False
    return value.startswith(("/", "~", ".")) or (":" in value and "/" in value)


def _env_suspect(ev: Evidence, cmp: Comparison, config: RankConfig) -> str | None:
    """ "missing" or "different" if this variable could explain the failure, else None."""
    key, side = ev.env_key, cmp.failing_side
    if key is None or side is None or _is_platform_var(key, config) or _is_session_var(key, config):
        return None
    own = ev.env_values[0] if side == "a" else ev.env_values[1]
    other = ev.env_values[1] if side == "a" else ev.env_values[0]
    # Path-valued variables (PATH, PYTHONPATH, JAVA_HOME, ...) differ between almost any two
    # machines; their effect shows up as file events instead, which are ranked on their own.
    if _is_path_value(own) or _is_path_value(other):
        return None
    if own is None and other is not None:
        return "missing"
    if own is not None and other is not None:
        return "different"
    return None


def env_read_state(ev: Evidence, cmp: Comparison) -> tuple[str, Event | None]:
    """Whether the program read this variable, from ``capture --trace-env`` (Phase S).

    Returns ``("read", event)``, ``("unread", None)`` when the record is complete and the
    variable was never read, or ``("unknown", None)``. The failing side decides when there
    is one; otherwise both sides are considered.
    """
    key = ev.env_key
    if key is None:
        return "unknown", None
    sides = [cmp.failing_side] if cmp.failing_side else ["a", "b"]
    reads = [cmp.env_reads[s] for s in sides if s in cmp.env_reads]
    for side_reads in reads:
        if key in side_reads.first_read:
            return "read", side_reads.first_read[key]
    if reads and all(r.complete for r in reads) and not is_glibc_internal(key):
        return "unread", None
    return "unknown", None


def _env_failure(
    ev: Evidence, cmp: Comparison, config: RankConfig, suspects: int
) -> tuple[float, str | None]:
    """A variable missing on the failing side, or set differently, is like a failed call.

    With --trace-env, a variable the program read gets full credit, and one it never read
    gets none: it cannot have changed what the program did.
    """
    state, read_event = env_read_state(ev, cmp)
    key = ev.env_key
    if state == "unread":
        return (
            0.0,
            f"{key} was never read by the program (--trace-env), so it is unlikely the cause",
        )
    kind = _env_suspect(ev, cmp, config)
    if kind is None:
        return 0.0, None
    text = (
        f"{key} is missing where the command failed"
        if kind == "missing"
        else f"{key} has a different value where the command failed"
    )
    if read_event is not None:
        return config.one_sided_failure_value, f"{text}, and the program read it ({read_event.id})"
    share = min(1.0, ENV_FULL_CREDIT_UP_TO / max(suspects, 1))
    if share < 1.0:
        text += f" (one of {suspects} such variables, so it counts less)"
    return config.one_sided_failure_value * share, text


def _env_values_in_play(cmp: Comparison) -> list[tuple[str, str]]:
    """(variable, value) for differing variables, for spotting paths built from them."""
    pairs = []
    for d in cmp.divergences:
        ev = cmp.evidence[d.id]
        if d.kind == "env_diff" and ev.env_key and ev.env_key != "PATH":
            pairs += [
                (ev.env_key, v)
                for v in ev.env_values
                if v and len(v) >= 4 and not _is_path_value(v)
            ]
    return pairs


def _failed_one_side(d: Divergence, ev: Evidence, cmp: Comparison, config: RankConfig,
                     env_suspects: int) -> tuple[float, str | None]:  # fmt: skip
    if d.kind == "env_diff":
        return _env_failure(ev, cmp, config, env_suspects)
    benign = set(config.benign_errnos)
    a_err = next((e.errno for e in ev.a_events if e.errno and e.errno not in benign), None)
    b_err = next((e.errno for e in ev.b_events if e.errno and e.errno not in benign), None)
    if d.kind == "result_mismatch" and bool(a_err) != bool(b_err):
        failed, ok = ("a", "b") if a_err else ("b", "a")
        text = (
            f"failed on {_side_name(cmp, failed)} ({a_err or b_err}) but succeeded on "
            f"{_side_name(cmp, ok)}"
        )
        if cmp.failing_side is not None and failed != cmp.failing_side:
            return PASSING_SIDE_FAILURE_VALUE, f"{text}, the side whose command succeeded"
        return 1.0, text
    one_sided = bool(ev.a_events) != bool(ev.b_events)
    if one_sided and (a_err or b_err):
        side = "a" if ev.a_events else "b"
        target = (ev.a_events or ev.b_events)[0].target
        name = PurePosixPath(target).name if target else ""
        if name and name in cmp.found_names.get(side, set()):
            return (
                0.0,
                f"search-path probe: {name} was found at another path on {_side_name(cmp, side)}",
            )
        text = f"failing call ({a_err or b_err}) seen only on {_side_name(cmp, side)}"
        if cmp.failing_side is not None and side != cmp.failing_side:
            return PASSING_SIDE_FAILURE_VALUE, f"{text}, the side whose command succeeded"
        return config.one_sided_failure_value, text
    return 0.0, None


def _failing_events(ev: Evidence, cmp: Comparison) -> list[Event]:
    if cmp.failing_side == "a":
        return ev.a_events
    if cmp.failing_side == "b":
        return ev.b_events
    return []


def _proximity(
    ev: Evidence, cmp: Comparison, read_event: Event | None = None
) -> tuple[float, str | None]:
    """How close to the failing exit the divergence happened (later is more suspicious).

    For a variable recorded by --trace-env, the moment the program read it counts.
    """
    side = cmp.failing_side
    if read_event is not None and side is not None:
        events, what = [read_event], f"{ev.env_key} read "
    else:
        events, what = _failing_events(ev, cmp), ""
        # Environment differences are fixed before the program runs; distance means nothing.
        if ev.pair_index < 0:
            events = []
    if not events or side is None:
        return 0.0, None
    exit_seq = max(cmp.exit_seq.get(side, 0), 1)
    seq = max(e.seq for e in events)
    distance = max(exit_seq - seq, 0)
    return min(seq / exit_seq, 1.0), (
        f"{what}{distance} events before the failing exit on {_side_name(cmp, side)}"
    )


def _install_root(program: str) -> str | None:
    """``/opt/py/3.11/x64`` for ``/opt/py/3.11/x64/bin/python3``; None if too broad."""
    path = PurePosixPath(program).parent
    if path.name == "bin":
        path = path.parent
    # /usr or / would claim half the system; only specific install folders count.
    return str(path) if len(path.parts) >= 4 else None


def _program_roots(cmp: Comparison) -> dict[tuple[int, str], str]:
    """Install folders of programs that differ between the sides, per process pair and side."""
    roots: dict[tuple[int, str], str] = {}
    for d in cmp.divergences:
        if d.kind != "executable_mismatch":
            continue
        ev = cmp.evidence[d.id]
        for side, events in (("a", ev.a_events), ("b", ev.b_events)):
            root = _install_root(events[0].target) if events and events[0].target else None
            if root:
                roots[(ev.pair_index, side)] = root
    return roots


def _consequence(
    d: Divergence,
    ev: Evidence,
    cmp: Comparison,
    roots: dict[tuple[int, str], str],
    env_values: list[tuple[str, str]],
) -> str | None:
    """Why ``d`` looks like a consequence of another divergence rather than a cause, or None."""
    if bool(ev.a_events) != bool(ev.b_events) and 0 <= ev.pair_index < len(cmp.process_pairs):
        side = "a" if ev.a_events else "b"
        root = roots.get((ev.pair_index, side))
        target = (ev.a_events or ev.b_events)[0].target or ""
        for key, value in env_values:
            if value in target:
                return (
                    f"the path contains {value}, the value of {key}: follows from that difference"
                )
        if root and (target == root or target.startswith(root + "/")):
            return (
                f"inside {root}, the install folder of the different program on "
                f"{_side_name(cmp, side)}: follows from that difference"
            )
    if cmp.failing_side is None:
        return None
    if d.kind == "exit_status_mismatch":
        return "the exit status is the symptom being explained, not a cause"
    if ev.pair_index < 0 or ev.pair_index >= len(cmp.process_pairs):
        return None
    if bool(ev.a_events) == bool(ev.b_events):
        return None
    side = "a" if ev.a_events else "b"
    boundary = cmp.last_matched_seq.get((ev.pair_index, side), -1)
    if all(e.seq > boundary for e in ev.a_events or ev.b_events):
        return (
            f"only on {_side_name(cmp, side)} after the two runs stopped matching: likely a "
            "consequence of an earlier difference"
        )
    return None


def _stability(cmp: Comparison) -> tuple[float, str]:
    a_ok, b_ok = cmp.a_run_count >= 2, cmp.b_run_count >= 2
    if a_ok and b_ok:
        return 1.0, (
            f"stable across repeated runs ({cmp.a_run_count} on {cmp.a_label}, "
            f"{cmp.b_run_count} on {cmp.b_label})"
        )
    single = [label for label, ok in ((cmp.a_label, a_ok), (cmp.b_label, b_ok)) if not ok]
    value = 0.75 if a_ok or b_ok else 0.5
    return value, f"single run on {' and '.join(single)}, so not confirmed against noise"


def _earliest(
    divergences: list[Divergence], cmp: Comparison, weak_env: set[str]
) -> dict[str, tuple[float, str]]:
    by_process: dict[int, list[Divergence]] = defaultdict(list)
    result: dict[str, tuple[float, str]] = {}
    for d in divergences:
        pair = cmp.evidence[d.id].pair_index
        if pair < 0:
            # Environment differences exist before the program runs and must not push the
            # process's own divergences later. Weak ones (extra or CI platform variables)
            # do not get full "first" credit.
            value = 0.5 if d.id in weak_env else 1.0
            result[d.id] = (value, "set before the program started")
        else:
            by_process[pair].append(d)
    for pair, items in by_process.items():
        name = cmp.process_pairs[pair][0] if pair < len(cmp.process_pairs) else "unmatched"
        for index, d in enumerate(items):
            value = 1.0 - index / len(items)
            result[d.id] = (
                value,
                f"{_ordinal(index + 1)} of {len(items)} divergences in process {name}",
            )
    return result


def rank_divergences(cmp: Comparison, config: RankConfig | None = None) -> list[Divergence]:
    """Return copies of ``cmp.divergences`` with score and reasons, best first.

    Ties keep trace order (divergence id), so output is deterministic.
    """
    config = config or RankConfig()
    total_weight = sum(config.weights.values()) or 1.0
    stability = _stability(cmp)
    categories = {d.id: _category(d, cmp.evidence[d.id], cmp, config) for d in cmp.divergences}
    read_info = {
        d.id: env_read_state(cmp.evidence[d.id], cmp)
        for d in cmp.divergences
        if d.kind == "env_diff"
    }
    read_state = {key: state for key, (state, _) in read_info.items()}
    for key, state in read_state.items():
        if state == "unread":
            # Never read by the program (complete --trace-env record): half category credit.
            value, reason = categories[key]
            note = "halved because the program never read it"
            categories[key] = (value * UNREAD_ENV_FACTOR, f"{reason}, {note}" if reason else note)
    weak_env = {
        d.id
        for d in cmp.divergences
        if d.kind == "env_diff"
        and (
            categories[d.id][0] < category_value("env_diff", config) or read_state[d.id] == "unread"
        )
    }
    earliest = _earliest(cmp.divergences, cmp, weak_env)
    roots = _program_roots(cmp)
    env_values = _env_values_in_play(cmp)
    env_suspects = sum(
        1
        for d in cmp.divergences
        if d.kind == "env_diff"
        and read_state[d.id] == "unknown"
        and _env_suspect(cmp.evidence[d.id], cmp, config)
    )
    ranked: list[Divergence] = []
    for d in cmp.divergences:
        ev = cmp.evidence[d.id]
        consequence = _consequence(d, ev, cmp, roots, env_values)
        category, category_reason = categories[d.id]
        signals: dict[SignalName, tuple[float, str | None]] = {
            "failed_one_side": _failed_one_side(d, ev, cmp, config, env_suspects),
            "category": (category, category_reason),
            "earliest_in_process": earliest[d.id],
            "stability": stability,
            "proximity_to_failing_exit": _proximity(ev, cmp, read_info.get(d.id, ("", None))[1]),
            "not_failure_consequence": (0.0, consequence) if consequence else (1.0, None),
        }
        score = sum(config.weights.get(name, 0.0) * value for name, (value, _) in signals.items())
        reasons = [reason for _, reason in signals.values() if reason]
        ranked.append(
            d.model_copy(update={"score": round(score / total_weight, 3), "reasons": reasons})
        )
    order = {d.id: i for i, d in enumerate(cmp.divergences)}
    ranked.sort(key=lambda d: (-d.score, order[d.id]))
    return ranked


def severity(divergence: Divergence, config: RankConfig | None = None) -> str:
    """``CRITICAL``, ``WARNING`` or ``INFO`` from the score (Design.md 4.1)."""
    config = config or RankConfig()
    if divergence.score >= config.critical_threshold:
        return "CRITICAL"
    if divergence.score >= config.warning_threshold:
        return "WARNING"
    return "INFO"
