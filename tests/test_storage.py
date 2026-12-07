from dataclasses import replace
from datetime import timedelta
import logging
import sqlite3

from gateway.__main__ import logging_setup
from gateway.telemetry import Telemetry,utc

def test_telemetry_degrades_without_reusing_old_value(settings,cabinet):
    s=replace(settings,history_days=0)
    t=Telemetry(s,cabinet)
    assert t.snapshot()["flow_c"]==49.5
    cabinet.down=True
    t.tick=-1e30
    status=t.snapshot()
    assert status["status"]=="unavailable" and status["flow_c"] is None
    assert status["received_at"] is None and status["last_success_at"]

def test_history_row_limit_retention_and_summary(settings,cabinet):
    t=Telemetry(replace(settings,history_rows=100,history_days=1),cabinet)
    row=t.snapshot()
    expired={**row,"received_at":(utc()-timedelta(days=2)).isoformat()}
    t.record(expired)
    for k in range(105):
        t.record({**row,"received_at":(utc()-timedelta(seconds=105-k)).isoformat()})
    result=t.history(24,1000)
    assert len(result["readings"])==100
    with sqlite3.connect(t.path) as db:
        assert db.execute("select count(*) from samples").fetchone()==(100,)
    assert t.summary(24)["metrics"]["room_c"]["mean"]==22.1

def test_bounded_rotation_and_separate_audit(settings):
    s=replace(settings,log_bytes=16384,log_backups=2,log_level="WARNING")
    logger=logging.getLogger("zont")
    logging_setup(s)
    logging.getLogger("zont.telemetry").info("skip_me")
    for _ in range(2400):
        logging.getLogger("zont.control").info("write_verified operation=heating.flow")
    files=list(s.state_dir.glob("gateway.log*"))
    assert len(files)==3 and max(p.stat().st_size for p in files)<=s.log_bytes
    assert all("skip_me" not in p.read_text() for p in files)
    assert "write_verified" in (s.state_dir/"gateway.log").read_text()
    for handler in logger.handlers[:]:
        logger.removeHandler(handler)
        handler.close()
