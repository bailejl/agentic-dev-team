"""Print how a local `ci-local.sh` run may use the CPU.

A full local run used to size its pool and its pytest workers from the raw
core count, which held a developer machine at 100% CPU until the gate ended.
The budget is a share of the online cores less the cores the machine is
already keeping busy, so the gate leaves the rest of the machine usable:

    budget = max(MIN_BUDGET, floor(cores * CORE_SHARE - busy))

`busy` is measured over one second: `iostat` on macOS, `/proc/stat` on
Linux. The load average is only the fallback, because it lags a minute behind
and on macOS it also counts threads that use no CPU.

The budget is then split. `chk_hook_units` gets `PYTEST_SHARE` of it as
pytest workers; each worker keeps about `CORES_PER_WORKER` cores busy,
because the suite's tests start git and Python child processes. The other
checks share the cores left over, at least `MIN_OTHER_CHECKS` at a time.
`chk_hook_units` holds one slot of the pool (`PYTEST_SLOTS`); ci-local.sh
runs it first and gives the pool the whole budget once it ends.

`CI_LOCAL_CPU_BUDGET=<n>` replaces the computed budget, raised to
`MIN_BUDGET` when smaller. A value that is not a positive integer is reported
on stderr and ignored.
CI never reads `CI_LOCAL_CPU_BUDGET`: ci-local.sh skips this script when `CI` or
`GITHUB_ACTIONS` is set.

Usage: python3 scripts/ci_cpu_budget.py
Prints three integers: the budget, the pool size while pytest runs (its check
plus the checks beside it), and the pytest worker count. The gate falls back
to its own sizing when this script fails.
"""

from __future__ import annotations

import math
import os
import subprocess
import sys
import time
from collections.abc import Mapping
from fractions import Fraction
from pathlib import Path
from typing import NamedTuple

#: The share of the online cores the gate may keep busy.
CORE_SHARE = 0.75

#: The smallest budget: below it the pool and pytest stop running in parallel.
MIN_BUDGET = 2

#: The core count assumed when the OS does not report one.
FALLBACK_CORES = 2

#: The share of the budget that goes to pytest workers.
PYTEST_SHARE = Fraction(3, 5)

#: The cores one pytest worker keeps busy, its child processes included.
CORES_PER_WORKER = Fraction(7, 5)

#: The pool slots chk_hook_units holds: the first entry of CHECKS in ci-local.sh.
PYTEST_SLOTS = 1

#: The fewest other checks that run beside pytest.
MIN_OTHER_CHECKS = 1

OVERRIDE_VAR = "CI_LOCAL_CPU_BUDGET"

#: How long the CPU is watched before the budget is set.
SAMPLE_SECONDS = 1

#: How much longer than the sample `iostat` may take before it is abandoned.
IOSTAT_GRACE_SECONDS = 5

PROC_STAT = Path("/proc/stat")

#: The indexes of the `/proc/stat` cpu fields that count as not busy: idle
#: and iowait.
_IDLE_FIELD_INDEXES = (3, 4)

#: How many `/proc/stat` cpu fields make up the total: user through steal.
#: guest and guest_nice follow them, already counted inside user and nice
#: (proc(5)).
_TOTAL_FIELD_COUNT = 8


class Plan(NamedTuple):
    budget: int
    jobs: int
    pytest_workers: int


def compute_budget(cores: int, busy: float) -> int:
    """The cores the gate may use on a machine of `cores` cores with `busy`
    cores already in use."""
    return max(MIN_BUDGET, math.floor(cores * CORE_SHARE - busy))


def split_budget(budget_cores: int) -> Plan:
    """Split `budget_cores` between pytest's workers and the checks beside it."""
    pytest_workers = max(MIN_BUDGET, math.floor(budget_cores * PYTEST_SHARE))
    other_checks = max(
        MIN_OTHER_CHECKS,
        budget_cores - math.ceil(pytest_workers * CORES_PER_WORKER),
    )
    return Plan(budget_cores, other_checks + PYTEST_SLOTS, pytest_workers)


def read_override(env: Mapping[str, str]) -> int | None:
    """The budget `CI_LOCAL_CPU_BUDGET` sets, or None when it is unset or
    not a positive integer."""
    raw = env.get(OVERRIDE_VAR, "").strip()
    if not raw:
        return None
    if raw.isascii() and raw.isdigit() and int(raw) > 0:
        return int(raw)
    print(
        f"ci_cpu_budget: ignoring {OVERRIDE_VAR}={raw!r}; it must be a positive integer",
        file=sys.stderr,
    )
    return None


def idle_share_from_iostat(output: str) -> float | None:
    """The idle share of the last sample in `iostat -n 0 -c 2` output, or
    None when the output has no `id` column."""
    rows = [line.split() for line in output.splitlines() if line.strip()]
    header = next((row for row in rows if "id" in row), None)
    if header is None or len(rows[-1]) != len(header):
        return None
    try:
        return float(rows[-1][header.index("id")]) / 100
    except ValueError:
        return None


def idle_share_from_proc_stat(before: str, after: str) -> float | None:
    """The idle share between two reads of `/proc/stat`, or None when either
    read has no aggregate cpu line or no time passed between them."""
    ticks_before, ticks_after = _cpu_ticks(before), _cpu_ticks(after)
    if ticks_before is None or ticks_after is None:
        return None
    total = sum(ticks_after[:_TOTAL_FIELD_COUNT]) - sum(
        ticks_before[:_TOTAL_FIELD_COUNT]
    )
    if total <= 0:
        return None
    idle = sum(
        ticks_after[i] - ticks_before[i]
        for i in _IDLE_FIELD_INDEXES
        if i < min(len(ticks_before), len(ticks_after))
    )
    return idle / total


def _cpu_ticks(stat: str) -> list[int] | None:
    for line in stat.splitlines():
        fields = line.split()
        if fields and fields[0] == "cpu":
            try:
                return [int(value) for value in fields[1:]]
            except ValueError:
                return None
    return None


def busy_cores(
    cores: int, idle_share: float | None, load_average: float | None
) -> float:
    """The cores in use: from the measured idle share when there is one,
    else the 1-minute load average, else 0."""
    if idle_share is not None:
        return cores * (1 - idle_share)
    if load_average is not None:
        return load_average
    return 0.0


def _proc_stat_idle_share() -> float | None:
    try:
        before = PROC_STAT.read_text()
        time.sleep(SAMPLE_SECONDS)
        return idle_share_from_proc_stat(before, PROC_STAT.read_text())
    except OSError:
        return None


def _iostat_idle_share() -> float | None:
    try:
        sample = subprocess.run(
            ["iostat", "-n", "0", "-c", "2", "-w", str(SAMPLE_SECONDS)],
            capture_output=True,
            text=True,
            timeout=SAMPLE_SECONDS + IOSTAT_GRACE_SECONDS,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return idle_share_from_iostat(sample.stdout)


def _load_average() -> float | None:
    try:
        return os.getloadavg()[0]
    except OSError:
        return None


def _measured_idle_share() -> float | None:
    """The idle share over `SAMPLE_SECONDS`, or None when it cannot be read."""
    if PROC_STAT.exists():
        return _proc_stat_idle_share()
    return _iostat_idle_share()


def main() -> int:
    override = read_override(os.environ)
    if override is None:
        cores = os.cpu_count() or FALLBACK_CORES
        busy = busy_cores(cores, _measured_idle_share(), _load_average())
        budget_cores = compute_budget(cores, busy)
    else:
        budget_cores = max(MIN_BUDGET, override)
    print(*split_budget(budget_cores))
    return 0


if __name__ == "__main__":
    sys.exit(main())
