from dataclasses import replace
import sqlite3

import pytest
from conftest import Cabinet
from gateway.control import Control, Refused, proposal

@pytest.mark.parametrize("target",[None,0,45,47,51.25,99,True,float("nan"),float("inf"),"51"])
def test_invalid_targets(writers,cabinet,target):
    with pytest.raises(Refused):
        proposal(writers,cabinet.state(),"heating.flow",target)

@pytest.mark.parametrize("patch",[
    {"online":False},{"state":{}},{"id":1002},{"alarm":True},{"sensors":[]},{"circuits":[]},
    {"sensors":[{"id":1104,"status":"ok","triggered":True}]},
    {"sensors":[{"id":1104,"status":"ok","triggered":False},{"id":1104,"status":"ok","triggered":False}]},
    {"sensors":[{"id":1104,"status":"ok","triggered":False},{"id":1110,"status":"failure"}]},
])
def test_bad_state_rejected(writers,cabinet,patch):
    with pytest.raises(Refused):
        proposal(writers,{**cabinet.state(),**patch},"heating.flow",51)
    assert not cabinet.writes

def test_readonly_and_per_operation_flags(settings,writers,cabinet):
    for s in (settings,replace(writers,allow_heat_target=False)):
        with pytest.raises(Refused):
            Control(s,cabinet).prepare("heating.flow",51)
    assert not cabinet.writes

def test_one_exact_approval_durable(writers,cabinet):
    c=Control(writers,cabinet)
    pid=c.prepare("heating.flow",51)["plan_id"]
    assert c.inspect(pid)["approved"] is False
    with pytest.raises(Refused,match="host_approval"):
        c.execute(pid)
    assert not cabinet.writes
    c.approve(pid)
    assert c.execute(pid)["status"]=="verified"
    with pytest.raises(Refused):
        Control(writers,cabinet).execute(pid)
    assert len(cabinet.writes)==1

def test_changed_state_refuses(writers,cabinet):
    c=Control(writers,cabinet)
    pid=c.prepare("heating.flow",51)["plan_id"]
    c.approve(pid)
    cabinet.data["circuits"][2]["target_temp"]=44
    with pytest.raises(Refused,match="state_changed"):
        c.execute(pid)
    assert not cabinet.writes

def test_consumed_on_failure_and_recovery(writers,cabinet):
    c=Control(writers,cabinet)
    pid=c.prepare("heating.flow",51)["plan_id"]
    c.approve(pid)
    def failed(p):
        cabinet.writes.append(p)
        raise TimeoutError()
    cabinet.write=failed
    assert c.execute(pid)=={"status":"not_verified","operation":"heating.flow",
                            "sent":"unknown","retry":False,"requires_local_review":True}
    with pytest.raises(Refused,match="prior_attempt"):
        Control(writers,cabinet).prepare("heating.flow",51)
    assert len(cabinet.writes)==1
    c.clear_unverified()
    with pytest.raises(Refused,match="cooldown"):
        c.prepare("heating.flow",51)

def test_other_circuit_side_effect_is_not_success(writers,cabinet):
    c=Control(writers,cabinet)
    pid=c.prepare("dhw.temperature",41)["plan_id"]
    c.approve(pid)
    fn=cabinet.write
    def affects_other(p):
        fn(p)
        cabinet.data["circuits"][2]["target_temp"]=52
    cabinet.write=affects_other
    assert c.execute(pid)["status"]=="not_verified"

@pytest.mark.parametrize("mutation",[
    {"can_be_applied":[1201,1202]},{"can_be_applied":[]},{"timer":1},{"applied":[1201,1202]},
])
def test_mode_scope_fails_closed(writers,mutation):
    a=Cabinet(mode=True)
    a.data["modes"][1].update(mutation)
    with pytest.raises(Refused,match="mode_scope"):
        Control(writers,a).prepare("heating.off")
    assert a.writes==[]

def test_mode_switch_heating_only(writers):
    a=Cabinet(mode=True)
    c=Control(writers,a)
    plan=c.prepare("heating.off")["plan_id"]
    c.approve(plan)
    assert c.execute(plan)["status"]=="verified"
    assert a.data["circuits"][1]["target_temp"]==40
    assert a.data["circuits"][2]["target_temp"]==45

def test_expiration_and_path_rejection(writers,cabinet):
    c=Control(writers,cabinet)
    pid=c.prepare("heating.flow",51)["plan_id"]
    with sqlite3.connect(writers.state_dir/"control.sqlite") as db:
        db.execute("UPDATE plans SET expires=0")
    with pytest.raises(Refused,match="expired"):
        c.approve(pid)
    with pytest.raises(Refused,match="invalid_plan"):
        c.inspect("../invalid")
    assert not cabinet.writes

def test_busy_and_open_plan_cap(writers,cabinet):
    c=Control(writers,cabinet)
    with c._locked():
        with pytest.raises(Refused,match="control_busy"):
            c.prepare("heating.flow",51)
    for _ in range(16):
        c.prepare("heating.flow",51)
    with pytest.raises(Refused,match="too_many"):
        c.prepare("heating.flow",51)
