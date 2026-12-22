"""Read-only Web Vitrina catalog for authenticated WB Buyer observations."""

from __future__ import annotations

from dataclasses import dataclass, replace
from math import isfinite
from types import SimpleNamespace
from typing import Any, Iterable, Mapping

from packages.application import sheet_vitrina_v1_cycle_spp as spp
from packages.business_time import business_date_from_timestamp
from packages.contracts.registry_upload_bundle_v1 import MetricV2Item

SOURCE_KEY = "wb_buyer_authenticated"
WALLET_PRICE_METRIC_KEY = "buyer_wallet_price_rub"
NONWALLET_PRICE_METRIC_KEY = "buyer_nonwallet_price_rub"
EFFECTIVE_DISCOUNT_METRIC_KEY = "effective_nonwallet_discount"
AVG_EFFECTIVE_DISCOUNT_METRIC_KEY = "avg_effective_nonwallet_discount"
AUTHENTICATED_SPP_METRIC_KEY = "authenticated_spp"
AUTHENTICATED_DISCOUNT_LABEL = "СПП с авторизацией"
METRIC_KEYS = (
    WALLET_PRICE_METRIC_KEY,
    NONWALLET_PRICE_METRIC_KEY,
    EFFECTIVE_DISCOUNT_METRIC_KEY,
    AVG_EFFECTIVE_DISCOUNT_METRIC_KEY,
    AUTHENTICATED_SPP_METRIC_KEY,
)


def extend_metrics_with_authenticated_buyer(metrics: Iterable[MetricV2Item]) -> list[MetricV2Item]:
    existing = list(metrics)
    keys = {item.metric_key for item in existing}
    additions = (
        (WALLET_PRICE_METRIC_KEY, "Цена покупателя с кошельком, ₽", "rub", 516, "SKU"),
        (NONWALLET_PRICE_METRIC_KEY, "Цена покупателя без кошелька, ₽", "rub", 517, "SKU"),
        (EFFECTIVE_DISCOUNT_METRIC_KEY, AUTHENTICATED_DISCOUNT_LABEL, "percent", 518, "SKU"),
        (AVG_EFFECTIVE_DISCOUNT_METRIC_KEY, AUTHENTICATED_DISCOUNT_LABEL, "percent", 518, "TOTAL"),
        (AUTHENTICATED_SPP_METRIC_KEY, "СПП покупателя, %", "percent", 519, "SKU"),
        (spp.GUEST, "СПП без авторизации", "percent", 519, "SKU"),
        ("avg_" + spp.GUEST, "СПП без авторизации", "percent", 519, "TOTAL"),
        (spp.COMBINED, "СПП", "percent", 520, "SKU"),
        ("avg_" + spp.COMBINED, "СПП", "percent", 520, "TOTAL"),
    )
    return [
        *existing,
        *(
            MetricV2Item(
                metric_key=key,
                enabled=True,
                scope=scope,
                label_ru=label,
                calc_type="metric",
                calc_ref=(EFFECTIVE_DISCOUNT_METRIC_KEY if key == AVG_EFFECTIVE_DISCOUNT_METRIC_KEY else spp.TOTALS.get(key, key)),
                show_in_data=True,
                format=metric_format,
                display_order=order,
                section="Цены",
            )
            for key, label, metric_format, order, scope in additions
            if key not in keys
        ),
    ]


HIDDEN_BUYER_ROWS = frozenset({
    AUTHENTICATED_SPP_METRIC_KEY, NONWALLET_PRICE_METRIC_KEY, "avg_spp", "seller_price_change_rub",
    "spp_proxy", "avg_spp_proxy", "buyer_price_rub",
})


def visible_authenticated_buyer_metrics(metrics: Iterable[MetricV2Item]) -> list[MetricV2Item]:
    """Visibility only. Keep the underlying pair, event ledger and API inputs."""
    return [item for item in metrics if item.metric_key not in HIDDEN_BUYER_ROWS]


def load_visible_snapshot(runtime: Any, now: Any) -> Any:
    # Use the very same business-date anchor and atomic published fallback as Web Vitrina.
    from packages.application.sheet_vitrina_v1_web_vitrina import _load_default_visible_snapshot
    from packages.business_time import default_business_as_of_date
    return _load_default_visible_snapshot(runtime=runtime, default_as_of_date=default_business_as_of_date(now))


