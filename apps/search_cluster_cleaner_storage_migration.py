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
from packages.application.search_cluster_cleaner_migration import (
    RollbackWait,
    shadow_import,
    cutover,
    rollback,
    localize,
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["budget", "shadow", "cutover", "localize", "rollback"])
    parser.add_argument("--runtime-dir", type=Path, required=True)
    parser.add_argument("--admission-dir", type=Path, required=True)
    parser.add_argument("--evidence", help="for shadow use a unique request reference; reuse it to read back the same result")
    parser.add_argument("--expected-shadow-digest")
    parser.add_argument("--phase", choices=["shadow", "cutover", "localize", "rollback"], help="read-only budget phase")
    args = parser.parse_args()
    store = CleanerStore(StoreRegistry(args.runtime_dir), admission_dir=args.admission_dir)
    guard = AdmissionGuard(args.admission_dir, store)
    if args.phase and args.action != "budget":
        parser.error("--phase applies only to budget")
    if args.action != "budget" and not args.evidence:
        parser.error("storage transition requires --evidence")
    if args.action == "budget":
        from packages.application.search_cluster_cleaner_storage_budget import storage_budget
        phase = args.phase or ("rollback" if store.separated else "shadow")
        if (phase in {"localize", "rollback"}) != store.separated:
            parser.error("selected budget phase does not match the current storage owner")
        shadow = None
        if phase == "cutover":
            receipt = json.loads((store.registry.runtime_dir / "cleaner_shadow_receipt.json").read_text())
            shadow = (store.registry.runtime_dir / receipt["path"]).resolve(strict=True)
            if not shadow.is_relative_to(store.registry.runtime_dir):
                parser.error("shadow path is outside the runtime")
        result = storage_budget(store, migration=True, phase=phase, shadow_path=shadow,
                                restore_inline=phase == "rollback")
    elif args.action == "shadow":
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
    elif args.action == "localize":
        result = localize(store, guard, evidence=args.evidence)
    else:
        try:
            result = rollback(store, guard, evidence=args.evidence)
        except RollbackWait as exc:
            print(json.dumps(dict(
                status="waiting", reason=exc.code, message=str(exc),
                next_action="Повторите ту же команду rollback после " + exc.retry_after[exc.code],
                transition_id=exc.transition_id,
                owner_transferred=exc.owner_transferred,
                external_hold=exc.external_hold,
            ), ensure_ascii=False, sort_keys=True))
            raise SystemExit(75) from None
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
