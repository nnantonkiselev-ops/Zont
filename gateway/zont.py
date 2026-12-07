"""A small TLS-only, fixed-origin Widget API v3 adapter."""
import json
import time
import httpx
from .settings import header, own_file

class UpstreamError(ValueError):
    pass

class Zont:
    BASE = "https://my.zont.online/api/widget/v3"

    def __init__(self, settings, *, transport=None):
        self.settings = settings
        self._client = httpx.Client(
            timeout=settings.timeout_s, trust_env=False, follow_redirects=False,
            transport=transport, limits=httpx.Limits(max_connections=4,max_keepalive_connections=2),
        )

    def close(self):
        self._client.close()

    def _call(self, method, suffix, *, body=None):
        try:
            token = header(json.loads(own_file(self.settings.token_file,16384))["token"], token=True)
            headers = {"X-ZONT-Token":token,"X-ZONT-Client":self.settings.client,
                       "Accept":"application/json","Accept-Encoding":"identity"}
            deadline=time.monotonic()+self.settings.timeout_s
            with self._client.stream(method, self.BASE+suffix, headers=headers, json=body) as res:
                if res.status_code != 200:
                    raise UpstreamError("upstream_http_error")
                if res.headers.get("content-encoding","identity").lower() != "identity":
                    raise UpstreamError("upstream_encoding")
                buf=bytearray()
                cap=2*1024*1024 if method=="GET" else 65536
                for chunk in res.iter_raw():
                    if len(buf)+len(chunk)>cap or time.monotonic()>deadline:
                        raise UpstreamError("upstream_limit")
                    buf.extend(chunk)
                if time.monotonic()>deadline:
                    raise UpstreamError("upstream_limit")
            payload=json.loads(buf)
            if type(payload) is not dict or payload.get("ok") is not True:
                raise UpstreamError("upstream_unconfirmed")
            return payload
        except UpstreamError:
            raise
        except (ValueError,TypeError,KeyError,OSError,httpx.HTTPError,RecursionError):
            raise UpstreamError("upstream_unavailable") from None

    def state(self):
        device=self._call("GET",f"/devices/{self.settings.device_id}").get("device")
        if type(device) is not dict or type(device.get("id")) is not int or device["id"]!=self.settings.device_id:
            raise UpstreamError("wrong_device")
        return device

    def write(self, proposal):
        op=proposal["operation"]
        s=self.settings
        if op not in s.operations:
            raise UpstreamError("write_disabled")
        if op in ("heating.flow","dhw.temperature"):
            cid=s.heat_circuit if op=="heating.flow" else s.dhw_circuit
            self._call("POST",f"/devices/{s.device_id}/circuits/{cid}/actions/target-temp",
                       body={"target_temp":proposal["requested"]})
        elif op in ("heating.schedule","heating.off"):
            mid=s.schedule_mode if op=="heating.schedule" else s.off_mode
            self._call("POST",f"/devices/{s.device_id}/modes/{mid}/actions/activate",
                       body={"circuit_id":s.heat_circuit})
        else:
            raise UpstreamError("write_disabled")
