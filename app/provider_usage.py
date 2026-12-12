"""Provider-specific decoding and a common, honest quota display contract.

Only documented CLI events enter this cache. No credential files or OAuth endpoints.
"""
import math
import time
from datetime import datetime, timezone

BUCKETS = {"five_hour": ("five_hour", "5 hour", 300), "seven_day": ("weekly", "Weekly", 10080),
           "seven_day_opus": ("weekly_opus", "Weekly · Opus", 10080),
           "seven_day_sonnet": ("weekly_sonnet", "Weekly · Sonnet", 10080)}


def number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def claude_limits(event):
    """An absent utilization is unknown, including an allowed or rejected event."""
    if not isinstance(event, dict) or event.get("type") != "rate_limit_event":
        return None
    info = event.get("rate_limit_info")
    if not isinstance(info, dict) or info.get("status") not in ("allowed", "allowed_warning", "rejected"):
        return None
    bucket = info.get("rateLimitType")
    if not isinstance(bucket, str):
        bucket = None
    kind, label, mins = BUCKETS.get(bucket, ("other", "Usage", None))
    utilization = info.get("utilization")
    used = (utilization * 100 if number(utilization) and 0 <= utilization <= 1
            and info.get("isUsingOverage") is not True else None)
    reset = info.get("resetsAt")
    return {"windows": [dict(kind=kind, label=label, duration_mins=mins, used_percent=used, status=info["status"],
                              resets_at=reset if number(reset) and reset > 0 else None)],
            "status": info["status"], "source": "stream-json/rate_limit_event",
            "reached_type": bucket or "unknown" if info["status"] == "rejected" else None,
            "ordinary_usage_allowed": False if info["status"] == "rejected" else None,
            "fetched_at": datetime.now(timezone.utc).isoformat()}


def display_limits(provider, snapshot, *, ttl=300, error="", state="unknown"):
    now = time.time()
    data = dict(snapshot or {})
    try:
        age = now - datetime.fromisoformat(data["fetched_at"].replace("Z", "+00:00")).timestamp()
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError, OSError):
        age = float("inf")
    stale = age < 0 or age >= ttl
    windows = []
    # Keep both expected windows visible, even if the provider has never reported them.
    raw_windows = data.get("windows", [])
    for kind, label in (("five_hour", "5 hour"), ("weekly", "Weekly")):
        if not any(w.get("kind") == kind for w in raw_windows):
            raw_windows = [*raw_windows, dict(kind=kind, label=label, used_percent=None, resets_at=None)]
    for raw in raw_windows:
        w = dict(raw)
        expired = number(w.get("resets_at")) and w["resets_at"] <= now
        used = w.get("used_percent")
        remaining = max(0, 100 - used) if number(used) and 0 <= used <= 100 and not stale and not expired and not error else None
        w.update(remaining_percent=remaining, stale=stale or expired,
                 color="unknown" if remaining is None else "ok" if remaining >= 50 else "warm" if remaining >= 20 else "hot")
        windows.append(w)
    return {**data, "provider": provider, "windows": windows, "stale": stale,
            "available": any(w["remaining_percent"] is not None for w in windows),
            "state": "error" if error else "stale" if snapshot and stale else state,
            "error": error, "fetched_at": data.get("fetched_at"),
            "source": data.get("source", "account/rateLimits/read" if provider == "codex" else "stream-json")}


class ClaudeUsage:
    """Event-loop-owned atomic snapshots; each bucket retains its own timestamp."""
    def __init__(self, db):
        import json
        self.db = db
        try:
            self.snapshot = json.loads(db.get_settings("usage.").get("usage.claude", "null"))
        except (ValueError, TypeError):
            self.snapshot = None
        if (not isinstance(self.snapshot, dict) or not isinstance(self.snapshot.get("windows"), list)
                or any(not isinstance(w, dict) or not isinstance(w.get("kind"), str) for w in self.snapshot["windows"])):
            self.snapshot = None

    def update(self, event):
        import json
        parsed = claude_limits(event)
        if parsed is None:
            return
        prev = self.snapshot or {}
        incoming = parsed["windows"][0]
        incoming["fetched_at"] = parsed["fetched_at"]
        windows = [w for w in prev.get("windows", []) if w["kind"] != incoming["kind"]]
        parsed["windows"] = [*windows, incoming]
        self.snapshot = parsed
        self.db.set_setting("usage.claude", json.dumps(parsed))

    def view(self, metadata):
        result = display_limits("claude", self.snapshot, error=metadata.get("error", ""), state=metadata.get("state", "unknown"))
        # A new five-hour event must not refresh a week-old weekly percentage.
        for i, window in enumerate((self.snapshot or {}).get("windows", [])):
            individual = display_limits("claude", {"windows": [window], "fetched_at": window.get("fetched_at")}, error=metadata.get("error", ""))
            result["windows"][i] = individual["windows"][0]
        result["available"] = any(w["remaining_percent"] is not None for w in result["windows"])
        rejected = [w["kind"] for w in result["windows"] if w.get("status") == "rejected" and not w["stale"]]
        result["reached_type"] = ", ".join(rejected) or None
        result["ordinary_usage_allowed"] = False if rejected else None
        return {**result, "version": metadata.get("version"), "auth_state": metadata.get("state", "unknown")}
