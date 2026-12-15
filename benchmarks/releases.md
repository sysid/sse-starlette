# Performance of the releases

One line per release, appended by `benchmarks/report.py log` in the `perf-log` workflow.
Do not edit by hand. How to read it: `TESTING.md`.

- **Counts** are exact. They compare down the whole table, as long as the dependencies
  are the same: see the last point.
- **Timings** are ratios to the release in "Timings against", measured in alternating
  rounds in the same job. Above 1 means slower. `+` or `-` marks a difference that asv
  considers significant. Read the control first: it runs none of this library's code,
  so a ratio other than about 1.00 there means the run was disturbed.
- Every release is measured on a GitHub runner with Python 3.15 and the newest
  dependencies of the day in "Measured", not with those of its own time.

| Release | Released | Measured | Loop steps per response | Loop steps per event | Tasks per idle connection | Bytes per idle connection | Timings against | Complete 2k responses | Open and disconnect 300 connections | Stream 20k events | Encode an event | Control: Starlette stream |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
