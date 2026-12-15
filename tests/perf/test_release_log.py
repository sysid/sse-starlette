"""The release log: its counters, and the line it writes per release. See TESTING.md.

The log measures the cost of a connection with its own code, `benchmarks/benchmarks/counters.py`,
because asv has to run it against old releases, where this test suite does not exist. The
first test keeps that code and the budgets of `test_budgets.py` from drifting apart.
"""

import logging
import sys

import pytest

from benchmarks import report
from benchmarks.benchmarks import counters
from tests.perf.test_budgets import (
    BYTES_BUDGET_PYTHON,
    BYTES_PER_IDLE_CONNECTION,
    BYTES_TOLERANCE,
    LOOP_STEPS_PER_EVENT,
    LOOP_STEPS_PER_RESPONSE,
    TASKS_PER_IDLE_CONNECTION,
)

# What asv prints for `asv continuous --no-only-changed`, shortened to the rows of the log.
ASV_TABLE = """\
| Change   | Before [6adad68b] <v3.8.0>   | After [366bd38c] <v4.0.0>   |   Ratio | Benchmark (Parameter)                             |
|----------|------------------------------|-----------------------------|---------|---------------------------------------------------|
| +        | 301±2ms                      | 355±4ms                     |    1.18 | response.time_complete_2k_responses               |
|          | 51.2±0.8ms                   | 57.9±0.5ms                  |   ~1.13 | response.time_open_and_disconnect_300_connections |
|          | 16                           | 17                          |    1.06 | counters.track_loop_steps_per_response            |
|          | 27.3k                        | 29.1k                       |    1.07 | counters.track_bytes_per_idle_connection          |
|          | 16.8±0.3ms                   | 16.7±0.05ms                 |    0.99 | response.time_control_starlette_stream_20k_chunks |
|          | 1.99±0.06μs                  | 1.97±0.04μs                 |    0.99 | response.time_encode_event                        |
|          | 110±0.3ms                    | 112±2ms                     |    1.01 | response.time_stream_20k_events                   |
|          | 5.0                          | 5.0                         |    1    | counters.track_tasks_per_idle_connection          |
|          | 1.0                          | 1.0                         |    1    | counters.track_loop_steps_per_event               |
""".splitlines()


@pytest.fixture
def library_logging_as_in_production(caplog):
    # As in test_budgets.py: pytest keeps every log record, which would count as memory.
    caplog.set_level(logging.WARNING, logger="sse_starlette")


def test_counters_whenMeasuredForTheLog_thenCountsEqualBudgets():
    assert counters.track_loop_steps_per_response() == LOOP_STEPS_PER_RESPONSE
    assert counters.track_loop_steps_per_event() == LOOP_STEPS_PER_EVENT
    assert counters.track_tasks_per_idle_connection() == TASKS_PER_IDLE_CONNECTION


@pytest.mark.skipif(
    sys.version_info[:2] != BYTES_BUDGET_PYTHON,
    reason="the bytes budget is for Python %d.%d" % BYTES_BUDGET_PYTHON,
)
def test_counters_whenMeasuredForTheLog_thenBytesEqualBudget(
    library_logging_as_in_production,
):
    assert counters.track_bytes_per_idle_connection() == pytest.approx(
        BYTES_PER_IDLE_CONNECTION, rel=BYTES_TOLERANCE
    )


def test_logLine_whenReleaseHasPredecessor_thenCountersAndRatiosToPredecessor():
    line = report.log_line(
        "v4.0.0", "2026-12-15", "2026-12-16", ASV_TABLE, predecessor="v3.8.0"
    )

    assert line == (
        "| v4.0.0 | 2026-12-15 | 2026-12-16 | 17 | 1.0 | 5.0 | 29.1k |"
        " v3.8.0 | 1.18 + | 1.13 | 1.01 | 0.99 | 0.99 |"
    )


def test_logLine_whenFirstReleaseOfLog_thenCountersOfBeforeColumnAndNoRatios():
    line = report.log_line(
        "v3.8.0", "2026-12-13", "2026-12-16", ASV_TABLE, predecessor=None
    )

    assert (
        line
        == "| v3.8.0 | 2026-12-13 | 2026-12-16 | 16 | 1.0 | 5.0 | 27.3k | | | | | | |"
    )


def test_logLine_whenBenchmarkFailedForRelease_thenCellSaysSo():
    table = [
        line.replace("| +  ", "| x  ")
        .replace("| 355±4ms ", "| failed  ")
        .replace("|    1.18 |", "|     n/a |")
        for line in ASV_TABLE
    ]

    line = report.log_line(
        "v4.0.0", "2026-12-15", "2026-12-16", table, predecessor="v3.8.0"
    )

    assert "| v3.8.0 | n/a x |" in line


def test_recordedReleases_whenLogHasLines_thenTheirFirstCells():
    log = report.LOG_HEADER + [
        "| v3.8.0 | 2026-12-13 | 2026-12-16 | 16 | 1.0 | 5.0 | 27.3k | | | | | | |",
        "| v4.0.0 | 2026-12-15 | 2026-12-16 | 17 | 1.0 | 5.0 | 29.1k |"
        " v3.8.0 | 1.18 + | 1.13 | 1.01 | 0.99 | 0.99 |",
    ]

    assert report.recorded_releases(log) == {"v3.8.0", "v4.0.0"}


def test_logHeader_whenRead_thenOneHeadingPerCellOfALine():
    line = report.log_line(
        "v4.0.0", "2026-12-15", "2026-12-16", ASV_TABLE, predecessor="v3.8.0"
    )

    assert report.LOG_HEADER[-2].count("|") == line.count("|")
    assert report.LOG_HEADER[-1].count("|") == line.count("|")
