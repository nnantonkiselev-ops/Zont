"""CLI: serve, inspect, approve, or locally clear an unverified write interlock."""
import argparse
from contextlib import contextmanager
import fcntl
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import sqlite3
import sys

from .control import Control, Refused
from .settings import read_settings,private_directory

class RuntimeFilter(logging.Filter):
    def __init__(self, minlevel):
        super().__init__()
        self.minlevel=minlevel

    def filter(self, record):
        return record.name=="zont.control" or record.levelno>=self.minlevel

def logging_setup(settings, *, operator=False):
    # The long-lived listener has exactly one file writer. Operator commands
    # use a separate, serialized audit stream so they cannot race with rotation.
    filename="operator.log" if operator else "gateway.log"
    path=settings.state_dir/filename
    fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_APPEND|os.O_NOFOLLOW,0o600)
    os.close(fd)
    logger=logging.getLogger("zont")
    logger.handlers.clear()
    logger.propagate=False
    logger.setLevel(logging.INFO)
    f=RotatingFileHandler(path,maxBytes=settings.log_bytes,backupCount=settings.log_backups,encoding="utf-8")
    f.addFilter(RuntimeFilter(getattr(logging,settings.log_level)))
    formatter=logging.Formatter("%(asctime)sZ %(levelname)s %(name)s %(message)s","%Y-%m-%dT%H:%M:%S")
    import time
    formatter.converter=time.gmtime
    f.setFormatter(formatter)
    logger.addHandler(f)
    logging.raiseExceptions=False

@contextmanager
def process_lock(path):
    fd=os.open(path,os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW,0o600)
    with os.fdopen(fd,"r+") as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused("local_process_busy") from None
        yield

def main(argv=None):
    os.umask(0o077)
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--config",default=os.environ.get("ZONT_CONFIG"),type=Path,required=not os.environ.get("ZONT_CONFIG"))
    modes=p.add_subparsers(dest="action",required=True)
    for name in ("serve","check-config"):
        modes.add_parser(name)
    for name in ("inspect","approve"):
        modes.add_parser(name).add_argument("plan_id")
    modes.add_parser("clear-unverified").add_argument("--verified-in-zont",action="store_true",required=True)
    args=p.parse_args(argv)
    try:
        s=read_settings(args.config)
        private_directory(s.state_dir)
        if args.action=="check-config":
            from .server import LocalOnly
            from .settings import header,own_file
            LocalOnly(None,s)
            header(json.loads(own_file(s.token_file,16384))["token"],token=True)
            print(json.dumps({"config":"ok","mode":s.mode,"operations":s.operations}))
            return 0
        if args.action=="serve":
            import uvicorn
            from .server import create_app
            with process_lock(s.state_dir/"service.lock"):
                logging_setup(s)
                logging.getLogger("zont").info("gateway_start mode=%s",s.mode)
                uvicorn.run(create_app(s),host="127.0.0.1",port=s.port,workers=1,
                            proxy_headers=False,server_header=False,access_log=False,
                            log_level="error",limit_concurrency=24,timeout_keep_alive=5,
                            timeout_graceful_shutdown=110)
            return 0
        with process_lock(s.state_dir/"operator.lock"):
            logging_setup(s,operator=True)
            ctl=Control(s,None)
            if args.action=="inspect":
                print(json.dumps(ctl.inspect(args.plan_id),ensure_ascii=False,indent=2))
            elif args.action=="approve":
                ctl.approve(args.plan_id)
                print("One plan approved locally. No command was sent.")
            else:
                ctl.clear_unverified()
                print("Interlock cleared; earlier plans invalidated. No command was sent.")
        return 0
    except Refused as exc:
        print(f"Refused: {exc}",file=sys.stderr)
    except (ValueError,OSError,KeyError,TypeError,sqlite3.Error) as exc:
        print(f"Unavailable: {type(exc).__name__}. Check settings and private file permissions.",
              file=sys.stderr)
    return 2

if __name__=="__main__":
    raise SystemExit(main())
