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
    recovery = commands.add_parser('recover-held', help='Complete one previously prepared held transfer')
    recovery.add_argument('--operation-id', required=True)
    recovery.add_argument('--receipt-fingerprint', required=True)
    receipt = commands.add_parser('held-status', help='Read the current policy and the receipt for one transfer')
    receipt.add_argument('--operation-id', required=True)
    commands.add_parser('confirm-session')
    args = parser.parse_args()
    root = args.runtime_dir.resolve()
    runtime = RegistryUploadDbBackedRuntime(root)
    if args.action == 'status':
        queue = stage.queue_readback(runtime) if runtime.db_path.exists() else {'slots': [], 'human_attention': []}
        result = {'policy': stage.load_policy(root), **queue}
    elif args.action == 'held-status':
        from packages.application.wb_buyer_held_transfer import transfer_status
        result = transfer_status(runtime, args.operation_id)
    elif args.action == 'recover-held':
        from apps import wb_buyer_held_transfer_apply as adapter
        from packages.application.business_data_write_barrier import _validate_fingerprint
        from packages.application import wb_buyer_held_transfer as held
        installed, env_file, _ = adapter._target()
        if root != installed.runtime_dir:
            raise ValueError('held recovery requires the installed runtime')
        observed = held.transfer_status(installed, args.operation_id)
        receipt = observed['receipt']
        if (observed['status'] not in {'prepared', 'policy_committed_receipt_pending'}
                or receipt['fingerprint'] != args.receipt_fingerprint):
            raise ValueError('held recovery requires the exact incomplete receipt')
        original = receipt['request']
        if not original.get('expected_source_fingerprint'):
            raise ValueError('held recovery requires the reviewed source fingerprint')
        _validate_fingerprint(original['expected_source_fingerprint'])
        systemd, _, activity = adapter._clients(root, env_file, include_activity_reader=True)
        result = held.transfer(
            installed, operation_id=args.operation_id, app_dir=adapter.ROOT,
            systemd=systemd, activity_reader=activity, recover_only=True,
            expected_receipt_fingerprint=args.receipt_fingerprint,
            expected_source_fingerprint=original['expected_source_fingerprint'],
            **{field: original[field] for field in adapter.FIELDS})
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
