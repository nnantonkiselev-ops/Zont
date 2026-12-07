from datetime import datetime, timedelta, timezone
from dataclasses import replace
import json
import time

import httpx
import pytest
from starlette.testclient import TestClient

from gateway.google_home import GoogleConfig, create_app


@pytest.fixture
def cfg(tmp_path):
    a, b = tmp_path / "secret", tmp_path / "gateway"
    for i, p in enumerate((a, b)):
        p.write_text(str(i) * 48 + "\n")
        p.chmod(0o600)
    return GoogleConfig("fulfillment.example.invalid", "https://identity.example.invalid/token/check",
                        "fixture-client", a, "https://identity.example.invalid/tenant",
                        "fixture-audience", "fixture-owner", "fixture-home", b)


@pytest.fixture
def service(cfg):
    calls = []
    claims = {
        "active": True, "token_type": "Bearer", "client_id": cfg.oauth_client_id,
        "iss": cfg.issuer, "aud": [cfg.audience], "sub": cfg.owner_subject,
        "scope": cfg.scope, "exp": int(time.time()) + 600,
    }
    health = {"ok": True, "mode": "read-only", "control_enabled": False}
    reading = {
        "source": "zont", "status": "available", "online": True,
        "received_at": datetime.now(timezone.utc).isoformat(),
        "room_c": 22.0, "flow_c": 45, "dhw_c": 41,
    }

    def mock(req):
        calls.append((req.method, str(req.url)))
        if str(req.url) == cfg.introspection_url:
            assert req.method == "POST"
            assert req.headers["authorization"].startswith("Basic ")
            assert req.content == b"token=token_fixture&token_type_hint=access_token"
            body = claims
        else:
            assert req.method == "GET"
            assert req.url.host == "127.0.0.1" and req.url.port == 18743
            assert req.url.path in ("/healthz", "/v1/readings")
            assert req.headers["authorization"] == "Bearer " + "1" * 48
            body = health if req.url.path == "/healthz" else reading
        return httpx.Response(200, headers={"content-type":"application/json"},
                              stream=httpx.ByteStream(json.dumps(body).encode()))

    app = create_app(cfg, transport=httpx.MockTransport(mock))
    with TestClient(app, base_url="https://" + cfg.public_host, client=("127.0.0.1", 44000)) as cli:
        yield cli, calls, claims, reading, health


def intent(cli, kind, payload=None):
    item = {"intent": "action.devices." + kind, "payload": payload}
    return cli.post("/google/fulfillment", headers={"Authorization": "Bearer token_fixture"},
                    json={"requestId": "fixture-id", "inputs": [item]})


def test_sync_and_query(service):
    cli, calls, _, _, _ = service
    r = intent(cli, "SYNC")
    assert r.status_code == 200 and r.json()["payload"]["agentUserId"] == "fixture-home"
    desc = r.json()["payload"]["devices"]
    assert {d["id"] for d in desc} == {"zont-room", "zont-flow", "zont-dhw"}
    assert all(not d["willReportState"] for d in desc)
    assert all(any(k.startswith("queryOnly") and v is True for k, v in d["attributes"].items()) for d in desc)
    assert len(calls) == 1
    r = intent(cli, "QUERY", {"devices": [{"id": d["id"]} for d in desc] + [{"id": "missing"}]})
    states = r.json()["payload"]["devices"]
    assert states["zont-room"]["thermostatTemperatureAmbient"] == 22
    assert states["zont-flow"]["temperatureAmbientCelsius"] == 45
    assert states["zont-dhw"]["temperatureAmbientCelsius"] == 41
    assert states["missing"]["errorCode"] == "deviceNotFound"
    assert len(calls) == 4


@pytest.mark.parametrize("patch", [
    {"active": False}, {"active": "true"}, {"token_type": "Refresh"},
    {"client_id": "unrelated"}, {"iss": "wrong"}, {"aud": "wrong"}, {"sub": None},
    {"sub": "unrelated"}, {"scope": "heating.read.extra"}, {"scope": None},
    {"exp": 0}, {"exp": None},
])
def test_bad_claims_never_reach_gateway(service, patch):
    cli, calls, claims, _, _ = service
    claims.update(patch)
    r = intent(cli, "QUERY", {"devices": [{"id": "zont-room"}]})
    assert r.status_code == 401
    assert len(calls) == 1


