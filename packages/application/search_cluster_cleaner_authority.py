"""Published SKU input and current, independently revocable dispatch rights.

A snapshot describes identity only. It never grants permission. The permission
lock is retained until the particular cleaner transaction commits; revocation
returns only after previously accepted dispatches are separated from new work.
"""

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import math
import os
from pathlib import Path
import time
import uuid

from packages.contracts.search_cluster_cleaner import CleanerError, canonical, digest

SNAPSHOT_MAX_AGE = 300
SNAPSHOT_REFRESH_SECONDS = 60
MAX_PERMISSION_LIFETIME = 30 * 24 * 3600
DAILY_PRODUCT_TYPES = {
    prefix + group: (kind, frame)
    for prefix, frame in (('', 'black'), ('no_frame_', 'none'))
    for group, kind in (('clean', 'clean'), ('anti_spy', 'anti'), ('matte', 'matte'))
}


def _atomic(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name("." + path.name + "." + uuid.uuid4().hex)
    try:
        with temporary.open("x", encoding="utf-8") as out:
            os.chmod(temporary, 0o600)
            out.write(canonical(value))
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, path)
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        temporary.unlink(missing_ok=True)


def _current_rules_digest():
    from packages.application.search_cluster_cleaner_rules_identity import executable_rules_digest
    return executable_rules_digest()