def published_buyer_rows(snapshot: Any, nm_ids: Iterable[int]) -> dict[int, dict[str, Any]]:
    """One publication and column. Never fill a gap from an earlier day or an action."""
    result = {int(nm): {} for nm in nm_ids}
    dates = list(getattr(snapshot, "date_columns", ()) or ())
    sheet = next((s for s in getattr(snapshot, "sheets", ()) if s.sheet_name == "DATA_VITRINA"), None)
    if not dates or not sheet:
        return result
    day = max(dates)
    index = 2 + dates.index(day)
    cells = (getattr(snapshot, "metadata", {}) or {}).get("server_cell_presentation") or {}
    rows = {r[1]: r for r in sheet.rows if len(r) > index}
    for nm, record in result.items():
        for key in (WALLET_PRICE_METRIC_KEY, EFFECTIVE_DISCOUNT_METRIC_KEY):
            row_id = f"SKU:{nm}|{key}"
            if row_id not in rows:
                continue
            cell = (cells.get(row_id) or {}).get(day) or {}
            provenance = cell.get("source_provenance") or {}
            facts = cell.get("metric_observations") or provenance.get("metric_observations") or []
            if (cell.get("source") != SOURCE_KEY or cell.get("source_as_of_date") != day
                    or len(facts) != 1 or not isinstance(facts[0], Mapping)):
                continue
            measured = str(facts[0].get("measured_at") or "")
            reference = str(facts[0].get("observation_reference") or "")
            if (not measured or measured != cell.get("source_observed_at")
                    or not reference.endswith(f":{nm}") or not reference.rpartition(":")[0]
                    or provenance.get("metric_key", key) != key or provenance.get("business_date", day) != day
                    or provenance.get("source_key", SOURCE_KEY) != SOURCE_KEY):
                continue
            try:
                if business_date_from_timestamp(measured) != day:
                    continue
                value = float(rows[row_id][index])
            except (ValueError, TypeError):
                continue
            if not isfinite(value) or (key == WALLET_PRICE_METRIC_KEY and value <= 0):
                continue
            record.update({key: value, key + "__date": day, key + "__observed_at": measured})
    return result


def projection_payload(projection: Mapping[str, Any], *, business_date: str) -> SimpleNamespace:
    """Adapt the persisted daily projection to the existing source status reader."""

    diagnostics = dict(projection.get("diagnostics") or {})
    first_run = str(diagnostics.get("first_run_business_date") or "")
    pre_cutover = not first_run or business_date < first_run
    scope_unknown = diagnostics.get("eligible_scope_source") == "unknown_historical_roster"
    kind = "not_available" if pre_cutover or scope_unknown else str(projection.get("kind") or "empty")
    if pre_cutover:
        diagnostics["reason"] = "pre_cutover"
    elif scope_unknown:
        diagnostics["reason"] = "eligible_roster_unknown"
    items = [
        SimpleNamespace(**dict(item))
        for item in ([] if scope_unknown else projection.get("items", []))
        if isinstance(item, Mapping) and type(item.get("nm_id")) is int
    ]
    latest_measured_at = max((str(item.measured_at or "") for item in items), default="")
    detail = "pre_cutover" if pre_cutover else "eligible_roster_unknown" if scope_unknown else "persisted_authenticated_buyer_observations"
    if kind == "empty" and str(diagnostics.get("current_auth_run_reference") or ""):
        detail += "; account_context_reset=true"
    if latest_measured_at:
        detail += f"; latest_measured_at={latest_measured_at}"
    coverage = diagnostics.get("metric_coverage", {})
    for key, label in ((WALLET_PRICE_METRIC_KEY, "daily_wallet"),
                       (NONWALLET_PRICE_METRIC_KEY, "daily_nonwallet"),
                       (EFFECTIVE_DISCOUNT_METRIC_KEY, "daily_discount")):
        metric = coverage.get(key, {})
        if metric:
            detail += f"; {label}={metric['covered_count']}/{metric['requested_count']}"
            if diagnostics.get("slot_started_at"):
                detail += f"; slot_{label}={metric['fresh_count']}/{metric['requested_count']}"
    if diagnostics.get("stage_status"):
        detail += f"; stage_status={diagnostics['stage_status']}; stage_reason={diagnostics.get('stage_reason', '')}"
    detail += "; expected_account_match=unknown; spp_evidence=components_unknown; business_completeness=shadow"
    return SimpleNamespace(
        kind=kind,
        snapshot_date=str(projection.get("snapshot_date") or business_date),
        requested_count=0 if scope_unknown else int(projection.get("requested_count") or 0),
        covered_count=0 if scope_unknown else int(projection.get("covered_count") or 0),
        missing_nm_ids=[] if scope_unknown else list(projection.get("missing_nm_ids") or []),
        items=items,
        diagnostics=diagnostics,
        temporal_snapshot_acceptable=(kind == "incomplete" and diagnostics.get("projection_policy") in {
            "authenticated_daily_independent_v2", "legacy_published_cells_preserved_v1"}),
        detail=detail,
    )


