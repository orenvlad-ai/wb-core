"""Request identity and historical read-only account lookup regressions."""

from __future__ import annotations

import hashlib
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from packages.adapters import registry_upload_http_entrypoint as http
from packages.application.registry_upload_db_backed_runtime import (
    RegistryUploadDbBackedRuntime, _default_sheet_vitrina_manage_users_for_role,
    _default_sheet_vitrina_sections_for_role,
)


def check_readonly_old_schemas():
    for columns in ((), ("allowed_sections_json",), ("manage_users",),
                    ("allowed_sections_json", "manage_users")):
        with TemporaryDirectory(prefix="personal-ui-auth-ro-") as tmp:
            runtime = RegistryUploadDbBackedRuntime(Path(tmp))
            with sqlite3.connect(runtime.db_path) as conn:
                conn.execute("CREATE TABLE sheet_vitrina_v1_users (user_id TEXT, username TEXT, "
                             "display_name TEXT, role TEXT, password_hash TEXT, is_active INTEGER, "
                             "created_at TEXT, updated_at TEXT" +
                             (", allowed_sections_json TEXT" if "allowed_sections_json" in columns else "") +
                             (", manage_users INTEGER" if "manage_users" in columns else "") + ")")
                for role in ("admin", "operator", "supplier"):
                    values = [role, role, role, role, "hash", 1, "old", "old"]
                    if "allowed_sections_json" in columns:
                        values.append('[]')
                    if "manage_users" in columns:
                        values.append(0)
                    conn.execute("INSERT INTO sheet_vitrina_v1_users VALUES(" + ",".join("?" for _ in values) + ")", values)
            before = hashlib.sha256(runtime.db_path.read_bytes()).hexdigest()
            with patch("packages.application.registry_upload_db_backed_runtime._ensure_schema", side_effect=AssertionError("auth attempted schema write")):
                for role in ("admin", "operator", "supplier"):
                    user = runtime.load_sheet_vitrina_user_by_username(role)
                    legacy = len(columns) < 2
                    assert user["allowed_sections"] == (_default_sheet_vitrina_sections_for_role(role) if legacy else [])
                    assert user["manage_users"] == (_default_sheet_vitrina_manage_users_for_role(role) if legacy else False)
            assert hashlib.sha256(runtime.db_path.read_bytes()).hexdigest() == before


def check_request_identity():
    user = {"username": "alice", "role": "operator", "allowed_sections": ["vitrina", "sku_management"]}
    config = {"enabled": True, "configured": True}
    paths = (http.DEFAULT_SHEET_WEB_VITRINA_USER_CONFIG_PATH,
             http.DEFAULT_SKU_MANAGEMENT_PATH, http.DEFAULT_SKU_MANAGEMENT_SETTINGS_PATH,
             http.DEFAULT_SKU_INVENTORY_BALANCE_PATH, http.DEFAULT_SKU_INVENTORY_BALANCE_SETTINGS_PATH)
    for path in paths:
        for method in ("GET", "POST"):
            handler = SimpleNamespace(headers={}, command=method)
            with patch.object(http, "_web_auth_config", return_value=config), \
                 patch.object(http, "_resolve_authenticated_web_user", return_value=dict(user)) as resolve, \
                 patch.object(http, "_user_can_access_path", return_value=True), \
                 patch.object(http, "_write_json_response") as response:
                assert http._ensure_web_auth(handler, urlparse(path))  # old client
                key = http._current_web_user_config_key(handler)
                resolve.return_value = dict(user, role="admin")
                assert http._current_web_user_config_key(handler) == key
                assert resolve.call_count == 1, "identity was reread after authorization"
                handler.headers = {"X-WebCore-User-Config-Key": key}
                assert not http._ensure_web_auth(handler, urlparse(path))
                assert response.call_args.args[1] == 412
                assert resolve.call_count == 2, "keepalive reused the preceding identity"
                resolve.return_value = dict(user)
                assert http._ensure_web_auth(handler, urlparse(path))
                resolve.return_value = None
                assert not http._ensure_web_auth(handler, urlparse(path))


def main():
    check_readonly_old_schemas()
    check_request_identity()
    print("personal_ui_identity_smoke: OK (4 historical schemas, 3 roles, 10 API/method combinations)")


if __name__ == "__main__":
    main()
