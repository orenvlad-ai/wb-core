"""Bounded on-demand current-day sync for web-source snapshots."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from time import monotonic
from packages.application.wb_bot_status import PROBE, seller_evidence
from dataclasses import asdict, dataclass, is_dataclass
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import subprocess
from typing import Callable
from urllib import error, parse, request as urllib_request
from zoneinfo import ZoneInfo


DEFAULT_WB_WEB_BOT_DIR = Path("/opt/wb-web-bot")
DEFAULT_WB_AI_DIR = Path("/opt/wb-ai")
DEFAULT_API_BASE_URL = "http://127.0.0.1:8000"
DEFAULT_TIMEOUT_SEC = 600
DEFAULT_SYNC_MODE = "auto"
BUSINESS_TIMEZONE = ZoneInfo("Asia/Yekaterinburg")


@dataclass(frozen=True)
class WebSourceCurrentSyncConfig:
    mode: str
    wb_web_bot_dir: Path
    wb_ai_dir: Path
    api_base_url: str
    timeout_sec: int
    canonical_supplier_id: str
    canonical_supplier_label: str


@dataclass(frozen=True)
class ClosedDaySourceState:
    source_key: str
    snapshot_date: str
    row_count: int
    fetched_at: str | None
    item_digests: dict[str, str] | None = None


def _serving_item_digest(item):
    value=asdict(item) if is_dataclass(item) else dict(item)
    for key,v in value.items():
        if isinstance(v,(int,float,Decimal)) and not isinstance(v,bool):
            number=float(v);value[key]=int(number) if number.is_integer() else number
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=False).encode()).hexdigest()


def serving_payload_matches(state, payload, nm_ids=None):
    if state.snapshot_date<'2026-09-11':return True
    if state.item_digests is None or payload is None:return False
    items=payload.get('items') if isinstance(payload,dict) else getattr(payload,'items',None)
    if not isinstance(items,list):return False
    actual={str(i['nm_id'] if isinstance(i,dict) else i.nm_id):_serving_item_digest(i) for i in items}
    expected={k:v for k,v in state.item_digests.items() if nm_ids is None or int(k) in nm_ids}
    return len(actual)==len(items) and actual==expected


def qualified_serving_state(source_key,snapshot_date,raw,target):
    """Bind observation time to the complete serving generation, not raw alone."""
    empty={'row_count':0,'fetched_at':None,'item_digests':None}
    if not raw or len(raw)!=len(target):return empty
    funnel=source_key=='seller_funnel_snapshot'
    fields=('nm_id','name','vendor_code','view_count','open_card_count','ctr') if funnel else ('nm_id','views_current','ctr_current','orders_current','position_avg')
    source={r['nm_id']:r for r in raw};serving={r['nm_id']:r for r in target}
    if len(source)!=len(raw) or len(serving)!=len(target) or set(source)!=set(serving):return empty
    clocks=[];digests={}
    for nm,row in source.items():
        after=serving[nm]
        if funnel:
            if row['snapshot_date']!=snapshot_date or after['snapshot_date']!=snapshot_date:return empty
        elif any(r['date_from']!=snapshot_date or r['date_to']!=snapshot_date for r in (row,after)) or row['raw_json']!=after['raw_json']:return empty
        if any(row[k]!=after[k] for k in fields):return empty
        if not row.get('fetched_at') or not after.get('handoff_synced_at'):return empty
        observed=_parse_timestamp(str(row['fetched_at']))
        if _parse_timestamp(str(after['handoff_synced_at']))<observed:return empty
        if funnel and (not after.get('source_fetched_at') or _parse_timestamp(str(after['source_fetched_at']))!=observed):return empty
        clocks.append(observed)
        digests[str(nm)]=_serving_item_digest({k:after[k] for k in fields})
    return {'row_count':len(target),'fetched_at':min(clocks).isoformat(),'item_digests':digests}


def load_web_source_current_sync_config() -> WebSourceCurrentSyncConfig:
    raw_timeout = str(
        os.environ.get("SHEET_VITRINA_WEBSOURCE_CURRENT_SYNC_TIMEOUT_SEC", DEFAULT_TIMEOUT_SEC)
    ).strip()
    try:
        timeout_sec = int(raw_timeout)
    except ValueError as exc:
        raise ValueError(
            "SHEET_VITRINA_WEBSOURCE_CURRENT_SYNC_TIMEOUT_SEC must be an integer"
        ) from exc
    if timeout_sec < 1:
        raise ValueError("SHEET_VITRINA_WEBSOURCE_CURRENT_SYNC_TIMEOUT_SEC must be positive")

    return WebSourceCurrentSyncConfig(
        mode=str(
            os.environ.get("SHEET_VITRINA_WEBSOURCE_CURRENT_SYNC_MODE", DEFAULT_SYNC_MODE)
        ).strip().lower()
        or DEFAULT_SYNC_MODE,
        wb_web_bot_dir=Path(
            str(
                os.environ.get(
                    "SHEET_VITRINA_WEBSOURCE_CURRENT_SYNC_WB_WEB_BOT_DIR",
                    DEFAULT_WB_WEB_BOT_DIR,
                )
            ).strip()
        ),
        wb_ai_dir=Path(
            str(
                os.environ.get(
                    "SHEET_VITRINA_WEBSOURCE_CURRENT_SYNC_WB_AI_DIR",
                    DEFAULT_WB_AI_DIR,
                )
            ).strip()
        ),
        api_base_url=str(
            os.environ.get(
                "SHEET_VITRINA_WEBSOURCE_CURRENT_SYNC_API_BASE_URL",
                DEFAULT_API_BASE_URL,
            )
        ).strip()
        or DEFAULT_API_BASE_URL,
        timeout_sec=timeout_sec,
        canonical_supplier_id=str(os.environ.get("SELLER_PORTAL_CANONICAL_SUPPLIER_ID", "")).strip(),
        canonical_supplier_label=str(os.environ.get("SELLER_PORTAL_CANONICAL_SUPPLIER_LABEL", "")).strip(),
    )


class ShellBackedWebSourceCurrentSync:
    """Materialize current-day Search Analytics and Seller Funnel before refresh."""

    def __init__(
        self,
        config: WebSourceCurrentSyncConfig | None = None,
        *,
        closed_day_source_state_loader: Callable[[str, str], ClosedDaySourceState | None] | None = None,
    ) -> None:
        self.config = config or load_web_source_current_sync_config()
        self.observed_states: dict[tuple[str, str], ClosedDaySourceState] = {}
        self._closed_day_source_state_loader = (
            closed_day_source_state_loader or self._load_closed_day_source_state
        )

    def ensure_snapshot(self, snapshot_date: str) -> None:
        self.observed_states.clear()
        if not self._is_enabled():
            return

        sources = (
            ("search_analytics", self._has_search_analytics_snapshot, self._materialize_search_analytics),
            ("sales_funnel", self._has_sales_funnel_snapshot, self._materialize_sales_funnel),
        )
        ready = {}
        failures = []
        for name, probe, _ in sources:
            try:
                ready[name] = probe(snapshot_date)
            except Exception as exc:
                # An unavailable serving probe is unknown, not permission to
                # overwrite that source. Its sibling may still be collected.
                ready[name] = None
                failures.append(f"{name} initial snapshot probe failed: {exc}")
        if all(ready.values()):
            return
        # Session/account authority is shared. A failure here gates both sources.
        self._ensure_seller_portal_session_ready()

        for name, _, materialize in sources:
            if ready[name] is False:
                try:
                    materialize(snapshot_date)
                except Exception as exc:
                    # Never hand off a failed collector's old raw generation;
                    # the independent sibling still owns its own attempt.
                    failures.append(f"{name} materialization failed: {exc}")

        missing = []
        for name, probe, _ in sources:
            try:
                if not probe(snapshot_date):
                    missing.append(name)
            except Exception as exc:
                missing.append(name)
                failures.append(f"{name} final snapshot probe failed: {exc}")
        if failures or missing:
            detail = "; ".join(failures)
            if missing:
                detail += ("; " if detail else "") + "missing exact-date materialization=" + ",".join(missing)
            raise RuntimeError(f"current-day web-source sync incomplete on {snapshot_date}: {detail}")

    def ensure_closed_day_snapshot(self, *, source_key: str, snapshot_date: str) -> ClosedDaySourceState:
        if not self._is_enabled():
            raise RuntimeError("closed-day web-source sync is disabled in current runtime")
        self._ensure_seller_portal_session_ready()
        if source_key == "web_source_snapshot":
            self._materialize_search_analytics(snapshot_date)
            return self._ensure_closed_day_source_freshness(source_key=source_key, snapshot_date=snapshot_date)
        if source_key == "seller_funnel_snapshot":
            self._materialize_sales_funnel(snapshot_date)
            return self._ensure_closed_day_source_freshness(source_key=source_key, snapshot_date=snapshot_date)
        raise ValueError(f"unsupported closed-day web-source source_key: {source_key}")

    def _collector_command(self, source_key: str, snapshot_date: str) -> list[str]:
        context = PROBE.get()
        scope = ["--runtime-dir", str(context[2])] if context and context[2] else []
        return [str(self.config.wb_web_bot_dir / "venv" / "bin" / "python"),
                str(Path(__file__).resolve().parents[2] / "apps" / "seller_portal_web_source_collect.py"),
                "--source-key", source_key, "--date", snapshot_date,
                "--canonical-env", str(self.config.wb_ai_dir / ".env"),
                "--bot-dir", str(self.config.wb_web_bot_dir), *scope, "--write-source"]

    def _is_enabled(self) -> bool:
        if self.config.mode == "off":
            return False
        if self.config.mode == "force":
            return True
        if self.config.mode != "auto":
            raise ValueError(
                "SHEET_VITRINA_WEBSOURCE_CURRENT_SYNC_MODE must be one of: auto, force, off"
            )
        return self.config.wb_web_bot_dir.exists() and self.config.wb_ai_dir.exists()

    def _has_search_analytics_snapshot(self, snapshot_date: str) -> bool:
        payload = _fetch_json(
            f"{self.config.api_base_url.rstrip('/')}/v1/search-analytics/snapshot"
            f"?{parse.urlencode({'date_to': snapshot_date})}"
        )
        return _is_usable_search_analytics_payload(payload, snapshot_date) and self._current_source_is_fresh("web_source_snapshot", snapshot_date,payload)

    def _has_sales_funnel_snapshot(self, snapshot_date: str) -> bool:
        payload = _fetch_json(
            f"{self.config.api_base_url.rstrip('/')}/v1/sales-funnel/daily"
            f"?{parse.urlencode({'date': snapshot_date})}"
        )
        return _is_usable_sales_funnel_payload(payload, snapshot_date) and self._current_source_is_fresh("seller_funnel_snapshot", snapshot_date,payload)

    def _current_source_is_fresh(self, source_key: str, snapshot_date: str, payload=None) -> bool:
        self.observed_states.pop((source_key, snapshot_date), None)
        if snapshot_date < "2026-09-11":
            return True
        state = self._closed_day_source_state_loader(source_key, snapshot_date)
        if state is None or state.row_count <= 0 or not state.fetched_at:
            return False
        if state.source_key!=source_key or state.snapshot_date!=snapshot_date or (payload is not None and not serving_payload_matches(state,payload)):
            return False
        observed = _parse_timestamp(state.fetched_at)
        now = datetime.now(timezone.utc)
        if observed > now + timedelta(minutes=5) or observed < now - timedelta(hours=1):
            return False
        self.observed_states[(source_key, snapshot_date)] = state
        return True

    def _run(
        self,
        command: list[str],
        *,
        cwd: Path,
        env: dict[str, str],
        label: str,
    ) -> None:
        completed = subprocess.run(
            command,
            cwd=str(cwd),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=self.config.timeout_sec,
        )
        if completed.returncode == 0:
            return
        stdout_tail = completed.stdout.strip()[-800:]
        stderr_tail = completed.stderr.strip()[-800:]
        details = "; ".join(
            part
            for part in [
                f"stdout={stdout_tail}" if stdout_tail else "",
                f"stderr={stderr_tail}" if stderr_tail else "",
            ]
            if part
        )
        raise RuntimeError(f"{label} failed (rc={completed.returncode}){': ' + details if details else ''}")

    def _materialize_search_analytics(self, snapshot_date: str) -> None:
        bot_python = self.config.wb_web_bot_dir / "venv" / "bin" / "python"
        ai_python = self.config.wb_ai_dir / "venv" / "bin" / "python"
        bot_env = _build_env(self.config.wb_web_bot_dir / ".env")
        ai_env = _build_env(self.config.wb_ai_dir / ".env")
        self._run(
            self._collector_command("web_source_snapshot", snapshot_date),
            cwd=self.config.wb_web_bot_dir,
            env=bot_env,
            label=f"search_analytics sync {snapshot_date}",
        )
        self._run(
            [
                str(ai_python),
                "run_web_source_handoff.py",
                "--only",
                "search-analytics",
                "--search-analytics-date-to",
                snapshot_date,
            ],
            cwd=self.config.wb_ai_dir,
            env=ai_env,
            label=f"search_analytics handoff {snapshot_date}",
        )

    def _materialize_sales_funnel(self, snapshot_date: str) -> None:
        bot_python = self.config.wb_web_bot_dir / "venv" / "bin" / "python"
        ai_python = self.config.wb_ai_dir / "venv" / "bin" / "python"
        bot_env = _build_env(self.config.wb_web_bot_dir / ".env")
        ai_env = _build_env(self.config.wb_ai_dir / ".env")
        self._run(
            self._collector_command("seller_funnel_snapshot", snapshot_date),
            cwd=self.config.wb_web_bot_dir,
            env=bot_env,
            label=f"sales_funnel sync {snapshot_date}",
        )
        self._run(
            [
                str(ai_python),
                "run_web_source_handoff.py",
                "--only",
                "sales-funnel",
                "--sales-funnel-date",
                snapshot_date,
            ],
            cwd=self.config.wb_ai_dir,
            env=ai_env,
            label=f"sales_funnel handoff {snapshot_date}",
        )

    def _ensure_closed_day_source_freshness(self, *, source_key: str, snapshot_date: str) -> ClosedDaySourceState:
        state = self._closed_day_source_state_loader(source_key, snapshot_date)
        if state is None or state.row_count <= 0 or state.source_key != source_key or state.snapshot_date != snapshot_date:
            raise RuntimeError(
                "closed_day_source_freshness_not_accepted: "
                f"source_key={source_key}; snapshot_date={snapshot_date}; reason=source_rows_missing_after_sync"
            )
        if not state.fetched_at:
            raise RuntimeError(
                "closed_day_source_freshness_not_accepted: "
                f"source_key={source_key}; snapshot_date={snapshot_date}; reason=source_fetched_at_missing"
            )
        fetched_at = _parse_timestamp(state.fetched_at)
        required_after = _closed_day_required_fetched_after(snapshot_date)
        if fetched_at < required_after or fetched_at > datetime.now(timezone.utc) + timedelta(minutes=5):
            raise RuntimeError(
                "closed_day_source_freshness_not_accepted: "
                f"source_key={source_key}; snapshot_date={snapshot_date}; "
                f"source_fetched_at={fetched_at.isoformat()}; required_after={required_after.isoformat()}"
            )

        return state

    def _load_closed_day_source_state(self, source_key: str, snapshot_date: str) -> ClosedDaySourceState | None:
        ai_python = self.config.wb_ai_dir / "venv" / "bin" / "python"
        ai_env = _build_env(self.config.wb_ai_dir / ".env")
        probe = subprocess.run(
            [
                str(ai_python),
                "-c",
                _CLOSED_DAY_SOURCE_STATE_PROBE_SCRIPT,
                source_key,
                snapshot_date,
                str(Path(__file__).resolve().parents[2]),
            ],
            cwd=str(self.config.wb_ai_dir),
            env=ai_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=self.config.timeout_sec,
        )
        if probe.returncode != 0:
            stderr_tail = probe.stderr.strip()[-800:]
            stdout_tail = probe.stdout.strip()[-800:]
            details = "; ".join(
                part
                for part in [
                    f"stdout={stdout_tail}" if stdout_tail else "",
                    f"stderr={stderr_tail}" if stderr_tail else "",
                ]
                if part
            )
            raise RuntimeError(
                "closed_day_source_freshness_probe_failed: "
                f"source_key={source_key}; snapshot_date={snapshot_date}"
                f"{': ' + details if details else ''}"
            )
        payload = json.loads(probe.stdout or "{}")
        return ClosedDaySourceState(
            source_key=source_key,
            snapshot_date=snapshot_date,
            row_count=int(payload.get("row_count", 0) or 0),
            fetched_at=str(payload.get("fetched_at", "") or "") or None,
            item_digests=payload.get('item_digests'),
        )

    def _ensure_seller_portal_session_ready(self) -> None:
        context = PROBE.get()
        if context and context[2]:
            from apps.seller_portal_automation_guard import seller_portal_automation_lock
            from packages.application import wb_login
            from uuid import uuid4
            root = context[2]
            # Queue the cycle's session check like the dated collector. A complaint
            # may still own the browser when the cycle reaches the seller reports.
            with seller_portal_automation_lock(runtime_dir=root, owner="wb_login", purpose="source",
                    run_id=uuid4().hex, expected_max_seconds=50, inherit_operation=True,
                    wait_seconds=min(120, self.config.timeout_sec)):
                generation = wb_login.seller_profile(self.config.wb_web_bot_dir / "storage_state.json",
                                                     self.config.canonical_supplier_id)
                state = wb_login.read(root, "seller")
                if wb_login.fresh(state, generation, context[1]()) and state.get("access") != "unknown":
                    access = state["access"]
                    seller_evidence(access, generation=generation, checked=state["checked_at"])
                    if access == "valid":
                        return
                    raise RuntimeError("seller_portal_session_invalid: " + access)
                return self._check_seller(context)
        self._check_seller(context)

    def _check_seller(self, context):
        deadline = monotonic() + min(self.config.timeout_sec, 45)
        for attempt in range(2):
            try:
                self._probe_seller_portal(max(1, deadline - monotonic()))
                return
            except (subprocess.TimeoutExpired, OSError, RuntimeError) as error:
                if str(error).startswith("seller_portal_session_missing"):
                    seller_evidence("unknown")
                    raise
                if not str(error).startswith("seller_portal_session_probe_failed"):
                    if not isinstance(error, (subprocess.TimeoutExpired, OSError)):
                        raise
                state = (context[0].get("wb_bots", {}).get("seller", {}) if context else {})
                retry = bool(context and not attempt and not state.get("retried")
                             and deadline - monotonic() > 5 and not isinstance(error, OSError))
                seller_evidence("unknown", retry=retry)
                if not retry:
                    raise

    def _probe_seller_portal(self, timeout: float) -> None:
        storage_state_path = self.config.wb_web_bot_dir / "storage_state.json"
        if not storage_state_path.exists():
            raise RuntimeError(
                "seller_portal_session_missing: "
                "storage_state.json is missing; manual seller portal login is required"
            )

        from packages.application.wb_login import seller_profile
        generation = seller_profile(storage_state_path, self.config.canonical_supplier_id)
        bot_python = self.config.wb_web_bot_dir / "venv" / "bin" / "python"
        bot_env = _build_env(self.config.wb_web_bot_dir / ".env")
        probe = subprocess.run(
            [
                str(bot_python),
                "-c",
                _SELLER_PORTAL_SESSION_PROBE_SCRIPT,
                str(storage_state_path), str(self.config.canonical_supplier_id or ""),
            ],
            cwd=str(self.config.wb_web_bot_dir),
            env=bot_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        )
        if probe.returncode != 0:
            stderr_tail = probe.stderr.strip()[-800:]
            stdout_tail = probe.stdout.strip()[-800:]
            details = "; ".join(
                part
                for part in [
                    f"stdout={stdout_tail}" if stdout_tail else "",
                    f"stderr={stderr_tail}" if stderr_tail else "",
                ]
                if part
            )
            raise RuntimeError(
                "seller_portal_session_probe_failed"
                f"{': ' + details if details else ''}"
            )

        try:
            payload = json.loads(probe.stdout or "{}")
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                "seller_portal_session_probe_failed: invalid probe JSON output"
            ) from exc

        if generation != seller_profile(storage_state_path, self.config.canonical_supplier_id):
            raise RuntimeError("seller_portal_session_probe_failed: profile_changed")
        if payload.get("ok") is True:
            expected_supplier_id = str(self.config.canonical_supplier_id or "").strip()
            if not expected_supplier_id:
                raise RuntimeError("seller_portal_session_probe_failed: supplier_not_configured")
            supplier_context = payload.get("supplier_context")
            current_supplier_id = ""
            if isinstance(supplier_context, dict):
                current_supplier_id = (
                    str(supplier_context.get("current_supplier_id") or "").strip()
                    or str(supplier_context.get("analytics_supplier_id") or "").strip()
                )
                unique_supplier_ids = {
                    str(value or "").strip()
                    for value in (
                        supplier_context.get("current_supplier_id"),
                        supplier_context.get("current_supplier_external_id"),
                        supplier_context.get("analytics_supplier_id"),
                    )
                    if str(value or "").strip()
                }
            else:
                unique_supplier_ids = set()
            if not unique_supplier_ids:
                raise RuntimeError("seller_portal_session_probe_failed: supplier_unknown")
            if unique_supplier_ids != {expected_supplier_id}:
                seller_evidence("wrong_org" if expected_supplier_id not in unique_supplier_ids else "unknown", generation=generation)
                expected_label = str(self.config.canonical_supplier_label or "").strip()
                details = "; ".join(
                    part
                    for part in [
                        f"expected_supplier_id={expected_supplier_id}",
                        f"expected_supplier_label={expected_label}" if expected_label else "",
                        f"current_supplier_id={current_supplier_id}" if current_supplier_id else "",
                    ]
                    if part
                )
                raise RuntimeError(f"seller_portal_wrong_supplier: {details}")
            seller_evidence("valid", generation=generation)
            return

        reason = str(payload.get("reason") or "")
        if reason in {"login_page", "login_redirect", "two_factor_required", "security_challenge"}:
            seller_evidence("login_required" if reason.startswith("login_") else reason, generation=generation)
            raise RuntimeError(f"seller_portal_session_invalid: {reason}")
        raise RuntimeError("seller_portal_session_probe_failed: unconfirmed")


def _build_env(env_path: Path) -> dict[str, str]:
    env = os.environ.copy()
    env.update(_load_env_file(env_path))
    return env


def _load_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip()
    return values


def _fetch_json(url: str) -> dict[str, object] | None:
    request = urllib_request.Request(url, method="GET")
    try:
        with urllib_request.urlopen(request, timeout=5) as response:
            return json.loads(response.read().decode("utf-8"))
    except error.HTTPError as exc:
        if exc.code == 404:
            return None
        body = exc.read().decode("utf-8")
        raise RuntimeError(f"current-day web-source probe failed with status {exc.code}: {body}") from exc
    except error.URLError as exc:
        raise RuntimeError(f"current-day web-source probe failed: {exc}") from exc


def _is_usable_sales_funnel_payload(
    payload: dict[str, object] | None,
    snapshot_date: str,
) -> bool:
    if not isinstance(payload, dict):
        return False
    if str(payload.get("date", "") or "") != snapshot_date:
        return False
    items = payload.get("items")
    if not isinstance(items, list) or not items:
        return False
    return any(
        _item_metric_value(item, "view_count") > 0 or _item_metric_value(item, "open_card_count") > 0
        for item in items
        if isinstance(item, dict)
    )


def _is_usable_search_analytics_payload(
    payload: dict[str, object] | None,
    snapshot_date: str,
) -> bool:
    if not isinstance(payload, dict):
        return False
    if str(payload.get("date_to", "") or "") != snapshot_date:
        return False
    items = payload.get("items")
    if not isinstance(items, list) or not items:
        return False
    return any(
        _item_metric_value(item, "views_current") > 0
        or _item_metric_value(item, "ctr_current") > 0
        or _item_metric_value(item, "orders_current") > 0
        for item in items
        if isinstance(item, dict)
    )


def _item_metric_value(item: dict[str, object], key: str) -> float:
    value = item.get(key)
    if isinstance(value, bool):
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    return 0.0


def _closed_day_required_fetched_after(snapshot_date: str) -> datetime:
    snapshot_day = date.fromisoformat(snapshot_date)
    next_business_day_start = datetime.combine(
        snapshot_day + timedelta(days=1),
        time(0, 0),
        tzinfo=BUSINESS_TIMEZONE,
    )
    return next_business_day_start.astimezone(timezone.utc)


def _parse_timestamp(value: str) -> datetime:
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


_CLOSED_DAY_SOURCE_STATE_PROBE_SCRIPT = r"""
import json
import os
import sys
import psycopg2
sys.path.insert(0,sys.argv[3])
from packages.adapters.web_source_current_sync import qualified_serving_state
source_key,snapshot_date=sys.argv[1:3]
funnel=source_key=='seller_funnel_snapshot'
if source_key not in {'seller_funnel_snapshot','web_source_snapshot'}:raise SystemExit('unsupported-source-key')
rows=[]
for target in (False,True):
    prefix='' if target else 'WEB_SOURCE_SRC_'
    conn=psycopg2.connect(**{name:os.environ[prefix+key] for name,key in
        [('host','PGHOST'),('port','PGPORT'),('dbname','PGDATABASE'),('user','PGUSER'),('password','PGPASSWORD')]},connect_timeout=5)
    conn.set_session(readonly=True,isolation_level='REPEATABLE READ')
    table=('web_source_sales_funnel_daily' if funnel else 'web_source_search_analytics_daily') if target else ('sales_funnel_daily_raw' if funnel else 'search_analytics_raw')
    col='snapshot_date' if funnel else 'date_to'
    try:
        with conn.cursor() as cur:
            cur.execute(f'SELECT * FROM public.{table} WHERE {col}=%s::date ORDER BY nm_id',(snapshot_date,))
            values=[dict(zip([c.name for c in cur.description],r)) for r in cur.fetchall()]
            for row in values:
                for key in ('snapshot_date','date_from','date_to'):
                    if key in row:row[key]=row[key].isoformat()
            rows.append(values)
    finally:conn.rollback();conn.close()
