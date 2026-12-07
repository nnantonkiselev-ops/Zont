"""Start the real local listener; never call a tool that reads the controller."""
import json
import socket
import subprocess
import sys
import time

import httpx
import pytest

@pytest.mark.parametrize("writes",[False,True])
def test_local_socket(settings,tmp_path,writes):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1",0))
        port=sock.getsockname()[1]
    config=tmp_path/"config.toml"
    base={"device_id":settings.device_id,"client":settings.client,"token_file":str(settings.token_file),
          "access_token_file":str(settings.access_token_file),"state_dir":str(settings.state_dir),
          "port":port,"history_days":0}
    if writes:
        base.update(mode="control",heat_circuit=1201,dhw_circuit=1202,power_sensor=1104,
                    allow_heat_target=True)
    config.write_text("\n".join(f"{k}={json.dumps(v)}" for k,v in base.items())+"\n")
    config.chmod(0o600)
    root=[sys.executable,"-m","gateway","--config",str(config)]
    check=subprocess.run([*root,"check-config"],capture_output=True,check=True,timeout=12)
    assert json.loads(check.stdout)["config"]=="ok"
    proc=subprocess.Popen([*root,"serve"], stdout=subprocess.DEVNULL,stderr=subprocess.PIPE)
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}",timeout=2,trust_env=False) as client:
            for _ in range(50):
                if proc.poll() is not None:
                    raise RuntimeError(proc.stderr.read().decode())
                try:
                    health=client.get("/healthz")
                    break
                except httpx.ConnectError:
                    time.sleep(.15)
            else:
                raise RuntimeError("local listener did not start")
            assert health.status_code==401
            h={"Authorization":"Bearer "+settings.access_token_file.read_text(),
               "Accept":"application/json, text/event-stream","MCP-Protocol-Version":"2025-11-25"}
            assert client.get("/healthz",headers=h).json()["control_enabled"] is writes
            listing=client.post("/mcp",headers=h,json={"id":1,"jsonrpc":"2.0","method":"tools/list"})
            assert listing.status_code==200
            names={x["name"] for x in listing.json()["result"]["tools"]}
            assert "zont_get_status" in names
            assert ("zont_execute_live_command" in names) is writes
            assert "zont_approve_live_command" not in names
    finally:
        proc.terminate()
        try:
            proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
