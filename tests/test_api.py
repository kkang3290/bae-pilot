import httpx
import pytest


@pytest.fixture
async def client(db_config):
    from bae_pilot.app import create_app
    from bae_pilot.config import Settings

    app = create_app(
        Settings(
            **db_config,
            api_token="test-management-token",
            debounce_s=0,
            min_send_interval_s=0,
        ),
        start_worker=False,
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as http:
            yield http, app.state.runtime


def body(**updates):
    return {
        "account_id": "demo-account",
        "conversation_id": "demo-chat",
        "event_id": "api-one",
        "sender_id": "peer",
        "text": "你好",
        **updates,
    }


HEADERS = {"Authorization": "Bearer test-management-token"}
PATH = "/api/v1/channels/mock/accounts/demo-account/conversations/demo-chat"


async def test_conversation_routes_validate_all_three_path_identifiers(client):
    http, _ = client
    for part in ("mock", "demo-account", "demo-chat"):
        path = PATH.replace(part, "bad%20id")
        response = await http.get(path + "/relationship-memories", headers=HEADERS)
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "validation_error"


async def test_health_is_public_but_data_and_controls_require_auth(client):
    http, _ = client
    assert (await http.get("/healthz")).status_code == 200
    result = await http.get("/api/v1/connectors")
    assert result.status_code == 401
    assert result.json()["error"]["code"] == "unauthorized"
    assert result.json()["error"]["request_id"]
    assert (
        await http.get("/api/v1/connectors", headers={"Authorization": "Bearer wrong"})
    ).status_code == 401


async def test_api_event_to_automatic_reply_and_control_conflicts(client):
    http, runtime = client
    accepted = await http.post("/api/v1/mock/events", json=body(), headers=HEADERS)
    assert accepted.status_code == 202
    assert accepted.headers["location"].startswith("/api/v1/events/")
    await runtime.drain()
    status = await http.get(accepted.headers["location"], headers=HEADERS)
    assert status.status_code == 200 and status.json()["data"]["status"] == "handled"
    delivered = await http.get(PATH + "/outbox", headers=HEADERS)
    assert delivered.json()["data"][0]["status"] == "sent"
    state = (await http.get(PATH, headers=HEADERS)).json()["data"]
    paused = await http.patch(
        PATH, json={"mode": "paused", "expected_revision": state["revision"]}, headers=HEADERS
    )
    assert paused.status_code == 200 and paused.json()["data"]["mode"] == "paused"
    stale = await http.patch(
        PATH, json={"mode": "auto", "expected_revision": state["revision"]}, headers=HEADERS
    )
    assert stale.status_code == 409


async def test_mock_ingress_cannot_impersonate_wechat_or_unknown_account(client):
    http, _ = client
    impersonated = await http.post(
        "/api/v1/mock/events", json=body(channel="wechat"), headers=HEADERS
    )
    assert impersonated.status_code == 422
    unknown = await http.post(
        "/api/v1/mock/events", json=body(account_id="unknown"), headers=HEADERS
    )
    assert unknown.status_code == 403
    connectors = (await http.get("/api/v1/connectors", headers=HEADERS)).json()["data"]
    wechat = next(item for item in connectors if item["channel"] == "wechat")
    assert wechat["available"] is False
    assert wechat["reason"] == "connector_not_implemented"


async def test_invalid_payload_and_duplicate_conflict_have_correct_statuses(client):
    http, _ = client
    assert (
        await http.post("/api/v1/mock/events", json=body(text=""), headers=HEADERS)
    ).status_code == 422
    assert (await http.post("/api/v1/mock/events", json=body(), headers=HEADERS)).status_code == 202
    duplicate = await http.post("/api/v1/mock/events", json=body(), headers=HEADERS)
    assert duplicate.status_code == 200 and duplicate.json()["data"]["duplicate"]
    conflict = await http.post("/api/v1/mock/events", json=body(text="不同"), headers=HEADERS)
    assert conflict.status_code == 409
    assert (await http.get(PATH + "/messages?limit=10001", headers=HEADERS)).status_code == 422


async def test_http_server_requires_explicit_management_secret():
    from bae_pilot.app import create_app
    from bae_pilot.config import Settings
    from bae_pilot.domain import AppError

    with pytest.raises(AppError, match="api_token_required"):
        create_app(Settings())


@pytest.mark.parametrize(
    "method,path,code",
    [("GET", "/missing", "not_found"), ("DELETE", "/healthz", "method_not_allowed")],
)
async def test_routing_errors_use_safe_envelope(client, method, path, code):
    http, _ = client
    response = await http.request(method, path, headers=HEADERS)
    assert response.json()["error"]["code"] == code
    assert response.json()["error"]["request_id"] == response.headers["x-request-id"]


async def test_oversized_stream_is_rejected_with_security_headers(client):
    http, runtime = client

    async def chunks():
        yield b"x" * 40000
        yield b"y" * 40000

    result = await http.post("/api/v1/mock/events", content=chunks(), headers=HEADERS)
    assert result.status_code == 413
    assert result.json()["error"]["code"] == "request_too_large"
    assert result.headers["x-content-type-options"] == "nosniff"
    assert result.headers["cache-control"] == "no-store"
    assert (await runtime.store.status())["conversations"] == []


async def test_message_pagination_has_no_gaps_or_repeats(client):
    http, _ = client
    for index in range(5):
        await http.post("/api/v1/mock/events", json=body(event_id=f"page-{index}"), headers=HEADERS)
    recent = (await http.get(PATH + "/messages?limit=2", headers=HEADERS)).json()
    assert [m["event_id"] for m in recent["data"]] == ["page-3", "page-4"]
    older = (
        await http.get(
            PATH + f"/messages?limit=2&before={recent['meta']['next_cursor']}", headers=HEADERS
        )
    ).json()
    assert [m["event_id"] for m in older["data"]] == ["page-1", "page-2"]
    last = (
        await http.get(
            PATH + f"/messages?limit=2&before={older['meta']['next_cursor']}", headers=HEADERS
        )
    ).json()
    assert [m["event_id"] for m in last["data"]] == ["page-0"]
    assert last["meta"] == {"has_more": False, "next_cursor": None}


async def test_validation_does_not_echo_private_input(client):
    http, _ = client
    result = await http.post(
        "/api/v1/mock/events", json=body(private_secret="do-not-echo-this"), headers=HEADERS
    )
    assert result.status_code == 422
    assert "do-not-echo-this" not in result.text


async def test_api_limiter_counts_invalid_authentication_attempts(client):
    http, _ = client
    for _ in range(120):
        assert (await http.get("/api/v1/status")).status_code == 401
    result = await http.get("/api/v1/status", headers=HEADERS)
    assert result.status_code == 429
    assert result.headers["retry-after"] == "60"


async def test_internal_error_is_contained_without_secret_traceback(client, monkeypatch, caplog):
    http, runtime = client

    async def broken_status():
        raise ValueError("private-chat-must-not-be-logged")

    monkeypatch.setattr(runtime.store, "status", broken_status)
    # ASGITransport propagates escaped server exceptions by default; containment is part of the contract.
    result = await http.get("/api/v1/status", headers=HEADERS)
    assert result.status_code == 500
    assert result.json()["error"]["code"] == "internal_error"
    assert result.headers["cache-control"] == "no-store"
    assert "private-chat" not in result.text + caplog.text
    assert all(record.exc_info is None for record in caplog.records)


async def test_non_ascii_bearer_is_rejected_not_a_server_error(client):
    http, _ = client
    result = await http.get("/api/v1/status", headers={b"Authorization": b"Bearer \xff"})
    assert result.status_code == 401
    assert result.json()["error"]["code"] == "unauthorized"


async def test_relationship_memory_requires_token_and_paginates_current_and_history(client):
    http, runtime = client
    path = PATH + "/relationship-memories"
    assert (await http.get(path)).status_code == 401
    for n, text in enumerate(["我喜欢喝拿铁", "我现在喜欢喝热茶"]):
        await http.post(
            "/api/v1/mock/events", json=body(text=text, event_id=f"pref-{n}"), headers=HEADERS
        )
        await runtime.drain()
    current = (await http.get(path, headers=HEADERS)).json()
    assert [m["quote"] for m in current["data"]] == ["我现在喜欢喝热茶"]
    assert not current["meta"]["has_more"]
    history = (await http.get(path + "?history=true&limit=1", headers=HEADERS)).json()
    assert history["meta"]["has_more"]
    older = (
        await http.get(
            path + "?history=true&before=" + str(history["meta"]["next_cursor"]), headers=HEADERS
        )
    ).json()
    assert older["data"][0]["quote"] == "我喜欢喝拿铁"
    assert older["data"][0]["is_current"] is False
    assert (await http.get(path.replace("demo-chat", "other"), headers=HEADERS)).json()[
        "data"
    ] == []


async def test_manual_memory_uses_existing_evidence_and_is_safe_against_stale_edits(client):
    http, runtime = client
    path = PATH + "/relationship-memories"
    received = await http.post(
        "/api/v1/mock/events", json=body(text="我们第一次旅行去了杭州"), headers=HEADERS
    )
    source = received.json()["data"]["record_id"]
    entry = {
        "expected_memory_id": None,
        "change": {
            "category": "experience",
            "subject": "shared",
            "topic": "第一次旅行",
            "content": "对方说首次旅行在杭州",
            "action": "remember",
            "source_event_id": source,
            "quote": "第一次旅行去了杭州",
        },
    }
    assert (await http.post(path, json=entry)).status_code == 401
    assert (
        await http.post(
            path, json={**entry, "change": {**entry["change"], "quote": "在别处"}}, headers=HEADERS
        )
    ).status_code == 422
    response = await http.post(path, json=entry, headers=HEADERS)
    assert response.status_code == 200
    memory_id = response.json()["data"]["memory_id"]
    assert (await http.post(path, json=entry, headers=HEADERS)).status_code == 409
    assert (await http.get(PATH + "/outbox", headers=HEADERS)).json()["data"] == []
    assert (await http.get(PATH, headers=HEADERS)).json()["data"]["memory_version"] == 0
    await runtime.drain()
    (saved,) = (await http.get(path, headers=HEADERS)).json()["data"]
    assert saved["memory_id"] == memory_id and saved["recorded_by"] == "operator"
    entry["change"]["action"] = "retract"
    entry["expected_memory_id"] = memory_id
    assert (await http.post(path, json=entry, headers=HEADERS)).status_code == 200
    assert (await http.get(path, headers=HEADERS)).json()["data"][0]["status"] == "retracted"
    assert (await http.post(path, json=entry, headers=HEADERS)).status_code == 409


async def test_status_exposes_local_retrieval_without_filesystem_details(client):
    http, runtime = client
    response = await http.get("/api/v1/status", headers=HEADERS)
    assert response.json()["data"]["memory_retrieval"] == (
        "hybrid" if runtime.semantic else "lexical"
    )
    assert str(runtime.settings.semantic_model_dir) not in response.text


async def test_timeline_orders_dates_handles_ties_and_isolates_cursors(client):
    http, runtime = client
    path = PATH + "/relationship-timeline"
    assert (await http.get(path)).status_code == 401
    for i, text in enumerate(["我喜欢喝拿铁", "我现在喜欢喝茶", "我们是2024年5月20日认识的"]):
        response = await http.post(
            "/api/v1/mock/events",
            json=body(text=text, event_id=f"date-{i}", occurred_at="2026-02-05T14:10:00+08:00"),
            headers=HEADERS,
        )
        assert response.status_code == 202
        await runtime.drain()
    result = await http.get(path + "?limit=2", headers=HEADERS)
    assert result.status_code == 200
    page = result.json()
    assert [m["quote"] for m in page["data"]] == ["我喜欢喝拿铁", "我现在喜欢喝茶"]
    assert [m["is_current"] for m in page["data"]] == [False, True]
    assert all("scope" not in m and "terms" not in m for m in page["data"])
    cursor = page["meta"]["next_cursor"]
    assert page["meta"]["has_more"] and cursor == page["data"][0]["memory_id"]
    older = (await http.get(path, params={"before": cursor}, headers=HEADERS)).json()
    assert [m["happened_on"] for m in older["data"]] == ["2024-05-20"]
    assert not older["meta"]["has_more"]
    scoped = (await http.get(path, params={"topic": " 饮品 "}, headers=HEADERS)).json()
    assert scoped["data"] == page["data"]
    other = path.replace("demo-account", "foreign")
    assert (await http.get(other, params={"before": cursor}, headers=HEADERS)).json()["data"] == []
    for params in [{"limit": 101}, {"before": 0}, {"topic": ""}]:
        assert (await http.get(path, params=params, headers=HEADERS)).status_code == 422


async def test_profile_requires_auth_and_tracks_operator_corrections_and_retraction(client):
    http, runtime = client
    path = PATH + "/relationship-profile"
    assert (await http.get(path)).status_code == 401
    empty = {"preferences": [], "observations": []}
    assert (await http.get(path, headers=HEADERS)).json()["data"] == empty
    text = "我难过时，希望你先听我说"
    await http.post("/api/v1/mock/events", json=body(text=text), headers=HEADERS)
    await runtime.drain()
    first = (await http.get(path, headers=HEADERS)).json()["data"]["preferences"][0]
    assert first["quote"] == text and first["dimension"] == "comfort" and first["subject"] == "peer"
    assert (await http.get(path.replace("demo-chat", "foreign"), headers=HEADERS)).json()[
        "data"
    ] == empty
    assert "scope" not in first and "terms" not in first
    edit = {
        "expected_memory_id": first["memory_id"],
        "change": {
            "category": "preference",
            "subject": "peer",
            "topic": first["topic"],
            "source_event_id": first["source_event_id"],
            "action": "remember",
            "quote": "先听我说",
            "content": "先听我说",
        },
    }
    url = PATH + "/relationship-memories"
    saved = await http.post(url, json=edit, headers=HEADERS)
    assert saved.status_code == 200
    assert (await http.get(path, headers=HEADERS)).json()["data"]["preferences"][0][
        "quote"
    ] == "先听我说"
    edit["change"]["action"] = "retract"
    assert (await http.post(url, json=edit, headers=HEADERS)).status_code == 409
    edit["expected_memory_id"] = saved.json()["data"]["memory_id"]
    assert (await http.post(url, json=edit, headers=HEADERS)).status_code == 200
    assert (await http.get(path, headers=HEADERS)).json()["data"] == empty


async def test_writing_style_is_authenticated_scoped_and_contains_no_free_text(client):
    from tests.test_writing_style import CASUAL, SUBJECTS, manual

    http, r = client
    route = PATH + "/writing-style"
    assert (await http.get(route)).status_code == 401
    assert (await http.get(route.replace("demo-chat", "other"), headers=HEADERS)).status_code == 403
    before = (await http.get(route, headers=HEADERS)).json()["data"]
    assert before["state"] == "learning" and before["sample_size"] == 0
    messages = await manual(r, CASUAL)
    result = await http.get(route, headers=HEADERS)
    assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
    learned = result.json()["data"]
    assert learned["scenes"]["chat"]["openings"] == ["嗯嗯"]
    assert learned["sample_size"] == 8 and learned["latest_source_id"] == 8
    assert all(fragment not in result.text for fragment in [*SUBJECTS, "demo-account", "sender_id"])
    assert not await r.store.outbox(messages[0].key)
