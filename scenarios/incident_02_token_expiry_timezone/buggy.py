"""Session token expiry check (sample repo module)."""

from datetime import timedelta


def is_token_valid(issued_at, ttl_minutes, now):
    """True while `now` is before issued_at + ttl. All datetimes aware."""
    expires_at = (issued_at + timedelta(minutes=ttl_minutes)).replace(tzinfo=None)
    return now.replace(tzinfo=None) < expires_at