@pytest.mark.parametrize("patch", [
    {"source": "simulator"}, {"room_c": False}, {"room_c": None}, {"online": False},
    {"received_at": "bad"}, {"received_at": "2022-01-01T00:00:00"}, {"status": "unavailable"},
    {"received_at": (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()},
    {"received_at": (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()},
])
def test_stale_data_never_returned(service, patch):
    cli, _, _, reading, _ = service
    reading.update(patch)
    r = intent(cli, "QUERY", {"devices": [{"id": "zont-room"}]})
    assert r.json()["payload"]["devices"]["zont-room"] == {"online": False, "status": "OFFLINE"}


def test_execute_and_disconnect_never_touch_gateway(service):
    cli, calls, _, _, _ = service
    cmd = {"commands": [{"devices": [{"id": "zont-room"}, {"id": "fake-switch"}],
                         "execution": [{"command": "action.devices.commands.OnOff", "params": {"on": True}}]}]}
    r = intent(cli, "EXECUTE", cmd)
    assert [i["errorCode"] for i in r.json()["payload"]["commands"]] == ["functionNotSupported", "deviceNotFound"]
    assert intent(cli, "DISCONNECT").status_code == 200
    assert len(calls) == 2 and all(method == "POST" for method, _ in calls)


def test_bad_requests_rejected_before_provider(service):
    cli, calls, _, _, _ = service
    path = "/google/fulfillment"
    auth = {"Authorization": "Bearer token_fixture", "Content-Type": "application/json"}
    assert cli.post(path, json={}).status_code == 401
    assert cli.post(path, json={}, headers={**auth, "Origin": "https://site.invalid"}).status_code == 403
    assert cli.post(path, json={}, headers={**auth, "Host": "unexpected.invalid"}).status_code == 403
    assert cli.post(path, headers=auth, content=b"{" * 16385).status_code == 413
    assert cli.post(path, headers=auth, content=b"{").status_code == 400
    assert cli.post(path, headers={**auth, "Content-Type": "text/plain"}, content=b"{}").status_code == 415
    assert cli.post("/mcp", headers=auth, json={}).status_code == 404
    assert cli.get("/v1/readings", headers=auth).status_code == 404
    assert calls == []


def test_introspection_rejects_redirect_without_following(cfg):
    hosts = []

    def deny(req):
        hosts.append(req.url.host)
        return httpx.Response(302, headers={"Location": "https://unrelated.example.invalid/"})

    with TestClient(create_app(cfg, httpx.MockTransport(deny)), base_url="https://" + cfg.public_host,
                    client=("127.0.0.1", 44000)) as cli:
        assert intent(cli, "SYNC").status_code == 503
    assert hosts == ["identity.example.invalid"]


def test_reject_insecure_configuration(cfg):
    with pytest.raises(ValueError):
        create_app(replace(cfg, introspection_url="http://identity.example.invalid/token"))
    cfg.gateway_token_file.chmod(0o644)
    with pytest.raises(ValueError):
        create_app(cfg)


@pytest.mark.parametrize("patch", [
    {"mode": "control", "control_enabled": True}, {"mode": "read-only", "control_enabled": True},
    {"mode": "control", "control_enabled": False}, {"ok": False}, {"control_enabled": None},
])
def test_query_rejects_non_read_only_gateway(service, patch):
    cli, calls, _, _, health = service
    health.update(patch)
    r = intent(cli, "QUERY", {"devices": [{"id": "zont-room"}]})
    assert r.json()["payload"]["devices"]["zont-room"] == {"online": False, "status": "OFFLINE"}
    assert calls == [("POST", "https://identity.example.invalid/token/check"),
                     ("GET", "http://127.0.0.1:18743/healthz")]
