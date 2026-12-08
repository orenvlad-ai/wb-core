"""Local/offline transfer of personal screen settings."""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from packages.application import personal_ui_store as store, personal_ui_transfer as transfer
from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime-dir", required=True, type=Path)
    parser.add_argument("action", choices=("migrate", "backup", "verify-cutover", "restore", "rollback"))
    parser.add_argument("--backup-dir", type=Path)
    parser.add_argument("--settings-only", action="store_true",
                        help="Back up the three settings documents and the active personal UI store")
    args = parser.parse_args()
    if args.settings_only and args.action != "backup":
        parser.error("--settings-only is valid only for backup")
    if not args.runtime_dir.is_dir():
        parser.error("runtime directory must exist")
    runtime = RegistryUploadDbBackedRuntime(args.runtime_dir.resolve())
    if args.action in {"backup", "verify-cutover", "restore"}:
        if args.backup_dir is None:
            parser.error("--backup-dir is required for backup and restore")
        if args.action == "backup":
            result = transfer.backup(runtime, args.backup_dir, settings_only=args.settings_only)
        elif args.action == "verify-cutover":
            result = transfer.verify_cutover(runtime, args.backup_dir)
        else:
            result = transfer.restore(runtime, args.backup_dir)
    elif args.action == "migrate":
        with store.lifecycle(runtime, True):
            result = store.activate(runtime, explicit=True)
    else:
        result = transfer.rollback(runtime)
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
