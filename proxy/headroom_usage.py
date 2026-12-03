"""Per-session Headroom usage, built from the sidecar's request history.

The sidecar keeps no session id. Its own "display session" rolls over after a period of
inactivity, so sessions here are rebuilt the same way: consecutive history rows closer than
``gap_minutes`` apart belong to one session.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

DEFAULT_GAP_MINUTES = 60

_SUM_FIELDS = (
    "total_tokens_saved",
    "compression_savings_usd",
    "cache_read_tokens",
    "cache_savings_usd",
    "total_input_tokens",
    "total_input_cost_usd",
    "output_tokens",
    "output_savings_usd",
    "tool_tokens_saved",
)


def _parse(ts: str) -> datetime | None:
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _iso(d: datetime) -> str:
    return d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def group_sessions(
    history: list[dict[str, Any]],
    gap_minutes: int = DEFAULT_GAP_MINUTES,
) -> list[dict[str, Any]]:
    """Split history rows into sessions, newest first.

    Rows without a parseable timestamp are skipped. Each session reports its request count,
    summed token and cost figures, the models and agents seen, and a savings percentage
    computed from tokens saved over input tokens (input + saved).
    """
    gap = timedelta(minutes=gap_minutes)
    rows = []
    for row in history or []:
        when = _parse(row.get("timestamp"))
        if when is not None:
            rows.append((when, row))
    rows.sort(key=lambda pair: pair[0])

    sessions: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    last: datetime | None = None
    for when, row in rows:
        if current is None or last is None or when - last > gap:
            current = _new_session(when)
            sessions.append(current)
        last = when
        current["_last"] = when
        current["requests"] += 1
        for field in _SUM_FIELDS:
            current[field] += float(row.get(field) or 0)
        current["models"].add(str(row.get("model") or "unknown"))
        current["agents"].add(str(row.get("agent") or "unknown"))

    out = []
    for s in reversed(sessions):
        last_at = s.pop("_last")
        s["started_at"] = _iso(s["started_at"])
        s["last_activity_at"] = _iso(last_at)
        s["models"] = sorted(s["models"])
        s["agents"] = sorted(s["agents"])
        base = s["total_input_tokens"] + s["total_tokens_saved"]
        s["savings_percent"] = round(100.0 * s["total_tokens_saved"] / base, 2) if base else 0.0
        for field in _SUM_FIELDS:
            if isinstance(s[field], float):
                s[field] = round(s[field], 6)
        out.append(s)
    return out


def _new_session(when: datetime) -> dict[str, Any]:
    session: dict[str, Any] = {
        "started_at": when,
        "requests": 0,
        "models": set(),
        "agents": set(),
    }
    for field in _SUM_FIELDS:
        session[field] = 0.0
    return session
