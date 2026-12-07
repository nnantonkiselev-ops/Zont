from dataclasses import replace
import json
import httpx
import pytest
from starlette.testclient import TestClient

from gateway.control import Control
from gateway.server import create_app
from gateway.settings import ConfigError, own_file, private_directory
from gateway.zont import Zont, UpstreamError

def auth(s):
    return {"Authorization":"Bearer "+s.access_token_file.read_text().strip()}

def headers(s):
    return {**auth(s),"Accept":"application/json, text/event-stream","MCP-Protocol-Version":"2025-11-25"}

def rpc(client,s,method,params=None):
    data={"jsonrpc":"2.0","id":1,"method":method}
    if params is not None:
        data["params"]=params
    out=client.post("/mcp",headers=headers(s),json=data)
    assert out.status_code==200,out.text
    return out.json()["result"]

def test_mcp_readonly_lists_no_write_tools(settings,cabinet):
    s=replace(settings,history_days=0)
    with TestClient(create_app(s,adapter=cabinet),base_url=f"http://127.0.0.1:{s.port}",client=("127.0.0.1",53000)) as c:
        listed=rpc(c,s,"tools/list")
        assert {t["name"] for t in listed["tools"]}=={"zont_get_status","zont_get_summary","zont_get_history"}
        status=rpc(c,s,"tools/call",{"name":"zont_get_status","arguments":{}})
        assert status.get("structuredContent",json.loads(status["content"][0]["text"]))["room_c"]==22.1
        assert cabinet.writes==[]

def test_mcp_end_to_end_requires_local_approval(writers,cabinet):
    s=replace(writers,history_days=0)
    with TestClient(create_app(s,adapter=cabinet),base_url=f"http://127.0.0.1:{s.port}",client=("127.0.0.1",53000)) as c:
        def tool(n,**a):
            res=rpc(c,s,"tools/call",{"name":n,"arguments":a})
            return res.get("structuredContent",json.loads(res["content"][0]["text"]))
        plan=tool("zont_prepare_live_command",operation="heating.flow",target_c=51)["plan_id"]
        assert tool("zont_execute_live_command",plan_id=plan)["reason"]=="host_approval_required"
        assert not cabinet.writes
        Control(s,cabinet).approve(plan)
        assert tool("zont_execute_live_command",plan_id=plan)["status"]=="verified"
        assert len(cabinet.writes)==1

def test_local_checks_and_body_size(settings,cabinet):
    s=replace(settings,history_days=0)
    app=create_app(s,adapter=cabinet)
    url=f"http://127.0.0.1:{s.port}"
    with TestClient(app,base_url=url,client=("127.0.0.1",53000)) as c:
        assert c.get("/healthz").status_code==401
        assert c.get("/healthz",headers={**auth(s),"host":"bad.invalid"}).status_code==403
        assert c.get("/healthz",headers={**auth(s),"Origin":"http://localhost"}).status_code==403
        assert c.get("/healthz",headers=auth(s)).json()["mode"]=="read-only"
        assert c.post("/mcp",headers=headers(s),content=b"x"*65537).status_code==413
    with TestClient(create_app(s,adapter=cabinet),base_url=url,client=("198.51.100.4",53000)) as c:
        assert c.get("/v1/readings",headers=auth(s)).status_code==403

def test_private_files_and_no_symlink(settings,tmp_path):
    link=tmp_path/"link"
    link.symlink_to(settings.token_file)
    with pytest.raises(OSError):
        own_file(link,4096)
    settings.token_file.chmod(0o644)
    with pytest.raises(ConfigError):
        own_file(settings.token_file,4096)
    settings.state_dir.chmod(0o755)
    with pytest.raises(ConfigError):
        private_directory(settings.state_dir)

@pytest.mark.parametrize("kwargs",[
    {"mode":"real-readonly"},{"mode":"control"},{"port":80},{"device_id":True},
    {"allow_heat_modes":True},{"verify_attempts":75},{"log_backups":-1},{"heat_max_c":100},
    {"allow_dhw_target":"true"},{"client":"test\r\nbad"},{"max_delta_c":3},
])
def test_config_fails_closed(settings,kwargs):
    with pytest.raises(ConfigError):
        replace(settings,**kwargs).validate()

def test_official_outbound_shape_and_no_readonly_write(settings,writers,cabinet):
    seen=[]
    def handler(req):
        seen.append((req.method,str(req.url),json.loads(req.content) if req.content else None))
        assert req.headers["x-zont-client"]=="test@example.invalid"
        assert req.headers["x-zont-token"]=="test-placeholder-never-a-real-token"
        assert "Authorization" not in req.headers
        return httpx.Response(200,stream=httpx.ByteStream(json.dumps({"ok":True,"device":cabinet.state()}).encode()))
    t=httpx.MockTransport(handler)
    with pytest.raises(UpstreamError,match="disabled"):
        Zont(settings,transport=t).write({"operation":"heating.flow","requested":51})
    z=Zont(writers,transport=t)
    assert z.state()["id"]==1001
    z.write({"operation":"heating.flow","requested":51})
    z.write({"operation":"heating.off","requested":1302})
    assert seen==[
        ("GET","https://my.zont.online/api/widget/v3/devices/1001",None),
        ("POST","https://my.zont.online/api/widget/v3/devices/1001/circuits/1201/actions/target-temp",{"target_temp":51}),
        ("POST","https://my.zont.online/api/widget/v3/devices/1001/modes/1302/actions/activate",{"circuit_id":1201}),
    ]
    z.close()

@pytest.mark.parametrize("res",[
    httpx.Response(302,headers={"location":"https://other.invalid"}),
    httpx.Response(200,headers={"content-encoding":"gzip"},stream=httpx.ByteStream(b"not-gzip")),
    httpx.Response(200,stream=httpx.ByteStream(b'{"ok":true,"device":{"id":1002}}')),
    httpx.Response(200,stream=httpx.ByteStream(b'{"ok":false,"error":"test-placeholder-never-a-real-token"}')),
    httpx.Response(200,stream=httpx.ByteStream(b" "*2097153)),
])
def test_upstream_errors_bounded_and_not_reflected(settings,res):
    visits=[]
    def handler(req):
        visits.append(req.url.host)
        return res
    with pytest.raises(UpstreamError) as e:
        Zont(settings,transport=httpx.MockTransport(handler)).state()
    assert visits==["my.zont.online"]
    assert "test-placeholder" not in str(e.value)