class CleanerAuthority:
    def __init__(self, directory, store, *, clock=time.time):
        self.directory, self.store, self.clock = Path(directory), store, clock
        self.path = self.directory / "dispatch-permissions.json"
        self.snapshot_path = self.directory / "sku-catalog-snapshot.json"

    @contextmanager
    def _lock(self):
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        with (self.directory / "dispatch-permissions.lock").open("a+b") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

    def _read(self, path):
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(value, dict):
                raise ValueError()
            return value
        except (OSError, ValueError, TypeError) as exc:
            raise CleanerError(
                "dispatch_authority_unavailable",
                "Актуальное право отправки недоступно",
                409,
            ) from exc

    def publish_catalog(self, account):
        """Read the canonical catalog through its published contract, never clone settings."""
        from packages.application.sku_catalog import read_catalog_snapshot

        with self.store.registry.session(
            "operational", mode="ro", operation="cleaner_sku_snapshot", timeout_ms=250
        ) as conn:
            snapshot = read_catalog_snapshot(conn)
        rows = [
            dict(
                nm_id=int(r["nm_id"]),
                item_id=r["item_id"],
                product_type=r.get("product_type"),
                archived=not bool(r.get("is_active", 1)),
            )
            for r in snapshot.items
            if r.get("nm_id")
        ]
        value = dict(
            version=1,
            account=account.key,
            catalog_version=snapshot.version,
            published_at=self.clock(),
            items=rows,
        )
        value["sha256"] = digest(value)
        _atomic(self.snapshot_path, value)
        return value

    def preview_daily_grants(self, cleaner, *, generation, batch_id, expires_at):
        """Draft the initial allowlist from a frozen daily request, never from a live catalog."""
        from packages.application.search_cluster_cleaner import batch_child_id
        from packages.application.search_cluster_cleaner_daily import occurrence_id

        now = self.clock()
        if not math.isfinite(expires_at) or not now < expires_at <= now + MAX_PERMISSION_LIFETIME:
            raise ValueError("invalid expiry")
        if self.path.exists():
            raise CleanerError("authority_already_initialized", "Список разрешений уже существует", 409)
        with self.store.read() as conn:
            conn.execute("BEGIN")
            if not self.store.separated or not self.store._audit_manifest():
                raise CleanerError("local_store_required", "Нужна отдельная база чистки", 409)
            settings = cleaner._settings(conn)
            occurrence = conn.execute("""SELECT d.*,s.owner,s.actor_authority,s.generation,s.created_at AS slot
                FROM cleaner_daily_occurrences d JOIN cleaner_daily_schedules s USING(account,schedule_id)
                WHERE d.account=? AND d.batch_id=? AND d.state='batch_queued' AND s.enabled=1""",
                (cleaner.key, batch_id)).fetchone()
            if (not occurrence or generation != settings["generation"] or generation != occurrence["generation"]
                    or json.loads(occurrence["details"]).get("slot_created_at") != occurrence["slot"]
                    or occurrence_id(cleaner, occurrence["schedule_id"], occurrence["local_date"]) != batch_id
                    or cleaner._active_manual_batch(conn) != batch_id):
                raise CleanerError("schedule_changed", "Нет соответствующего незавершённого запуска", 409)
            request = conn.execute("""SELECT facts FROM cleaner_events WHERE account=?
                AND kind='self_service_batch_requested' AND json_extract(facts,'$.batch_id')=?
                ORDER BY sequence LIMIT 1""", (cleaner.key, batch_id)).fetchone()
            frozen = json.loads(request[0]) if request else {}
            if (frozen.get("account_key") != cleaner.key or frozen.get("generation") != generation
                    or frozen.get("actor") != occurrence["owner"]
                    or frozen.get("actor_authority") != occurrence["actor_authority"]
                    or frozen.get("daily_occurrence") != dict(schedule_id=occurrence["schedule_id"],
                                                               local_date=occurrence["local_date"])
                    or frozen.get("selected_categories") != ["active"] or not frozen.get("items")):
                raise CleanerError("batch_authority_mismatch", "Не подтверждён состав плановой чистки", 409)
            child = conn.execute("""SELECT facts FROM cleaner_events WHERE account=?
                AND kind LIKE 'self_service_%' AND json_extract(facts,'$.job_id')=?
                ORDER BY sequence DESC LIMIT 1""", (cleaner.key, batch_child_id(batch_id, 0))).fetchone()
            job = json.loads(child[0]) if child else {}
            if (job.get("batch_id") != batch_id or job.get("batch_index") != 0 or job.get("state") != "waiting"
                    or job.get("authority_wait_reason") not in {"dispatch_authority_revoked", "dispatch_permissions_missing"}
                    or job.get("write_run_id") or job.get("stage", "fetching") != "fetching"):
                raise CleanerError("job_changed", "Первая пара не ожидает начального допуска", 409)
            targets = []
            for item in frozen["items"]:
                if item["status"] != "active" or any(type(item[k]) is not int or item[k] <= 0 for k in ("advert_id","nm_id")):
                    raise ValueError("invalid frozen pair")
                targets.append(f"{item['advert_id']}:{item['nm_id']}")
            if len(set(targets)) != len(targets) or targets[0] != f"{job['advert_id']}:{job['nm_id']}":
                raise ValueError("inconsistent frozen pairs")
            return [dict(target=t, rules_version=settings["rules_version"], expires_at=expires_at) for t in targets]

    def replace_permissions(
        self, *, account, generation, grants, actor, expected_revision
    ):
        """Explicit administrator command; no catalog refresh can add or renew a grant."""
        if not actor or not generation:
            raise ValueError("actor and generation required")
        prepared = {}
        for grant in grants:
            pair = str(grant["target"])
            fields = pair.split(":")
            if len(fields) != 2 or any(not v.isdigit() or int(v) <= 0 for v in fields):
                raise ValueError("exact target required")
            if (
                pair in prepared
                or not grant.get("rules_version")
                or type(grant.get("expires_at")) not in (float, int)
                or not math.isfinite(grant["expires_at"])
                or not self.clock()
                < grant["expires_at"]
                <= self.clock() + MAX_PERMISSION_LIFETIME
            ):
                raise ValueError("invalid grant")
            prepared[pair] = dict(
                rules_version=grant["rules_version"],
                expires_at=grant["expires_at"],
                revoked=bool(grant.get("revoked", False)),
            )
        with self._lock():
            previous = self._read(self.path) if self.path.exists() else dict(revision=0)
            if previous["revision"] != expected_revision:
                raise CleanerError(
                    "authority_revision_conflict", "Право уже изменено", 409
                )
            if previous.get("account", account.key) != account.key:
                raise CleanerError("account_mismatch", "Иной продавец", 409)
            value = dict(
                version=1,
                account=account.key,
                generation=generation,
                revision=expected_revision + 1,
                actor=actor,
                updated_at=self.clock(),
                grants=prepared,
            )
            value["revoked_actors"] = previous.get("revoked_actors", [])
            # An administrator omitting an old target is never consent to rediscover it.
            excluded = (set(previous.get("daily_excluded", [])) | set(previous.get("grants", {}))) - set(prepared)
            if excluded:
                value["daily_excluded"] = sorted(excluded)
            if "daily_onboarding" in previous:
                value["daily_onboarding"] = dict(previous["daily_onboarding"], enabled=False, expires_at=None)
            _atomic(self.path, value)
            return value

    def configure_daily(self, cleaner, generation, *, actor, expected_revision, expires_at, renew_existing=False, include_manual=False):
        """Explicit, time-bounded admin delegation. Replacement of rights cancels it."""
        with self._lock():
            rights = self._read(self.path)
            now = self.clock()
            if (not self.store.separated or not actor.strip() or rights.get('version') != 1 or rights.get('account') != cleaner.key
                    or rights.get('generation') != generation or rights.get('revision') != expected_revision):
                raise CleanerError('authority_revision_conflict', 'Изменились права или продавец', 409)
            if expires_at is not None and (type(expires_at) not in (int, float)
                    or not now < expires_at <= now + MAX_PERMISSION_LIFETIME):
                raise ValueError('invalid expiry')
            previous = rights.get('daily_onboarding', {})
            scope = dict(rules_version=cleaner.rules_version, rules_digest=cleaner.rules_digest,
                         owner=cleaner.owner_username)
            same_scope = all(previous.get(key) == value for key, value in scope.items())
            policy_id = previous['policy_id'] if same_scope else uuid.uuid4().hex
            if renew_existing:
                if not same_scope or expires_at is None:
                    raise ValueError('renewal requires unchanged scope and explicit expiry')
                for grant in rights['grants'].values():
                    if (grant.get('daily_origin', {}).get('policy_id') == policy_id
                            and grant.get('revoked') is False):
                        grant['expires_at'] = expires_at
            rights['daily_onboarding'] = dict(**scope, enabled=expires_at is not None,
                                              expires_at=expires_at, actor=actor, policy_id=policy_id,
                                              include_manual=include_manual is True and expires_at is not None)
            rights.update(revision=expected_revision + 1, actor=actor, updated_at=now)
            _atomic(self.path, rights)
            return rights

    def daily_catalog_item(self, account_key, nm_id):
        snapshot = self._read(self.snapshot_path)
        unsigned = {k: v for k, v in snapshot.items() if k != "sha256"}
        age = self.clock() - float(snapshot['published_at'])
        if (snapshot.get('version') != 1 or snapshot.get('sha256') != digest(unsigned)
                or snapshot.get('account') != account_key or not 0 <= age <= SNAPSHOT_MAX_AGE):
            raise CleanerError('catalog_stale', 'Нужен свежий справочник SKU', 409)
        matches = [r for r in snapshot['items'] if int(r['nm_id']) == nm_id]
        if (len(matches) != 1 or matches[0]['archived'] is not False
                or not isinstance(matches[0].get('item_id'), str) or not matches[0]['item_id']):
            raise CleanerError('catalog_unavailable', 'Нет однозначной активной карточки SKU', 409)
        if matches[0].get('product_type') not in DAILY_PRODUCT_TYPES:
            raise CleanerError('catalog_group_unknown', 'Не определена группа стекла в справочнике', 409)
        return dict(item_id=matches[0]['item_id'], product_type=matches[0]['product_type'])

    def daily_policy(self, rights, cleaner, generation):
        policy = rights.get('daily_onboarding') or {}
        now = self.clock()
        if (rights.get('version') != 1 or rights.get('account') != cleaner.key
                or rights.get('generation') != generation or policy.get('enabled') is not True
                or not policy.get('policy_id') or policy.get('owner') != cleaner.owner_username
                or cleaner.owner_username.casefold() in rights.get('revoked_actors', [])
                or policy.get('rules_version') != cleaner.rules_version
                or policy.get('rules_digest') != cleaner.rules_digest
                or not now < policy['expires_at'] <= now + MAX_PERMISSION_LIFETIME):
            raise CleanerError('daily_policy_inactive', 'Нет действующего разрешения на автоподключение', 409)
        return policy

    def manual_policy(self, rights, cleaner, generation, actor):
        policy = self.daily_policy(rights, cleaner, generation)
        if (policy.get('include_manual') is not True or not actor
                or actor != cleaner.owner_username.strip().casefold()):
            raise CleanerError('manual_grant_required', 'Автоподключение для ручной чистки выключено', 409)
        return policy

    def grant_daily_pair(self, cleaner, generation, target, *, expected, sku, fingerprint, batch_id, recheck):
        # Never issue a second grant, overwrite a denial or extend an existing term.
        with self._lock():
            rights = self._read(self.path)
            policy = self.daily_policy(rights, cleaner, generation)
            if (rights['revision'] != expected['revision'] or policy != expected['daily_onboarding']
                    or target.key in rights['grants'] or target.key in rights.get('daily_excluded', [])
                    or self.daily_catalog_item(cleaner.key, target.nm_id) != sku):
                raise CleanerError('authority_revision_conflict', 'Изменились условия допуска', 409)
            with self.store.read() as conn:
                settings = cleaner._settings(conn)
                profile = cleaner._profile(conn, target.nm_id)
                if (settings['generation'] != generation or settings['rules_version'] != cleaner.rules_version
                        or not profile or profile.semantic_fingerprint != fingerprint
                        or DAILY_PRODUCT_TYPES[sku['product_type']] != (profile.kind, profile.frame)
                        or conn.execute('SELECT 1 FROM cleaner_target_holds WHERE account=? AND target=?',
                                        (cleaner.key, target.key)).fetchone()):
                    raise CleanerError('daily_profile_changed', 'Допуск товара изменился', 409)
            # Last check under the external permission lock, after all WB reads.
            recheck()
            rights['grants'][target.key] = dict(
                revoked=False, expires_at=policy['expires_at'], rules_version=policy['rules_version'],
                daily_origin=dict(batch_id=batch_id, policy_id=policy['policy_id'],
                                  item_id=sku['item_id'], product_type=sku['product_type'], fingerprint=fingerprint),
            )
            rights.update(revision=rights['revision'] + 1, actor='daily-onboarding', updated_at=self.clock())
            _atomic(self.path, rights)
            return rights

    def revoke(self, target, *, actor, expected_revision):
        with self._lock():
            value = self._read(self.path)
            if value["revision"] != expected_revision:
                raise CleanerError(
                    "authority_revision_conflict", "Право уже изменено", 409
                )
            if target not in value["grants"]:
                raise ValueError("unknown target")
            value["grants"][target]["revoked"] = True
            value.update(
                revision=expected_revision + 1, actor=actor, updated_at=self.clock()
            )
            _atomic(self.path, value)
            return value

    def restore_actor(self, subject, *, actor, expected_revision):
        with self._lock():
            self.require_actor(subject)
            value = self._read(self.path)
            if value["revision"] != expected_revision:
                raise CleanerError(
                    "authority_revision_conflict", "Право уже изменено", 409
                )
            value["revoked_actors"] = [
                name
                for name in value.get("revoked_actors", [])
                if name != subject.casefold()
            ]
            value.update(
                revision=expected_revision + 1, actor=actor, updated_at=self.clock()
            )
            _atomic(self.path, value)
            return value

    @contextmanager
    def permit(self, admission, target, *, actor=None, daily=False, manual_policy_id=None):
        with self._lock():
            # Distinguish an unprovisioned owner from individual revocations.
            # CleanerError is a ValueError, so keep this outside the broad guard.
            if not self.path.is_file():
                raise CleanerError("dispatch_permissions_missing",
                                   "Для службы чистки не настроены разрешения на обработку кампаний", 409)
            try:
                rights = self._read(self.path)
                snapshot = self._read(self.snapshot_path)
                unsigned = {k: v for k, v in snapshot.items() if k != "sha256"}
                now = self.clock()
                if (
                    snapshot.get("version") != 1
                    or snapshot.get("sha256") != digest(unsigned)
                    or snapshot.get("account") != admission["account"]
                    or not math.isfinite(float(snapshot["published_at"]))
                    or not 0
                    <= now - float(snapshot["published_at"])
                    <= SNAPSHOT_MAX_AGE
                ):
                    raise ValueError("catalog stale or identity mismatch")
                matching = [
                    r
                    for r in snapshot["items"]
                    if int(r["nm_id"]) == int(target.split(":")[1])
                ]
                if len(matching) != 1 or matching[0]["archived"]:
                    raise ValueError("catalog target unavailable")
                grant = rights["grants"].get(target)
                with self.store.read() as conn:
                    settings = conn.execute(
                        "SELECT rules_version FROM cleaner_settings WHERE account=?",
                        (admission["account"],),
                    ).fetchone()
                if (
                    rights.get("version") != 1
                    or rights.get("account") != admission["account"]
                    or rights.get("generation") != admission["generation"]
                    or not grant
                    or grant["revoked"]
                    or type(grant.get("revoked")) is not bool
                    or not math.isfinite(float(grant["expires_at"]))
                    or not now
                    < float(grant["expires_at"])
                    <= now + MAX_PERMISSION_LIFETIME
                    or not settings
                    or grant["rules_version"] != settings["rules_version"]
                ):
                    raise ValueError("current dispatch right unavailable")
                if 'daily_origin' in grant:
                    origin = grant['daily_origin']
                    policy = rights['daily_onboarding']
                    manual_allowed = (not daily and actor and manual_policy_id
                                      and policy.get('include_manual') is True
                                      and policy.get('policy_id') == manual_policy_id
                                      and actor == policy.get('owner', '').strip().casefold())
                    if (not (daily and actor is None or manual_allowed) or policy.get('enabled') is not True
                            or origin['policy_id'] != policy['policy_id']
                            or not now < policy['expires_at'] <= now + MAX_PERMISSION_LIFETIME
                            or policy['rules_version'] != settings['rules_version']
                            or policy['rules_digest'] != _current_rules_digest()
                            or policy['owner'].casefold() in rights.get('revoked_actors', [])
                            or matching[0]['item_id'] != origin['item_id']
                            or origin['product_type'] not in DAILY_PRODUCT_TYPES
                            or matching[0].get('product_type') != origin['product_type']):
                        raise ValueError("daily authorization changed")
                    with self.store.read() as conn:
                        current = conn.execute(
                            "SELECT p.fingerprint FROM cleaner_profiles p JOIN cleaner_profile_heads h "
                            "ON p.account=h.account AND p.nm_id=h.nm_id AND p.version=h.active_version "
                            "WHERE p.account=? AND p.nm_id=?", (admission['account'], int(target.split(':')[1]))
                        ).fetchone()
                    if not current or current[0] != origin['fingerprint']:
                        raise ValueError("daily profile changed")
                if actor:
                    if actor.casefold() in rights.get("revoked_actors", []):
                        raise ValueError("actor revoked")
                    self.require_actor(actor)
            except (ValueError, KeyError, TypeError, IndexError) as exc:
                raise CleanerError(
                    "dispatch_authority_revoked",
                    "Отправка ожидает действующего допуска и справочника",
                    409,
                ) from exc
            yield dict(
                revision=rights["revision"], catalog_version=snapshot["catalog_version"]
            )

    def require_actor(self, actor):
        from packages.adapters.registry_upload_http_entrypoint import (
            _web_auth_config,
            _normalize_public_allowed_sections,
        )

        auth = _web_auth_config()
        if auth["enabled"] and actor.casefold() == auth["username"].casefold():
            return
        try:
            with self.store.registry.session(
                "operational",
                mode="ro",
                operation="cleaner_current_actor",
                timeout_ms=250,
            ) as c:
                row = c.execute(
                    "SELECT is_active,role,allowed_sections_json FROM sheet_vitrina_v1_users WHERE lower(username)=?",
                    (actor.casefold(),),
                ).fetchone()
            if (
                not row
                or not row["is_active"]
                or row["role"] not in {"admin", "operator"}
                or "ads"
                not in _normalize_public_allowed_sections(
                    json.loads(row["allowed_sections_json"]), role=row["role"]
                )
            ):
                raise ValueError("actor permission revoked")
        except Exception as exc:
            raise CleanerError(
                "dispatch_actor_revoked",
                "Текущее право автора на рекламу недоступно",
                409,
            ) from exc