def _plain_projection_value(value):
    """Canonical cached payloads hydrate nested dictionaries as namespaces."""
    if isinstance(value, Mapping):
        return {key: _plain_projection_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain_projection_value(item) for item in value]
    if isinstance(value, SimpleNamespace):
        return _plain_projection_value(vars(value))
    return value


_PROJECTION_FIELDS = ("frozen_input_digest", "slot_started_at", "publication_cutoff_at",
                      "auth_run_reference", "profile_reference")


@dataclass(frozen=True)
class DiscountScope:
    members: tuple[int, ...]
    scope_version: str
    catalog_version: str
    receipt: dict | None = None
    legacy_binding: dict | None = None

    def proof(self, members=None):
        ids = self.members if members is None else sorted(members)
        return dict(scope_version=self.scope_version, catalog_version=self.catalog_version,
                    calculation_scope=[f"SKU:{nm}" for nm in ids])

    def matches_projection(self, cell, day, members):
        """The same value, including zero, can belong to a different run."""
        proof = cell.get("source_provenance") or {}
        if (not isinstance(proof, dict) or proof.get("business_date") != day
                or proof.get("source_key") != SOURCE_KEY or proof.get("metric_key") != EFFECTIVE_DISCOUNT_METRIC_KEY
                or cell.get("source_as_of_date", day) != day):
            return False
        binding = self.legacy_binding or self.receipt.get("projection_binding")
        if not isinstance(binding, dict) or binding.keys() != set(_PROJECTION_FIELDS):
            return False
        for key, value in binding.items():
            if proof.get(key) != value or cell.get(key, value) != value:
                return False
        observations = proof.get("metric_observations")
        if not isinstance(observations, list) or cell.get("metric_observations", observations) != observations:
            return False
        if (proof.get("requested_count") != len(members) or proof.get("daily_covered_count") != len(observations)
                or proof.get("observation_version", self.receipt["observation_version"]) != self.receipt["observation_version"]
                or any(not isinstance(obs, dict) for obs in observations)):
            return False
        if proof.get("slot_started_at"):
            fresh = sum(obs.get("fresh_in_slot") is True for obs in observations)
            if proof.get("fresh_in_slot_count") != fresh or cell.get("fresh_in_slot_count") != fresh:
                return False
        facts = [self.receipt["facts"].get(str(n), {}).get(EFFECTIVE_DISCOUNT_METRIC_KEY, {}) for n in members]
        expected = [f for f in facts if f.get("latest_valid") is True]
        return len(observations) == len(expected) and all(
            fact.get("observation_reference") and obs.get("observation_reference") == fact["observation_reference"]
            and fact.get("observed_at") and obs.get("measured_at") == fact["observed_at"]
            and all(binding[k] and fact.get(k) == binding[k] for k in ("profile_reference", "auth_run_reference"))
            and ("fresh_in_slot" not in fact or (obs.get("fresh_in_slot") is True) == fact["fresh_in_slot"])
            for obs, fact in zip(observations, expected))


