#!/usr/bin/env python3
"""Explicit offline cleaner storage transition; every switch remains held."""

from __future__ import annotations
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from packages.application.storage_registry import StoreRegistry
from packages.application.search_cluster_cleaner_store import CleanerStore
from packages.application.search_cluster_cleaner_admission import AdmissionGuard
from packages.application.search_cluster_cleaner_audit_cpu import AuditCpuWait
from packages.application.search_cluster_cleaner_migration import (
    shadow_import,
    cutover,
    rollback,
)
from packages.contracts.search_cluster_cleaner import CleanerError


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["shadow", "cutover", "rollback"])
    parser.add_argument("--runtime-dir", type=Path, required=True)
    parser.add_argument("--admission-dir", type=Path, required=True)
    parser.add_argument("--evidence", required=True)
    parser.add_argument("--expected-shadow-digest")
    args = parser.parse_args()
    store = CleanerStore(StoreRegistry(args.runtime_dir))
    guard = AdmissionGuard(args.admission_dir, store)
    if args.action == "shadow":
        result = shadow_import(store, guard, evidence=args.evidence)
    elif args.action == "cutover":
        if not args.expected_shadow_digest:
            parser.error("cutover requires --expected-shadow-digest")
        result = cutover(
            store,
            guard,
            evidence=args.evidence,
            expected_shadow_digest=args.expected_shadow_digest,
        )
    else:
        try:
            result = rollback(store, guard, evidence=args.evidence)
        except (AuditCpuWait, CleanerError) as exc:
            retry_after = {
                "audit_delivery_busy": "освобождения доставки",
                "audit_backlog": "возобновления доставки",
                "audit_cpu_wait": "проверки доступности квоты CPU",
                "audit_storage_budget": "восстановления свободного места под оба журнала и откат",
            }
            if exc.code not in retry_after:
                raise
            marker = args.runtime_dir / "cleaner_storage_transition.json"
            transition = json.loads(marker.read_text()) if marker.exists() else {}
            print(json.dumps(dict(
                status="waiting", reason=exc.code, message=str(exc),
                next_action="Повторите ту же команду rollback после " + retry_after[exc.code],
                transition_id=transition.get("transition_id"),
                owner_transferred=False,
            ), ensure_ascii=False, sort_keys=True))
            raise SystemExit(75) from None
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
