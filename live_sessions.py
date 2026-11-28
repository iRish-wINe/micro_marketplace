
"""Live session lifecycle helpers shared by the marketplace and Creator Studio."""

from datetime import datetime, timedelta, timezone

# Maximum duration of every live session: 20 minutes.
LIVE_SESSION_DURATION = timedelta(minutes=20)


def _stamp(moment):
    """Return a consistent UTC ISO timestamp."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)

    return moment.astimezone(timezone.utc).isoformat()


def end_expired_live_sessions(query_db, now=None):
    """Close expired live sessions and return the sessions closed.

    Safe to call repeatedly.
    Preserves vendor notifications in app.py.
    """
    moment = now or datetime.now(timezone.utc)
    stamp = _stamp(moment)

    rows = query_db(
        """
        SELECT id, title, vendor_id, channel_name, ends_at
        FROM live_sessions
        WHERE status = 'live' AND ends_at <= ?
        """,
        (stamp,),
    ) or []

    closed = []

    for row in rows:
        updated = query_db(
            """
            UPDATE live_sessions
            SET status = 'ended', ended_at = ?
            WHERE id = ? AND status = 'live' AND ends_at <= ?
            """,
            (stamp, row["id"], stamp),
        )

        if updated:
            closed.append(dict(row))

    return closed
