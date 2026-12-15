#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Compare the timings of two commits with asv and print the table. See TESTING.md.

    benchmarks/report.py compare                  # main against HEAD
    benchmarks/report.py compare v3.8.0 HEAD      # any two commits, tags or branches
    benchmarks/report.py noise --repetitions 10   # HEAD against a copy of itself
    benchmarks/report.py log                      # releases missing from releases.md

asv benchmarks commits, not the working tree: commit a change before measuring it.

`noise` answers how large a difference this machine reports when nothing changed. It compares
HEAD with a second commit object that has the same tree. That object is made with
`git commit-tree`: no branch, no ref and nothing in the working tree changes.

`log` appends one line per release to benchmarks/releases.md: its counts, and its timings
as ratios to the release before it. Each release is compared with its predecessor in one
asv run, so the two are measured in alternating rounds on the same machine. The log is
recorded in CI only, so that all of its lines come from the same kind of machine.

The exit code is 0 whenever a table was produced, whatever the table says: this is a report,
not a gate. In GitHub Actions the tables also go to the job summary.

Writes benchmarks/.asv/ (environments and results, git-ignored) and ~/.asv-machine.json.
"""

import argparse
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
# One Python for asv itself and for the environments it builds (asv.conf.json).
ASV = ["uvx", "--python", "3.15", "asv@0.6.6"]
# asv stores results under the machine's name and defaults to the hostname. A hostname does
# not belong in results that may be committed to a public repository later.
MACHINE = "ci" if os.environ.get("CI") else "local"

LOG = HERE / "releases.md"
# The oldest release the log starts from when nothing else is asked for.
FIRST_RELEASE = "v3.0.0"
# Benchmark and column heading. Of a count the log keeps the value, of a timing the ratio.
COUNTERS = [
    ("counters.track_loop_steps_per_response", "Loop steps per response"),
    ("counters.track_loop_steps_per_event", "Loop steps per event"),
    ("counters.track_tasks_per_idle_connection", "Tasks per idle connection"),
    ("counters.track_bytes_per_idle_connection", "Bytes per idle connection"),
]
TIMINGS = [
    ("response.time_complete_2k_responses", "Complete 2k responses"),
    (
        "response.time_open_and_disconnect_300_connections",
        "Open and disconnect 300 connections",
    ),
    ("response.time_stream_20k_events", "Stream 20k events"),
    ("response.time_encode_event", "Encode an event"),
    ("response.time_control_starlette_stream_20k_chunks", "Control: Starlette stream"),
]
LOG_COLUMNS = [
    "Release",
    "Released",
    "Measured",
    *[heading for _benchmark, heading in COUNTERS],
    "Timings against",
    *[heading for _benchmark, heading in TIMINGS],
]
# The table has to stay the last thing in the file: a new release is one appended line.
LOG_HEADER = [
    "# Performance of the releases",
    "",
    "One line per release, appended by `benchmarks/report.py log` in the `perf-log` workflow.",
    "Do not edit by hand. How to read it: `TESTING.md`.",
    "",
    "- **Counts** are exact. They compare down the whole table, as long as the dependencies",
    "  are the same: see the last point.",
    '- **Timings** are ratios to the release in "Timings against", measured in alternating',
    "  rounds in the same job. Above 1 means slower. `+` or `-` marks a difference that asv",
    "  considers significant. Read the control first: it runs none of this library's code,",
    "  so a ratio other than about 1.00 there means the run was disturbed.",
    "- Every release is measured on a GitHub runner with Python 3.15 and the newest",
    '  dependencies of the day in "Measured", not with those of its own time.',
    "",
    "| " + " | ".join(LOG_COLUMNS) + " |",
    "|" + "---|" * len(LOG_COLUMNS),
]


def git(*args, **environment):
    completed = subprocess.run(
        ["git", *args],
        cwd=HERE,
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, **environment},
    )
    return completed.stdout.strip()


def copy_of(commit):
    """A second commit object with the tree of `commit`: the same code under another hash."""
    date = git("show", "--no-patch", "--format=%cI", commit)
    # Fixed identity and date: the same commit always gets the same copy, on any machine.
    identity = {
        "GIT_AUTHOR_NAME": "benchmark",
        "GIT_AUTHOR_EMAIL": "benchmark@localhost",
        "GIT_AUTHOR_DATE": date,
        "GIT_COMMITTER_NAME": "benchmark",
        "GIT_COMMITTER_EMAIL": "benchmark@localhost",
        "GIT_COMMITTER_DATE": date,
    }
    message = "Copy for the noise run: same tree as its parent"
    return git(
        "commit-tree", f"{commit}^{{tree}}", "-p", commit, "-m", message, **identity
    )


def compare(base, head):
    """Benchmarks both commits in alternating rounds. Returns asv's table and its verdict."""
    command = [*ASV, "continuous", "--machine", MACHINE, "--interleave-rounds"]
    command += ["--no-only-changed", base, head]
    asv = subprocess.Popen(
        command, cwd=HERE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
    )
    table, verdict = [], []
    for line in asv.stdout:
        print(line, end="", flush=True)
        if line.startswith("|"):
            table.append(line.rstrip())
        elif table and line.strip():
            verdict.append(line.strip())
    exit_code = asv.wait()
    if not table:
        sys.exit(f"asv produced no comparison (exit code {exit_code})")
    return table, verdict


