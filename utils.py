"""Small shared helpers for the payments layer."""

from datetime import datetime, timezone


def utcnow():
    """Return the current UTC time as an ISO-8601 string."""
    return datetime.now(timezone.utc).isoformat()
