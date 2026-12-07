"""Plan, authorize and verify write commands. The MCP client cannot authorize."""
from contextlib import contextmanager, closing
from datetime import datetime, timezone
import fcntl
import json
import logging
import math
import os
import re
import secrets
import sqlite3
import time

LOG=logging.getLogger("zont.control")
STATE_KEYS=("type","status","current_mode","is_off","target_temp","time_left","in_summer_mode","work_mode")

class Refused(ValueError):
    pass

def _require(condition, code):
    if not condition:
        raise Refused(code)

def _index(device, name):
    rows=device.get(name)
    _require(type(rows) is list and len(rows)<=256, "invalid_"+name)
    out={}
    for row in rows:
        _require(type(row) is dict and type(row.get("id")) is int and row["id"]>0
                 and row["id"] not in out, "ambiguous_"+name)
        out[row["id"]]=row
    return out

def _number(value):
    return type(value) in (float,int) and -1000<=value<=1000

def _zero(value):
    return type(value) is int and value==0

def _device(s,d):
    _require(type(d) is dict and type(d.get("id")) is int and d["id"]==s.device_id
             and d.get("online") is True and type(d.get("state")) is dict
             and d["state"].get("name")=="online", "controller_unavailable")
    sensors=_index(d,"sensors")
    power=sensors.get(s.power_sensor,{})
    _require(power.get("name")==s.power_sensor_name and power.get("status")=="ok" and power.get("triggered") is False,"power_check_failed")
    _require(not any(x.get("triggered") is True or x.get("status") in
                     ("alarm","failure","error","fault") for x in sensors.values()),"controller_alert")
    for key in ("alarm","has_alarm"):
        _require(key not in d or d[key] is False,"controller_alert")
    circuits=_index(d,"circuits")
    for cid,kind in ((s.heat_circuit,"consumer"),(s.dhw_circuit,"dhw")):
        row=circuits.get(cid,{})
        _require(row.get("type")==kind and row.get("status")=="ok","circuit_unavailable")
    scopes={}
    for cid,row in circuits.items():
        state={k:row[k] for k in STATE_KEYS if k in row}
        _require(all(v is None or type(v) in (bool,int,float,str) and
                     (type(v) is not str or len(v)<=64) and
                     (type(v) is not float or math.isfinite(v)) for v in state.values()),
                 "invalid_circuit_state")
        scopes[str(cid)]=state
    return circuits,scopes

def _mode(s,d,heat):
    modes=_index(d,"modes")
    for mid in (s.schedule_mode,s.off_mode):
        m=modes.get(mid,{})
        _require(m.get("can_be_applied")==[s.heat_circuit] and
                 all(type(x) is int for x in m["can_be_applied"]) and
                 _zero(m.get("timer")) and m.get("applied") in ([],[s.heat_circuit]) and
                 all(type(x) is int for x in m["applied"]), "mode_scope_not_heating_only")
    active=heat.get("current_mode")
    _require(type(active) is int and active in (s.schedule_mode,s.off_mode) and
             heat.get("is_off") is (active==s.off_mode) and
             modes[active]["applied"]==[s.heat_circuit] and
             modes[s.schedule_mode if active==s.off_mode else s.off_mode]["applied"]==[] and
             _zero(heat.get("time_left")) and heat.get("in_summer_mode") is False,
             "heating_mode_unverified")
    return active

def proposal(s,d,op,target=None):
    _require(type(op) is str and op in s.operations,"operation_disabled")
    circuits,before=_device(s,d)
    cid=s.dhw_circuit if op=="dhw.temperature" else s.heat_circuit
    c=circuits[cid]
    if op in ("heating.schedule","heating.off"):
        _require(target is None,"unexpected_target")
        selected=_mode(s,d,c)
        requested=s.schedule_mode if op=="heating.schedule" else s.off_mode
        _require(requested!=selected,"already_in_requested_mode")
    else:
        _require(c.get("is_off") is False and "current_mode" in c and c["current_mode"] is None
                 and c.get("in_summer_mode") is False and _zero(c.get("time_left"))
                 and c.get("work_mode")=="on_request","verified_manual_mode_required")
        old,low,high,step=(c.get(k) for k in ("target_temp","min","max","step"))
        _require(all(_number(x) for x in (target,old,low,high,step)) and
                 0.001<=step<=100 and low<high and low<=old<=high,"invalid_target_or_limits")
        mn,mx=(s.heat_min_c,s.heat_max_c) if op=="heating.flow" else (s.dhw_min_c,s.dhw_max_c)
        pt=(target-low)/step
        _require(max(mn,low)<=target<=min(mx,high) and 0.099999<=abs(target-old)<=s.max_delta_c
                 and abs(pt-round(pt))<=1e-6,"target_outside_safe_limits")
        requested=target
    return {"device_id":s.device_id,"operation":op,"requested":requested,"circuit":cid,"before":before}

def verified(s,d,p):
    c,views=_device(s,d)
    cid=str(p["circuit"])
    other=lambda o:{k:v for k,v in o.items() if k!=cid}
    _require(other(views)==other(p["before"]),"other_circuit_changed")
    if p["operation"] in ("heating.schedule","heating.off"):
        return _mode(s,d,c[p["circuit"]])==p["requested"]
    return views[cid]=={**p["before"][cid],"target_temp":p["requested"]}

