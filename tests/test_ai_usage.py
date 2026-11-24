from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
import json
import pytest

from ai import usage


@pytest.fixture(autouse=True)
def ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(usage.settings, "persist_dir", str(tmp_path))


async def test_tracks_tokens_cost_and_source_without_customer_content(tmp_path):
    response = NS(model="claude-sonnet-5", usage=NS(
        input_tokens=100, output_tokens=20, cache_read_input_tokens=1000,
        cache_creation_input_tokens=300,
        cache_creation=NS(ephemeral_5m_input_tokens=100, ephemeral_1h_input_tokens=200)))
    client = NS(messages=NS(create=AsyncMock(return_value=response)))
    result = await usage.tracked_create(client, operation="mail_triage", channel="email",
        model="claude-sonnet-5", messages=[{"role": "user", "content": "PRIVATE CUSTOMER TEXT"}])
    assert result is response
    report = usage.report()
    row = report["groups"][0]
    assert row["operation"] == "mail_triage" and row["channel"] == "email"
    assert row["calls"] == 1 and row["input_fresh"] == 100
    assert row["estimated_usd"] == pytest.approx(.00165)
    assert "PRIVATE CUSTOMER TEXT" not in json.dumps(report)
    assert b"PRIVATE CUSTOMER TEXT" not in (tmp_path / "ai_usage.sqlite3").read_bytes()


async def test_failed_call_is_counted_without_inventing_cost():
    client = NS(messages=NS(create=AsyncMock(side_effect=RuntimeError("private credential"))))
    with pytest.raises(RuntimeError):
        await usage.tracked_create(client, operation="refund_analysis", model="claude-sonnet-5")
    row = usage.report()["groups"][0]
    assert row["errors"] == 1 and row["unpriced_calls"] == 1
    assert "private credential" not in json.dumps(row)


async def test_unknown_cache_duration_is_not_priced_as_free():
    response = NS(usage=NS(input_tokens=1, output_tokens=1,
        cache_creation_input_tokens=500, cache_read_input_tokens=0))
    client = NS(messages=NS(create=AsyncMock(return_value=response)))
    await usage.tracked_create(client, operation="reply", model="claude-sonnet-5")
    row = usage.report()["groups"][0]
    assert row["cache_write_unknown"] == 500 and row["unpriced_calls"] == 1


async def test_meter_failure_never_blocks_response(monkeypatch):
    response = NS(usage=NS(input_tokens=1, output_tokens=1))
    client = NS(messages=NS(create=AsyncMock(return_value=response)))
    monkeypatch.setattr(usage, "_persist", lambda row: (_ for _ in ()).throw(OSError("disk full")))
    assert await usage.tracked_create(client, operation="reply", model="claude-sonnet-5") is response


def test_report_requires_debug_key_and_bounds_days(monkeypatch):
    from fastapi.testclient import TestClient
    from main import app
    monkeypatch.setattr(usage.settings, "debug_key", "test-usage-secret")
    client = TestClient(app)
    assert client.get("/debug/ai-usage").status_code == 403
    assert client.get("/debug/ai-usage", params={"key": "test-usage-secret"}).status_code == 200
    assert client.get("/debug/ai-usage", params={"key": "test-usage-secret", "days": 999}).status_code == 422
