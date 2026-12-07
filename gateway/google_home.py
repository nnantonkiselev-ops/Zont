"""Read-only Google Home Cloud-to-cloud fulfillment, isolated from MCP."""
from __future__ import annotations

import argparse
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sys
import time
import tomllib
from urllib.parse import urlsplit

import anyio
import httpx
from starlette.applications import Starlette
from starlette.requests import ClientDisconnect
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from .settings import ConfigError, header, own_file

KEY = re.compile(r"[A-Za-z0-9._~:-]{1,200}")
HOST = re.compile(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?")
BEARER = re.compile(rb"Bearer ([A-Za-z0-9._~+/-]+={0,4})", re.IGNORECASE)
READINGS = {
    "zont-room": ("room_c", "Температура в доме", True),
    "zont-flow": ("flow_c", "Температура теплоносителя", False),
    "zont-dhw": ("dhw_c", "Температура горячей воды", False),
}
MAX_REQUEST = 16384
MAX_UPSTREAM = 8192
TIMEOUT = 4


@dataclass(frozen=True)
class GoogleConfig:
    public_host: str
    introspection_url: str
    oauth_client_id: str
    oauth_secret_file: Path
    issuer: str
    audience: str
    owner_subject: str
    agent_id: str
    gateway_token_file: Path
    scope: str = "heating.read"
    gateway_port: int = 18743
    port: int = 18744
    max_age_s: int = 180
    devices: tuple[str, ...] = tuple(READINGS)

    def validate(self):
        if not (isinstance(self.public_host, str) and HOST.fullmatch(self.public_host)
                and "." in self.public_host and ".." not in self.public_host):
            raise ConfigError("invalid_public_host")
        for value in (self.oauth_client_id, self.audience, self.owner_subject, self.agent_id, self.scope):
            if not isinstance(value, str) or not KEY.fullmatch(value):
                raise ConfigError("invalid_oauth_identifier")
        for address in (self.introspection_url, self.issuer):
            if not isinstance(address, str) or any(ord(c) < 33 or ord(c) > 126 for c in address):
                raise ConfigError("invalid_oauth_url")
            parts = urlsplit(address)
            if (parts.scheme != "https" or not parts.hostname or parts.username is not None
                    or parts.password is not None or not parts.path or parts.query or parts.fragment):
                raise ConfigError("invalid_oauth_url")
        for path in (self.oauth_secret_file, self.gateway_token_file):
            if not isinstance(path, Path) or not path.is_absolute():
                raise ConfigError("absolute_secret_paths_required")
        if self.oauth_secret_file == self.gateway_token_file:
            raise ConfigError("separate_google_gateway_secrets_required")
        for value in (self.port, self.gateway_port):
            if type(value) is not int or not 1024 <= value <= 65535:
                raise ConfigError("invalid_port")
        if self.port == self.gateway_port:
            raise ConfigError("different_gateway_and_fulfillment_ports_required")
        if type(self.max_age_s) is not int or not 30 <= self.max_age_s <= 300:
            raise ConfigError("invalid_reading_age")
        if (type(self.devices) is not tuple or not self.devices or len(self.devices) > len(READINGS)
                or any(not isinstance(x, str) or x not in READINGS for x in self.devices)
                or len(set(self.devices)) != len(self.devices)):
            raise ConfigError("invalid_devices")
        return self

    @classmethod
    def load(cls, path):
        data = tomllib.loads(own_file(path, 16384, private=False).decode("utf-8"))
        for key in ("oauth_secret_file", "gateway_token_file"):
            if not isinstance(data.get(key), str):
                raise ConfigError("missing_secret_path")
            data[key] = Path(data[key])
        if "devices" in data:
            if type(data["devices"]) is not list:
                raise ConfigError("invalid_devices")
            data["devices"] = tuple(data["devices"])
        return cls(**data).validate()


def credential(path):
    value = header(own_file(path, 1024).decode("ascii").rstrip("\n"), token=True)
    if len(value) < 32 or not re.fullmatch(r"[A-Za-z0-9._~+/=-]+", value):
        raise ConfigError("invalid_private_token")
    return value


async def get_json(client, method, url, **kwargs):
    async with client.stream(method, url, headers={
        "Accept": "application/json", "Accept-Encoding": "identity", **kwargs.pop("headers", {})
    }, **kwargs) as result:
        if result.status_code != 200 or result.headers.get("content-encoding", "identity").lower() != "identity":
            raise ValueError("upstream_response_rejected")
        if result.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
            raise ValueError("upstream_content_type_rejected")
        buffer = bytearray()
        async for part in result.aiter_raw():
            if len(buffer) + len(part) > MAX_UPSTREAM:
                raise ValueError("upstream_response_too_large")
            buffer.extend(part)
        body = json.loads(buffer)
        if type(body) is not dict:
            raise ValueError("upstream_response_not_object")
        return body


async def authenticated(cfg, client, token):
    # This confidential client also owns the OAuth authorization-code flow.
    # An active token for another OAuth client, owner, scope, or audience is denied.
    secret = await anyio.to_thread.run_sync(credential, cfg.oauth_secret_file)
    with anyio.fail_after(TIMEOUT):
        identity = await get_json(client, "POST", cfg.introspection_url,
                                  data={"token": token, "token_type_hint": "access_token"},
                                  auth=httpx.BasicAuth(cfg.oauth_client_id, secret))
    aud = identity.get("aud")
    scopes = identity.get("scope")
    return (
        identity.get("active") is True
        and identity.get("token_type") == "Bearer"
        and identity.get("client_id") == cfg.oauth_client_id
        and identity.get("iss") == cfg.issuer
        and (aud == cfg.audience or (type(aud) is list and cfg.audience in aud))
        and identity.get("sub") == cfg.owner_subject
        and isinstance(scopes, str) and cfg.scope in scopes.split()
        and type(identity.get("exp")) is int and identity["exp"] > time.time()
    )


async def sample(cfg, client):
    try:
        token = await anyio.to_thread.run_sync(credential, cfg.gateway_token_file)
        origin = f"http://127.0.0.1:{cfg.gateway_port}"
        headers = {"Authorization": "Bearer " + token}
        with anyio.fail_after(TIMEOUT):
            health = await get_json(client, "GET", origin + "/healthz", headers=headers)
            if (health.get("ok") is not True or health.get("mode") != "read-only"
                    or health.get("control_enabled") is not False):
                return {}
            return await get_json(client, "GET", origin + "/v1/readings", headers=headers)
    except (OSError, ValueError, TimeoutError, httpx.HTTPError, RecursionError):
        return {}


def descriptor(dev):
    _, name, room = READINGS[dev]
    temp = "TemperatureSetting" if room else "TemperatureControl"
    return {
        "id": dev, "type": "action.devices.types.SENSOR",
        "traits": ["action.devices.traits." + temp], "name": {"name": name},
        "attributes": {"queryOnlyTemperatureSetting": True,
                       "thermostatTemperatureUnit": "C", "availableThermostatModes": ["off"]} if room else
                      {"queryOnlyTemperatureControl": True, "temperatureUnitForUX": "C",
                       "temperatureRange": {"minThresholdCelsius": -80, "maxThresholdCelsius": 150}},
        "willReportState": False,
    }


def current_state(row, dev, max_age):
    try:
        ts = datetime.fromisoformat(row["received_at"])
        age = (datetime.now(timezone.utc) - ts).total_seconds()
    except (KeyError, TypeError, ValueError, OverflowError):
        return {"online": False, "status": "OFFLINE"}
    key, _, room = READINGS[dev]
    val = row.get(key)
    if not (row.get("source") == "zont" and row.get("status") == "available" and
            row.get("online") is True and 0 <= age <= max_age and
            type(val) in (int, float) and -80 <= val <= 150):
        return {"online": False, "status": "OFFLINE"}
    return {
        "online": True, "status": "SUCCESS",
        **({"thermostatMode": "off", "thermostatTemperatureAmbient": val} if room else
           {"temperatureAmbientCelsius": val}),
    }


def requested(payload, execute=False):
    if type(payload) is not dict:
        raise ValueError("invalid_request")
    commands = payload.get("commands") if execute else [payload]
    if type(commands) is not list or not 1 <= len(commands) <= 16:
        raise ValueError("invalid_request")
    result = []
    for command in commands:
        rows = command.get("devices") if type(command) is dict else None
        if type(rows) is not list or not 1 <= len(rows) <= 16:
            raise ValueError("invalid_request")
        for row in rows:
            i = row.get("id") if type(row) is dict else None
            if type(i) is not str or not KEY.fullmatch(i):
                raise ValueError("invalid_device_id")
            result.append(i)
    return list(dict.fromkeys(result))


def result(body, status=200):
    return JSONResponse(body, status_code=status, headers={"Cache-Control": "no-store"})


async def json_request(req):
    media = req.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media != "application/json":
        return None, 415
    try:
        with anyio.fail_after(TIMEOUT):
            data = bytearray()
            async for chunk in req.stream():
                if len(data) + len(chunk) > MAX_REQUEST:
                    return None, 413
                data.extend(chunk)
            parsed = json.loads(data)
            return (parsed, 200) if type(parsed) is dict else (None, 400)
    except (ValueError, RecursionError, ClientDisconnect):
        return None, 400
    except TimeoutError:
        return None, 408


def create_app(cfg, transport=None):
    cfg.validate()
    if credential(cfg.oauth_secret_file) == credential(cfg.gateway_token_file):
        raise ConfigError("separate_google_gateway_secrets_required")
    allowed_hosts = (cfg.public_host, f"{cfg.public_host}:443")

    @asynccontextmanager
    async def lifetime(app):
        async with httpx.AsyncClient(
                transport=transport, timeout=TIMEOUT, trust_env=False, follow_redirects=False,
                limits=httpx.Limits(max_connections=12, max_keepalive_connections=4)) as client:
            app.state.client = client
            yield

    async def fulfill(req):
        if req.client is None or req.client.host != "127.0.0.1":
            return result({"error": "forbidden"}, 403)
        if tuple(req.headers.getlist("host")) not in {(h,) for h in allowed_hosts} or "origin" in req.headers:
            return result({"error": "forbidden"}, 403)
        values = [v for k, v in req.scope.get("headers", []) if k == b"authorization"]
        match = BEARER.fullmatch(values[0]) if len(values) == 1 and len(values[0]) <= 4096 else None
        if not match:
            return Response(status_code=401, headers={"WWW-Authenticate": "Bearer", "Cache-Control": "no-store"})
        payload, status = await json_request(req)
        if payload is None:
            return result({"error": "invalid_request"}, status)
        try:
            ok = await authenticated(cfg, req.app.state.client, match.group(1).decode("ascii"))
        except (OSError, ValueError, TimeoutError, httpx.HTTPError, RecursionError):
            return result({"error": "identity_service_unavailable"}, 503)
        if not ok:
            return Response(status_code=401, headers={"WWW-Authenticate": "Bearer", "Cache-Control": "no-store"})
        rid, inputs = payload.get("requestId"), payload.get("inputs")
        if (type(rid) is not str or not 1 <= len(rid) <= 128 or
            not rid.isprintable() or type(inputs) is not list or len(inputs) != 1 or type(inputs[0]) is not dict):
            return result({"error": "invalid_request"}, 400)
        item = inputs[0]
        intent = item.get("intent")
        if intent == "action.devices.SYNC":
            answer = {"agentUserId": cfg.agent_id, "devices": [descriptor(i) for i in cfg.devices]}
        elif intent in ("action.devices.QUERY", "action.devices.EXECUTE"):
            try:
                ids = requested(item.get("payload"), execute=intent.endswith(".EXECUTE"))
            except ValueError:
                return result({"error": "invalid_devices"}, 400)
            if intent.endswith(".EXECUTE"):
                # No ZONT/MCP request and no controller changes, even for known IDs.
                answer = {"commands": [{"ids": [i], "status": "ERROR",
                           "errorCode": "functionNotSupported" if i in cfg.devices else "deviceNotFound"} for i in ids]}
            else:
                row = await sample(cfg, req.app.state.client) if any(i in cfg.devices for i in ids) else {}
                answer = {"devices": {i: current_state(row, i, cfg.max_age_s) if i in cfg.devices else
                          {"online": False, "status": "ERROR", "errorCode": "deviceNotFound"} for i in ids}}
        elif intent == "action.devices.DISCONNECT":
            # There are no sessions/caches here. Provider handles token revocation.
            return Response(status_code=200, headers={"Cache-Control": "no-store"})
        else:
            return result({"error": "unsupported_intent"}, 400)
        return result({"requestId": rid, "payload": answer})

    return Starlette(routes=[Route("/google/fulfillment", fulfill, methods=["POST"])], lifespan=lifetime)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args()
    try:
        cfg = GoogleConfig.load(args.config)
        app = create_app(cfg)
    except (ValueError, TypeError, OSError):
        print("Invalid Google Home configuration or secrets; see setup guide.", file=sys.stderr)
        return 2
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=cfg.port, proxy_headers=False, access_log=False,
                server_header=False, log_level="error", workers=1, limit_concurrency=20,
                timeout_keep_alive=5, timeout_graceful_shutdown=15)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
