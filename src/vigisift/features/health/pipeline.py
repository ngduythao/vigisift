"""Whether alerts still flow end to end, for a monitor such as Gatus (deploy/gatus)."""

from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# A site counts as unreachable after this many reconcile cycles without a successful read of
# its Frigate API (features/alerts/reconcile.py advances `sites.synced_until`). A new site gets
# as long from when it was added.
STALE_AFTER_CYCLES = 3
# Frigate gives the VLM 120 s, so a summary still missing this long after a review ended is lost.
SUMMARY_GRACE_MIN = 10
# Reviews that ended in this window, before the grace period, are counted.
SUMMARY_WINDOW_MIN = 60
# Only cameras Frigate summarised at least once in this many days: one with summaries off
# isn't missing them. A vision model down this long drops out, and one that never worked is
# never counted: the Ollama check covers this machine's.
SUMMARISED_CAMERA_DAYS = 30
# A lone timeout is noise: a site fails from this many bare alerts, when they are most of them.
MIN_MISSING = 2


@dataclass(frozen=True)
class SiteSummaries:
    site_id: str
    # Alerts (not detections) that ended in the window, and those of them with no summary.
    ended: int
    missing: int

    @property
    def ok(self) -> bool:
        return self.missing < MIN_MISSING or self.missing * 2 <= self.ended


@dataclass(frozen=True)
class PipelineStatus:
    stale_sites: list[str]
    summaries: list[SiteSummaries]

    def as_json(self) -> dict[str, object]:
        return {
            "stale_sites": self.stale_sites,
            "sites_without_summaries": [s.site_id for s in self.summaries if not s.ok],
            "summaries": {
                s.site_id: {"ended": s.ended, "missing": s.missing} for s in self.summaries
            },
        }


async def pipeline_status(session: AsyncSession, reconcile_interval_sec: float) -> PipelineStatus:
    stale = await session.execute(
        text(
            "SELECT id FROM sites WHERE coalesce(synced_until, created_at)"
            " < now() - make_interval(secs => :stale) ORDER BY id"
        ),
        {"stale": reconcile_interval_sec * STALE_AFTER_CYCLES},
    )
    # The `started_at` bounds let the index skip old alerts; no review lasts a day.
    counts = await session.execute(
        text(
            "SELECT a.site_id, count(*) AS ended,"
            " count(*) FILTER (WHERE a.summary IS NULL) AS missing"
            " FROM camera_alerts a WHERE a.severity = 'alert'"
            " AND a.started_at > now() - interval '1 day'"
            " AND a.ended_at BETWEEN now() - make_interval(mins => :since)"
            " AND now() - make_interval(mins => :until)"
            " AND EXISTS (SELECT 1 FROM camera_alerts s"
            " WHERE s.site_id = a.site_id AND s.camera = a.camera AND s.summary IS NOT NULL"
            " AND s.started_at > now() - make_interval(days => :days))"
            " GROUP BY a.site_id ORDER BY a.site_id"
        ),
        {
            "since": SUMMARY_GRACE_MIN + SUMMARY_WINDOW_MIN,
            "until": SUMMARY_GRACE_MIN,
            "days": SUMMARISED_CAMERA_DAYS,
        },
    )
    return PipelineStatus(
        list(stale.scalars()),
        [SiteSummaries(row.site_id, row.ended, row.missing) for row in counts],
    )
