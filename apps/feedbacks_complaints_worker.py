"""Dedicated complaint owner; never runs the three-hour calculation."""

from pathlib import Path
import argparse
import json
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from packages.application.feedback_complaints_dispatch import drain, isolated
from packages.application.secondary_service_entrypoints import complaints_service_entrypoint


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime-dir", required=True)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    runtime = Path(args.runtime_dir)
    app = None
    while True:
        if isolated(runtime):
            if app is None:
                app = complaints_service_entrypoint(runtime)
            if app is None:  # Owner changed while the service was waking.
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