def _legacy_discount_scope(dated, day, version, receipt, cell):
    """Read a sealed pre-binding Ready only with its original TOTAL and dated roster."""
    from packages.application.day_sources import _ids, seller_selection
    # Before discount rosters were introduced, this was the exact working
    # selection. Never apply today's inactivity exemptions to a saved mean.
    original = seller_selection(dated, day)
    ids = receipt.get("buyer_applicable_nm_ids")
    proof = cell.get("source_provenance")
    evidence = cell.get("metric_scope_evidence")
    new_fields = {"scope_version", "catalog_version", "calculation_scope", "observation_version", "source_version"}
    if (not original or not _ids(ids) or ids != sorted(original[0])
            or not _ids(dated.get("applicable_nm_ids")) or set(dated["applicable_nm_ids"]) != set(ids)
            or "late_positive_nm_ids" in receipt or receipt.get("valid_response") is not True
            or receipt.get("fresh") is not True or not isinstance(receipt.get("response_complete"), bool)
            or not isinstance(proof, dict) or not isinstance(evidence, dict)
            or new_fields.intersection(cell) or new_fields.intersection(proof)
            or cell.get("source") != SOURCE_KEY or cell.get("source_as_of_date") != day
            or cell.get("projection_policy") != "authenticated_daily_independent_v2"
            or not proof.get("frozen_input_digest") or not all(k in proof for k in _PROJECTION_FIELDS)
            or cell.get("metric_observations") != proof.get("metric_observations")
            or any(cell.get(k) != proof[k] for k in ("frozen_input_digest", "slot_started_at", "publication_cutoff_at"))
            or evidence.get("operand_date") != day or evidence.get("sku_metric_keys") != [EFFECTIVE_DISCOUNT_METRIC_KEY]):
        return None
    requested, received, missing = (receipt.get(k + "_nm_ids") for k in ("requested", "received", "missing"))
    facts = receipt.get("facts")
    if (not all(_ids(x) for x in (requested, received, missing))
            or not set(received) <= set(requested) <= set(dated["candidate_nm_ids"])
            or set(missing) != set(requested) - set(received)
            or receipt.get("transport_kind") not in ("success", "incomplete")
            or receipt["transport_kind"] == "success" and missing
            or receipt["response_complete"] != (
                set(dated["candidate_nm_ids"]) - original[1] <= set(received)
                and (receipt["transport_kind"] == "success" or receipt.get("partial_verified") is True))
            or set(facts) != set(map(str, received))
            or any("fresh_in_slot" in row[EFFECTIVE_DISCOUNT_METRIC_KEY] for row in facts.values())):
        return None
    # The archived observation list follows the original config order, which
    # can differ from the sorted receipt IDs and from today's table order.
    roster = {f"SKU:{n}": n for n in ids}
    ordered = evidence.get("applicable_scope")
    if (not isinstance(ordered, list) or len(ordered) != len(ids)
            or not all(isinstance(r, str) for r in ordered) or set(ordered) != roster.keys()):
        return None
    absent = [r for r in ordered if not facts.get(str(roster[r]), {}).get(EFFECTIVE_DISCOUNT_METRIC_KEY, {}).get("latest_valid")]
    if (evidence.get("missing_scope") != absent or cell.get("requested_count") != len(ids)
            or cell.get("daily_covered_count") != len(ids) - len(absent)):
        return None
    binding = {k: proof[k] for k in _PROJECTION_FIELDS}
    scope = DiscountScope(tuple(ids), dated["scope_version"], version, receipt, binding)
    return scope if scope.matches_projection(cell, day, [roster[r] for r in ordered]) else None


def discount_scope(catalog, day, total_cell=None, receipt=None):
    """Resolve the same dated buyer roster before materialization and on read."""
    from packages.application.day_sources import _ids, _intact, buyer_selection
    dated = catalog.get("day_scopes", {}).get(day)
    version = catalog.get("catalog_versions_by_date", {}).get(day, catalog.get("catalog_version"))
    if (not isinstance(dated, dict) or not dated.get("scope_version")
            or catalog.get("error") or not isinstance(version, str) or not version.strip()
            or catalog.get("unknown_assortment_nm_ids_by_date", {}).get(day)):
        return None
    cell = total_cell or {}
    if receipt is not None:
        if (not isinstance(receipt, dict) or not _intact(receipt, SOURCE_KEY, day)
                or receipt.get("scope_version") != dated.get("scope_version") or receipt.get("catalog_version") != version):
            return None
        # The source seal covers the entire response, but the archived
        # calculations independently name the input versions they used.
        versions = {SOURCE_KEY: receipt["observation_version"], "scope_version": receipt["scope_version"]}
        calculations = receipt.get("calculations")
        facts = receipt.get("facts")
        if (not isinstance(calculations, dict) or not isinstance(facts, dict)
                or any(not isinstance(row, dict) or not isinstance(row.get(EFFECTIVE_DISCOUNT_METRIC_KEY), dict)
                       for row in facts.values())
                or any(not isinstance(calc, dict) or calc.get("input_versions") != versions
                       or not _ids(calc.get("covered_nm_ids")) for calc in calculations.values())):
            return None
        if "projection_binding" not in receipt:
            return _legacy_discount_scope(dated, day, version, receipt, cell)
    selection = buyer_selection(dated, day)
    if selection is None:
        return None
    # Only the final pin may contradict an early absence. It can add required
    # cards, never remove a missing observation or certify a complete answer.
    members = selection[0]
    if receipt is not None:
        late = receipt.get("late_positive_nm_ids", [])
        ids = receipt.get("buyer_applicable_nm_ids")
        if (not _ids(late) or late and receipt.get("response_complete") is not False
                or any(dated["assortment_state"].get(str(n)) not in ("pending", "included") for n in late)
                or not _ids(ids) or ids != sorted(members | set(late))):
            return None
        members = set(ids)
    scope = DiscountScope(tuple(sorted(members)), dated["scope_version"], version, receipt)
    # A different day/version must not be used to reinterpret a frozen total.
    if receipt is not None and total_cell is not None:
        if (not scope.matches_projection(cell, day, scope.members)
                or cell["source_provenance"].get("observation_version") != receipt["observation_version"]
                or any(proof.get(k) != v for proof in (cell, cell["source_provenance"]) for k, v in scope.proof().items())):
            return None
    for proof in (cell, cell.get("source_provenance") or {}):
        if (not isinstance(proof, dict) or proof.get("business_date", day) != day
                or proof.get("source_as_of_date", day) != day
                or any(key in proof and proof[key] != value for key, value in scope.proof().items())):
            return None
    return scope