def revoke_actor_before_role_change(runtime_dir, actor):
    """The user editor closes cleaner rights before acknowledging revocation."""
    from packages.application.storage_registry import StoreRegistry
    from packages.application.search_cluster_cleaner_store import CleanerStore

    store = CleanerStore(StoreRegistry(Path(runtime_dir)))
    if not store.separated:
        return
    manifest = json.loads(store.manifest_path.read_text())
    directory = manifest.get("admission_dir")
    if not directory:
        raise RuntimeError("cleaner authority directory unavailable")
    authority = CleanerAuthority(Path(directory), store)
    with authority._lock():
        rights = authority._read(authority.path)
        rights["revoked_actors"] = sorted(
            set(rights.get("revoked_actors", [])) | {actor.casefold()}
        )
        rights.update(revision=rights["revision"] + 1, updated_at=time.time())
        _atomic(authority.path, rights)


def manual_batch_policy(conn, account, job):
    """A manual grant requires the exact owner-selected and prepared child."""
    from packages.application.search_cluster_cleaner import batch_child_id
    batch, index = job.get('batch_id'), job.get('batch_index')
    if (not batch or type(index) is not int or index < 0
            or job.get('job_id') != batch_child_id(batch, index)):
        return None
    row = conn.execute(
        "SELECT facts FROM cleaner_events WHERE account=? AND kind LIKE 'self_service_batch_%' "
        "AND json_extract(facts,'$.batch_id')=? ORDER BY sequence DESC LIMIT 1",
        (account, batch)).fetchone()
    parent = json.loads(row[0]) if row else {}
    plan = parent.get('preparation') or {}
    if (not plan or parent.get('daily_occurrence') or parent.get('actor_authority') != 'configured_owner'
            or parent.get('actor') != job.get('actor') or parent.get('generation') != job.get('generation')
            or parent.get('account_key') != account or parent.get('state') not in ('queued', 'running', 'retry_wait')
            or index >= len(parent['items']) or parent.get('current_index') != index
            or str(index) in parent.get('item_updates', {}) or job.get('actor_authority') != 'configured_owner'
            or job.get('account_key') != account):
        return None
    item = parent['items'][index]
    key = f"{item['advert_id']}:{item['nm_id']}"
    if (key in plan['targets'] and key in (parent.get('onboarding') or {}).get('managed', [])
            and all(item[k] == job[k] for k in ('advert_id', 'nm_id'))):
        return plan['policy_id']
    return None


