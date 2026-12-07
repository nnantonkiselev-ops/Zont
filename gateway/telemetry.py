"""Receive and retain only allowlisted measurements, not raw controller payloads."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import logging
import sqlite3
import threading
import time

LOG=logging.getLogger("zont.telemetry")
FIELDS=("room_c","flow_c","flow_setpoint_c","dhw_c","dhw_setpoint_c","modulation_pct")

def utc():
    return datetime.now(timezone.utc)

def numeric(value,lo=-80,hi=150):
    return value if type(value) in (float,int) and lo<=value<=hi else None

def entity(rows,ident):
    if not ident or type(rows) is not list:
        return {}
    matches=[x for x in rows if type(x) is dict and type(x.get("id")) is int and x["id"]==ident]
    return matches[0] if len(matches)==1 else {}

class Telemetry:
    def __init__(self,s,z):
        self.s,self.z=s,z
        self.lock=threading.Lock()
        self.tick=-1e30
        self.last=None
        self.path=s.state_dir/"history.sqlite"
        self.last_success=None

    def snapshot(self):
        with self.lock:
            if time.monotonic()-self.tick<self.s.poll_s:
                return dict(self.last)
            try:
                d=self.z.state()
                received=utc().isoformat()
                online=d.get("online") is True
                def sensor(ident,kind):
                    row=entity(d.get("sensors"),ident)
                    if online and row.get("status")=="ok" and row.get("type")==kind:
                        if kind=="modulation":
                            return numeric(row.get("value"),0,100)
                        return numeric(row.get("value"))
                    return None
                def target(ident,kind):
                    row=entity(d.get("circuits"),ident)
                    if online and row.get("status")=="ok" and row.get("type")==kind:
                        return numeric(row.get("target_temp"),0,150)
                    return None
                heater=entity(d.get("circuits"),self.s.heat_circuit)
                off=heater.get("is_off")
                sensors=d.get("sensors")
                reported_fault=any(type(x) is dict and (x.get("triggered") is True or x.get("status") in
                                   ("alarm","failure","error","fault")) for x in sensors) if type(sensors) is list else False
                alert=True if online and (reported_fault or d.get("alarm") is True or d.get("has_alarm") is True) else None
                previous=self.last
                row={"source":"zont","status":"available" if online else "controller_offline",
                     "received_at":received,"measured_at":None,"online":online,
                     "heating_enabled":not off if online and heater.get("type")=="consumer" and
                     heater.get("status")=="ok" and type(off) is bool else None,
                     "alert_detected":alert,
                     "room_c":sensor(self.s.room_sensor,"temperature"),
                     "flow_c":sensor(self.s.flow_sensor,"temperature"),
                     "dhw_c":sensor(self.s.dhw_sensor,"temperature"),
                     "flow_setpoint_c":target(self.s.heat_circuit,"consumer"),
                     "dhw_setpoint_c":target(self.s.dhw_circuit,"dhw"),
                     "modulation_pct":sensor(self.s.modulation_sensor,"modulation")}
                if online:
                    self.last_success=received
                if previous is None or previous["status"]!=row["status"]:
                    LOG.info("telemetry_status state=%s",row["status"])
            except (ValueError,OSError,TypeError,KeyError):
                if self.last is None or self.last["status"]!="unavailable":
                    LOG.warning("telemetry_unavailable")
                row={"source":"zont","status":"unavailable","online":None,"received_at":None,
                     "last_success_at":self.last_success,"measured_at":None,"alert_detected":None,
                     "heating_enabled":None,**dict.fromkeys(FIELDS)}
            self.last,self.tick=row,time.monotonic()
            if self.s.history_days and row["status"]=="available":
                try:
                    self.record(row)
                except (sqlite3.Error,OSError):
                    LOG.warning("history_write_failed")
            return dict(row)

    def db(self):
        c=sqlite3.connect(self.path,timeout=2)
        try:
            c.execute("PRAGMA journal_mode=DELETE")
            c.execute("PRAGMA max_page_count=8192")
            with c:
                c.execute("CREATE TABLE IF NOT EXISTS samples (id INTEGER PRIMARY KEY, ts TEXT NOT NULL, data TEXT NOT NULL)")
                c.execute("CREATE INDEX IF NOT EXISTS samples_ts ON samples(ts)")
            return c
        except BaseException:
            c.close()
            raise

    def record(self,row):
        until=(utc()-timedelta(days=self.s.history_days)).isoformat()
        with closing(self.db()) as c,c:
            c.execute("DELETE FROM samples WHERE ts<?",(until,))
            c.execute("DELETE FROM samples WHERE id <= (SELECT id FROM samples ORDER BY id DESC LIMIT 1 OFFSET ?)",
                      (self.s.history_rows-1,))
            c.execute("INSERT INTO samples(ts,data) VALUES(?,?)",(row["received_at"],json.dumps(row,allow_nan=False)))

    def history(self,hours,limit):
        if type(hours) is not int or type(limit) is not int or not (1<=hours<=self.s.history_days*24 and 1<=limit<=1000):
            if self.s.history_days==0:
                return {"status":"disabled","readings":[]}
            return {"status":"invalid_range","readings":[]}
        since=(utc()-timedelta(hours=hours)).isoformat()
        try:
            with closing(self.db()) as c:
                rs=c.execute("SELECT data FROM samples WHERE ts>=? ORDER BY ts DESC,id DESC LIMIT ?",(since,limit)).fetchall()
                return {"status":"ok","readings":[json.loads(x[0]) for x in reversed(rs)]}
        except (sqlite3.Error,OSError,ValueError):
            return {"status":"storage_unavailable","readings":[]}

    def summary(self,hours):
        result=self.history(hours,1000)
        rows=result["readings"]
        metrics={}
        for key in FIELDS:
            seq=[r[key] for r in rows if r.get(key) is not None]
            if seq:
                metrics[key]={"samples":len(seq),"min":min(seq),"max":max(seq),"mean":round(sum(seq)/len(seq),2)}
        return {"source":"zont","status":result["status"],"samples":len(rows),"sample_limit":1000,
                "possibly_truncated":len(rows)==1000,"metrics":metrics,"gas_m3":None,
                "window_start":rows[0]["received_at"] if rows else None,
                "window_end":rows[-1]["received_at"] if rows else None}
