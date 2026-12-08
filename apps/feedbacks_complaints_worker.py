"""Dedicated complaint owner; never runs the three-hour calculation."""

from pathlib import Path
import argparse
import json
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from packages.application.feedback_complaints_dispatch import drain, isolated
from packages.application.secondary_worker_release import COMPLAINTS, startup_identity, publish_startup, release_complete
from packages.application.secondary_service_entrypoints import complaints_service_entrypoint


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime-dir", required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--systemd-service", action="store_true")
    mode.add_argument("--once", action="store_true")
    args = parser.parse_args()
    runtime = Path(args.runtime_dir)
    identity = startup_identity() if args.systemd_service else None
    app = None
    published = False
    while True:
        if isolated(runtime):
            if app is None:
                app = complaints_service_entrypoint(runtime)
            if app is None:  # Owner changed while the service was waking.
                continue
            if identity is not None and not published:
                publish_startup(runtime, COMPLAINTS, identity)
                published = True
            if not release_complete(identity):
                time.sleep(1)
                continue
            app.feedbacks_complaints_block.recover_dispatch()
            app.feedbacks_auto_complaints_block.recover_dispatch()
            result = drain(runtime)
        else:
            app = None
            result = {"status": "paused", "reason": "complaint_owner_not_isolated"}
        if args.once:
            print(json.dumps(result))
            return
        time.sleep(1)


if __name__ == "__main__":
    main()