def bind_late_discount(plan, day, receipt):
    """Recompute only this open Ready cell if a late positive enlarged its roster."""
    from packages.application.web_vitrina_group_blocks import dated_discount_average
    row_id = "TOTAL|" + AVG_EFFECTIVE_DISCOUNT_METRIC_KEY
    cells = plan.metadata.get("server_cell_presentation", {})
    total = cells.get(row_id, {}).get(day, {})
    catalog = plan.metadata.get("sku_catalog_scopes", {})
    if not total.get("scope_version") or day not in plan.date_columns or not discount_scope(catalog, day, total):
        return plan
    scope = discount_scope(catalog, day, receipt=receipt)
    sheet = next((s for s in plan.sheets if s.sheet_name == "DATA_VITRINA"), None)
    if not scope or not sheet:
        return plan
    index = 2 + plan.date_columns.index(day)
    rows = {row[1]: row for row in sheet.rows if len(row) > index}
    if row_id not in rows:
        return plan
    operands = {}
    for nm in scope.members:
        key = f"SKU:{nm}|" + EFFECTIVE_DISCOUNT_METRIC_KEY
        if key in rows:
            operands[nm] = SimpleNamespace(nm_id=nm, values_by_date={day: rows[key][index]},
                                           presentation_by_date=cells.get(key, {}))
    value, cell = dated_discount_average(operands, scope, day, total)
    updated = list(rows[row_id])
    updated[index] = value
    revised = replace(sheet, rows=[updated if row is rows[row_id] else row for row in sheet.rows])
    presentation = {**cells, row_id: {**cells[row_id], day: cell}}
    return replace(plan, sheets=[revised if s is sheet else s for s in plan.sheets],
                   metadata={**plan.metadata, "server_cell_presentation": presentation})


def discount_windows(rows, dates, catalog, sources=None):
    """Check the pinned response once per day, including compact group-only reads."""
    catalog = catalog or {}
    total = next((r for r in rows if r.row_id == "TOTAL|" + AVG_EFFECTIVE_DISCOUNT_METRIC_KEY), None)
    windows = {}
    for day in dates:
        cell = total.presentation_by_date.get(day, {}) if total else {}
        inputs = (sources or {}).get(day, {})
        buyer = inputs.get(SOURCE_KEY)
        if (catalog.get("mode_by_date", {}).get(day, catalog.get("mode")) == "unified"
                or catalog.get("working_metrics_by_date", {}).get(day) is True or "scope_version" in cell):
            if sources is not None and not buyer:
                windows[day] = None
            else:
                windows[day] = discount_scope(catalog, day, cell, buyer)
    return windows


