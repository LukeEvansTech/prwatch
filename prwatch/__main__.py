"""prwatch command line.

python -m prwatch serve                 # web UI on 127.0.0.1:8080 plus the scheduled sweeps
python -m prwatch sweep                # one sweep now
python -m prwatch push-forget DEVICE   # remove one phone, by the start of its token
"""

from __future__ import annotations

import argparse
import os
import sys

from fieldkit import logs, push

from . import config, sweep
from .db import open_db


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="prwatch")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve")
    sub.add_parser("sweep")
    sub.add_parser("push-forget").add_argument("device")
    a = ap.parse_args(argv)
    logs.setup()
    s = config.load()
    db = open_db(s.common.db_path)

    if a.cmd == "serve":
        import uvicorn  # pylint: disable=import-outside-toplevel

        from .web import create_app  # pylint: disable=import-outside-toplevel

        app = create_app(s, db, start_scheduler=True)
        port = int(os.environ.get("PORT", "8080"))
        uvicorn.run(app, host=s.bind_address, port=port, log_config=None)
        return 0
    if a.cmd == "push-forget":
        said = push.forget_device(db, a.device)
        print(said)
        return 0 if said == "removed" else 1
    run_id = sweep.run(db, s, trigger="cli")
    row = db.one("SELECT status FROM runs WHERE id = ?", run_id)
    return 0 if row is not None and row["status"] == "success" else 1


if __name__ == "__main__":
    sys.exit(main())
