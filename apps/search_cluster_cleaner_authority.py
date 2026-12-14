#!/usr/bin/env python3
"""Local administrator contract for SKU publication and revocable cleaner grants.

This changes local authorization only and never contacts WB or starts a job.
"""

import argparse
from datetime import datetime
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from packages.application.search_cluster_cleaner_authority import CleanerAuthority
from packages.application.search_cluster_cleaner_web import CleanerWeb


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--runtime-dir", type=Path, required=True)
    p.add_argument("--admission-dir", type=Path, required=True)
    sub = p.add_subparsers(dest="action", required=True)
    sub.add_parser("publish-catalog")
    preview = sub.add_parser("preview-daily-grants")
    preview.add_argument("--batch-id", required=True)
    preview.add_argument("--expires-at", required=True, help="ISO 8601 with explicit UTC offset")
    indexes = sub.add_parser("read-indexes")
    indexes.add_argument("--apply-window", default="")
    q = sub.add_parser("quiesce-legacy")
    q.add_argument("--evidence", required=True)
    q = sub.add_parser("prepare-legacy-return")
    q.add_argument("--transition-id", required=True)
    q.add_argument("--quiesce-request-id", required=True)
    q.add_argument("--evidence", required=True)
    q = sub.add_parser("daily-onboarding")
    q.add_argument("--actor", required=True)
    q.add_argument("--expected-revision", type=int, required=True)
    q.add_argument("--include-manual", action="store_true", help="Allow owner-selected batches to use the same preflight")
    q.add_argument("--renew-existing", action="store_true", help="Explicitly reset expiry of unrevoked auto grants")
    choice = q.add_mutually_exclusive_group(required=True)
    choice.add_argument("--expires-at", help="ISO 8601 with explicit UTC offset")
    choice.add_argument("--disable", action="store_true")
    for name in ("replace", "revoke", "restore-actor"):
        q = sub.add_parser(name)
        q.add_argument("--actor", required=True)
        q.add_argument("--expected-revision", type=int, required=True)
        if name == "replace":
            q.add_argument("--grants", type=Path, required=True)
        elif name == "revoke":
            q.add_argument("--target", required=True)
        else:
            q.add_argument("--subject", required=True)
    args = p.parse_args()
    if args.action == "read-indexes":
        from packages.application.search_cluster_cleaner_indexes import prepare_indexes
        from packages.application.search_cluster_cleaner_store import CleanerStore
        from packages.application.storage_registry import StoreRegistry

        store = CleanerStore(StoreRegistry(args.runtime_dir), admission_dir=args.admission_dir)
        print(json.dumps(prepare_indexes(store, apply_window=args.apply_window)))
        return
    if args.action == "quiesce-legacy":
        from packages.application.search_cluster_cleaner_lifecycle import (
            request_quiesce,
        )

        print(
            json.dumps(
                request_quiesce(args.runtime_dir, evidence=args.evidence),
                ensure_ascii=False,
            )
        )
        return
    if args.action == "prepare-legacy-return":
        from packages.application.search_cluster_cleaner_lifecycle import prepare_legacy_return
        from packages.application.search_cluster_cleaner_admission import AdmissionGuard
        from packages.application.search_cluster_cleaner_store import CleanerStore
        from packages.application.storage_registry import StoreRegistry

        store = CleanerStore(StoreRegistry(args.runtime_dir), admission_dir=args.admission_dir)
        result = prepare_legacy_return(store, AdmissionGuard(args.admission_dir, store),
                                       transition_id=args.transition_id, request_id=args.quiesce_request_id,
                                       evidence=args.evidence)
        print(json.dumps(result, ensure_ascii=False))
        return
    web = CleanerWeb.from_env(args.runtime_dir, admission_dir=args.admission_dir)
    cleaner = web.require_service()
    authority = CleanerAuthority(args.admission_dir, cleaner.store)
    if args.action == "preview-daily-grants":
        expiry = datetime.fromisoformat(args.expires_at)
        if expiry.utcoffset() is None:
            raise ValueError("explicit time zone required")
        result = authority.preview_daily_grants(cleaner, generation=web.generation,
                                                batch_id=args.batch_id, expires_at=expiry.timestamp())
    elif args.action == "daily-onboarding":
        expiry = None if args.disable else datetime.fromisoformat(args.expires_at)
        if expiry is not None and expiry.utcoffset() is None:
            raise ValueError("explicit time zone required")
        result = authority.configure_daily(cleaner, web.generation, actor=args.actor,
                                           expected_revision=args.expected_revision,
                                           expires_at=expiry.timestamp() if expiry is not None else None,
                                           renew_existing=args.renew_existing, include_manual=args.include_manual)
    elif args.action == "publish-catalog":
        result = authority.publish_catalog(cleaner.account)
    elif args.action == "replace":
        result = authority.replace_permissions(
            account=cleaner.account,
            generation=web.generation,
            grants=json.loads(args.grants.read_text()),
            actor=args.actor,
            expected_revision=args.expected_revision,
        )
    elif args.action == "revoke":
        result = authority.revoke(
            args.target, actor=args.actor, expected_revision=args.expected_revision
        )
    else:
        result = authority.restore_actor(
            args.subject, actor=args.actor, expected_revision=args.expected_revision
        )
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
