"""Local owner switch and session acknowledgement for the selected three-hour cycle."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from packages.application import wb_buyer_cycle_stage as stage
from packages.application.business_data_heavy_admission import HeavyAdmissionBusy, heavy_admitted
from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runtime-dir', type=Path, required=True)
    commands = parser.add_subparsers(dest='action', required=True)
    commands.add_parser('status')
    switch = commands.add_parser('switch')
    switch.add_argument('owner', choices=('cycle', 'legacy'))
    switch.add_argument('--budget-seconds', type=float, default=stage.DEFAULT_BUDGET_SECONDS)
    switch.add_argument('--reserve-seconds', type=float, default=stage.DEFAULT_RESERVE_SECONDS)
    commands.add_parser('confirm-session')
    args = parser.parse_args()
    root = args.runtime_dir.resolve()
    runtime = RegistryUploadDbBackedRuntime(root)
    if args.action == 'status':
        queue = stage.queue_readback(runtime) if runtime.db_path.exists() else {'slots': [], 'human_attention': []}
        result = {'policy': stage.load_policy(root), **queue}
    else:
        try:
            with heavy_admitted(root, operation='buyer-owner-control'):
                if args.action == 'switch':
                    result = stage.switch_owner(runtime, mode=args.owner, budget_seconds=args.budget_seconds,
                                                reserve_seconds=args.reserve_seconds)
                else:
                    from apps import wb_buyer_chrome_auth, wb_buyer_chrome_price
                    login = wb_buyer_chrome_auth.raw_status()
                    refs = wb_buyer_chrome_price.current_context_references()
                    if (login.get('status') != 'completed' or not login.get('login_confirmed')
                            or not all(refs.values()) or refs['auth_run_reference'] != login.get('run_id')):
                        raise ValueError('buyer login is not confirmed for the current profile')
                    stage.confirm_session(runtime, **refs)
                    result = {'status': 'session_confirmed', 'next_attempt': 'next_calendar_slot'}
        except HeavyAdmissionBusy:
            print(json.dumps({'status': 'busy', 'changed': False}))
            return 2
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == '__main__':
    from packages.procedure_journal import cli_scope

    with cli_scope('wb_buyer_cycle_control'):
        raise SystemExit(main())
