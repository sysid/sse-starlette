#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Compare the timings of two commits with asv and print the table. See TESTING.md.

    benchmarks/report.py compare                  # main against HEAD
    benchmarks/report.py compare v3.8.0 HEAD      # any two commits, tags or branches
    benchmarks/report.py noise --repetitions 10   # HEAD against a copy of itself

asv benchmarks commits, not the working tree: commit a change before measuring it.

`noise` answers how large a difference this machine reports when nothing changed. It compares
HEAD with a second commit object that has the same tree. That object is made with
`git commit-tree`: no branch, no ref and nothing in the working tree changes.

The exit code is 0 whenever a table was produced, whatever the table says: this is a report,
not a gate. In GitHub Actions the tables also go to the job summary.

Writes benchmarks/.asv/ (environments and results, git-ignored) and ~/.asv-machine.json.
"""

import argparse
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
# One Python for asv itself and for the environments it builds (asv.conf.json).
ASV = ["uvx", "--python", "3.15", "asv@0.6.6"]
# asv stores results under the machine's name and defaults to the hostname. A hostname does
# not belong in results that may be committed to a public repository later.
MACHINE = "ci" if os.environ.get("CI") else "local"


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


def rows(table):
    """(change, ratio, benchmark) of every result row; rows without a ratio are left out."""
    for line in table[2:]:
        change, _before, _after, ratio, benchmark = [
            cell.strip() for cell in line.strip("|").split("|")
        ]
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


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    compare_parser = commands.add_parser("compare", help="two commits")
    compare_parser.add_argument("base", nargs="?", default="main")
    compare_parser.add_argument("head", nargs="?", default="HEAD")
    noise_parser = commands.add_parser("noise", help="HEAD against a copy of itself")
    noise_parser.add_argument("--repetitions", type=int, default=10)
    args = parser.parse_args()

    if git("status", "--porcelain", "--", "../sse_starlette"):
        print("WARNING: sse_starlette has uncommitted changes. They are not measured.")
    subprocess.run(
        [*ASV, "machine", "--machine", MACHINE, "--yes"], cwd=HERE, check=True
    )
    if args.command == "compare":
        report_comparison(args.base, args.head)
    else:
        report_noise(args.repetitions)


if __name__ == "__main__":
    main()