print(json.dumps(qualified_serving_state(source_key,snapshot_date,*rows)))
"""

_SELLER_PORTAL_SESSION_PROBE_SCRIPT = f"""
import sys
sys.path.insert(0, {str(Path(__file__).resolve().parents[2])!r})
from packages.adapters.seller_portal_login_surface import surface
""" + r"""
import time
import json
import sys
import base64
from pathlib import Path
from playwright.sync_api import sync_playwright


storage_state_path = Path(sys.argv[1])
if not storage_state_path.exists():
    print(json.dumps({"ok": False, "status": "seller_portal_session_missing"}))
    raise SystemExit(0)

auth_validate_statuses = []
final_url = ""
title = ""
current_supplier_id = ""
current_supplier_external_id = ""
analytics_supplier_id = ""
analytics_user_id = ""

with sync_playwright() as playwright:
    browser = playwright.chromium.launch(headless=True)
    context = browser.new_context(storage_state=str(storage_state_path))
    page = context.new_page()

    def on_response(response):
        url = response.url
        if (
            "seller.wildberries.ru/ns/passport-portal/" in url
            and "/validate" in url
        ):
            auth_validate_statuses.append(response.status)

    page.on("response", on_response)
    page.goto(
        "https://seller.wildberries.ru/search-analytics/my-search-queries",
        wait_until="domcontentloaded",
        timeout=30000,
    )
    expected = sys.argv[2] if len(sys.argv) > 2 else ""
    deadline = time.monotonic() + 18
    while True:
        final_url = page.url
        reason = surface(page)
        try:
            supplier_cookies = [(item["name"], item.get("value", "").strip())
                for item in context.cookies(["https://seller.wildberries.ru"])
                if item.get("name") in {"x-supplier-id", "x-supplier-id-external"}]
            cookies = dict(supplier_cookies)
            raw = page.evaluate("() => window.localStorage.getItem('analytics-external-data') || ''")
            analytics = json.loads(base64.b64decode(raw).decode("utf-8")) if raw else {}
            current_supplier_id = cookies.get("x-supplier-id", "")
            current_supplier_external_id = cookies.get("x-supplier-id-external", "")
            analytics_supplier_id = str(analytics.get("idSupplier") or "").strip()
            analytics_user_id = str(analytics.get("idUser") or "").strip()
        except Exception:
            current_supplier_id = current_supplier_external_id = analytics_supplier_id = analytics_user_id = ""
        ids = {current_supplier_id, current_supplier_external_id, analytics_supplier_id} - {""}
        if ids:
            ids.update(value for _, value in supplier_cookies if value)
        body_markers = {"login_page": reason == "login_page", "captcha_or_challenge": reason == "security_challenge",
                        "access_denied": reason == "access_denied"}
        has_validate_401 = 401 in auth_validate_statuses
        if reason in {"report", "unverified_page"} and has_validate_401:
            reason = "validate_401"
        if reason == "report":
            reason = "valid" if len(ids) == 1 and page.url == final_url else "unverified_page"
        remaining = deadline - time.monotonic()
        if remaining <= 0 or (reason == "valid" and (not expected or ids == {expected})) or reason in {
                "login_page", "login_redirect", "two_factor_required", "security_challenge", "access_denied"}:
            break
        page.wait_for_timeout(min(500, max(1, int(remaining * 1000))))
    title = page.title()
    browser.close()

ok = reason == "valid"
explicit = reason in {"login_redirect", "login_page", "two_factor_required", "security_challenge"}
print(
    json.dumps(
        {
            "ok": ok,
            "status": "ok" if ok else "seller_portal_session_invalid" if explicit else "seller_portal_session_probe_failed",
            "reason": reason,
            "final_url": final_url,
            "title": title,
            "body_markers": body_markers,
            "body_excerpt": "",
            "auth_validate_statuses": auth_validate_statuses[-10:],
            "has_validate_401": has_validate_401,
            "supplier_context": {
                "current_supplier_id": current_supplier_id,
                "current_supplier_external_id": current_supplier_external_id,
                "analytics_supplier_id": analytics_supplier_id,
                "analytics_user_id": analytics_user_id,
                "unique_supplier_ids": [
                    value
                    for value in dict.fromkeys(
                        [
                            current_supplier_id,
                            current_supplier_external_id,
                            analytics_supplier_id,
                        ]
                    )
                    if value
                ],
            },
        }
    )
)
"""
