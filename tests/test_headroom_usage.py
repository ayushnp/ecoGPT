import json

import httpx
from fastapi.testclient import TestClient

from proxy import headroom_settings as hs
from proxy import headroom_usage as hu
from proxy.app import create_app
from proxy.config import Settings, save_settings


def _row(ts, saved=0, inp=0, cost=0.0, model="claude-haiku-5-5", agent="claude-code"):
    return {
        "timestamp": ts,
        "model": model,
        "agent": agent,
        "total_tokens_saved": saved,
        "total_input_tokens": inp,
        "compression_savings_usd": cost,
        "cache_read_tokens": 10,
        "cache_savings_usd": 0.5,
        "total_input_cost_usd": 0.25,
        "output_tokens": 3,
        "output_savings_usd": 0.0,
        "tool_tokens_saved": 0,
        "tool_schema_savings_usd": 0.0,
        "total_output_cost_usd": 0.1,
    }


def test_rows_inside_the_gap_form_one_session():
    rows = [
        _row("2026-11-25T10:00:00Z", saved=100, inp=900),
        _row("2026-11-25T10:30:00Z", saved=50, inp=950),
    ]
    sessions = hu.group_sessions(rows)
    assert len(sessions) == 1
    s = sessions[0]
    assert s["requests"] == 2
    assert s["total_tokens_saved"] == 150
    assert s["total_input_tokens"] == 1850
    assert s["started_at"] == "2026-11-25T10:00:00Z"
    assert s["last_activity_at"] == "2026-11-25T10:30:00Z"
    assert s["savings_percent"] == round(100 * 150 / (1850 + 150), 2)


def test_a_gap_longer_than_the_limit_starts_a_new_session():
    rows = [
        _row("2026-11-25T10:00:00Z", saved=10),
        _row("2026-11-25T12:30:00Z", saved=20),
    ]
    sessions = hu.group_sessions(rows, gap_minutes=60)
    assert len(sessions) == 2
    # newest first
    assert sessions[0]["started_at"] == "2026-11-25T12:30:00Z"
    assert sessions[1]["started_at"] == "2026-11-25T10:00:00Z"


def test_rows_are_ordered_by_time_before_grouping():
    rows = [
        _row("2026-11-25T10:40:00Z", saved=1),
        _row("2026-11-25T10:00:00Z", saved=2),
    ]
    sessions = hu.group_sessions(rows)
    assert len(sessions) == 1
    assert sessions[0]["started_at"] == "2026-11-25T10:00:00Z"
    assert sessions[0]["last_activity_at"] == "2026-11-25T10:40:00Z"


def test_models_and_agents_are_collected_per_session():
    rows = [
        _row("2026-11-25T10:00:00Z", model="claude-haiku-5-5", agent="claude-code"),
        _row("2026-11-25T10:05:00Z", model="gpt-6.1-sol", agent="codex"),
    ]
    s = hu.group_sessions(rows)[0]
    assert s["models"] == ["claude-haiku-5-5", "gpt-6.1-sol"]
    assert s["agents"] == ["claude-code", "codex"]


def test_rows_without_a_usable_timestamp_are_skipped():
    rows = [{"timestamp": "not-a-date", "total_tokens_saved": 5}, _row("2026-11-25T10:00:00Z", saved=7)]
    sessions = hu.group_sessions(rows)
    assert len(sessions) == 1
    assert sessions[0]["total_tokens_saved"] == 7


def test_zero_input_gives_zero_percent_not_a_division_error():
    s = hu.group_sessions([_row("2026-11-25T10:00:00Z", saved=0, inp=0)])[0]
    assert s["savings_percent"] == 0.0


def _sidecar(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/stats-lifetime":
        return httpx.Response(200, json={"requests": {"total": 3}, "tokens": {"saved": 9}})
    if request.url.path == "/stats-history":
        assert request.url.params.get("range") == "7d"
        return httpx.Response(200, json={
            "display_session": {"requests": 1, "tokens_saved": 4},
            "display_session_policy": {"rollover_inactivity_minutes": 60},
            "history": [_row("2026-11-25T10:00:00Z", saved=4, inp=40)],
            "by_model": {"claude-haiku-5-5": {"requests": 1}},
            "retention": {"max_history_points": 5000},
        })
    return httpx.Response(404)


def _client(tmp_path, sidecar_handler):
    settings_path = tmp_path / "config.json"
    save_settings(Settings(upstream_url="http://gateway.test", exposed_models=[],
                           headroom=hs.normalize({})), settings_path)
    app = create_app(
        settings_path=settings_path,
        db_path=tmp_path / "usage.db",
        claude_settings_path=tmp_path / "claude.json",
        sidecar_transport=httpx.MockTransport(sidecar_handler),
        manage_sidecar=False,
    )
    return TestClient(app)


def test_usage_route_returns_lifetime_display_session_and_sessions(tmp_path):
    with _client(tmp_path, _sidecar) as client:
        resp = client.get("/api/headroom/usage?range=7d")
    assert resp.status_code == 200
    body = resp.json()
    assert body["lifetime"]["requests"]["total"] == 3
    assert body["display_session"]["tokens_saved"] == 4
    assert len(body["sessions"]) == 1
    assert body["sessions"][0]["total_tokens_saved"] == 4
    assert body["by_model"]["claude-haiku-5-5"]["requests"] == 1


def test_usage_route_reports_502_when_sidecar_is_down(tmp_path):
    def down(request):
        raise httpx.ConnectError("refused", request=request)

    with _client(tmp_path, down) as client:
        resp = client.get("/api/headroom/usage")
    assert resp.status_code == 502
    assert "Sidecar usage unavailable" in json.dumps(resp.json())
