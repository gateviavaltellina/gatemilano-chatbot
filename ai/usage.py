"""Payload-free AI metering, shared by every production Anthropic call.

List-price estimates (USD, 2026-11-24), not invoices. Unknown models, missing
usage and unspecified cache TTLs remain explicitly unpriced. No customer text.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
import sqlite3
import time

from config import settings

logger = logging.getLogger(__name__)
TOKEN_FIELDS = ("input_fresh", "cache_read", "cache_write_5m", "cache_write_1h",
                "cache_write_unknown", "output")
# https://platform.claude.com/docs/en/about-claude/pricing
RATES = {"claude-sonnet-5": (2, .2, 2.5, 4, 0, 10),
         "claude-haiku-4-5": (1, .1, 1.25, 2, 0, 5)}


def _get(obj, key, default=None):
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _path():
    return Path(settings.persist_dir) / "ai_usage.sqlite3" if settings.persist_dir else None


def _persist(row):
    path = _path()
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path, timeout=2) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS usage (ts REAL NOT NULL, data TEXT NOT NULL)")
        conn.execute("CREATE INDEX IF NOT EXISTS usage_ts ON usage(ts)")
        conn.execute("INSERT INTO usage VALUES (?, ?)", (row["ts"], json.dumps(row)))
        conn.execute("DELETE FROM usage WHERE ts < ?", (time.time() - 90 * 86400,))


def _record(row):
    # This function must never turn a successful customer response into an error.
    try:
        logger.info("AI_USAGE %s", json.dumps(row, separators=(",", ":")))
        _persist(row)
    except Exception as exc:
        logger.warning("AI_USAGE storage failure: %s", type(exc).__name__)


async def tracked_create(client, *, operation, channel="internal", venue="unspecified", **kwargs):
    started = time.monotonic()
    row = dict(ts=time.time(), operation=operation, channel=channel, venue=venue,
               model=kwargs.get("model", "unknown"), status="error", estimated_usd=None,
               usage_known=False, **{k: 0 for k in TOKEN_FIELDS})
    try:
        response = await client.messages.create(**kwargs)
    except Exception as exc:
        row["error_type"] = type(exc).__name__
        row["latency_ms"] = round((time.monotonic() - started) * 1000)
        _record(row)
        raise
    # Metering is best effort, including responses from future SDK versions.
    try:
        row["status"] = "ok"
        row["model"] = _get(response, "model") or row["model"]
        usage = _get(response, "usage")
        row["usage_known"] = usage is not None
        row["input_fresh"] = int(_get(usage, "input_tokens", 0) or 0)
        row["cache_read"] = int(_get(usage, "cache_read_input_tokens", 0) or 0)
        row["output"] = int(_get(usage, "output_tokens", 0) or 0)
        creation = _get(usage, "cache_creation")
        row["cache_write_5m"] = int(_get(creation, "ephemeral_5m_input_tokens", 0) or 0)
        row["cache_write_1h"] = int(_get(creation, "ephemeral_1h_input_tokens", 0) or 0)
        row["cache_write_unknown"] = max(0, int(_get(usage, "cache_creation_input_tokens", 0) or 0)
                                          - row["cache_write_5m"] - row["cache_write_1h"])
        rates = RATES.get(row["model"])
        if row["usage_known"] and rates and not row["cache_write_unknown"]:
            row["estimated_usd"] = sum(row[k] * p for k, p in zip(TOKEN_FIELDS, rates)) / 1e6
    except Exception as exc:
        logger.warning("AI_USAGE metering failure: %s", type(exc).__name__)
        row["estimated_usd"] = None
        row["metering_error"] = type(exc).__name__
    row["latency_ms"] = round((time.monotonic() - started) * 1000)
    _record(row)
    return response


def report(days=7):
    """Read-only aggregate, safe to expose only behind the existing debug auth."""
    days = max(1, min(90, days))
    path = _path()
    rows = []
    if path and path.exists():
        with sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2) as conn:
            rows = [json.loads(x[0]) for x in conn.execute(
                "SELECT data FROM usage WHERE ts >= ? ORDER BY ts", (time.time() - days * 86400,))]
    groups = {}
    for r in rows:
        key = tuple(r[k] for k in ("operation", "channel", "venue", "model"))
        if key not in groups:
            groups[key] = dict(zip(("operation", "channel", "venue", "model"), key),
                calls=0, errors=0, unpriced_calls=0, estimated_usd=0,
                **{k: 0 for k in TOKEN_FIELDS})
        group = groups[key]
        group["calls"] += 1
        group["errors"] += r["status"] != "ok"
        group["unpriced_calls"] += r["estimated_usd"] is None
        group["estimated_usd"] += r["estimated_usd"] or 0
        for k in TOKEN_FIELDS:
            group[k] += r[k]
    return dict(days=days, persistence_enabled=path is not None, calls=len(rows),
                first_record_at=rows[0]["ts"] if rows else None,
                estimated_usd=sum(r["estimated_usd"] or 0 for r in rows),
                unpriced_calls=sum(r["estimated_usd"] is None for r in rows),
                pricing_as_of="2026-11-24", groups=list(groups.values()))