def cells(table):
    """(change, before, after, ratio, benchmark) of every result row, as asv printed them."""
    for line in table[2:]:
        yield [cell.strip() for cell in line.strip("|").split("|")]


def rows(table):
    """(change, ratio, benchmark) of every result row; rows without a ratio are left out."""
    for change, _before, _after, ratio, benchmark in cells(table):
        try:
            # asv prefixes a ratio it does not consider significant with "~".
            yield change, float(ratio.lstrip("~")), benchmark
        except ValueError:
            continue


def publish(lines):
    text = "\n".join(lines) + "\n"
    print(text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as file:
            file.write(text)


def report_comparison(base_name, head_name):
    # ^{commit}: for an annotated tag, the commit it points to, not the tag object.
    base = git("rev-parse", base_name + "^{commit}")
    head = git("rev-parse", head_name + "^{commit}")
    table, verdict = compare(base, head)
    publish(
        [
            f"### Timings: `{base_name}` ({base[:8]}) against `{head_name}` ({head[:8]})",
            "",
            *table,
            "",
            *verdict,
            "",
            "Ratio above 1 means slower. Read `time_control_starlette_stream_20k_chunks`"
            " first: it runs none of this library's code, so a ratio other than about 1.00"
            " there means the run was disturbed.",
        ]
    )


def report_noise(repetitions):
    head = git("rev-parse", "HEAD")
    copy = copy_of(head)
    ratios, flagged, tables = {}, {}, []
    for repetition in range(1, repetitions + 1):
        table, verdict = compare(head, copy)
        tables += [f"Repetition {repetition}", "", *table, "", *verdict, ""]
        for change, ratio, benchmark in rows(table):
            ratios.setdefault(benchmark, []).append(ratio)
            flagged[benchmark] = flagged.get(benchmark, 0) + (change != "")
    publish(
        [
            f"### Noise: {head[:8]} against a copy of itself, {repetitions} repetitions",
            "",
            "Both sides are the same code, so every ratio other than 1.00 is noise.",
            "",
            "| Benchmark | Lowest ratio | Highest ratio | Reported as changed |",
            "|---|---:|---:|---:|",
            *[
                f"| {benchmark} | {min(values):.2f} | {max(values):.2f} |"
                f" {flagged[benchmark]} of {len(values)} |"
                for benchmark, values in sorted(ratios.items())
            ],
            "",
            "<details><summary>All repetitions</summary>",
            "",
            *tables,
            "</details>",
        ]
    )


def log_line(release, released, measured, table, predecessor):
    """The line of `release` in the log, from asv's comparison with its predecessor.

    `predecessor=None` is for the first release of the log. It is the "before" side of the
    first comparison, and it has no release to give a ratio to.
    """
    results = {
        benchmark: (change, before, after, ratio)
        for change, before, after, ratio, benchmark in cells(table)
    }
    value = 2 if predecessor else 1
    counts = [results[benchmark][value] for benchmark, _heading in COUNTERS]
    ratios = []
    for benchmark, _heading in TIMINGS:
        change, _before, _after, ratio = results[benchmark]
        try:
            # asv prefixes a ratio it does not consider significant with "~".
            ratio = f"{float(ratio.lstrip('~')):.2f}"
        except ValueError:
            pass  # "n/a": the benchmark failed for one of the two releases
        ratios.append(f"{ratio} {change}".strip() if predecessor else "")
    line = [release, released, measured, *counts, predecessor or "", *ratios]
    return "|" + "".join(f" {cell} |" if cell else " |" for cell in line)


def recorded_releases(log_lines):
    return {line.split("|")[1].strip() for line in log_lines if line.startswith("| v")}


def releases_since(first):
    tags = git("tag", "--list", "v*", "--merged", "HEAD", "--sort=version:refname")
    tags = tags.split()
    if first not in tags:
        sys.exit(f"{first} is not a release tag in the history of HEAD")
    return tags[tags.index(first) :]


def record_releases(first, log):
    """Appends the releases from `first` on that the log does not have yet."""
    if not log.exists():
        log.write_text("\n".join(LOG_HEADER) + "\n")
    recorded = recorded_releases(log.read_text().splitlines())
    measured = datetime.now(timezone.utc).date().isoformat()
    releases = releases_since(first)
    new_lines = []
    for predecessor, release in zip(releases, releases[1:]):
        if release in recorded:
            continue
        table, _verdict = compare(
            git("rev-parse", predecessor + "^{commit}"),
            git("rev-parse", release + "^{commit}"),
        )
        lines = []
        for tag, against in ((predecessor, None), (release, predecessor)):
            if tag not in recorded:
                released = git("show", "--no-patch", "--format=%cs", tag + "^{commit}")
                lines.append(log_line(tag, released, measured, table, against))
                recorded.add(tag)
        # One release at a time: what is measured is kept if a later release fails.
        with log.open("a") as file:
            file.write("\n".join(lines) + "\n")
        new_lines += lines
    if new_lines:
        publish(["### Release log: new lines", "", *LOG_HEADER[-2:], *new_lines])
    else:
        publish(["### Release log: no release is missing"])


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    compare_parser = commands.add_parser("compare", help="two commits")
    compare_parser.add_argument("base", nargs="?", default="main")
    compare_parser.add_argument("head", nargs="?", default="HEAD")
    noise_parser = commands.add_parser("noise", help="HEAD against a copy of itself")
    noise_parser.add_argument("--repetitions", type=int, default=10)
    log_parser = commands.add_parser("log", help="releases missing from the log")
    log_parser.add_argument("--since", default=FIRST_RELEASE, help="first release")
    log_parser.add_argument("--output", type=Path, default=LOG, help="the log file")
    args = parser.parse_args()

    if args.command == "log" and args.output == LOG and MACHINE != "ci":
        sys.exit(
            f"{LOG.name} is recorded in CI, so that all lines come from the same kind of"
            " machine. To try the log here, pass --output with another file."
        )

    if git("status", "--porcelain", "--", "../sse_starlette"):
        print("WARNING: sse_starlette has uncommitted changes. They are not measured.")
    subprocess.run(
        [*ASV, "machine", "--machine", MACHINE, "--yes"], cwd=HERE, check=True
    )
    if args.command == "compare":
        report_comparison(args.base, args.head)
    elif args.command == "noise":
        report_noise(args.repetitions)
    else:
        record_releases(args.since, args.output)


if __name__ == "__main__":
    main()