def run_actor(conn, account, run_id):
    return run_authority(conn, account, run_id)[0]


def run_authority(conn, account, run_id):
    """Use the original manual initiator; scheduled batches retain service authority."""
    run = conn.execute(
        "SELECT request_id,trigger,apply_group_id FROM cleaner_runs WHERE account=? AND run_id=?",
        (account, run_id),
    ).fetchone()
    if not run:
        raise CleanerError(
            "dispatch_actor_revoked", "Исходное задание отсутствует", 409
        )
    row = conn.execute(
        "SELECT facts FROM cleaner_events WHERE account=? AND kind LIKE 'self_service_%' AND (json_extract(facts,'$.scan_run_id')=? OR json_extract(facts,'$.write_run_id')=?) ORDER BY sequence DESC LIMIT 1",
        (account, run_id, run_id),
    ).fetchone()
    if row:
        job = json.loads(row["facts"]).get("job_id")
        initial = conn.execute(
            "SELECT facts FROM cleaner_events WHERE account=? AND kind='self_service_requested' AND json_extract(facts,'$.job_id')=? ORDER BY sequence LIMIT 1",
            (account, job),
        ).fetchone()
        if initial:
            facts = json.loads(initial["facts"])
            if is_daily_job(conn, account, facts):
                return None, None
            if facts.get("actor"):
                return facts["actor"], manual_batch_policy(conn, account, facts)
    request = (
        conn.execute(
            "SELECT actor FROM cleaner_requests WHERE account=? AND request_id=?",
            (account, run["request_id"]),
        ).fetchone()
        if run["request_id"]
        else None
    )
    if request:
        return request["actor"], None
    if run["trigger"] == "continuation" and run["apply_group_id"]:
        original = conn.execute(
            "SELECT run_id FROM cleaner_runs WHERE account=? AND apply_group_id=? AND trigger<>'continuation' ORDER BY created_at LIMIT 1",
            (account, run["apply_group_id"]),
        ).fetchone()
        if original:
            return run_authority(conn, account, original["run_id"])
    if run["trigger"] == "scheduled":
        return None, None
    raise CleanerError("dispatch_actor_revoked", "Автор команды не подтверждён", 409)


def is_daily_job(conn, account, job):
    batch_id = job.get("batch_id")
    if not batch_id:
        return False
    parent = conn.execute(
        "SELECT facts FROM cleaner_events WHERE account=? AND kind='self_service_batch_requested' AND json_extract(facts,'$.batch_id')=? ORDER BY sequence LIMIT 1",
        (account, batch_id),
    ).fetchone()
    return bool(parent and json.loads(parent["facts"]).get("daily_occurrence"))