class Control:
    def __init__(self,s,adapter):
        self.s,self.z=s,adapter

    @contextmanager
    def _locked(self):
        _require(bool(self.s.operations),"write_disabled")
        # A separate Unix lock covers the network call and final verification, across processes.
        fd=os.open(self.s.state_dir/"control.lock",os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW,0o600)
        with os.fdopen(fd,"r+") as lock:
            try:
                fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:
                raise Refused("control_busy") from None
            with closing(sqlite3.connect(self.s.state_dir/"control.sqlite",timeout=1)) as db:
                db.execute("PRAGMA journal_mode=DELETE")
                db.execute("PRAGMA synchronous=FULL")
                db.execute("PRAGMA max_page_count=1024")
                with db:
                    db.execute("CREATE TABLE IF NOT EXISTS plans (id TEXT PRIMARY KEY, created REAL NOT NULL, expires REAL NOT NULL, command TEXT NOT NULL, approved INTEGER NOT NULL)")
                    db.execute("CREATE TABLE IF NOT EXISTS guard (id INTEGER PRIMARY KEY CHECK(id=1), attempted REAL NOT NULL, unresolved INTEGER NOT NULL)")
                    db.execute("INSERT OR IGNORE INTO guard VALUES(1,0,0)")
                yield db

    @staticmethod
    def _read(db,pid):
        _require(type(pid) is str and re.fullmatch(r"[a-f0-9]{32}",pid) is not None,"invalid_plan_id")
        row=db.execute("SELECT created,expires,command,approved FROM plans WHERE id=?",(pid,)).fetchone()
        now=time.time()
        _require(row is not None and row[0]<=now<row[1],"unknown_or_expired_plan")
        return row

    def _guard(self,db):
        last,pending=db.execute("SELECT attempted,unresolved FROM guard WHERE id=1").fetchone()
        _require(not pending,"prior_attempt_requires_local_review")
        _require(time.time()-last>=self.s.cooldown_s,"cooldown_active")

    def prepare(self,op,target=None):
        with self._locked() as db:
            self._guard(db)
            now=time.time()
            with db:
                db.execute("DELETE FROM plans WHERE expires<=? OR created>?",(now,now))
            _require(db.execute("SELECT COUNT(*) FROM plans").fetchone()[0]<16,"too_many_open_plans")
            p=proposal(self.s,self.z.state(),op,target)
            pid=secrets.token_hex(16)
            now=time.time()
            with db:
                db.execute("INSERT INTO plans VALUES(?,?,?,?,0)",(pid,now,now+self.s.approval_ttl_s,json.dumps(p)))
            return {"status":"approval_required","plan_id":pid,
                    "expires_in_s":self.s.approval_ttl_s,"sent":False,**p}

    def inspect(self,pid):
        with self._locked() as db:
            row=self._read(db,pid)
            return {"proposal":json.loads(row[2]),"approved":bool(row[3]),
                    "expires_at":datetime.fromtimestamp(row[1],timezone.utc).isoformat()}

    def approve(self,pid):
        with self._locked() as db:
            row=self._read(db,pid)
            self._guard(db)
            _require(not row[3],"already_approved")
            with db:
                db.execute("UPDATE plans SET approved=1 WHERE id=?",(pid,))
            LOG.info("plan_approved")

    def clear_unverified(self):
        with self._locked() as db,db:
            db.execute("DELETE FROM plans")
            db.execute("UPDATE guard SET unresolved=0,attempted=? WHERE id=1",(time.time(),))
        LOG.warning("local_operator_cleared_interlock")

    def execute(self,pid):
        with self._locked() as db:
            self._guard(db)
            row=self._read(db,pid)
            _require(row[3]==1,"host_approval_required")
            p=json.loads(row[2])
            op=p["operation"]
            target=p["requested"] if op in ("heating.flow","dhw.temperature") else None
            _require(proposal(self.s,self.z.state(),op,target)==p,"state_changed_replan")
            self._read(db,pid)
            with db:
                db.execute("DELETE FROM plans")
                db.execute("UPDATE guard SET attempted=?,unresolved=1 WHERE id=1",(time.time(),))
            LOG.info("write_attempt operation=%s",op)
            # Once committed, even an exception or crash must not allow replay.
            try:
                self.z.write(p)
            except (ValueError,OSError,TypeError,KeyError):
                LOG.warning("upstream_write_outcome_unknown")
            try:
                for _ in range(self.s.verify_attempts):
                    time.sleep(self.s.verify_interval_s)
                    try:
                        snapshot=self.z.state()
                    except (ValueError,OSError):
                        continue
                    if verified(self.s,snapshot,p):
                        with db:
                            db.execute("UPDATE guard SET unresolved=0 WHERE id=1")
                        LOG.info("write_verified operation=%s",op)
                        return {"status":"verified","operation":op,"requested":p["requested"],"sent":True}
            except (ValueError,OSError,KeyError,TypeError,sqlite3.Error):
                pass
            LOG.error("write_unverified_interlock_set")
            return {"status":"not_verified","operation":op,"sent":"unknown","retry":False,
                    "requires_local_review":True}
