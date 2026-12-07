"""MCP and bounded local HTTP, sharing one fail-closed configuration."""
import asyncio
from contextlib import asynccontextmanager, suppress
import hmac
import logging
import sqlite3
from typing import Any

import anyio
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse

from .control import Control, Refused
from .settings import header, own_file, private_directory
from .telemetry import Telemetry
from .zont import Zont

LOG=logging.getLogger("zont.server")

def response(payload,status=200):
    return JSONResponse(payload,status_code=status,headers={"Cache-Control":"no-store"})

class LocalOnly:
    CAP=65536
    def __init__(self, app, s):
        self.app,self.s=app,s
        self.hosts={f"127.0.0.1:{s.port}",f"localhost:{s.port}"}
        self.token=self.read_token()

    def read_token(self):
        value=header(own_file(self.s.access_token_file,1024).decode("ascii").rstrip("\n"),token=True)
        if len(value)<32:
            raise ValueError("local_access_token_too_short")
        return b"Bearer "+value.encode("ascii")

    async def __call__(self,scope,receive,send):
        if scope["type"]!="http":
            return await self.app(scope,receive,send)
        r=Request(scope)
        peer=scope.get("client")
        hosts=r.headers.getlist("host")
        if not peer or peer[0]!="127.0.0.1" or len(hosts)!=1 or hosts[0] not in self.hosts or "origin" in r.headers:
            return await response({"error":"local_only"},403)(scope,receive,send)
        tokens=[v for k,v in scope.get("headers",[]) if k==b"authorization"]
        if len(tokens)!=1 or len(tokens[0])>1100 or not hmac.compare_digest(tokens[0],self.token):
            return await response({"error":"unauthorized"},401)(scope,receive,send)
        if r.method!="POST":
            return await self.app(scope,receive,send)
        data=bytearray()
        try:
            with anyio.fail_after(5):
                while True:
                    event=await receive()
                    if event["type"]!="http.request":
                        return
                    part=event.get("body",b"")
                    if len(data)+len(part)>self.CAP:
                        return await response({"error":"request_too_large"},413)(scope,receive,send)
                    data.extend(part)
                    if not event.get("more_body",False):
                        break
        except TimeoutError:
            return await response({"error":"request_timeout"},408)(scope,receive,send)
        first=True
        async def replay():
            nonlocal first
            if first:
                first=False
                return {"type":"http.request","body":bytes(data),"more_body":False}
            return await receive()
        return await self.app(scope,replay,send)

def create_app(s, *, adapter=None):
    s.validate()
    private_directory(s.state_dir)
    z=adapter or Zont(s)
    t=Telemetry(s,z)
    ctl=Control(s,z)
    hosts=[f"127.0.0.1:{s.port}",f"localhost:{s.port}"]
    m=FastMCP("ZONT Gateway",host="127.0.0.1",port=s.port,stateless_http=True,json_response=True,
              transport_security=TransportSecuritySettings(
                  enable_dns_rebinding_protection=True,allowed_hosts=hosts,allowed_origins=[]))

    @m.tool()
    async def zont_get_status() -> dict[str, Any]:
        """Read allowlisted live ZONT telemetry; receipt time is not measurement time."""
        return await anyio.to_thread.run_sync(t.snapshot)

    @m.tool()
    async def zont_get_history(hours: int=24,limit: int=60) -> dict[str, Any]:
        """Read bounded history of received samples."""
        return await anyio.to_thread.run_sync(t.history,hours,limit)

    @m.tool()
    async def zont_get_summary(hours: int=24) -> dict[str, Any]:
        """Summarize received measurements. Does not estimate gas consumption."""
        return await anyio.to_thread.run_sync(t.summary,hours)

    if s.operations:
        def guarded(action,*args):
            try:
                return action(*args)
            except Refused as exc:
                LOG.info("control_refused code=%s",exc)
                return {"status":"refused","reason":str(exc),"sent":False}
            except (ValueError,OSError,TypeError,KeyError,sqlite3.Error):
                LOG.warning("control_unavailable")
                return {"status":"unavailable","sent":False}

        @m.tool()
        def zont_live_control_capabilities() -> dict[str, Any]:
            """List the allowed operations. No action is sent."""
            return {"commands":list(s.operations),"requires_local_approval":True,
                    "max_delta_c":s.max_delta_c,"expires_seconds":s.approval_ttl_s}

        @m.tool()
        async def zont_prepare_live_command(operation: str,target_c: float|None=None) -> dict[str, Any]:
            """Read the real controller and prepare an exact plan. Does not send a command."""
            return await anyio.to_thread.run_sync(guarded,ctl.prepare,operation,target_c)

        @m.tool()
        async def zont_execute_live_command(plan_id: str) -> dict[str, Any]:
            """Execute once only after the trusted local operator approves the plan."""
            return await anyio.to_thread.run_sync(guarded,ctl.execute,plan_id)

    @m.custom_route("/healthz",methods=["GET"])
    async def health(_:Request):
        return response({"ok":True,"mode":s.mode,"control_enabled":bool(s.operations)})

    @m.custom_route("/v1/readings",methods=["GET"])
    async def readings(_:Request):
        return response(await anyio.to_thread.run_sync(t.snapshot))

    @m.custom_route("/v1/summary",methods=["GET"])
    async def summary(r:Request):
        try:
            h=int(r.query_params.get("hours","24"))
        except ValueError:
            return response({"error":"invalid_range"},400)
        out=await anyio.to_thread.run_sync(t.summary,h)
        return response(out,400 if out["status"]=="invalid_range" else 503 if out["status"]=="storage_unavailable" else 200)

    app=m.streamable_http_app()
    old=app.router.lifespan_context

    async def poll(stop):
        while not stop.is_set():
            await anyio.to_thread.run_sync(t.snapshot)
            with suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(),s.poll_s)

    @asynccontextmanager
    async def lifetime(application):
        async with old(application):
            stop=asyncio.Event()
            worker=asyncio.create_task(poll(stop)) if s.history_days else None
            try:
                yield
            finally:
                if worker:
                    stop.set()
                    await worker
                if adapter is None:
                    await anyio.to_thread.run_sync(z.close)

    app.router.lifespan_context=lifetime
    return LocalOnly(app,s)
