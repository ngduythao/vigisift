"""Whether alerts still flow end to end, for a monitor such as Gatus (deploy/gatus)."""

from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# A site counts as unreachable after this many reconcile cycles without a successful read of
# its Frigate API (features/alerts/reconcile.py advances `sites.synced_until`).
STALE_AFTER_CYCLES = 3
# Frigate gives the VLM 120 s, so a summary still missing this long after a review ended is lost.
SUMMARY_GRACE_MIN = 10
# Reviews that ended in this window, before the grace period, are counted.
SUMMARY_WINDOW_MIN = 60


@dataclass(frozen=True)
class PipelineStatus:
    stale_sites: list[str]
    # Alerts (not detections) that ended in the window, and those of them with no summary.
    ended: int
    missing: int

    @property
    def summaries_ok(self) -> bool:
        # A lone timeout is noise; the VLM down or overloaded leaves most alerts bare.
        return self.missing * 2 <= self.ended

    def as_json(self) -> dict[str, object]:
        return {
            "stale_sites": self.stale_sites,
            "summaries": {"ended": self.ended, "missing": self.missing, "ok": self.summaries_ok},
        }


async def pipeline_status(session: AsyncSession, reconcile_interval_sec: float) -> PipelineStatus:
    stale = await session.execute(
        text(
            "SELECT id FROM sites WHERE synced_until IS NULL"
            " OR synced_until < now() - make_interval(secs => :stale) ORDER BY id"
        ),
        {"stale": reconcile_interval_sec * STALE_AFTER_CYCLES},
    )
    # The `started_at` bound lets the index skip old alerts; no review lasts a day.
    counts = (
        await session.execute(
            text(
                "SELECT count(*) AS ended, count(*) FILTER (WHERE summary IS NULL) AS missing"
                " FROM camera_alerts WHERE severity = 'alert'"
                " AND started_at > now() - interval '1 day'"
                " AND ended_at BETWEEN now() - make_interval(mins => :since)"
                " AND now() - make_interval(mins => :until)"
            ),
            {"since": SUMMARY_GRACE_MIN + SUMMARY_WINDOW_MIN, "until": SUMMARY_GRACE_MIN},
        )
    ).one()
    return PipelineStatus(list(stale.scalars()), counts.ended, counts.missing)
