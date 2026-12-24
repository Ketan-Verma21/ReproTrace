# ReproTrace

[![ci](https://github.com/Ketan-Verma21/ReproTrace/actions/workflows/ci.yml/badge.svg)](https://github.com/Ketan-Verma21/ReproTrace/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/reprotrace)](https://pypi.org/project/reprotrace/)

Turn a mysterious CI failure into evidence.

A test passes on your machine and fails in CI. The logs say `FileNotFoundError` or
`certificate verify failed`, and the real question is: *what is different between the two
machines?* ReproTrace answers that with evidence instead of guesswork. It records what the
command does at the operating-system level on each machine (files opened, programs run,
environment, network calls) using `strace`, compares the two recordings, and ranks the
differences by how likely they are to explain the failure. Every finding points to the exact
system calls behind it.

![Demo: capture a working and a failing run, diff them, the missing file ranks first](https://raw.githubusercontent.com/Ketan-Verma21/ReproTrace/main/docs/demo.gif)

## How it works

1. **Capture** the same command in each environment, ideally two or more times, with
   `strace -f`.
2. **Normalize** what always differs between machines (home folder, working directory, PIDs,
   timestamps, temp paths) and drop calls that vary from run to run on the same machine.
3. **Align** the two recordings process by process and list where they diverge: a file
   found on one side only, a call that fails on one side, a different program or library, a
   different environment variable.
4. **Rank** the divergences with explained signals: did it fail on the failing side only?
   Is it the first difference in its process? Is it stable across runs? Is it just a
   consequence of an earlier difference?
5. **Report** in the terminal or as a Markdown report you can attach to an issue.

The ranking is a heuristic. A top-ranked divergence is consistent with the failure; it is not
proof of the cause.

## Install

Linux only (strace is Linux-specific). Needs Python 3.11 or newer and `strace`.

```text
sudo apt install strace pipx            # Debian/Ubuntu; Fedora: sudo dnf install strace pipx
pipx install reprotrace
reprotrace --help
```

pipx keeps the tool in its own environment. If your system Python is older than 3.11 (Ubuntu
22.04 ships 3.10), install a newer one (for example `python3.11`) and point pipx at it:
`pipx install --python python3.11 reprotrace`. Run `pipx ensurepath` once if the
`reprotrace` command is not found afterwards. `python3 -m pip install reprotrace` inside a
virtual environment works too.

## 60-second demo

A command that reads `settings.toml` works where the file exists and fails where it does not.
Capture both situations and compare them:

```text
mkdir reprotrace-demo && cd reprotrace-demo
printf 'debug = false\n' > settings.toml
reprotrace capture --label good --runs 2 -- python3 -c "open('settings.toml').read()"
rm settings.toml
reprotrace capture --label bad --runs 2 -- python3 -c "open('settings.toml').read()"
reprotrace diff good bad
reprotrace report
```

The `bad` captures print Python's `FileNotFoundError`; that is the failure being
investigated. `diff` then prints something like this (shortened; the counts depend on the
machine):

```text
Comparison  |  good (2 run(s)) vs bad (2 run(s))
Command: python3 -c open('settings.toml').read()
Exit codes: good exit 0, bad exit 1

Top divergences (ranked, heuristic)  |  105 total: 1 critical, 0 warning, 104 info

  1  [CRITICAL]  score 0.97  (d1, result_mismatch)
     openat <cwd>/settings.toml: OK on good, ENOENT on bad
     Evidence: good run_2817a3af02be:566   bad run_9ad0fd8d347e:566
     Why ranked here: failed on bad (ENOENT) but succeeded on good; result_mismatch (category
     weight 1.0); 1st of 105 divergences in process p0; stable across repeated runs (2 on
     good, 2 on bad); 328 events before the failing exit on bad
```

`report` writes the full Markdown report to `.reprotrace/reports/` (`report --html` for a
standalone HTML page with the same content). See
[`docs/example-report.md`](https://github.com/Ketan-Verma21/ReproTrace/blob/main/docs/example-report.md) for one made from real captures, where a
missing file and a different time zone both differ.

## Commands

| Command | What it does |
|---|---|
| `reprotrace capture --label NAME [--runs N] [--trace-env] -- CMD ...` | Trace a command (N times) and save the runs under a label; `--trace-env` also records which environment variables it reads |
| `reprotrace show RUN_ID` | One run: failed file opens, programs run, network connections |
| `reprotrace runs` | Saved runs, grouped by capture |
| `reprotrace diff A B` | Compare two labels (newest capture of each), group ids or run ids; ranked |
| `reprotrace verify [CMP_ID] [--yes]` | Prove an environment cause: re-run the failing command with the passing side's variables and narrow them to the ones that fix it |
| `reprotrace report [CMP_ID] [--html]` | Markdown report of the latest (or a given) comparison; `--html` writes one self-contained page instead (light and dark mode, works offline) |

Global options go before the command: `reprotrace --no-color diff ...` for plain output (or
set `NO_COLOR`), `reprotrace --debug ...` for stack traces. Data is stored in `.reprotrace/`
in the current folder.

## Proving the cause: `verify`

The ranking says what *most likely* caused the failure. `reprotrace verify` checks it for
causes in the environment by running the command again:

1. It re-runs the command in the current folder with the failing side's exact environment,
   read from its trace, and checks that the failure still happens here.
2. It re-runs it with the passing side's values for every variable that differs. If the
   command still fails, the environment alone is not the cause, and verify says so.
3. It narrows those variables down with delta debugging to the smallest set that still
   fixes the failure: about 2 log2(N) runs for one cause among N variables.

```text
$ reprotrace verify
Command: python3 app.py
...
Verified: the failure goes away with this change:
  set APP_MODE=prod  (d1)
Unchanged, the command ended with exit 1 (1 of 1 run(s)); with the change, exit 0, as on good.
The other 14 differing variable(s) are not needed for the fix.
5 run(s) used.
```

That was a real pair where 15 variables differed and the ranking could not separate them
(all WARNING). verify only changes the environment, and it asks before running your
command (`--yes` skips the question). It hides the command's output and prints values
through the same redaction as everything else. Use `--runs 3` for flaky commands. Values
cut short in the trace (strace keeps 200 characters) are taken from your shell when they
match, and left out otherwise. A failing side captured on another machine (CI) may not
reproduce here; verify then says so instead of guessing.

## Which environment variables does the program read?

strace sees system calls, and reading an environment variable is not one, so a plain
comparison can only say which variables *differ*. Between a developer laptop and CI that is
often a dozen or more, all ranked alike. `capture --trace-env` also records which ones the
program actually reads:

```text
reprotrace capture --label local --trace-env -- python app.py
```

It injects two small helpers into the traced command only: a `getenv()`/`secure_getenv()`
wrapper loaded with `LD_PRELOAD` (compiled from C on first use, so it needs `cc`; cached in
`~/.cache/reprotrace/`), and a start-up hook for Python, whose `os.environ` never calls
`getenv()`. Each read is written into the strace recording itself as a harmless failing
`access("/.reprotrace-env/NAME")` call, so it lands under the right process, in order.

In the comparison, a differing variable that the program read gets full weight and its read
time counts like any other event. If the record is complete, a variable it never read
drops to info. The helpers are stripped from the comparison, so a traced side compares
cleanly with an untraced one. On a real pair where a missing `APP_MODE` broke a Python
script and 12 other variables also differed, the cause went from a 12-way tie (all
WARNING) to first on its own (CRITICAL), and 8 never-read variables dropped to info.

The record is marked incomplete, and nothing is ranked lower, when it cannot be trusted: a
shell ran (shells expand `$VAR` from their own copy), a program ignored `LD_PRELOAD`
(statically linked, e.g. Go, or setuid), Python ran with `-I`, `-E` or `-S`, or the program
read the whole environment at once (`os.environ.copy()`). Reads inside glibc itself (`TZ`,
`LANG`/`LC_*`, `PATH` in `execvp`, `LD_*`) are invisible to the wrapper, so those
variables are never called unread.

## Comparing CI with your machine

[`docs/CI.md`](https://github.com/Ketan-Verma21/ReproTrace/blob/main/docs/CI.md) shows how to capture the command in GitHub Actions, download the
run folders as an artifact, and compare them with a capture from your machine. The workflow
in `.github/workflows/ci.yml` includes a working example.

## Privacy

strace records the full environment of the traced command, so `raw.strace` files can
contain secrets (tokens, keys) from your shell. They stay in `.reprotrace/runs/` and are never
uploaded by ReproTrace. Terminal output, `meta.json` and reports redact secret-looking values,
but review raw traces before sharing them, and keep `.reprotrace/` out of version control.

## Evaluation

`eval/scenarios/` holds eight failures planted in pairs of Docker images (missing CA bundle,
time zone, locale, missing environment variable, dependency version, file permission,
missing program on `PATH`, missing config file). One command builds the images, captures both
sides, compares them and scores where the planted cause ranks (needs Docker; about 5-10
minutes):

```text
python eval/run_eval.py --update-readme
```

<!-- eval:start -->
Measured 2026-10-21 with `python eval/run_eval.py` (3 runs per side).

| Scenario | Cause rank | Top 3 | Divergences | Ranked above cause | Warnings | Runs needed | Rank with 1 run | Tracing overhead |
|---|---|---|---|---|---|---|---|---|
| dependency_version | 1 | yes | 9 | 0 | 4 | 1 | 1 | 3.1x |
| locale | 1 | yes | 52 | 0 | 3 | 1 | 1 | 2.2x |
| missing_ca_bundle | 1 | yes | 5 | 0 | 1 | 1 | 1 | 2.5x |
| missing_config_file | 1 | yes | 9 | 0 | 1 | 1 | 1 | 3.0x |
| missing_env_var | 1 | yes | 7 | 0 | 1 | 1 | 1 | 3.8x |
| path_binary | 1 | yes | 21 | 0 | 2 | 1 | 1 | 3.6x |
| permission | 1 | yes | 9 | 0 | 1 | 1 | 1 | 3.2x |
| timezone | 1 | yes | 7 | 0 | 3 | 1 | 1 | 3.8x |

**Totals:** top-1 8/8, top-3 8/8.

Scenarios are written by the author of ReproTrace, so these numbers describe these scenarios only; they are not general proof of accuracy. Tracing overhead compares the mean traced run (including strace start-up) with the mean untraced run of the same command; the commands are short, so start-up dominates.
<!-- eval:end -->

## Limitations

- Linux only, and the command must be traceable: inside containers strace may need
  `--cap-add=SYS_PTRACE` (see `docs/CI.md`).
- Tracing slows commands down (about 3-4x on the short evaluation commands, mostly strace
  start-up), so timing-dependent failures may not reproduce under tracing.
- strace cannot see which environment variables a program actually reads; without
  `--trace-env` the environment comparison covers everything passed to the command. With
  it, see the coverage limits above (shells, static binaries, glibc-internal reads).
- The same command line must be captured on both sides; processes are matched by the
  programs they run.
- The ranking is a heuristic tuned on a small set of author-written scenarios. Read the
  evidence, not just the score.
- Run-to-run noise is filtered only for sides captured with two or more runs.
- `verify` tests environment causes only (not missing files or programs), re-runs the
  command in the current folder, and needs the failure to reproduce on this machine.

## Experimental: AI explanation

`reprotrace explain` can send the top-ranked divergences (summaries, reasons, event ids, short
redacted excerpts; never raw traces or the environment) to Google Gemini and add the
returned hypotheses to the report, labeled as AI-generated. Answers that cite evidence not in
the comparison are rejected. It needs `GEMINI_API_KEY` and is not needed for anything else.
On a real local-vs-CI comparison it gave a valid answer that named the actual cause; it has
not been evaluated systematically yet, and the free tier is often overloaded or
rate-limited. Google's free tier may use prompts to improve its products.

## Development

```text
git clone https://github.com/Ketan-Verma21/ReproTrace && cd ReproTrace
python3.11 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest && ruff check .
```

The tests use real strace recordings in `testdata/traces/` (regenerate them with
`testdata/capture_fixtures.sh`); several tests also trace small commands live, so install
strace first.

## License

MIT. See [LICENSE](https://github.com/Ketan-Verma21/ReproTrace/blob/main/LICENSE).
