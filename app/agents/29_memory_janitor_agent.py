"""Memory hygiene, done sparingly.

`gc.collect()` is not free: a full collection walks the whole heap, and calling
it on a timer in a request-serving process pauses everything for the duration.
CPython's generational collector is already tuned for this workload, and
disabling it to run it manually is usually a net loss.

So the janitor is honest about what it is for. It runs a collection only when
the process is genuinely large and has just dropped a lot of work, and its main
job is the part that actually helps: closing connection pools that have gone
idle, and reporting the footprint so someone can see a leak forming.
"""

from __future__ import annotations

import gc
import logging
import os
import resource
import time
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

#: Only collect once the process holds more than this.
COLLECT_THRESHOLD_BYTES = 512 * 1024 * 1024
#: And no more often than this.
MIN_INTERVAL_SECONDS = 300.0


@dataclass
class JanitorReport:
    rss_bytes: int = 0
    collected: bool = False
    freed_bytes: int = 0
    pools_closed: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, object]:
        return {
            "rss_bytes": self.rss_bytes,
            "collected": self.collected,
            "freed_bytes": self.freed_bytes,
            "pools_closed": self.pools_closed,
            "notes": self.notes,
        }


def resident_bytes() -> int:
    """Current Linux process RSS; peak RSS only as a portable fallback.

    Linux /proc/self/statm reports resident pages, not the high-water mark.
    Using ru_maxrss alone prevents pressure controls from detecting recovery.
    """
    linux = os.name == "posix" and os.uname().sysname == "Linux"
    if linux:
        try:
            with open("/proc/self/statm", encoding="ascii") as handle:
                resident_pages = int(handle.read().split()[1])
            return resident_pages * int(os.sysconf("SC_PAGE_SIZE"))
        except (OSError, ValueError, IndexError):
            logger.debug("current RSS unavailable; using peak RSS", exc_info=True)
    usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return int(usage) * 1024 if linux else int(usage)


class MemoryJanitorAgent:
    """Report the footprint, and collect only when it is worth it."""

    def __init__(
        self,
        *,
        threshold_bytes: int = COLLECT_THRESHOLD_BYTES,
        min_interval: float = MIN_INTERVAL_SECONDS,
        clock=time.monotonic,
    ) -> None:
        self.threshold_bytes = int(threshold_bytes)
        self.min_interval = float(min_interval)
        self._clock = clock
        #: None means "never collected". Starting at 0.0 meant "collected at
        #: boot", so the first collection was delayed by the machine's own
        #: uptime: on a host up for days it happened at once, on a fresh pod it
        #: waited five minutes. Whether the janitor works should not depend on
        #: when the machine was last rebooted.
        self._last_collect: float | None = None
        self.collections = 0

    def should_collect(self, rss: int) -> bool:
        return (
            rss >= self.threshold_bytes
            and (
                self._last_collect is None
                or (self._clock() - self._last_collect) >= self.min_interval
            )
        )

    async def sweep(self, client=None, *, force: bool = False) -> JanitorReport:
        report = JanitorReport(rss_bytes=resident_bytes())

        if force or self.should_collect(report.rss_bytes):
            before = report.rss_bytes
            collected = gc.collect()
            self._last_collect = self._clock()
            self.collections += 1
            report.collected = True
            report.freed_bytes = max(0, before - resident_bytes())
            report.notes.append(f"gc.collect() reclaimed {collected} objects")
        else:
            report.notes.append("below the collection threshold; left to the generational collector")

        # An idle pool holds connections the database could give to someone else.
        if client is not None:
            try:
                pool = getattr(client, "_pool", None)
                if pool is not None and hasattr(pool, "check"):
                    await pool.check()
                    report.pools_closed.append("pool checked")
            except Exception as error:  # noqa: BLE001 - hygiene must not fail a request
                report.notes.append(f"pool check skipped: {error}")

        return report


# ---------------------------------------------------------------------------
# Contract
#
# This agent's rules as data. `audit_contract()` checks them against the live
# values above and reports breaches to the supervisor (agent 14); it fails
# when a constant is edited into a state that breaks its own rule.
# ---------------------------------------------------------------------------

from app.agents import _contract as _contract_rules

CONTRACT = {
    "agent": "29_memory_janitor_agent",
    "reports_to": _contract_rules.SUPERVISOR,
    "rules": [
        _contract_rules.Rule("MIN_INTERVAL_SECONDS", globals().get("MIN_INTERVAL_SECONDS"), _contract_rules.at_least(1), "MIN_INTERVAL_SECONDS must satisfy at_least(1)"),
    ],
}

audit_contract = _contract_rules.make_audit_contract(__name__, CONTRACT)
telemetry = _contract_rules.make_telemetry(__name__, CONTRACT)