def authenticated_buyer_presentation(*, rows, slots, live_sources, evaluator):
    """Persist per-metric factual time, slot freshness and failed attempt in cells.

    These fields are part of both Ready and History. Read-time rendering never
    queries the mutable observation store to upgrade an already published cell.
    Business obligation and an acceptable age remain a separate shadow policy.
    """
    result = {}
    statuses = {status.temporal_slot: status for status in live_sources.statuses
                if status.source_key == SOURCE_KEY}
    for index, slot in enumerate(slots):
        status = statuses.get(slot.slot_key)
        if status is None:
            continue
        diagnostics = _plain_projection_value(status.diagnostics or {})
        lookup = live_sources.slot_lookups[slot.slot_key].authenticated_buyer_lookup
        selected = evaluator.config_for_metric(AVG_EFFECTIVE_DISCOUNT_METRIC_KEY, slot.slot_key)
        members = [item.nm_id for item in (selected or [])]
        for row in rows:
            row_id = row[1]
            scope, metric = row_id.split("|", 1)
            if metric not in {WALLET_PRICE_METRIC_KEY, NONWALLET_PRICE_METRIC_KEY,
                              EFFECTIVE_DISCOUNT_METRIC_KEY, AVG_EFFECTIVE_DISCOUNT_METRIC_KEY}:
                continue
            key = EFFECTIVE_DISCOUNT_METRIC_KEY if metric == AVG_EFFECTIVE_DISCOUNT_METRIC_KEY else metric
            if diagnostics.get("projection_policy") == "legacy_published_cells_preserved_v1":
                result.setdefault(row_id, {})[slot.column_date] = dict(
                    diagnostics.get("historical_published_presentation_by_row_id", {}).get(row_id, {}))
                continue
            if scope.startswith("SKU:"):
                ids = [int(scope[4:])]
            elif scope == "TOTAL":
                ids = members
            else:
                continue
            facts = []
            attempts = []
            for nm_id in ids:
                item = lookup.get(nm_id)
                item_dict = _plain_projection_value(item) if item is not None else {}
                fact = dict(item_dict.get("metric_observations", {}).get(key, {}))
                if item_dict.get(key) is not None:
                    # Legacy accepted payloads retain their source time; they do
                    # not invent freshness for a slot that was never recorded.
                    fact.setdefault("measured_at", item_dict.get("measured_at", ""))
                    facts.append(fact)
                attempt_reason = str(diagnostics.get("latest_metric_attempt_reason_by_nm_id", {}).get(key,
                    diagnostics.get("latest_attempt_reason_by_nm_id", {})).get(str(nm_id), ""))
                attempt_at = str(diagnostics.get("latest_attempt_measured_at_by_nm_id", {}).get(str(nm_id), ""))
                attempts.append({"nm_id": nm_id, "reason": attempt_reason, "measured_at": attempt_at})
            covered = len(facts)
            fresh = sum(fact.get("fresh_in_slot") is True for fact in facts)
            measured = max((str(fact.get("measured_at") or "") for fact in facts), default="")
            oldest = min((str(fact.get("measured_at") or "") for fact in facts), default="")
            missing = row[2 + index] in (None, "")
            failed = [attempt for attempt in attempts if attempt["reason"] not in {"", "calculated_current_profile_nonwallet"}]
            slot_known = bool(diagnostics.get("slot_started_at"))
            reason = ("Разница цены продавца и цены покупателя без кошелька; состав скидки WB отдельно не подтверждён. "
                      if key == EFFECTIVE_DISCOUNT_METRIC_KEY else "Подтверждённая пара покупательских цен WB. ")
            reason += (f"Дневное значение: {covered}/{len(ids)} SKU. " +
                       (f"Новое измерение окна: {fresh}/{len(ids)} SKU. " if slot_known else "") +
                       (f"Фактическое время метрики: {measured}. " if measured else "Подходящего измерения за день нет. "))
            if covered and slot_known and fresh < covered:
                reason += f"Для {covered - fresh} из {len(ids)} SKU в дневное значение вошёл замер вне исходного трёхчасового окна. "
            if failed:
                reason += "Последняя попытка: " + "; ".join(f"{a['measured_at']} — {a['reason']}" for a in failed[:3]) + ". "
            stage = dict(diagnostics.get("stage_result") or {})
            states = diagnostics.get("current_slot_item_states_by_nm_id", {})
            slot_states = [dict(states[str(nm_id)]) for nm_id in ids if str(nm_id) in states]
            pending = set(stage.get("pending_nm_ids") or [])
            unvisited = [nm_id for nm_id in ids if (str(nm_id) in states and
                not states[str(nm_id)].get("attempted_in_slot") and states[str(nm_id)].get("state") != "observed")
                or (str(nm_id) not in states and nm_id in pending)]
            stage_reason = str(stage.get("reason") or stage.get("status") or "")
            queue_reasons = list(dict.fromkeys(state["reason"] for state in slot_states if state["nm_id"] in unvisited and state.get("reason")))
            if unvisited:
                reason += f"Не проверено в этом окне: {len(unvisited)}/{len(ids)} SKU; причина: {', '.join(queue_reasons) or stage_reason}. "
                if stage.get("next_retry_at"):
                    reason += f"Следующий повтор: {stage['next_retry_at']}. "
                elif stage.get("next_retry") == "next_calendar_slot":
                    reason += "Повтор — в следующем плановом запуске. "
            reason += "Личность покупателя не подтверждена. Правила обязательности и допустимого возраста — теневые."
            metric_slot_states = [dict(state.get("metric_states", {}).get(key) or {
                "state": "unavailable" if key == EFFECTIVE_DISCOUNT_METRIC_KEY and state.get("discount_reason") else state["state"],
                "reason": state.get("discount_reason") if key == EFFECTIVE_DISCOUNT_METRIC_KEY and state.get("discount_reason") else state.get("reason", ""),
                "attempted_at": state.get("attempted_at", ""), "attempted_in_slot": state.get("attempted_in_slot", False),
            }, nm_id=state["nm_id"]) for state in slot_states]
            slot_state = ("partial" if unvisited or any(s["state"] != "observed" for s in metric_slot_states)
                          or (slot_known and fresh < len(ids)) else "complete" if slot_known or metric_slot_states else "unknown")
            cell = {
                "source": SOURCE_KEY, "source_as_of_date": slot.column_date,
                "source_observed_at": measured, "source_oldest_observed_at": oldest,
                "quality_state": "missing" if missing else "partial" if covered < len(ids) else "exact",
                "quality_reason": reason, "reason": reason,
                "account_identity": "unverified", "business_completeness_mode": "shadow",
                "daily_covered_count": covered, "requested_count": len(ids),
                "fresh_in_slot_count": fresh if slot_known else None,
                "slot_started_at": diagnostics.get("slot_started_at", ""),
                "publication_cutoff_at": diagnostics.get("cutoff_at", ""),
                "frozen_input_digest": diagnostics.get("frozen_input_digest", ""),
                "projection_policy": diagnostics.get("projection_policy", "legacy"),
                "metric_observations": facts, "latest_attempts": attempts,
                "current_slot_item_states": slot_states,
                "current_slot_metric_states": metric_slot_states,
                "slot_state": slot_state,
            }
            cell["source_provenance"] = {
                "source_key": SOURCE_KEY, "business_date": slot.column_date,
                "metric_key": key, "account_identity": "unverified",
                "auth_run_reference": diagnostics.get("current_auth_run_reference", ""),
                "profile_reference": diagnostics.get("current_profile_reference", ""),
                "metric_observations": facts, "latest_attempts": attempts,
                "daily_covered_count": covered, "requested_count": len(ids),
                "fresh_in_slot_count": fresh if slot_known else None,
                "slot_started_at": diagnostics.get("slot_started_at", ""),
                "publication_cutoff_at": diagnostics.get("cutoff_at", ""),
                "frozen_input_digest": diagnostics.get("frozen_input_digest", ""),
                "current_slot_item_states": slot_states,
                "current_slot_metric_states": metric_slot_states, "slot_state": slot_state,
                "unvisited_nm_ids": unvisited,
                "queue_reason": stage_reason if unvisited else "",
                "next_retry_at": str(stage.get("next_retry_at") or "") if unvisited else "",
                "next_retry": str(stage.get("next_retry") or "") if unvisited else "",
            }
            if scope == "TOTAL" and metric == AVG_EFFECTIVE_DISCOUNT_METRIC_KEY:
                dated, _ = getattr(evaluator, "discount_by_slot", {}).get(slot.slot_key, (None, None))
                if dated is not None:
                    cell.update(dated.proof())
                    cell["source_provenance"].update(dated.proof())
                    inputs = getattr(live_sources.slot_lookups[slot.slot_key], "day_sources", None) or {}
                    if SOURCE_KEY in inputs:
                        cell["source_provenance"]["observation_version"] = inputs[SOURCE_KEY].get("observation_version")
            result.setdefault(row_id, {})[slot.column_date] = cell
    return result
