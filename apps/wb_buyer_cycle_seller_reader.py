#!/usr/bin/env python3
"""Bounded official quote child; inherited capability verified before network."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def main():
    from apps.wb_buyer_chrome_price import _runner_lock_proof
    parser = argparse.ArgumentParser()
    parser.add_argument('--runtime-dir', type=Path, required=True)
    parser.add_argument('--heavy-fd', type=int, required=True)
    parser.add_argument('--maintenance-fd', type=int, required=True)
    args = parser.parse_args()
    _runner_lock_proof(args.heavy_fd, args.maintenance_fd, args.runtime_dir)
    value = json.loads(sys.stdin.read(65536))
    from packages.adapters.prices_snapshot_block import HttpBackedPricesSnapshotSource
    from packages.contracts.prices_snapshot_block import PricesSnapshotRequest
    source = HttpBackedPricesSnapshotSource(timeout_seconds=float(value['timeout_seconds']))
    result = source.fetch(PricesSnapshotRequest(snapshot_type='current', snapshot_date=value['business_date'], nm_ids=value['nm_ids']))
    received_at = datetime.now(timezone.utc).isoformat()
    print(json.dumps({'received_at': received_at, 'goods': result}, separators=(',', ':')))


if __name__ == '__main__':
    from packages.procedure_journal import cli_scope

    with cli_scope('wb_buyer_cycle_seller_reader'):
        main()
