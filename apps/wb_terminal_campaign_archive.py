#!/usr/bin/env python3
"""Export/read back the local v2 completed-campaign archive; never write to WB."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from packages.adapters.wb_promotion import HttpBackedWbPromotionSource
from packages.application.wb_terminal_campaign_archive import export_terminal_archive, load_terminal_archive


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("export", "readback"))
    parser.add_argument("--directory", type=Path)
    parser.add_argument("--archive", type=Path)
    args = parser.parse_args()
    try:
        seller = os.environ.get("SELLER_PORTAL_CANONICAL_SUPPLIER_ID", "").strip()
        scope = os.environ.get("CHANGE_REGISTRY_ACCOUNT_SCOPE", "seller-portal-primary").strip()
        if not seller or not scope:
            raise ValueError("canonical seller/account configuration is missing")
        if args.command == "export":
            if args.directory is None:
                raise ValueError("--directory is required for export")
            # Pin a single runtime/token for the duration of the archive read.
            class PinnedV2ReadSource(HttpBackedWbPromotionSource):
                def _runtime(self):
                    return self.pinned_runtime
            source = PinnedV2ReadSource(campaign_version="v2")
            source.pinned_runtime = super(PinnedV2ReadSource, source)._runtime()
            path = export_terminal_archive(source=source, seller_id=seller, account_scope=scope,
                                           directory=args.directory)
        else:
            if args.archive is None:
                raise ValueError("--archive is required for readback")
            path = args.archive
        payload = load_terminal_archive(path, seller_id=seller, account_scope=scope)
        print(json.dumps({"status": "verified", "archive_path": str(path),
                          "archive_digest": payload["archive_digest"],
                          "terminal_count_fingerprint": payload["terminal_count_fingerprint"],
                          "completed_campaigns": len(payload["records"]),
                          "interval": payload["interval"], "wb_mutation_calls": payload["wb_mutation_calls"]},
                         sort_keys=True))
        return 0
    except Exception as exc:
        # Never print upstream response bodies, tokens or export payloads.
        print(json.dumps({"status": "failed", "error_code": type(exc).__name__}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
