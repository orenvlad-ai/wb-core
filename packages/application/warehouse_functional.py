"""Canonical six-warehouse state, functional cutover and bounded WB replay.

The immutable ``warehouse_opening_v1`` tables remain audit evidence.  This
module owns the only active warehouse read model.  A version is calculated
from a coherent source capture and published atomically; failed attempts never
replace the last good version.
"""

from __future__ import annotations

from collections import defaultdict
from contextlib import closing, nullcontext
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, localcontext
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Any, Callable, Iterable, Mapping

from packages.application import sku_catalog
from packages.business_time import business_date_from_timestamp
from packages.contracts.stocks_block import is_wb_aggregate
from packages.application.calculation_parameters import CalculationParametersBlock
from packages.application.canonical_cost_engine import CanonicalCostEngine
from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime
from packages.application.sqlite_contention import connect_sqlite
from packages.application.stocks_block import StocksBlock
from packages.application.warehouse_archival_estimate import (
    QUALITY as BUSINESS_APPROVED_ARCHIVAL_ESTIMATE_QUALITY,
    ensure_archival_estimate_schema,
    overlay_opening_cost_rows,
)
from packages.application.warehouse_functional_lock import warehouse_functional_write_lock
from packages.application.warehouse_business_projection import (
    ensure_functional_version_business_time_schema,
    ensure_warehouse_business_projection_schema,
    publish_functional_version_business_projection,
)
from packages.application.warehouse_event_order import (
    ff_operation_replay_sort_key as _ff_operation_replay_sort_key,
)
from packages.application.ff_warehouse_documents import FfWarehouseDocumentView
from packages.application.wb_supply_box_correction import (
    BOX_CORRECTION_TABLE,
    corrected_goods,
    ensure_wb_supply_box_correction_schema,
)
from packages.application.warehouse_stocks import (
    INACTIVE_SUPPLIER_STATUSES,
    WB_FINAL_ACCEPTED_STATUS_ID,
    WB_POST_SHIPMENT_GATE_STATUS_IDS,
    WarehouseOpeningSnapshotError,
    WarehouseStocksBlock,
    _is_doprinato,
    _normalized_wb_record,
    _validated_wb_goods,
)
from packages.application.warehouse_recovery_policy import (
    BeforeImageQuery,
    RecoveryState,
    WarehouseRecoveryRegistry,
    capture_before_images,
)


FUNCTIONAL_CUTOVER_ID = "warehouse_functional_cutover_v1"
CONTRACT_NAME = "sheet_vitrina_v1_warehouse_functional"
CONTRACT_VERSION = "v2"
ZERO = Decimal("0")
ONE = Decimal("1")

STAGE_PRODUCTION = "production"
STAGE_CHINA_TO_FF = "china_to_ff"
STAGE_FF = "ff"
STAGE_FF_TO_WB = "ff_to_wb"
STAGE_WB = "wb"
STAGE_DISCREPANCY = "wb_acceptance_discrepancy"
STAGES = (
    STAGE_PRODUCTION,
    STAGE_CHINA_TO_FF,
    STAGE_FF,
    STAGE_FF_TO_WB,
    STAGE_WB,
    STAGE_DISCREPANCY,
)

STAGE_NAMES = {
    STAGE_PRODUCTION: "На производстве",
    STAGE_CHINA_TO_FF: "Китай → FF",
    STAGE_FF: "Склад FF",
    STAGE_FF_TO_WB: "FF → WB",
    STAGE_WB: "Склад WB",
    STAGE_DISCREPANCY: "Расхождения приёмки WB",
}

BANK_FEE_CATEGORIES = {
    "bank_transfer_fee",
    "currency_control_fee",
    "currency_control_vat",
    "other_bank_fee",
}
LOGISTICS_DOCUMENT_TYPE = "logistics_invoice"
CUSTOMS_DOCUMENT_TYPE = "customs_declaration"
CUSTOMS_BY_QUANTITY = {"customs_fee_1010"}
CUSTOMS_BY_VALUE = {"import_duty_2010", "import_vat_5010"}
SUPPLIER_COST_AFFECTING_DOCUMENT_TYPES = (
    "supplier_cny_payment",
    "bank_transfer_application",
    "bank_fee",
    "bank_fee_statement",
    LOGISTICS_DOCUMENT_TYPE,
    CUSTOMS_DOCUMENT_TYPE,
)

WAREHOUSE_QUALITY_PRESENTATIONS: Mapping[str, tuple[str, str]] = {
    "provisional": (
        "Предварительная себестоимость",
        "Расчёт использует подтверждённые факты, но часть будущих расходов ещё не закрыта.",
    ),
    "confirmed_payments_provisional_expenses": (
        "Платежи подтверждены, часть расходов предварительная",
        "Фактические платежи и банковские комиссии учтены; не все расходы этапа подтверждены.",
    ),
    "certified": (
        "Все расходы учтены / Подтверждено документами",
        "Платежи и расходы этапа подтверждены первичными документами.",
    ),
    "source_changed_provisional": (
        "Предварительная себестоимость — источники изменились",
        "После сертификации изменился учитываемый документ; зелёный статус снят до успешного targeted replay.",
    ),
    "primary_documents": (
        "Подтверждено первичными документами",
        "Количество и капитал рассчитаны по связанным платежам, invoice и документам расходов.",
    ),
    "mixed": (
        "Смешанные источники",
        "В строке объединены партии с разным уровнем документального подтверждения.",
    ),
    "moving_weighted_average": (
        "Скользящая средневзвешенная",
        "Стоимость рассчитана последовательным replay канонического append-only FF ledger.",
    ),
    "facility_pool_exact_projection": (
        "Точный остаток facility × pool",
        "Количество и капитал FF равны точной сумме текущих остатков FBS/FBO по географическим складам.",
    ),
    "snapshot_fbs_wb_initial_provisional": (
        "Предварительная оценка по принятой стоимости FBS",
        "Стоимость взята из принятого снимка учёта FBS. Количество сообщает WB; эта оценка не подтверждает физическое перемещение товара.",
    ),
    "wb_receipt_wac_estimate": (
        "Предварительная средняя при приёмке WB",
        "Количество подтверждено снимком WB. Цена уточняется при сверке поставки и порядка движений.",
    ),
    "wb_cost_unavailable": (
        "Количество известно, себестоимость не определена",
        "Количество сохранено из официального снимка WB. Достаточного основания для оценки стоимости нет; капитал и средняя цена не определены.",
    ),
    "periodic_snapshot_wac": (
        "Средневзвешенная по историческому снимку",
        "Стоимость относится к точной бизнес-дате и учитывает подтверждённые приходы к этой дате.",
    ),
    "periodic_snapshot_wac_provisional": (
        "Текущая средневзвешенная WB",
        "Остаток взят из официального snapshot WB; себестоимость сохраняет статус исходных слоёв.",
    ),
    "periodic_snapshot_wac_closed": (
        "Закрытая средневзвешенная WB",
        "Количество и стоимость зафиксированы для закрытой канонической бизнес-даты.",
    ),
    "zero_quantity_without_cost_basis": (
        "Нулевой остаток без базы себестоимости",
        "На эту дату SKU присутствует в точном снимке с нулевым количеством; стоимость не подменяется нулём.",
    ),
    "same_purchase_price": (
        "По подтверждённой одинаковой закупочной цене",
        "SKU сопоставлен с подтверждённой строкой той же закупочной цены в базовой приёмке.",
    ),
    "interpolation": (
        "Интерполяция базовой стоимости",
        "Оценка зафиксирована при cutover между подтверждёнными ценовыми точками.",
    ),
    "extrapolation": (
        "Экстраполяция базовой стоимости",
        "Оценка зафиксирована при cutover по ближайшей подтверждённой ценовой точке.",
    ),
    "fallback_average": (
        "Оценка по зафиксированной средней",
        "Применена зафиксированная при cutover оценка с явным provenance.",
    ),
    "business_approved_archival_estimate": (
        "Утверждённая архивная оценка",
        "Владелец утвердил ретроспективную себестоимость для точного архивного manifest; новые фактические поступления заменят оценочную базу обычной WAC.",
    ),
    "direct_24_06": (
        "Зафиксировано по приёмке 24.06",
        "SKU-стоимость взята из подтверждённой базовой приёмки FF и заморожена для replay.",
    ),
    "direct_confirmed_downstream": (
        "Подтверждённые расходы FF → WB",
        "Расходы поставки от FF до WB связаны напрямую с этим SKU.",
    ),
    "confirmed_weighted_downstream_unit_cost": (
        "Средневзвешенные подтверждённые расходы FF → WB",
        "Несколько подтверждённых поставок объединены пропорционально их количеству.",
    ),
    "supply_specific_downstream_cost": (
        "Стоимость конкретной поставки FF → WB",
        "Входящая WAC и расходы этапа привязаны к конкретной поставке WB.",
    ),
    "proportional_wac_outbound": (
        "Списание по текущей средневзвешенной",
        "Капитал выбытия рассчитан пропорционально количеству по WAC на момент операции.",
    ),
    "current_wac_adjustment": (
        "Корректировка текущей средневзвешенной",
        "Версионированная корректировка меняет только производную стоимость, сохраняя первичный аудит.",
    ),
    "pooled_final_acceptance_discrepancy": (
        "Расхождение финальной приёмки",
        "Количество и капитал изолированы в отдельном пуле до доказанной доприёмки или корректировки.",
    ),
    "empty": (
        "Остаток отсутствует",
        "На выбранном срезе количество и товарный капитал равны нулю.",
    ),
}


class WarehouseFunctionalError(WarehouseOpeningSnapshotError):
    """Fail-closed functional warehouse invariant error."""


class WarehouseBusinessDateBoundaryError(WarehouseFunctionalError):
    """A coherent plan expired; a new source capture is required."""


def _current_snapshot_effective_date(*, captured_at: str, snapshot_date: Any) -> str:
    """Bind a current-state version only to its canonical capture business date."""

    candidate = str(snapshot_date or "")[:10]
    capture_business_date = business_date_from_timestamp(captured_at)
    if candidate != capture_business_date:
        raise WarehouseFunctionalError(
            "current warehouse source capture cannot be published with a stale WB snapshot date: "
            f"captured_business_date={capture_business_date}, snapshot_date={candidate or 'missing'}"
        )
    return candidate


def enqueue_warehouse_targeted_recalculation(
    *,
    runtime: RegistryUploadDbBackedRuntime,
    stable_source_id: str,
    source_revision: str,
    effective_date: str,
    affected_nm_ids: Iterable[int],
    requested_at: str | None = None,
) -> dict[str, Any]:
    """Coalesce one source revision under a bounded recovery operation."""

    stable_id = str(stable_source_id or "").strip()
    revision = str(source_revision or "").strip()
    business_date = str(effective_date or "")[:10]
    nm_ids = sorted({int(item) for item in affected_nm_ids if int(item) > 0})
    if not stable_id or not revision or len(business_date) != 10:
        raise ValueError("stable source id, revision and effective date are required")
    now = requested_at or _now()
    queue_id = _stable_id(
        "whrq",
        {"stable_source_id": stable_id, "source_revision": revision},
    )
    if stable_id.startswith(
        ("supplier_shipment:", "cny_document:", "supplier_costs:")
    ):
        mutation_kind = "supplier_document_confirmation"
        closure_kind = "document"
    elif stable_id.startswith("wb_supply:"):
        mutation_kind = "wb_supplies_refresh"
        closure_kind = "shipment"
    else:
        mutation_kind = "targeted_warehouse_publication"
        closure_kind = "sku_date"
    plan_fingerprint = _fingerprint(
        {
            "mutation_kind": mutation_kind,
            "stable_source_id": stable_id,
            "source_revision": revision,
            "effective_date": business_date,
            "affected_nm_ids": nm_ids,
        }
    )
    runtime.runtime_dir.mkdir(parents=True, exist_ok=True)
    with _connect(runtime.db_path) as conn:
        ensure_warehouse_functional_schema(conn)
        conn.commit()
    registry = WarehouseRecoveryRegistry(
        runtime_dir=runtime.runtime_dir,
        db_path=runtime.db_path,
    )
    before_images, read_bytes = capture_before_images(
        runtime.db_path,
        [
            BeforeImageQuery(
                table="sheet_vitrina_v1_warehouse_targeted_recalc_queue",
                query=(
                    "SELECT * FROM "
                    "sheet_vitrina_v1_warehouse_targeted_recalc_queue "
                    "WHERE stable_source_id=? OR queue_id=? ORDER BY queue_id"
                ),
                parameters=(stable_id, queue_id),
                key_columns=("queue_id",),
            )
        ],
    )
    noop_row = _targeted_enqueue_noop_row(
        before_images=before_images,
        source_revision=revision,
        effective_date=business_date,
        affected_nm_ids=nm_ids,
    )
    if noop_row is not None:
        recovery = registry.plan_noop(
            mutation_kind=mutation_kind,
            closure_kind=closure_kind,
            plan_fingerprint=plan_fingerprint,
            scope={
                "stable_source_id": stable_id,
                "source_revision": revision,
                "effective_date": business_date,
                "affected_nm_ids": nm_ids,
                "queue_id": str(noop_row["queue_id"]),
            },
        )
        try:
            from packages.application.warehouse_business_projection import (
                drain_warehouse_business_projection_outbox,
            )

            business_projection = drain_warehouse_business_projection_outbox(
                runtime,
                published_at=now,
            )
        except Exception as exc:  # source queue identity remains durable
            business_projection = {
                "status": "error",
                "error": str(exc).replace("\n", " ")[:1000],
            }
        return {
            **noop_row,
            "recovery_policy": recovery,
            "business_projection": business_projection,
        }
    if not any(
        str((image.get("key") or {}).get("queue_id") or "") == queue_id
        for image in before_images
    ):
        before_images.append(
            {
                "table": "sheet_vitrina_v1_warehouse_targeted_recalc_queue",
                "key": {"queue_id": queue_id},
                "before": None,
                "after": {
                    "queue_id": queue_id,
                    "stable_source_id": stable_id,
                    "source_revision": revision,
                    "effective_date": business_date,
                    "affected_nm_ids_json": _json(nm_ids),
                    "status": "queued",
                },
            }
        )
    recovery = registry.prepare_t1(
        mutation_kind=mutation_kind,
        closure_kind=closure_kind,
        plan_fingerprint=plan_fingerprint,
        scope={
            "stable_source_id": stable_id,
            "source_revision": revision,
            "effective_date": business_date,
            "affected_nm_ids": nm_ids,
            "queue_id": queue_id,
        },
        before_images=before_images,
        expected_after_images=[
            {
                "table": "sheet_vitrina_v1_warehouse_targeted_recalc_queue",
                "key": {"queue_id": queue_id},
                "stable_source_id": stable_id,
                "source_revision": revision,
                "effective_date": business_date,
                "affected_nm_ids": nm_ids,
            }
        ],
        source_digest=revision,
        read_bytes=read_bytes,
    )
    if recovery.get("lifecycle") == RecoveryState.VERIFIED.value:
        recovery = registry.begin_mutation(
            str(recovery["operation_id"]),
            expected_source_digest=revision,
        )
    try:
        result = _enqueue_warehouse_targeted_recalculation_unprotected(
            runtime=runtime,
            stable_source_id=stable_id,
            source_revision=revision,
            effective_date=business_date,
            affected_nm_ids=nm_ids,
            requested_at=now,
        )
    except Exception as exc:
        registry.fail_recoverable(
            str(recovery["operation_id"]),
            error=str(exc),
            next_action="resume_or_rollback_targeted_recalculation_enqueue",
        )
        raise
    recovery = registry.retain(
        str(recovery["operation_id"]),
        after_digest=_fingerprint({"queue": dict(result)}),
    )
    try:
        from packages.application.warehouse_business_projection import (
            drain_warehouse_business_projection_outbox,
        )

        business_projection = drain_warehouse_business_projection_outbox(
            runtime,
            published_at=now,
        )
    except Exception as exc:  # source mutation and outbox remain durable
        business_projection = {
            "status": "error",
            "error": str(exc).replace("\n", " ")[:1000],
        }
    return {
        **result,
        "recovery_policy": recovery,
        "business_projection": business_projection,
    }


def enqueue_supplier_replay_in_connection(conn: sqlite3.Connection, *, request: Mapping[str, Any]) -> dict[str, Any]:
    """Connection-aware queue delivery after supplier preparation; no drain/commit.

    Like the existing inventory transaction helper, insert the canonical queue
    with exact source identity. The caller owns schema setup and source recheck.
    """
    stable_id = "supplier_shipment:" + str(request["shipment_id"])
    revision = "supplier-preparation:" + str(request["revision"]) + ":" + str(request["source_fingerprint"])
    return enqueue_source_replay_in_connection(conn, stable_source_id=stable_id,
        source_revision=revision, effective_date=request["effective_date"],
        affected_nm_ids_json=request["affected_nm_ids_json"], requested_at=request["requested_at"])


def enqueue_source_replay_in_connection(conn: sqlite3.Connection, *, stable_source_id: str,
    source_revision: str, effective_date: str, affected_nm_ids_json: str, requested_at: str,
) -> dict[str, Any]:
    """Canonical exact queue insert; source owner validates and commits delivery."""
    stable_id, revision = stable_source_id, source_revision
    queue_id = _stable_id("whrq", {"stable_source_id": stable_id, "source_revision": revision})
    conn.execute("""INSERT INTO sheet_vitrina_v1_warehouse_targeted_recalc_queue(
        queue_id,stable_source_id,source_revision,effective_date,affected_nm_ids_json,
        status,requested_at,started_at,finished_at,error
    ) VALUES(?,?,?,?,?,'queued',?,NULL,NULL,NULL)
    ON CONFLICT(stable_source_id,source_revision) DO NOTHING""", (
        queue_id, stable_id, revision, effective_date,
        affected_nm_ids_json, requested_at,
    ))
    row = conn.execute("SELECT * FROM sheet_vitrina_v1_warehouse_targeted_recalc_queue WHERE stable_source_id=? AND source_revision=?", (stable_id, revision)).fetchone()
    return dict(row)


def _targeted_enqueue_noop_row(
    *,
    before_images: Iterable[Mapping[str, Any]],
    source_revision: str,
    effective_date: str,
    affected_nm_ids: Iterable[int],
) -> dict[str, Any] | None:
    """Return the unchanged queue row when enqueue semantics are already met."""

    rows = [
        dict(image["before"])
        for image in before_images
        if isinstance(image.get("before"), Mapping)
    ]
    queued = sorted(
        (row for row in rows if str(row.get("status") or "") == "queued"),
        key=lambda row: (
            str(row.get("requested_at") or ""),
            str(row.get("queue_id") or ""),
        ),
    )
    requested_nm_ids = {int(item) for item in affected_nm_ids if int(item) > 0}
    if queued:
        selected = queued[0]
        current_nm_ids = {
            int(item)
            for item in _loads(selected.get("affected_nm_ids_json"), [])
            if int(item) > 0
        }
        if (
            str(selected.get("source_revision") or "") == str(source_revision)
            and str(selected.get("effective_date") or "") <= str(effective_date)
            and requested_nm_ids <= current_nm_ids
        ):
            return selected
        return None
    exact = sorted(
        (
            row
            for row in rows
            if str(row.get("source_revision") or "") == str(source_revision)
        ),
        key=lambda row: (
            str(row.get("requested_at") or ""),
            str(row.get("queue_id") or ""),
        ),
    )
    if not exact:
        return None
    selected = exact[0]
    current_nm_ids = {
        int(item)
        for item in _loads(selected.get("affected_nm_ids_json"), [])
        if int(item) > 0
    }
    if (
        str(selected.get("status") or "") == "complete"
        and str(selected.get("effective_date") or "") <= str(effective_date)
        and requested_nm_ids == current_nm_ids
    ):
        return selected
    return None


def _enqueue_warehouse_targeted_recalculation_unprotected(
    *,
    runtime: RegistryUploadDbBackedRuntime,
    stable_source_id: str,
    source_revision: str,
    effective_date: str,
    affected_nm_ids: Iterable[int],
    requested_at: str | None = None,
) -> dict[str, Any]:
    """Persist the exact queue mutation after the public T1 guard is durable."""

    stable_id = str(stable_source_id)
    revision = str(source_revision)
    business_date = str(effective_date)
    nm_ids = sorted({int(item) for item in affected_nm_ids if int(item) > 0})
    now = requested_at or _now()
    queue_id = _stable_id(
        "whrq",
        {"stable_source_id": stable_id, "source_revision": revision},
    )
    with _connect(runtime.db_path) as conn:
        ensure_warehouse_functional_schema(conn)
        queued = conn.execute(
            """
            SELECT * FROM sheet_vitrina_v1_warehouse_targeted_recalc_queue
            WHERE stable_source_id=? AND status='queued'
            ORDER BY requested_at,queue_id LIMIT 1
            """,
            (stable_id,),
        ).fetchone()
        if queued is not None:
            combined_nm_ids = sorted(
                set(nm_ids)
                | {
                    int(item)
                    for item in _loads(
                        queued["affected_nm_ids_json"], []
                    )
                    if int(item) > 0
                }
            )
            same_revision = conn.execute(
                """
                SELECT * FROM sheet_vitrina_v1_warehouse_targeted_recalc_queue
                WHERE stable_source_id=? AND source_revision=? AND queue_id<>?
                ORDER BY requested_at,queue_id LIMIT 1
                """,
                (stable_id, revision, str(queued["queue_id"])),
            ).fetchone()
            if same_revision is not None:
                merged_nm_ids = sorted(
                    set(combined_nm_ids)
                    | {
                        int(item)
                        for item in _loads(
                            same_revision["affected_nm_ids_json"], []
                        )
                        if int(item) > 0
                    }
                )
                conn.execute(
                    """
                    UPDATE sheet_vitrina_v1_warehouse_targeted_recalc_queue
                    SET effective_date=MIN(effective_date,?),
                        affected_nm_ids_json=?,
                        requested_at=CASE
                            WHEN status='complete' THEN requested_at
                            ELSE ?
                        END,
                        error=CASE
                            WHEN status='complete' THEN error
                            ELSE NULL
                        END
                    WHERE queue_id=?
                    """,
                    (
                        business_date,
                        _json(merged_nm_ids),
                        now,
                        str(same_revision["queue_id"]),
                    ),
                )
                conn.execute(
                    """
                    UPDATE sheet_vitrina_v1_warehouse_targeted_recalc_queue
                    SET status='complete',finished_at=?,
                        error='superseded by identical coalesced revision'
                    WHERE queue_id=? AND status='queued'
                    """,
                    (now, str(queued["queue_id"])),
                )
                conn.commit()
                row = conn.execute(
                    """
                    SELECT * FROM sheet_vitrina_v1_warehouse_targeted_recalc_queue
                    WHERE queue_id=?
                    """,
                    (str(same_revision["queue_id"]),),
                ).fetchone()
                return dict(row) if row else {
                    "queue_id": str(same_revision["queue_id"]),
                    "status": str(same_revision["status"]),
                }
            conn.execute(
                """
                UPDATE sheet_vitrina_v1_warehouse_targeted_recalc_queue
                SET source_revision=?,effective_date=MIN(effective_date,?),
                    affected_nm_ids_json=?,requested_at=?,error=NULL
                WHERE queue_id=? AND status='queued'
                """,
                (
                    revision,
                    business_date,
                    _json(combined_nm_ids),
                    now,
                    str(queued["queue_id"]),
                ),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_warehouse_targeted_recalc_queue WHERE queue_id=?",
                (str(queued["queue_id"]),),
            ).fetchone()
            return dict(row) if row else {
                "queue_id": str(queued["queue_id"]),
                "status": "queued",
            }
        conn.execute(
            """INSERT INTO sheet_vitrina_v1_warehouse_targeted_recalc_queue(
                   queue_id,stable_source_id,source_revision,effective_date,affected_nm_ids_json,
                   status,requested_at,started_at,finished_at,error
               ) VALUES(?,?,?,?,?,'queued',?,NULL,NULL,NULL)
               ON CONFLICT(stable_source_id,source_revision) DO UPDATE SET
                   affected_nm_ids_json=excluded.affected_nm_ids_json,
                   effective_date=MIN(effective_date,excluded.effective_date),
                   requested_at=excluded.requested_at,
                   status=CASE WHEN status='complete' THEN status ELSE 'queued' END,
                   error=NULL""",
            (queue_id, stable_id, revision, business_date, _json(nm_ids), now),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM sheet_vitrina_v1_warehouse_targeted_recalc_queue WHERE queue_id=?",
            (queue_id,),
        ).fetchone()
    return dict(row) if row else {"queue_id": queue_id, "status": "queued"}


def load_supplier_flow_cost_state(
    *,
    runtime: RegistryUploadDbBackedRuntime,
    shipment_id: str,
) -> dict[str, Any]:
    """Return shipment-specific active production/China stage costs."""

    with _connect(runtime.db_path) as conn:
        tables = {
            str(row[0])
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "sheet_vitrina_v1_warehouse_functional_active" not in tables:
            return {}
        active = (
            conn.execute(
                "SELECT version_id FROM sheet_vitrina_v1_warehouse_functional_active WHERE slot=1"
            ).fetchone()
            if "sheet_vitrina_v1_warehouse_functional_active" in tables
            else None
        )
        if active is None:
            return {}
        stored_rows = conn.execute(
            """SELECT warehouse_key,quantity,capital_rub,certified,quality,provenance_json
               FROM sheet_vitrina_v1_warehouse_functional_balances
               WHERE version_id=? AND warehouse_key IN (?,?)""",
            (active["version_id"], STAGE_PRODUCTION, STAGE_CHINA_TO_FF),
        ).fetchall()
        shipment_row = (
            conn.execute(
                """
                SELECT actual_shipment_date,actual_ff_acceptance_date,order_status
                FROM sheet_vitrina_v1_supplier_shipments WHERE shipment_id=?
                """,
                (str(shipment_id or ""),),
            ).fetchone()
            if "sheet_vitrina_v1_supplier_shipments" in tables
            else None
        )
        document_ids = (
            [
                str(row[0])
                for row in conn.execute(
                    """
                    SELECT document_id
                    FROM sheet_vitrina_v1_supplier_financial_documents
                    WHERE supplier_order_id=?
                    """,
                    (str(shipment_id or ""),),
                ).fetchall()
            ]
            if "sheet_vitrina_v1_supplier_financial_documents" in tables
            else []
        )
        cny_document_ids = (
            [
                str(row[0])
                for row in conn.execute(
                    """
                    SELECT document_id
                    FROM sheet_vitrina_v1_cny_documents
                    WHERE source_order_id=?
                    """,
                    (str(shipment_id or ""),),
                ).fetchall()
            ]
            if "sheet_vitrina_v1_cny_documents" in tables
            else []
        )
        stable_ids = [
            f"supplier_shipment:{shipment_id}",
            f"supplier_costs:{shipment_id}",
            *[
                f"supplier_financial_document:{document_id}"
                for document_id in document_ids
            ],
            *[
                f"cny_document:{document_id}"
                for document_id in cny_document_ids
            ],
        ]
        # Account replay can affect several payments, including an old owner
        # after relink. Read its saved scope rather than every CNY account row.
        from packages.application.cny_preparation_intents import TABLE as cny_intents_table, SOURCE_ID as cny_source_id
        if cny_intents_table in tables:
            account = conn.execute(f"SELECT affected_shipment_ids_json FROM {cny_intents_table} WHERE account_id='account'").fetchone()
            if account is not None and shipment_id in _loads(account["affected_shipment_ids_json"], []):
                stable_ids.append(cny_source_id)
        queue_rows = []
        if (
            stable_ids
            and "sheet_vitrina_v1_warehouse_targeted_recalc_queue" in tables
        ):
            placeholders = ",".join("?" for _ in stable_ids)
            queue_rows = conn.execute(
                f"""
                SELECT status,error,requested_at,started_at
                FROM sheet_vitrina_v1_warehouse_targeted_recalc_queue
                WHERE stable_source_id IN ({placeholders})
                  AND status IN ('queued','running','error')
                ORDER BY requested_at DESC
                """,
                stable_ids,
            ).fetchall()
    selected_rows: list[dict[str, Any]] = []
    for stored_row in stored_rows:
        provenance = _loads(stored_row["provenance_json"], {})
        selected_sources = [
            dict(source)
            for source in provenance.get("source_records") or []
            if str(source.get("shipment_id") or "") == str(shipment_id or "")
        ]
        if not selected_sources:
            continue
        selected_quality_codes = sorted(
            {
                str(source.get("quality") or "").strip()
                for source in selected_sources
                if str(source.get("quality") or "").strip()
            }
        )
        selected_quality = (
            selected_quality_codes[0]
            if len(selected_quality_codes) == 1
            else (
                "mixed:" + ",".join(selected_quality_codes)
                if selected_quality_codes
                else str(stored_row["quality"] or "")
            )
        )
        selected_rows.append(
            {
                "warehouse_key": stored_row["warehouse_key"],
                "quantity": stored_row["quantity"],
                "capital_rub": stored_row["capital_rub"],
                # Aggregate balance flags describe every party of this SKU.
                # The supplier registry asks for one shipment, whose frozen
                # certification/quality is carried by its own flow records.
                "certified": all(
                    bool(source.get("expenses_complete_certification"))
                    for source in selected_sources
                ),
                "quality": selected_quality,
                # Revalidate only the shipment requested by the supplier
                # registry.  A balance can combine several shipments of one
                # SKU, but another shipment must not decide this card's tone.
                "provenance": {**provenance, "source_records": selected_sources},
            }
        )
    rows = _revalidate_balance_certifications(
        runtime=runtime,
        balances=selected_rows,
        active_version_id=str(active["version_id"]),
    )
    totals: defaultdict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "quantity": ZERO,
            "capital": ZERO,
            "certified": True,
            "quality": set(),
            "revalidation_failed": False,
        }
    )
    for row in rows:
        for source in dict(row.get("provenance") or {}).get("source_records") or []:
            stage = str(row["warehouse_key"])
            totals[stage]["quantity"] += _decimal(source.get("flow_quantity"))
            totals[stage]["capital"] += _decimal(source.get("flow_capital_rub"))
            totals[stage]["certified"] = totals[stage]["certified"] and bool(row["certified"])
            totals[stage]["quality"].add(str(row["quality"] or ""))
            if row.get("certification_revalidation_failed"):
                totals[stage]["quality"].add("source_changed_provisional")
                totals[stage]["revalidation_failed"] = True
    result: dict[str, Any] = {}
    for stage, item in totals.items():
        qty = _decimal(item["quantity"])
        capital = _decimal(item["capital"])
        result[stage] = {
            "quantity": _text(qty),
            "capital_rub": _text(capital),
            "average_unit_cost_rub": _text(capital / qty) if qty > ZERO else None,
            "certified": bool(item["certified"]),
            "quality": sorted(item["quality"]),
            "status": (
                "stale"
                if bool(item["revalidation_failed"])
                else "certified"
                if bool(item["certified"])
                else "provisional"
            ),
            "blocker": (
                "Active functional version не совпадает с текущими source/calculation fingerprints."
                if bool(item["revalidation_failed"])
                else ""
            ),
        }
    shipment_state = dict(shipment_row) if shipment_row is not None else {}
    actual_shipment_date = str(
        shipment_state.get("actual_shipment_date") or ""
    ).strip()
    actual_ff_acceptance_date = str(
        shipment_state.get("actual_ff_acceptance_date") or ""
    ).strip()
    stage_applicable = (
        {
            STAGE_PRODUCTION: not actual_shipment_date,
            STAGE_CHINA_TO_FF: bool(actual_shipment_date)
            and not actual_ff_acceptance_date,
        }
        if shipment_row is not None
        else {STAGE_PRODUCTION: True, STAGE_CHINA_TO_FF: True}
    )
    queue_state = queue_rows[0] if queue_rows else None
    queue_status = str(queue_state["status"]) if queue_state is not None else ""
    for stage in (STAGE_PRODUCTION, STAGE_CHINA_TO_FF):
        if not stage_applicable[stage]:
            result[stage] = {
                "status": "not_applicable",
                "average_unit_cost_rub": None,
                "certified": False,
                "reason": "Не применяется: поставка уже покинула эту стадию.",
            }
            continue
        if queue_status == "error":
            result[stage] = {
                "status": "error",
                "average_unit_cost_rub": None,
                "certified": False,
                "blocker": str(
                    queue_state["error"]
                    or "Targeted replay завершился ошибкой."
                ),
            }
        elif queue_status in {"running", "queued"}:
            result[stage] = {
                "status": queue_status,
                "average_unit_cost_rub": None,
                "certified": False,
                "reason": "Ожидает пересчёта current active functional version.",
            }
        elif stage not in result:
            result[stage] = {
                "status": "unavailable",
                "average_unit_cost_rub": None,
                "certified": False,
                "blocker": "В current active functional version нет себестоимости этой стадии.",
            }
    return result


def load_supplier_line_cost_breakdown(
    *,
    runtime: RegistryUploadDbBackedRuntime,
    shipment_id: str,
    actual_shipment_date_override: str | None = None,
) -> dict[str, Any]:
    """Expose the exact canonical supplier allocation used by warehouse replay.

    The read is deliberately calculated from primary sources, then compared
    with the fingerprints stored by the active immutable warehouse version.
    A closed shipment is green only while both fingerprints still match.
    """

    selected_id = str(shipment_id or "").strip()
    if not selected_id:
        return {}
    from packages.application.web_vitrina_window_read_context import (
        active_window_read_context, borrowed_operational_connection,
        WindowReadContextError,
    )
    borrowed = borrowed_operational_connection(runtime.db_path)
    with (borrowed if borrowed is not None else _connect_readonly(runtime.db_path)) as conn:
        tables = {
            str(row[0])
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        required = {
            "sheet_vitrina_v1_supplier_shipments",
            "sheet_vitrina_v1_supplier_shipment_lines",
            "sheet_vitrina_v1_cny_ledger_operations",
            "sheet_vitrina_v1_supplier_financial_documents",
            "sheet_vitrina_v1_supplier_financial_expense_lines",
        }
        if not required.issubset(tables):
            if active_window_read_context() is not None:
                raise WindowReadContextError("window supplier source schema is incomplete")
            return {}
        # Keep every primary-source row and the active certification pointer
        # in one SQLite read snapshot.  Without an explicit transaction a
        # concurrent document commit could make the explanation combine
        # revisions that the canonical warehouse calculation never observed
        # together.
        if borrowed is None:
            conn.execute("BEGIN")
        sources = {
            "shipments": [dict(row) for row in conn.execute(
                "SELECT * FROM sheet_vitrina_v1_supplier_shipments WHERE shipment_id=?",
                (selected_id,),
            ).fetchall()],
            "shipment_lines": [dict(row) for row in conn.execute(
                """SELECT * FROM sheet_vitrina_v1_supplier_shipment_lines
                   WHERE shipment_id=? ORDER BY sort_order,line_id""",
                (selected_id,),
            ).fetchall()],
            "cny_operations": [dict(row) for row in conn.execute(
                """SELECT * FROM sheet_vitrina_v1_cny_ledger_operations
                   WHERE source_order_id=? ORDER BY sequence_key,operation_id""",
                (selected_id,),
            ).fetchall()],
            "financial_documents": [dict(row) for row in conn.execute(
                """SELECT * FROM sheet_vitrina_v1_supplier_financial_documents
                   WHERE supplier_order_id=? ORDER BY document_date,document_id""",
                (selected_id,),
            ).fetchall()],
            "financial_expense_lines": [dict(row) for row in conn.execute(
                """SELECT * FROM sheet_vitrina_v1_supplier_financial_expense_lines
                   WHERE supplier_order_id=? ORDER BY financial_document_id,sort_order,line_id""",
                (selected_id,),
            ).fetchall()],
            "cny_documents": (
                [dict(row) for row in conn.execute(
                    """SELECT * FROM sheet_vitrina_v1_cny_documents
                       WHERE source_order_id=? ORDER BY operation_date,operation_datetime,document_id""",
                    (selected_id,),
                ).fetchall()]
                if "sheet_vitrina_v1_cny_documents" in tables
                else []
            ),
            "bank_operation_assignments": (
                [dict(row) for row in conn.execute(
                    """SELECT * FROM sheet_vitrina_v1_supplier_bank_operation_assignments
                       WHERE supplier_order_id=? ORDER BY semantic_operation_id""",
                    (selected_id,),
                ).fetchall()]
                if "sheet_vitrina_v1_supplier_bank_operation_assignments" in tables
                else []
            ),
            "payment_fee_confirmations": (
                [dict(row) for row in conn.execute(
                    """SELECT * FROM sheet_vitrina_v1_supplier_payment_fee_confirmations
                       WHERE supplier_order_id=? ORDER BY payment_document_id,confirmation_id""",
                    (selected_id,),
                ).fetchall()]
                if "sheet_vitrina_v1_supplier_payment_fee_confirmations" in tables
                else []
            ),
        }
        from packages.application.supplier_invoice_versions import select_sources
        select_sources(conn, sources)
        from packages.application.supplier_payment_parts import scoped_sources
        shared = scoped_sources(conn, selected_id)
        if shared is not None:
            sources.update(shared)
            sources["invoice_parts_projected"] = True
        if actual_shipment_date_override is not None and sources["shipments"]:
            # Targeted factual-date preview must remain query-only.  Apply the
            # proposed business date to the in-memory target row only; no
            # disposable full-database candidate is needed.
            sources["shipments"][0]["actual_shipment_date"] = (
                str(actual_shipment_date_override or "").strip() or None
            )
        active = (
            conn.execute(
                "SELECT version_id FROM sheet_vitrina_v1_warehouse_functional_active WHERE slot=1"
            ).fetchone()
            if "sheet_vitrina_v1_warehouse_functional_active" in tables
            else None
        )
        active_version_id = str(active["version_id"]) if active is not None else ""
        active_fingerprints: tuple[str, str] | None = None
        cost_replay: dict[str, Any] = {}
        if active is not None:
            certified_row = _effective_supplier_cost_state(
                conn,
                version_id=str(active["version_id"]),
                shipment_id=selected_id,
            )
            if certified_row is not None:
                active_fingerprints = (
                    str(certified_row["source_fingerprint"]),
                    str(certified_row["calculation_fingerprint"]),
                )
        if "sheet_vitrina_v1_warehouse_targeted_recalc_queue" in tables:
            replay_row = conn.execute(
                """
                SELECT queue_id,stable_source_id,source_revision,status,
                       requested_at,started_at,finished_at,error
                FROM sheet_vitrina_v1_warehouse_targeted_recalc_queue
                WHERE stable_source_id IN (?,?)
                ORDER BY requested_at DESC,queue_id DESC LIMIT 1
                """,
                (
                    f"supplier_costs:{selected_id}",
                    f"supplier_shipment:{selected_id}",
                ),
            ).fetchone()
            cost_replay = dict(replay_row) if replay_row is not None else {}
    allocation = _supplier_cost_allocations(sources).get(selected_id)
    if allocation is None:
        return {}
    result = _supplier_allocation_with_certification(
        allocation,
        active_version_id=active_version_id,
        active_fingerprints=active_fingerprints,
    )
    result["cost_replay"] = cost_replay
    return result


def load_supplier_cost_summary_fields(
    *,
    runtime: RegistryUploadDbBackedRuntime,
    shipment_ids: Iterable[str],
) -> dict[str, dict[str, Any]]:
    """Batch compact registry summaries in one coherent read snapshot.

    Full per-line/document proof stays on the shipment detail route.  The
    unpaginated collection receives only the aggregate fields it renders, so
    it never opens one connection or embeds one proof graph per row.
    """

    selected_ids = sorted({str(value or "").strip() for value in shipment_ids if str(value or "").strip()})
    if not selected_ids:
        return {}
    selected = set(selected_ids)
    with _connect(runtime.db_path) as conn:
        ensure_warehouse_functional_schema(conn)
        tables = {
            str(row[0])
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        required = {
            "sheet_vitrina_v1_supplier_shipments",
            "sheet_vitrina_v1_supplier_shipment_lines",
            "sheet_vitrina_v1_cny_ledger_operations",
            "sheet_vitrina_v1_supplier_financial_documents",
            "sheet_vitrina_v1_supplier_financial_expense_lines",
        }
        if not required.issubset(tables):
            return {}
        conn.execute("BEGIN")
        sources = {
            "shipments": [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM sheet_vitrina_v1_supplier_shipments ORDER BY shipment_id"
                ).fetchall()
                if str(row["shipment_id"] or "") in selected
            ],
            "shipment_lines": [
                dict(row)
                for row in conn.execute(
                    """SELECT * FROM sheet_vitrina_v1_supplier_shipment_lines
                       ORDER BY shipment_id,sort_order,line_id"""
                ).fetchall()
                if str(row["shipment_id"] or "") in selected
            ],
            "cny_operations": [
                dict(row)
                for row in conn.execute(
                    """SELECT * FROM sheet_vitrina_v1_cny_ledger_operations
                       ORDER BY sequence_key,operation_id"""
                ).fetchall()
                if str(row["source_order_id"] or "") in selected
            ],
            "financial_documents": [
                dict(row)
                for row in conn.execute(
                    """SELECT * FROM sheet_vitrina_v1_supplier_financial_documents
                       ORDER BY supplier_order_id,document_date,document_id"""
                ).fetchall()
                if str(row["supplier_order_id"] or "") in selected
            ],
            "financial_expense_lines": [
                dict(row)
                for row in conn.execute(
                    """SELECT * FROM sheet_vitrina_v1_supplier_financial_expense_lines
                       ORDER BY supplier_order_id,financial_document_id,sort_order,line_id"""
                ).fetchall()
                if str(row["supplier_order_id"] or "") in selected
            ],
            "cny_documents": (
                [
                    dict(row)
                    for row in conn.execute(
                        """SELECT * FROM sheet_vitrina_v1_cny_documents
                           ORDER BY source_order_id,operation_date,operation_datetime,document_id"""
                    ).fetchall()
                    if str(row["source_order_id"] or "") in selected
                ]
                if "sheet_vitrina_v1_cny_documents" in tables
                else []
            ),
            "bank_operation_assignments": (
                [
                    dict(row)
                    for row in conn.execute(
                        """SELECT * FROM sheet_vitrina_v1_supplier_bank_operation_assignments
                           ORDER BY supplier_order_id,semantic_operation_id"""
                    ).fetchall()
                    if str(row["supplier_order_id"] or "") in selected
                ]
                if "sheet_vitrina_v1_supplier_bank_operation_assignments" in tables
                else []
            ),
            "payment_fee_confirmations": (
                [
                    dict(row)
                    for row in conn.execute(
                        """SELECT * FROM sheet_vitrina_v1_supplier_payment_fee_confirmations
                           ORDER BY supplier_order_id,payment_document_id,confirmation_id"""
                    ).fetchall()
                    if str(row["supplier_order_id"] or "") in selected
                ]
                if "sheet_vitrina_v1_supplier_payment_fee_confirmations" in tables
                else []
            ),
        }
        from packages.application.supplier_invoice_versions import select_sources
        select_sources(conn, sources)
        from packages.application.supplier_payment_parts import invoice_sources, owner_groups, scoped_sources
        shared_orders = {
            sid: (invoice_sources(sources, sid) if group <= selected else scoped_sources(conn, sid, related=group))
            for sid, group in owner_groups(conn).items() if sid in selected
        }
        active = conn.execute(
            "SELECT version_id FROM sheet_vitrina_v1_warehouse_functional_active WHERE slot=1"
        ).fetchone()
        active_version_id = str(active["version_id"]) if active is not None else ""
        active_fingerprints_by_shipment: dict[str, tuple[str, str]] = {}
        cost_replay_by_shipment: dict[str, dict[str, Any]] = {}
        if active is not None:
            active_fingerprints_by_shipment = {
                shipment_id: (
                    str(row["source_fingerprint"]),
                    str(row["calculation_fingerprint"]),
                )
                for shipment_id, row in _effective_supplier_cost_states(
                    conn,
                    version_id=active_version_id,
                    shipment_ids=selected_ids,
                ).items()
            }
        if "sheet_vitrina_v1_warehouse_targeted_recalc_queue" in tables:
            for row in conn.execute(
                """
                SELECT queue_id,stable_source_id,source_revision,status,
                       requested_at,started_at,finished_at,error
                FROM sheet_vitrina_v1_warehouse_targeted_recalc_queue
                WHERE stable_source_id LIKE 'supplier_costs:%'
                   OR stable_source_id LIKE 'supplier_shipment:%'
                ORDER BY requested_at DESC,queue_id DESC
                """
            ).fetchall():
                stable_source_id = str(row["stable_source_id"] or "")
                shipment_id = stable_source_id.split(":", 1)[-1]
                if (
                    shipment_id in selected
                    and shipment_id not in cost_replay_by_shipment
                ):
                    cost_replay_by_shipment[shipment_id] = dict(row)
    ordinary = [h for h in sources["shipments"] if h["shipment_id"] not in shared_orders]
    allocations = _supplier_cost_allocations({**sources, "shipments": ordinary, "invoice_parts_projected": True})
    for sid, facts in shared_orders.items():
        subset = {**sources, **facts, "invoice_parts_projected": True, "shipments": [h for h in sources["shipments"] if h["shipment_id"] == sid]}
        allocations.update(_supplier_cost_allocations(subset))
    shipments_by_id = {
        str(item.get("shipment_id") or ""): item for item in sources["shipments"]
    }
    lines_by_id: defaultdict[str, list[dict[str, Any]]] = defaultdict(list)
    documents_by_id: defaultdict[str, list[dict[str, Any]]] = defaultdict(list)
    expense_lines_by_id: defaultdict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in sources["shipment_lines"]:
        lines_by_id[str(item.get("shipment_id") or "")].append(item)
    for item in sources["financial_documents"]:
        documents_by_id[str(item.get("supplier_order_id") or "")].append(item)
    for item in sources["financial_expense_lines"]:
        expense_lines_by_id[str(item.get("supplier_order_id") or "")].append(item)

    for sid, facts in shared_orders.items():
        documents_by_id[sid] = facts["financial_documents"]
        expense_lines_by_id[sid] = facts["financial_expense_lines"]
    # Keep legacy approximate columns available without returning to per-row
    # runtime queries.  Exact fields below always come from the canonical proof
    # and deliberately overwrite any legacy exact-looking values.
    from packages.application.supplier_financial_documents import build_financial_summary
    from packages.application.supplier_expense_allocation import (
        project_supplier_order_expense_allocation,
    )

    result: dict[str, dict[str, Any]] = {}
    for shipment_id in selected_ids:
        header = shipments_by_id.get(shipment_id, {})
        financial_summary = build_financial_summary(
            documents_by_id.get(shipment_id, []),
            expense_lines_by_id.get(shipment_id, []),
            shipment={"header": header, "lines": lines_by_id.get(shipment_id, [])},
        )
        per_unit = (
            dict(financial_summary.get("per_unit") or {})
            if isinstance(financial_summary.get("per_unit"), Mapping)
            else {}
        )
        allocation = allocations.get(shipment_id)
        canonical_allocation = (
            _supplier_allocation_with_certification(
                allocation,
                active_version_id=active_version_id,
                active_fingerprints=active_fingerprints_by_shipment.get(shipment_id),
            )
            if allocation is not None
            else {}
        )
        canonical_allocation["cost_replay"] = cost_replay_by_shipment.get(
            shipment_id, {}
        )
        canonical_summary = supplier_cost_summary_fields(canonical_allocation)
        result[shipment_id] = {
            "approx_invoice_cost_rub": per_unit.get("approx_invoice_cost_rub"),
            "approx_landed_cost_per_unit_rub": per_unit.get(
                "approx_landed_cost_per_unit_rub"
            ),
            **canonical_summary,
            "expense_allocation": project_supplier_order_expense_allocation(
                canonical_allocation
            ),
        }
    return result


def _supplier_allocation_with_certification(
    allocation: Mapping[str, Any],
    *,
    active_version_id: str,
    active_fingerprints: tuple[str, str] | None,
) -> dict[str, Any]:
    result = json.loads(json.dumps(dict(allocation), ensure_ascii=False, default=str))
    compatible_source_fingerprints = {
        str(result.get("source_fingerprint") or ""),
        *{
            str(item or "")
            for item in result.get("compatible_source_fingerprints") or []
        },
    } - {""}
    matches_active = bool(
        active_fingerprints
        and active_fingerprints[0] in compatible_source_fingerprints
        and active_fingerprints[1]
        == str(result.get("calculation_fingerprint") or "")
    )
    financial_readiness = dict(result.get("financial_readiness") or {})
    financial_ready = bool(financial_readiness.get("ready"))
    document_controls = list(result.get("document_controls") or [])
    allocation_complete = bool(
        document_controls
        and all(
            bool(item.get("conserved"))
            and int(item.get("eligible_component_count") or 0)
            == int(item.get("allocated_component_count") or 0)
            for item in document_controls
        )
    )
    certified = financial_ready and matches_active and allocation_complete
    result["certification"] = {
        "certified": certified,
        "source_fingerprint_matches": matches_active,
        "allocation_complete": allocation_complete,
        "financial_ready": financial_ready,
        "source_fingerprint": result.get("source_fingerprint"),
        "calculation_fingerprint": result.get("calculation_fingerprint"),
        "certified_source_fingerprint": active_fingerprints[0] if active_fingerprints else None,
        "certified_calculation_fingerprint": active_fingerprints[1] if active_fingerprints else None,
        "active_version_id": active_version_id or None,
        "status_code": "certified" if certified else "provisional",
        "status_label_ru": (
            "Все расходы учтены"
            if certified
            else "Предварительная себестоимость — не все расходы учтены"
        ),
        "reason_ru": (
            "Актуальные source/calculation fingerprints совпадают с сертифицированной версией."
            if certified
            else (
                "Актуальный расчёт ещё не совпал с сертифицированной версией или не прошёл полный контроль распределения."
                if financial_ready
                else "Не все финансово влияющие документы, компоненты и платежи подтверждены."
            )
        ),
    }
    return result


def _effective_supplier_cost_state(
    conn: sqlite3.Connection,
    *,
    version_id: str,
    shipment_id: str,
) -> sqlite3.Row | None:
    """Read one version's base certification plus append-only recovery overlay.

    Functional versions remain immutable.  A recovery replay therefore never
    inserts into ``warehouse_supplier_cost_states`` retroactively; it appends a
    version-scoped correction with an audited ``supersedes`` identity instead.
    A rollback is an append-only tombstone, so the previous state becomes
    effective again without deleting audit evidence.
    """

    return _effective_supplier_cost_states(
        conn,
        version_id=version_id,
        shipment_ids=[shipment_id],
    ).get(shipment_id)


def _effective_supplier_cost_states(
    conn: sqlite3.Connection,
    *,
    version_id: str,
    shipment_ids: Iterable[str],
) -> dict[str, sqlite3.Row]:
    """Batch effective certification reads in at most two SQLite statements."""

    selected = sorted(
        {
            str(shipment_id or "").strip()
            for shipment_id in shipment_ids
            if str(shipment_id or "").strip()
        }
    )
    if not selected:
        return {}
    placeholders = ",".join("?" for _ in selected)
    result: dict[str, sqlite3.Row] = {}
    corrections = conn.execute(
        f"""SELECT correction.shipment_id,correction.source_fingerprint,
                   correction.calculation_fingerprint,correction.expenses_complete,
                   correction.calculation_available,correction.state_fingerprint,
                   correction.replay_id,replay.sequence_no
            FROM sheet_vitrina_v1_warehouse_supplier_cost_state_corrections correction
            JOIN sheet_vitrina_v1_warehouse_supplier_cost_state_replays replay
              ON replay.replay_id=correction.replay_id
            LEFT JOIN sheet_vitrina_v1_warehouse_supplier_cost_state_replay_rollbacks rollback
              ON rollback.replay_id=replay.replay_id
            WHERE correction.version_id=?
              AND correction.shipment_id IN ({placeholders})
              AND rollback.replay_id IS NULL
              AND correction.expenses_complete=1
              AND correction.calculation_available=1
            ORDER BY correction.shipment_id,replay.sequence_no DESC""",
        (version_id, *selected),
    ).fetchall()
    for row in corrections:
        result.setdefault(str(row["shipment_id"]), row)
    remaining = [shipment_id for shipment_id in selected if shipment_id not in result]
    if not remaining:
        return result
    base_placeholders = ",".join("?" for _ in remaining)
    for row in conn.execute(
        f"""SELECT shipment_id,source_fingerprint,calculation_fingerprint,
                   expenses_complete,calculation_available,NULL AS state_fingerprint,
                   NULL AS replay_id,NULL AS sequence_no
            FROM sheet_vitrina_v1_warehouse_supplier_cost_states
            WHERE version_id=? AND shipment_id IN ({base_placeholders})
              AND expenses_complete=1 AND calculation_available=1""",
        (version_id, *remaining),
    ).fetchall():
        result[str(row["shipment_id"])] = row
    return result


def _revalidate_balance_certifications(
    *,
    runtime: RegistryUploadDbBackedRuntime,
    balances: Iterable[Mapping[str, Any]],
    active_version_id: str,
) -> list[dict[str, Any]]:
    """Fail closed when mutable supplier evidence no longer matches the active version.

    Balance rows intentionally retain the certification bit frozen in their
    immutable functional version.  Presentation cannot rely on that bit alone:
    a source mutation clears current shipment certification before targeted
    replay publishes a replacement version.  Reuse the canonical supplier
    allocation/fingerprint projection and require it to refer to the exact
    version whose balances are being rendered.
    """

    rows = [dict(item) for item in balances]
    shipment_ids_by_index = [
        _shipment_ids_from_provenance(item.get("provenance")) for item in rows
    ]
    shipment_ids = sorted(
        {
            shipment_id
            for item_ids in shipment_ids_by_index
            for shipment_id in item_ids
        }
    )
    certification_by_shipment: dict[str, bool] = {}
    for shipment_id in shipment_ids:
        proof = load_supplier_line_cost_breakdown(
            runtime=runtime,
            shipment_id=shipment_id,
        )
        certification = dict(proof.get("certification") or {})
        certification_by_shipment[shipment_id] = bool(
            certification.get("certified")
            and active_version_id
            and str(certification.get("active_version_id") or "")
            == active_version_id
        )

    result: list[dict[str, Any]] = []
    for item, item_shipment_ids in zip(rows, shipment_ids_by_index, strict=True):
        persisted_certified = bool(item.get("certified"))
        current_sources_certified = bool(
            not item_shipment_ids
            or all(
                certification_by_shipment.get(shipment_id, False)
                for shipment_id in item_shipment_ids
            )
        )
        item["persisted_certified"] = persisted_certified
        item["certified"] = persisted_certified and current_sources_certified
        item["certification_revalidated"] = bool(item["certified"])
        item["certification_source_shipments"] = item_shipment_ids
        item["certification_revalidation_failed"] = bool(
            persisted_certified and not current_sources_certified
        )
        result.append(item)
    return result


def _shipment_ids_from_provenance(value: Any) -> list[str]:
    """Collect supplier identities carried through nested warehouse provenance."""

    result: set[str] = set()

    def visit(item: Any) -> None:
        if isinstance(item, Mapping):
            shipment_id = str(item.get("shipment_id") or "").strip()
            if shipment_id:
                result.add(shipment_id)
            for nested in item.values():
                visit(nested)
        elif isinstance(item, (list, tuple)):
            for nested in item:
                visit(nested)

    visit(value)
    return sorted(result)


@dataclass(frozen=True)
class CostSeed:
    nm_id: int
    ff_unit_cost: Decimal
    wb_unit_cost: Decimal
    quality: str
    provenance: Mapping[str, Any]


@dataclass(frozen=True)
class WarehouseLine:
    warehouse_key: str
    nm_id: int
    quantity: Decimal
    capital: Decimal
    cost_covered_quantity: Decimal
    quality: str
    provenance: Mapping[str, Any]
    certified: bool = False
    wb_quantity: Decimal = ZERO
    wb_in_way_to_client: Decimal = ZERO
    wb_in_way_from_client: Decimal = ZERO

    @property
    def wac(self) -> Decimal | None:
        if (
            self.quantity <= ZERO
            or self.cost_covered_quantity < self.quantity
            or self.capital <= ZERO
        ):
            return None
        return self.capital / self.quantity


def moving_weighted_average(
    *, quantity: Any, capital: Any, inbound_quantity: Any, inbound_capital: Any
) -> tuple[Decimal, Decimal, Decimal | None]:
    current_qty = _decimal(quantity)
    current_capital = _decimal(capital)
    inbound_qty = _decimal(inbound_quantity)
    inbound_cap = _decimal(inbound_capital)
    if min(current_qty, current_capital, inbound_qty, inbound_cap) < ZERO:
        raise ValueError("WAC inputs cannot be negative")
    result_qty = current_qty + inbound_qty
    result_capital = current_capital + inbound_cap
    return (
        result_qty,
        result_capital,
        result_capital / result_qty if result_qty > ZERO else None,
    )


def proportional_ff_outbound(
    *, quantity: Any, capital: Any, outbound_quantity: Any
) -> tuple[Decimal, Decimal, Decimal]:
    """Consume an FF pool at its current WAC without leaving Decimal residue.

    A repeating Decimal WAC can leave an infinitesimal capital remainder when
    the final physical units are consumed in more than one operation.  Full
    depletion transfers the entire remaining capital; partial depletion keeps
    the ordinary proportional calculation.
    """

    current_qty = _decimal(quantity)
    current_capital = _decimal(capital)
    outbound = _decimal(outbound_quantity)
    if current_qty <= ZERO or current_capital <= ZERO or outbound <= ZERO:
        raise ValueError("FF outbound inputs must be positive")
    if outbound > current_qty:
        raise ValueError("FF outbound cannot exceed the current quantity")
    outbound_wac = current_capital / current_qty
    remaining_qty = current_qty - outbound
    remaining_capital = (
        ZERO
        if remaining_qty == ZERO
        else current_capital - outbound * outbound_wac
    )
    return remaining_qty, remaining_capital, outbound_wac


def roll_periodic_wac(
    *, quantity: Any, capital: Any, quantity_delta: Any, capital_delta: Any
) -> tuple[Decimal, Decimal, Decimal | None]:
    """Roll a periodic cost pool, permitting a bounded source correction.

    Accepted-quantity corrections are signed deltas.  They may reverse a
    previously posted inbound layer, but they may never make the cost pool
    negative.  Ordinary warehouse movements continue to use the stricter
    positive-only ``moving_weighted_average`` helper.
    """

    current_qty = _decimal(quantity)
    current_capital = _decimal(capital)
    delta_qty = _decimal(quantity_delta)
    delta_capital = _decimal(capital_delta)
    if current_qty < ZERO or current_capital < ZERO:
        raise ValueError("periodic WAC opening inputs cannot be negative")
    result_qty = current_qty + delta_qty
    result_capital = current_capital + delta_capital
    if result_qty < ZERO or result_capital < ZERO:
        raise WarehouseFunctionalError("accepted source correction would make the WB cost pool negative")
    return (
        result_qty,
        result_capital,
        result_capital / result_qty if result_qty > ZERO else None,
    )


def accepted_quantity_delta(*, packed: Any, accepted: Any, previously_posted: Any) -> Decimal:
    current = min(max(_decimal(packed), ZERO), max(_decimal(accepted), ZERO))
    posted = _decimal(previously_posted)
    if posted < ZERO:
        raise ValueError("previously posted accepted quantity cannot be negative")
    return current - posted


def accepted_capital_delta(
    *, packed: Any, accepted: Any, unit_cost: Any, previously_posted_capital: Any
) -> Decimal:
    """Return the exact full-layer delta for late cost evidence or quantity correction."""

    current = min(max(_decimal(packed), ZERO), max(_decimal(accepted), ZERO))
    cost = _decimal(unit_cost)
    posted_capital = _decimal(previously_posted_capital)
    if min(cost, posted_capital) < ZERO:
        raise ValueError("accepted cost state cannot be negative")
    return current * cost - posted_capital


def allocate_capital(
    lines: Iterable[Mapping[str, Any]], *, total_capital: Any, method: str
) -> dict[int, Decimal]:
    """Allocate without intermediate rounding and conserve the exact total."""

    capital = _decimal(total_capital)
    if capital < ZERO:
        raise ValueError("capital cannot be negative")
    normalized: list[tuple[int, Decimal]] = []
    for raw in lines:
        nm_id = int(raw.get("nm_id") or raw.get("internal_nm_id") or 0)
        quantity = _decimal(raw.get("quantity") or raw.get("qty"))
        invoice_value = _decimal(raw.get("invoice_value") or raw.get("amount"))
        weight = quantity if method == "quantity" else invoice_value
        if nm_id <= 0 or quantity <= ZERO or weight <= ZERO:
            raise ValueError("allocation lines require positive nm_id, quantity and weight")
        normalized.append((nm_id, weight))
    denominator = sum((weight for _, weight in normalized), ZERO)
    if not normalized or denominator <= ZERO:
        raise ValueError("allocation denominator must be positive")
    result: defaultdict[int, Decimal] = defaultdict(Decimal)
    remainder = capital
    for index, (nm_id, weight) in enumerate(normalized):
        allocated = remainder if index == len(normalized) - 1 else capital * weight / denominator
        remainder -= allocated
        result[nm_id] += allocated
    return dict(result)


def _allocate_supplier_component(
    lines: list[Mapping[str, Any]],
    *,
    total_capital: Decimal,
    method: str,
) -> dict[str, Decimal]:
    """Allocate one document component to invoice lines with exact conservation."""

    if total_capital < ZERO:
        raise ValueError("supplier component capital cannot be negative")
    weighted: list[tuple[str, Decimal]] = []
    for row in lines:
        line_id = str(row.get("line_id") or "").strip()
        weight = (
            _decimal(row.get("quantity"))
            if method == "quantity"
            else _decimal(row.get("invoice_value_cny"))
        )
        if not line_id or weight <= ZERO:
            raise ValueError("supplier allocation requires a stable line id and positive weight")
        weighted.append((line_id, weight))
    denominator = sum((weight for _, weight in weighted), ZERO)
    if not weighted or denominator <= ZERO:
        raise ValueError("supplier allocation denominator must be positive")
    result: dict[str, Decimal] = {}
    remainder = total_capital
    for index, (line_id, weight) in enumerate(weighted):
        value = remainder if index == len(weighted) - 1 else total_capital * weight / denominator
        remainder -= value
        result[line_id] = value
    if not _decimal_conserves(sum(result.values(), ZERO), total_capital):
        raise WarehouseFunctionalError("supplier document allocation does not conserve capital")
    return result


def _decimal_conserves(left: Any, right: Any) -> bool:
    """Compare at the documented sub-kopeck Decimal audit precision."""

    return abs(_decimal(left) - _decimal(right)) <= Decimal("0.000000000000000001")


def _dedupe_supplier_control_reasons(
    values: Iterable[Mapping[str, Any]],
    *,
    limit: int = 8,
) -> list[dict[str, str]]:
    """Keep canonical document diagnostics stable, compact and non-duplicated."""

    result: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for value in values:
        code = str(value.get("code") or "incomplete_cost_allocation").strip()
        reason_ru = str(value.get("reason_ru") or value.get("reason") or code).strip()
        key = (code, reason_ru)
        if not reason_ru or key in seen:
            continue
        seen.add(key)
        result.append({"code": code, "reason_ru": reason_ru})
        if len(result) >= limit:
            break
    return result


def _supplier_cost_allocations(sources: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Build the canonical per-line supplier cost proof used by warehouse replay and UI."""

    from packages.application import supplier_payment_parts as invoice_parts
    shared = invoice_parts.anchors(sources.get("cny_documents", [])) if not sources.get("invoice_parts_projected") else {}
    if shared:
        affected = {sid for doc in shared.values() for sid in (invoice_parts.owners(doc) | {doc["source_order_id"]})}
        headers = sources.get("shipments", [])
        result = _supplier_cost_allocations({**sources, "invoice_parts_projected": True,
                    "shipments": [header for header in headers if header["shipment_id"] not in affected]})
        for header in headers:
            sid = header["shipment_id"]
            if sid in affected:
                local = {**sources, **invoice_parts.invoice_sources(sources, sid), "invoice_parts_projected": True,
                         "shipments": [header], "shipment_lines": [r for r in sources["shipment_lines"] if r["shipment_id"] == sid]}
                result.update(_supplier_cost_allocations(local))
        return result
    shipments = {str(row["shipment_id"]): dict(row) for row in sources.get("shipments") or []}
    product_lines: defaultdict[str, list[dict[str, Any]]] = defaultdict(list)
    invalid_product_lines: defaultdict[str, list[dict[str, str]]] = defaultdict(list)
    for raw in sources.get("shipment_lines") or []:
        row = dict(raw)
        if str(row.get("line_type") or "") != "product":
            continue
        shipment_id = str(row.get("shipment_id") or "")
        line_id = str(row.get("line_id") or "").strip()
        nm_id = int(row.get("internal_nm_id") or 0)
        quantity = _decimal(row.get("qty"))
        invoice_value = _line_value(row)
        reasons: list[str] = []
        if not line_id:
            reasons.append("нет устойчивого ID строки")
        if nm_id <= 0:
            reasons.append("нет однозначного сопоставления с nmID")
        if quantity <= ZERO:
            reasons.append("количество не положительное")
        if invoice_value <= ZERO:
            reasons.append("стоимость строки invoice не положительная")
        if reasons:
            invalid_product_lines[shipment_id].append(
                {
                    "line_id": line_id or "без ID",
                    "reason_ru": ", ".join(reasons),
                }
            )
            continue
        product_lines[shipment_id].append(
            {
                **row,
                "line_id": line_id,
                "nm_id": nm_id,
                "quantity": quantity,
                "unit_price_cny": _decimal(row.get("unit_price")),
                "invoice_value_cny": invoice_value,
            }
        )
    cny_documents = {
        str(row.get("document_id") or ""): dict(row)
        for row in sources.get("cny_documents") or []
    }
    cny_documents_by_shipment: defaultdict[str, list[dict[str, Any]]] = defaultdict(list)
    for document in cny_documents.values():
        cny_documents_by_shipment[str(document.get("source_order_id") or "")].append(document)
    operations: defaultdict[str, list[dict[str, Any]]] = defaultdict(list)
    cost_operation_candidates: defaultdict[str, list[dict[str, Any]]] = defaultdict(list)
    for raw in sources.get("cny_operations") or []:
        source_document = cny_documents.get(str(raw.get("source_document_id") or ""))
        if str(raw.get("operation_type") or "") in {"supplier_payment_out", "transfer_fee"}:
            cost_operation_candidates[str(raw.get("source_order_id") or "")].append(dict(raw))
        if _counted_cny_operation(raw, document=source_document):
            operations[str(raw.get("source_order_id") or "")].append(dict(raw))
    financial_documents = {
        str(row.get("document_id") or ""): dict(row)
        for row in sources.get("financial_documents") or []
        if str(row.get("parse_status") or "") != "excluded"
    }
    financial_documents_by_shipment: defaultdict[str, list[dict[str, Any]]] = defaultdict(list)
    for document in financial_documents.values():
        financial_documents_by_shipment[str(document.get("supplier_order_id") or "")].append(document)
    bank_assignments_by_shipment: defaultdict[str, list[dict[str, Any]]] = defaultdict(list)
    for assignment in sources.get("bank_operation_assignments") or []:
        bank_assignments_by_shipment[str(assignment.get("supplier_order_id") or "")].append(dict(assignment))
    fee_confirmations_by_shipment: defaultdict[str, list[dict[str, Any]]] = defaultdict(list)
    for confirmation in sources.get("payment_fee_confirmations") or []:
        fee_confirmations_by_shipment[str(confirmation.get("supplier_order_id") or "")].append(dict(confirmation))
    expenses: defaultdict[str, list[dict[str, Any]]] = defaultdict(list)
    for raw in sources.get("financial_expense_lines") or []:
        if str(raw.get("financial_document_id") or "") in financial_documents:
            expenses[str(raw.get("supplier_order_id") or "")].append(dict(raw))
    for rows in product_lines.values():
        rows.sort(
            key=lambda item: (
                int(item.get("sort_order") or 0),
                str(item.get("line_id") or ""),
            )
        )
    for rows in operations.values():
        rows.sort(
            key=lambda item: (
                str(item.get("sequence_key") or ""),
                str(item.get("operation_id") or ""),
            )
        )
    for rows in cost_operation_candidates.values():
        rows.sort(
            key=lambda item: (
                str(item.get("sequence_key") or ""),
                str(item.get("operation_id") or ""),
            )
        )
    for rows in expenses.values():
        rows.sort(
            key=lambda item: (
                str(item.get("financial_document_id") or ""),
                int(item.get("sort_order") or 0),
                str(item.get("line_id") or ""),
            )
        )

    result: dict[str, dict[str, Any]] = {}
    for shipment_id, shipment in shipments.items():
        if str(shipment.get("order_status") or "").lower() in INACTIVE_SUPPLIER_STATUSES:
            continue
        rows = product_lines.get(shipment_id, [])
        payment_rows = [
            row for row in operations.get(shipment_id, [])
            if str(row.get("operation_type") or "") == "supplier_payment_out"
        ]
        fee_rows = [
            row for row in operations.get(shipment_id, [])
            if str(row.get("operation_type") or "") == "transfer_fee"
        ]
        stage = (
            STAGE_CHINA_TO_FF
            if str(shipment.get("actual_shipment_date") or "")[:10]
            else STAGE_PRODUCTION
        )
        blockers: list[dict[str, str]] = []
        if str(shipment.get("match_status") or "").strip() == "checksum_error":
            blockers.append(
                {
                    "code": "invoice_checksum_mismatch",
                    "reason_ru": (
                        "Итог строк invoice не совпадает с заявленным итогом документа. "
                        "Себестоимость не публикуется до исправления контрольной суммы."
                    ),
                }
            )
        for invalid_line in invalid_product_lines.get(shipment_id, []):
            blockers.append(
                {
                    "code": "invalid_invoice_product_line",
                    "reason_ru": (
                        f"Товарная строка {invalid_line['line_id']} не включена в расчёт: "
                        f"{invalid_line['reason_ru']}. Себестоимость поставки не публикуется."
                    ),
                }
            )
        if not rows:
            blockers.append(
                {
                    "code": "invoice_product_lines_unavailable",
                    "reason_ru": "Нет однозначно сопоставленных товарных строк invoice.",
                }
            )
        applied_advances = [credit for credit in shipment.get("invoice_credits", [])
                            if credit["kind"] == "supplier_advance" and _decimal(credit["amount_rub"]) > ZERO]
        if not payment_rows and not applied_advances:
            blockers.append(
                {
                    "code": "confirmed_supplier_payment_unavailable",
                    "reason_ru": "Нет подтверждённого платежа поставщику, связанного с invoice.",
                }
            )
        else:
            for payment in payment_rows:
                if abs(_decimal(payment.get("rub_value_delta"))) > ZERO:
                    continue
                blockers.append(
                    {
                        "code": "supplier_payment_rub_valuation_unavailable",
                        "reason_ru": (
                            "Подтверждённый платёж "
                            f"{str(payment.get('operation_id') or 'без ID')} не имеет положительной "
                            "фактической RUB-стоимости использованных юаней. Нулевая себестоимость "
                            "не предполагается."
                        ),
                    }
                )
        for fee in fee_rows:
            if abs(_decimal(fee.get("rub_value_delta"))) > ZERO or fee.get("invoice_zero_fee_rub"):
                continue
            blockers.append(
                {
                    "code": "bank_fee_rub_valuation_unavailable",
                    "reason_ru": (
                        "Банковская комиссия "
                        f"{str(fee.get('operation_id') or 'без ID')} не имеет положительной "
                        "RUB-стоимости и не может быть молча исключена из себестоимости."
                    ),
                }
            )
        line_components: defaultdict[str, list[dict[str, Any]]] = defaultdict(list)
        component_controls: list[dict[str, Any]] = []
        seen_source_components: set[str] = set()
        document_evidence: dict[tuple[str, str], dict[str, Any]] = {}

        def ensure_cost_document(
            *,
            document_id: str,
            document_type: str,
            source_document_id: str = "",
        ) -> dict[str, Any]:
            normalized_id = str(document_id or "").strip()
            normalized_type = str(document_type or "").strip()
            key = (normalized_id, normalized_type)
            evidence = document_evidence.setdefault(
                key,
                {
                    "document_id": normalized_id,
                    "document_type": normalized_type,
                    "source_document_ids": set(),
                    "components": [],
                    "incomplete_reasons": [],
                },
            )
            for value in (normalized_id, str(source_document_id or "").strip()):
                if value:
                    evidence["source_document_ids"].add(value)
            return evidence

        def add_document_reason(
            evidence: dict[str, Any],
            *,
            code: str,
            reason_ru: str,
        ) -> None:
            evidence["incomplete_reasons"].append(
                {"code": code, "reason_ru": reason_ru}
            )

        def add_document_component_candidate(
            evidence: dict[str, Any],
            *,
            source_component_id: str,
            amount_rub: Decimal | None,
            incomplete_reasons: Iterable[Mapping[str, str]] = (),
        ) -> None:
            evidence["components"].append(
                {
                    "source_component_id": source_component_id,
                    "amount_rub": amount_rub,
                    "incomplete_reasons": [dict(item) for item in incomplete_reasons],
                }
            )

        def cny_cost_document_evidence(
            source_document: Mapping[str, Any],
            operation: Mapping[str, Any] | None = None,
        ) -> dict[str, Any]:
            source_document_id = str(
                source_document.get("document_id")
                or (operation or {}).get("source_document_id")
                or ""
            ).strip()
            linked_financial_id = str(
                source_document.get("linked_financial_document_id") or ""
            ).strip()
            linked_financial = financial_documents.get(linked_financial_id, {})
            operation_type = str((operation or {}).get("operation_type") or "")
            inferred_type = (
                "supplier_cny_payment"
                if operation_type == "supplier_payment_out"
                else "bank_fee"
            )
            if linked_financial_id and linked_financial:
                return ensure_cost_document(
                    document_id=linked_financial_id,
                    document_type=str(linked_financial.get("document_type") or inferred_type),
                    source_document_id=source_document_id,
                )
            return ensure_cost_document(
                document_id=source_document_id,
                document_type=str(source_document.get("document_type") or inferred_type),
                source_document_id=source_document_id,
            )

        def add_component(
            *,
            source_component_id: str,
            component_key: str,
            label_ru: str,
            amount_rub: Decimal,
            method: str,
            document: Mapping[str, Any],
            source_amount_cny: Decimal | None = None,
            effective_rate: Decimal | None = None,
        ) -> None:
            if not rows or amount_rub <= ZERO and not (amount_rub == ZERO and document.get("invoice_zero_fee_rub")):
                return
            if source_component_id in seen_source_components:
                raise WarehouseFunctionalError(
                    f"supplier component counted twice: {source_component_id}"
                )
            seen_source_components.add(source_component_id)
            allocation_rows = rows
            if component_key == "supplier_payment" and shipment.get("invoice_correction_id"):
                allocation_rows = [{**r, "invoice_value_cny": r["purchase_weight_numerator"]} for r in rows]
            allocated = _allocate_supplier_component(
                allocation_rows,
                total_capital=amount_rub,
                method=method,
            )
            document_payload = {
                "document_id": str(document.get("document_id") or document.get("source_document_id") or ""),
                "number": str(document.get("document_number") or document.get("number") or ""),
                "date": str(document.get("document_date") or document.get("operation_date") or "")[:10],
                "status": str(document.get("parse_status") or document.get("status") or ""),
                "type": str(document.get("document_type") or document.get("operation_type") or ""),
            }
            for row in rows:
                line_id = str(row["line_id"])
                line_components[line_id].append(
                    {
                        "source_component_id": source_component_id,
                        "component_key": component_key,
                        "label_ru": label_ru,
                        "amount_rub": _text(allocated[line_id]),
                        "source_amount_rub": _text(amount_rub),
                        "source_amount_cny": (
                            _text(source_amount_cny) if source_amount_cny is not None else None
                        ),
                        "effective_rate_rub_per_cny": (
                            _text(effective_rate) if effective_rate is not None else None
                        ),
                        "allocation_method": "adjusted_purchase_value" if allocation_rows is not rows else method,
                        "allocation_method_ru": (
                            "Пропорционально количеству"
                            if method == "quantity"
                            else "По закупочной стоимости с учётом упаковки и компенсации" if allocation_rows is not rows
                            else "Пропорционально стоимости строк invoice"
                        ),
                        "document": document_payload,
                    }
                )
            component_controls.append(
                {
                    "source_component_id": source_component_id,
                    "component_key": component_key,
                    "source_amount_rub": _text(amount_rub),
                    "allocated_amount_rub": _text(sum(allocated.values(), ZERO)),
                    "conserved": _decimal_conserves(sum(allocated.values(), ZERO), amount_rub),
                }
            )

        for document in financial_documents.values():
            if str(document.get("supplier_order_id") or "") != shipment_id:
                continue
            document_type = str(document.get("document_type") or "")
            if document_type not in SUPPLIER_COST_AFFECTING_DOCUMENT_TYPES:
                continue
            evidence = ensure_cost_document(
                document_id=str(document.get("document_id") or ""),
                document_type=document_type,
                source_document_id=str(document.get("document_id") or ""),
            )
            if str(document.get("parse_status") or "") not in {"parsed", "confirmed"}:
                add_document_reason(
                    evidence,
                    code="financial_document_status_not_eligible",
                    reason_ru="Документ не имеет допустимого подтверждённого parse status.",
                )
        for document in cny_documents.values():
            if str(document.get("source_order_id") or "") != shipment_id:
                continue
            if str(document.get("document_type") or "") not in {
                "supplier_cny_payment",
                "bank_fee",
            }:
                continue
            evidence = cny_cost_document_evidence(document)
            if str(document.get("status") or "").strip().lower() != "posted":
                add_document_reason(
                    evidence,
                    code="cny_document_status_not_posted",
                    reason_ru="CNY-документ ещё не имеет допустимого canonical status.",
                )

        for operation in cost_operation_candidates.get(shipment_id, []):
            source_document = cny_documents.get(
                str(operation.get("source_document_id") or ""),
                {},
            )
            evidence = cny_cost_document_evidence(source_document, operation)
            candidate_reasons: list[dict[str, str]] = []
            raw_amount_rub = _optional_decimal(operation.get("rub_value_delta"))
            amount_rub = abs(raw_amount_rub) if raw_amount_rub is not None else None
            if not _counted_cny_operation(operation, document=source_document):
                candidate_reasons.append(
                    {
                        "code": "cny_operation_status_not_eligible",
                        "reason_ru": "Операция CNY ledger не имеет допустимого canonical status.",
                    }
                )
            if amount_rub is None or amount_rub <= ZERO and not operation.get("invoice_zero_fee_rub"):
                candidate_reasons.append(
                    {
                        "code": "cny_operation_rub_value_unavailable",
                        "reason_ru": "Операция CNY ledger не имеет положительной фактической RUB-стоимости.",
                    }
                )
            add_document_component_candidate(
                evidence,
                source_component_id="cny_operation:" + str(operation.get("operation_id") or ""),
                amount_rub=amount_rub,
                incomplete_reasons=candidate_reasons,
            )

        for expense in expenses.get(shipment_id, []):
            document = financial_documents.get(
                str(expense.get("financial_document_id") or ""),
                {},
            )
            document_type = str(document.get("document_type") or "")
            category = str(expense.get("category") or "")
            # CNY statement rows are provenance for the canonical CNY-ledger
            # fee operations already considered above.  Only independent,
            # positive RUB rows are additional eligible components; zero and
            # informational rows must not manufacture a false partial status.
            bank_fee_is_canonical_rub_line = bool(
                document_type == "bank_fee_statement"
                and category in BANK_FEE_CATEGORIES
                and str(expense.get("currency") or "").upper() == "RUB"
                and ((_optional_decimal(expense.get("amount_rub")) or ZERO) > ZERO or expense.get("invoice_zero_fee_rub"))
            )
            is_cost_candidate = bool(
                (
                    bank_fee_is_canonical_rub_line
                )
                or document_type == LOGISTICS_DOCUMENT_TYPE
                or (
                    document_type == CUSTOMS_DOCUMENT_TYPE
                    and category in CUSTOMS_BY_QUANTITY | CUSTOMS_BY_VALUE
                )
            )
            if not is_cost_candidate:
                continue
            evidence = ensure_cost_document(
                document_id=str(document.get("document_id") or expense.get("financial_document_id") or ""),
                document_type=document_type,
                source_document_id=str(expense.get("financial_document_id") or ""),
            )
            candidate_reasons = []
            if not _validated_financial_expense(document=document, expense=expense):
                candidate_reasons.append(
                    {
                        "code": "financial_component_status_not_eligible",
                        "reason_ru": "Строка расхода или документ ещё не подтверждены для canonical allocation.",
                    }
                )
            if document_type in {LOGISTICS_DOCUMENT_TYPE, CUSTOMS_DOCUMENT_TYPE} and stage != STAGE_CHINA_TO_FF:
                candidate_reasons.append(
                    {
                        "code": "supplier_stage_not_eligible",
                        "reason_ru": "Расход станет распределяемым после подтверждения отгрузки из Китая.",
                    }
                )
            amount_rub = _optional_decimal(expense.get("amount_rub"))
            if amount_rub is None or amount_rub <= ZERO and not expense.get("invoice_zero_fee_rub"):
                candidate_reasons.append(
                    {
                        "code": "financial_component_amount_not_positive",
                        "reason_ru": "Строка расхода не имеет положительной суммы в RUB.",
                    }
                )
            add_document_component_candidate(
                evidence,
                source_component_id="expense_line:" + str(expense.get("line_id") or ""),
                amount_rub=amount_rub,
                incomplete_reasons=candidate_reasons,
            )

        for operation in payment_rows:
            rub = abs(_decimal(operation.get("rub_value_delta")))
            cny = abs(_decimal(operation.get("cny_delta")))
            document = cny_documents.get(str(operation.get("source_document_id") or ""), operation)
            add_component(
                source_component_id="cny_operation:" + str(operation.get("operation_id") or ""),
                component_key="supplier_payment",
                label_ru="Фактический платёж поставщику",
                amount_rub=rub,
                method="invoice_value",
                document={**operation, **document},
                source_amount_cny=cny,
                effective_rate=(rub / cny if cny > ZERO else None),
            )
        for credit in shipment.get("invoice_credits") or []:
            if credit["kind"] == "supplier_advance":
                add_component(source_component_id=credit["source_key"], component_key="supplier_payment",
                              label_ru="Зачтённый аванс поставщику", amount_rub=_decimal(credit["amount_rub"]),
                              source_amount_cny=_decimal(credit["amount_cny"]), method="invoice_value",
                              document={"document_id": credit["source_key"], "operation_date": credit.get("effective_date") or shipment["invoice_correction_date"],
                                        "document_type": "supplier_advance_allocation", "status": "confirmed"})
        for operation in fee_rows:
            rub = abs(_decimal(operation.get("rub_value_delta")))
            cny = abs(_decimal(operation.get("cny_delta")))
            document = cny_documents.get(str(operation.get("source_document_id") or ""), operation)
            add_component(
                source_component_id="cny_operation:" + str(operation.get("operation_id") or ""),
                component_key="bank_fee",
                label_ru="Комиссия банка",
                amount_rub=rub,
                method="invoice_value",
                document={**operation, **document},
                source_amount_cny=cny,
                effective_rate=(rub / cny if cny > ZERO else None),
            )
        for expense in expenses.get(shipment_id, []):
            document = financial_documents.get(str(expense.get("financial_document_id") or ""), {})
            if not _validated_financial_expense(document=document, expense=expense):
                continue
            doc_type = str(document.get("document_type") or "")
            category = str(expense.get("category") or "")
            currency = str(expense.get("currency") or "").upper()
            amount = _decimal(expense.get("amount_rub"))
            component_key = ""
            label_ru = ""
            method = "invoice_value"
            if doc_type == "bank_fee_statement" and category in BANK_FEE_CATEGORIES and currency == "RUB":
                component_key, label_ru = "bank_fee", "Комиссия банка"
            elif stage == STAGE_CHINA_TO_FF and doc_type == LOGISTICS_DOCUMENT_TYPE:
                component_key, label_ru, method = "logistics", "Логистика Китай → FF", "quantity"
            elif stage == STAGE_CHINA_TO_FF and doc_type == CUSTOMS_DOCUMENT_TYPE:
                if category in CUSTOMS_BY_QUANTITY:
                    component_key, label_ru, method = "customs_fee_1010", "Таможенный сбор 1010", "quantity"
                elif category in CUSTOMS_BY_VALUE:
                    component_key = category
                    label_ru = "Пошлина 2010" if category == "import_duty_2010" else "Импортный НДС 5010"
            if not component_key or amount <= ZERO and not expense.get("invoice_zero_fee_rub"):
                continue
            add_component(
                source_component_id="expense_line:" + str(expense.get("line_id") or ""),
                component_key=component_key,
                label_ru=label_ru,
                amount_rub=amount,
                method=method,
                document={**document, "invoice_zero_fee_rub": expense.get("invoice_zero_fee_rub")},
            )

        allocated_by_source_component = {
            str(item.get("source_component_id") or ""): item
            for item in component_controls
        }
        document_controls: list[dict[str, Any]] = []
        for evidence in sorted(
            document_evidence.values(),
            key=lambda item: (
                str(item.get("document_type") or ""),
                str(item.get("document_id") or ""),
            ),
        ):
            candidates = list(evidence.get("components") or [])
            allocated = [
                allocated_by_source_component[str(item.get("source_component_id") or "")]
                for item in candidates
                if str(item.get("source_component_id") or "") in allocated_by_source_component
            ]
            reasons = [dict(item) for item in evidence.get("incomplete_reasons") or []]
            for candidate in candidates:
                reasons.extend(
                    dict(item) for item in candidate.get("incomplete_reasons") or []
                )
            if not candidates:
                reasons.append(
                    {
                        "code": "cost_components_not_recognized",
                        "reason_ru": "Документ не дал распознанных canonical cost-компонентов.",
                    }
                )
            if len(allocated) < len(candidates):
                reasons.append(
                    {
                        "code": "cost_components_not_fully_allocated",
                        "reason_ru": "Не все eligible cost-компоненты документа вошли в canonical allocation.",
                    }
                )
            if allocated and not all(bool(item.get("conserved")) for item in allocated):
                reasons.append(
                    {
                        "code": "document_allocation_not_conserved",
                        "reason_ru": "Контроль сохранения суммы документа не пройден.",
                    }
                )
            if allocated and blockers:
                reasons.append(
                    {
                        "code": "canonical_proof_has_blockers",
                        "reason_ru": "Canonical proof заказа имеет блокеры и не публикует распределённую себестоимость.",
                    }
                )
            reasons = _dedupe_supplier_control_reasons(reasons)
            candidate_amounts = [item.get("amount_rub") for item in candidates]
            eligible_amount = (
                sum((amount for amount in candidate_amounts if amount is not None), ZERO)
                if candidates and all(amount is not None for amount in candidate_amounts)
                else None
            )
            allocated_amount = sum(
                (_decimal(item.get("allocated_amount_rub")) for item in allocated),
                ZERO,
            )
            conserved = bool(
                candidates
                and len(allocated) == len(candidates)
                and all(bool(item.get("conserved")) for item in allocated)
                and not reasons
            )
            document_controls.append(
                {
                    "document_id": str(evidence.get("document_id") or ""),
                    "document_type": str(evidence.get("document_type") or ""),
                    "source_document_ids": sorted(evidence.get("source_document_ids") or []),
                    "cost_affecting": True,
                    "eligible_component_count": len(candidates),
                    "allocated_component_count": len(allocated),
                    "eligible_amount_rub": (
                        _text(eligible_amount) if eligible_amount is not None else None
                    ),
                    "allocated_amount_rub": _text(allocated_amount),
                    "conserved": conserved,
                    "incomplete_reasons": reasons,
                }
            )

        public_lines: list[dict[str, Any]] = []
        total_quantity = ZERO
        total_capital = ZERO
        for row in rows:
            line_id = str(row["line_id"])
            components = line_components.get(line_id, [])
            capital = sum((_decimal(item["amount_rub"]) for item in components), ZERO)
            quantity = _decimal(row["quantity"])
            total_quantity += quantity
            total_capital += capital
            public_lines.append(
                {
                    "line_id": line_id,
                    "nm_id": int(row["nm_id"]),
                    "sku": str(row.get("internal_sku") or ""),
                    "nomenclature_name": str(row.get("internal_name") or ""),
                    "barcode": str(row.get("barcode") or ""),
                    "quantity": _text(quantity),
                    "unit_price_cny": _text(row["unit_price_cny"]),
                    "invoice_value_cny": _text(row["invoice_value_cny"]),
                    **({"purchase_weight_numerator": row["purchase_weight_numerator"],
                        "purchase_weight_denominator": row["purchase_weight_denominator"],
                        "adjusted_purchase_value_cny": _text(_decimal(row["purchase_weight_numerator"]) / _decimal(row["purchase_weight_denominator"]))}
                       if shipment.get("invoice_correction_id") else {}),
                    "components": components,
                    "capital_rub": _text(capital) if not blockers else None,
                    "unit_cost_rub": _text(capital / quantity) if quantity > ZERO and not blockers else None,
                    "arithmetic": (
                        f"{_text(capital)} ₽ / {_text(quantity)} шт. = {_text(capital / quantity)} ₽/шт."
                        if quantity > ZERO and not blockers
                        else None
                    ),
                }
            )
        calculation_payload = {
            "shipment_id": shipment_id,
            "stage": stage,
            "invoice_currency": str(shipment.get("currency") or "").strip().upper(),
            "lines": public_lines,
            "component_controls": component_controls,
        }
        source_components: dict[str, dict[str, Any]] = {}
        for line in public_lines:
            for component in line.get("components") or []:
                source_components.setdefault(
                    str(component.get("source_component_id") or ""),
                    {
                        key: component.get(key)
                        for key in (
                            "source_component_id",
                            "component_key",
                            "source_amount_rub",
                            "source_amount_cny",
                            "effective_rate_rub_per_cny",
                            "allocation_method",
                            "document",
                        )
                    },
                )
        from packages.application.supplier_financial_documents import (
            build_supplier_financial_readiness,
            build_supplier_payment_fee_blocks,
            build_supplier_payment_readiness,
        )

        payment_readiness = build_supplier_payment_readiness(
            shipment,
            cny_documents_by_shipment.get(shipment_id, []),
        )
        payment_fee_projection = build_supplier_payment_fee_blocks(
            payment_readiness=payment_readiness,
            payment_documents=cny_documents_by_shipment.get(shipment_id, []),
            financial_documents=financial_documents_by_shipment.get(shipment_id, []),
            expense_lines=expenses.get(shipment_id, []),
            bank_operation_assignments=bank_assignments_by_shipment.get(shipment_id, []),
            zero_fee_confirmations=fee_confirmations_by_shipment.get(shipment_id, []),
        )
        financial_readiness = build_supplier_financial_readiness(
            payment_readiness=payment_readiness,
            financial_documents=financial_documents_by_shipment.get(shipment_id, []),
            document_controls=document_controls,
            payment_fee_blocks=payment_fee_projection["blocks"],
        )
        source_payload = {
            "shipment": {
                key: shipment.get(key)
                for key in (
                    "shipment_id",
                    "invoice_no",
                    "invoice_date",
                    "currency",
                    "actual_shipment_date",
                    "actual_ff_acceptance_date",
                    "order_status",
                    "declared_invoice_total",
                    "invoice_amount_total",
                    "match_status",
                )
            },
            "lines": [
                {
                    key: row.get(key)
                    for key in (
                        "line_id",
                        "nm_id",
                        "quantity",
                        "unit_price_cny",
                        "invoice_value_cny",
                    )
                }
                for row in rows
            ],
            "recognized_components": [
                source_components[key] for key in sorted(source_components)
            ],
            "payment_fee_blocks": [
                {
                    key: block.get(key)
                    for key in (
                        "payment_document_id",
                        "payment_fingerprint",
                        "status",
                        "evidence_source",
                        "fee_line_count",
                        "fee_total",
                        "fee_currency",
                        "fee_totals",
                    )
                }
                for block in payment_fee_projection["blocks"]
                if not bool(block.get("future"))
            ],
            "stage": stage,
        }
        source_fingerprint = "sha256:" + _hash(source_payload)
        compatible_source_fingerprints = [source_fingerprint]
        legacy_source_payload = json.loads(_json(source_payload))
        legacy_source_payload.pop("payment_fee_blocks", None)
        compatible_source_fingerprints.append(
            "sha256:" + _hash(legacy_source_payload)
        )
        for legacy_expenses_complete in (False, True, 0, 1):
            legacy_expenses_payload = json.loads(_json(legacy_source_payload))
            legacy_expenses_payload["shipment"]["expenses_complete"] = (
                legacy_expenses_complete
            )
            compatible_source_fingerprints.append(
                "sha256:" + _hash(legacy_expenses_payload)
            )
        calculation_fingerprint = "sha256:" + _hash(calculation_payload)
        result[shipment_id] = {
            "shipment_id": shipment_id,
            "invoice_no": str(shipment.get("invoice_no") or ""),
            "invoice_date": str(shipment.get("invoice_date") or "")[:10],
            "invoice_currency": str(shipment.get("currency") or "").strip().upper(),
            "first_payment_date": min(
                [str(row["operation_date"])[:10] for row in payment_rows if row.get("operation_date")]
                + [credit.get("effective_date") or shipment["invoice_correction_date"] for credit in applied_advances],
                default="",
            ),
            "actual_shipment_date": str(shipment.get("actual_shipment_date") or "")[:10],
            "actual_ff_acceptance_date": str(shipment.get("actual_ff_acceptance_date") or "")[:10],
            "stage": stage,
            "expenses_complete": bool(shipment.get("expenses_complete")),
            "source_fingerprint": source_fingerprint,
            "compatible_source_fingerprints": sorted(
                set(compatible_source_fingerprints)
            ),
            "calculation_fingerprint": calculation_fingerprint,
            "quantity": _text(total_quantity),
            "capital_rub": _text(total_capital) if not blockers else None,
            "average_unit_cost_rub": (
                _text(total_capital / total_quantity)
                if total_quantity > ZERO and not blockers
                else None
            ),
            "lines": public_lines,
            "blockers": blockers,
            "component_controls": component_controls,
            "cost_affecting_document_types": list(
                SUPPLIER_COST_AFFECTING_DOCUMENT_TYPES
            ),
            "document_controls": document_controls,
            "payment_readiness": payment_readiness,
            "financial_readiness": financial_readiness,
            "payment_fee_blocks": payment_fee_projection["blocks"],
            "controls": {
                "document_allocation_conserved": all(item["conserved"] for item in component_controls),
                "document_counted_once": len(seen_source_components) == len(component_controls),
                "line_components_equal_capital": all(
                    _decimal_conserves(
                        sum((_decimal(item["amount_rub"]) for item in line["components"]), ZERO),
                        line.get("capital_rub"),
                    )
                    for line in public_lines
                    if line.get("capital_rub") is not None
                ),
                "shipment_lines_equal_capital": (
                    _decimal_conserves(
                        sum((_decimal(line.get("capital_rub")) for line in public_lines), ZERO),
                        total_capital,
                    )
                ),
            },
        }
    return result


def supplier_cost_summary_fields(breakdown: Mapping[str, Any]) -> dict[str, Any]:
    """Project every exact-cost UI surface from one canonical proof."""

    canonical = dict(breakdown or {})
    blockers = list(canonical.get("blockers") or [])
    if not canonical or blockers:
        return {
            "exact_bank_fees_rub": None,
            "exact_currency_payment_cost_rub": None,
            "exact_landed_cost_total_rub": None,
            "exact_landed_cost_per_unit_rub": None,
            "exact_cost_status": "unavailable",
            "cost_freshness": {
                "status": "unavailable",
                "label": "Себестоимость недоступна",
            },
            "exact_cost_blockers": [
                str(item.get("reason_ru") or item.get("code") or "Недостающие данные")
                for item in blockers
            ] or ["Каноническая расшифровка себестоимости недоступна."],
            "exact_cost_warnings": [],
            "payment_readiness": dict(canonical.get("payment_readiness") or {}),
            "financial_readiness": dict(canonical.get("financial_readiness") or {}),
        }
    controls = list(canonical.get("component_controls") or [])
    certification = dict(canonical.get("certification") or {})
    financial_readiness = dict(canonical.get("financial_readiness") or {})
    readiness_blockers = [
        str(item.get("reason_ru") or item.get("code") or "")
        for item in financial_readiness.get("blockers") or []
        if str(item.get("reason_ru") or item.get("code") or "")
    ]
    cost_replay = dict(canonical.get("cost_replay") or {})
    replay_status = str(cost_replay.get("status") or "")
    cost_freshness = (
        "recalculating"
        if replay_status == "running"
        else "awaiting_recalculation"
        if replay_status == "queued"
        else "recalculation_error"
        if replay_status in {"error", "failed"}
        else "current_certified"
        if certification.get("certified")
        else "awaiting_recalculation"
        if bool(financial_readiness.get("ready"))
        else "preliminary"
    )
    return {
        "exact_bank_fees_rub": float(sum(
            (
                _decimal(item.get("source_amount_rub"))
                for item in controls
                if str(item.get("component_key") or "") == "bank_fee"
            ),
            ZERO,
        )),
        "exact_currency_payment_cost_rub": float(sum(
            (
                _decimal(item.get("source_amount_rub"))
                for item in controls
                if str(item.get("component_key") or "") == "supplier_payment"
            ),
            ZERO,
        )),
        "exact_landed_cost_total_rub": (
            float(_decimal(canonical.get("capital_rub")))
            if canonical.get("capital_rub") is not None
            else None
        ),
        "exact_landed_cost_per_unit_rub": (
            float(_decimal(canonical.get("average_unit_cost_rub")))
            if canonical.get("average_unit_cost_rub") is not None
            else None
        ),
        "exact_cost_status": (
            "certified"
            if certification.get("certified")
            else "pending"
            if cost_freshness == "awaiting_recalculation"
            else "provisional"
        ),
        "cost_freshness": {
            "status": cost_freshness,
            "label": (
                "Себестоимость актуальна и сертифицирована"
                if cost_freshness == "current_certified"
                else "Себестоимость пересчитывается"
                if cost_freshness == "recalculating"
                else "Ошибка пересчёта себестоимости"
                if cost_freshness == "recalculation_error"
                else "Себестоимость ожидает пересчёта"
                if cost_freshness == "awaiting_recalculation"
                else "Себестоимость предварительная"
            ),
            "queue_id": str(cost_replay.get("queue_id") or ""),
            "error": str(cost_replay.get("error") or "")[:500],
        },
        "exact_cost_blockers": readiness_blockers,
        "exact_cost_warnings": [],
        "payment_readiness": dict(canonical.get("payment_readiness") or {}),
        "financial_readiness": financial_readiness,
    }


def _supplier_cost_version_states(sources: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Freeze every active shipment's cost fingerprints in one functional version.

    This version-scoped state remains available after goods leave the supplier
    transit warehouses and their proof becomes nested inside the append-only FF
    ledger.  It therefore avoids inferring certification from the current
    warehouse location.
    """

    return [
        {
            "shipment_id": shipment_id,
            "source_fingerprint": str(allocation.get("source_fingerprint") or ""),
            "calculation_fingerprint": str(
                allocation.get("calculation_fingerprint") or ""
            ),
            "expenses_complete": bool(allocation.get("expenses_complete")),
            "calculation_available": not bool(allocation.get("blockers")),
        }
        for shipment_id, allocation in sorted(_supplier_cost_allocations(sources).items())
    ]


def reconcile_discrepancies(
    *,
    discrepancies: Iterable[Mapping[str, Any]],
    doprinato: Iterable[Mapping[str, Any]],
    audit: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Pool positive discrepancies by SKU and quarantine unmatched doprinato."""

    pools: dict[int, dict[str, Any]] = {}
    for raw in discrepancies:
        nm_id = int(raw.get("nm_id") or 0)
        quantity = _decimal(raw.get("quantity"))
        capital = _decimal(raw.get("capital"))
        if nm_id <= 0 or quantity < ZERO or capital < ZERO:
            raise ValueError("invalid discrepancy receipt")
        if quantity == ZERO:
            continue
        pool = pools.setdefault(
            nm_id,
            {
                "nm_id": nm_id,
                "quantity": ZERO,
                "capital": ZERO,
                "cost_covered_quantity": ZERO,
                "receipts": [],
                "matches": [],
            },
        )
        pool["quantity"] += quantity
        pool["capital"] += capital
        covered = (
            _decimal(raw.get("cost_covered_quantity"))
            if raw.get("cost_covered_quantity") is not None
            else quantity
            if capital > ZERO
            else ZERO
        )
        pool["cost_covered_quantity"] += min(covered, quantity)
        pool["receipts"].append(dict(raw))

    unmatched: list[dict[str, Any]] = []
    ordered = sorted(
        (dict(item) for item in doprinato),
        key=lambda item: (str(item.get("business_date") or ""), str(item.get("source_id") or "")),
    )
    for raw in ordered:
        nm_id = int(raw.get("nm_id") or 0)
        quantity = _decimal(raw.get("quantity"))
        if nm_id <= 0 or quantity < ZERO:
            raise ValueError("invalid doprinato")
        pool = pools.get(nm_id)
        available = _decimal((pool or {}).get("quantity"))
        matched = min(quantity, available)
        unmatched_qty = quantity - matched
        if matched > ZERO and pool is not None:
            coverage_share = (
                pool["cost_covered_quantity"] / pool["quantity"]
                if pool["quantity"] > ZERO
                else ZERO
            )
            matched_covered = matched * coverage_share
            wac = (
                pool["capital"] / pool["quantity"]
                if coverage_share >= Decimal("1") and pool["capital"] > ZERO
                else None
            )
            matched_capital = (
                matched * pool["capital"] / pool["quantity"]
                if pool["quantity"] > ZERO
                else ZERO
            )
            pool["quantity"] -= matched
            pool["capital"] -= matched_capital
            pool["cost_covered_quantity"] -= matched_covered
            pool["matches"].append(
                {
                    **raw,
                    "matched_quantity": _text(matched),
                    "matched_cost_covered_quantity": _text(matched_covered),
                    "wac": _text(wac) if wac is not None else None,
                }
            )
        else:
            wac = None
            matched_capital = ZERO
        if unmatched_qty > ZERO:
            unmatched.append(
                {
                    **raw,
                    "quantity": _text(unmatched_qty),
                    "matched_quantity": _text(matched),
                    "reason": str(raw.get("reason") or "no_positive_discrepancy_for_sku"),
                }
            )
        if audit is not None:
            audit.append(
                {
                    **raw,
                    "matched_quantity": _text(matched),
                    "unmatched_quantity": _text(unmatched_qty),
                    "matched_wac_rub": _text(wac) if wac is not None else None,
                    "matched_capital_rub": _text(matched_capital),
                }
            )
    balances = [
        {
            **pool,
            "quantity": _text(pool["quantity"]),
            "capital": _text(pool["capital"]),
            "cost_covered_quantity": _text(
                min(pool["cost_covered_quantity"], pool["quantity"])
            ),
            "wac": (
                _text(pool["capital"] / pool["quantity"])
                if pool["quantity"] > ZERO
                and pool["cost_covered_quantity"] >= pool["quantity"]
                and pool["capital"] > ZERO
                else None
            ),
        }
        for _, pool in sorted(pools.items())
        if pool["quantity"] > ZERO
    ]
    return balances, unmatched


def validate_cutover_ff_debit_coverage(capture: Mapping[str, Any]) -> dict[str, Any]:
    """Prove that every gated WB supply is already excluded from current FF.

    A supply is covered by an explicit append-only debit, by the immutable
    checkpoint membership, or by a business timestamp at/before the checkpoint
    boundary whose imported FF balance already absorbed it.
    """

    explicit_supply_ids = {
        str(row.get("source_object_id") or "")
        for row in capture.get("ff_operations") or []
        if str(row.get("source_type") or "")
        in {"wb_supply", "wb_supply_targeted_reconciliation"}
        and str(row.get("source_object_id") or "")
    }
    checkpoint_rows = list(capture.get("ff_auto_writeoff_checkpoint") or [])
    checkpoint = dict(checkpoint_rows[-1]) if checkpoint_rows else {}
    baseline_supply_ids = {
        str(item)
        for item in _loads(checkpoint.get("baseline_supply_ids_json"), [])
        if str(item or "")
    }
    checkpoint_date = str(checkpoint.get("created_at") or "")[:10]
    covered = 0
    checked = 0
    coverage_sources: defaultdict[str, int] = defaultdict(int)
    blockers: list[str] = []
    for raw in capture.get("wb_supplies") or []:
        record = _normalized_wb_record(raw)
        if _is_doprinato(record) or int(record.get("status_id") or 0) not in (
            WB_POST_SHIPMENT_GATE_STATUS_IDS | {WB_FINAL_ACCEPTED_STATUS_ID}
        ):
            continue
        if not any(_decimal(item.get("quantity")) > ZERO for item in _validated_wb_goods(record)):
            continue
        checked += 1
        supply_id = str(record.get("supply_id") or raw.get("supply_id") or "")
        wb_supply_id = str(record.get("wb_supply_id") or raw.get("wb_supply_id") or "")
        identities = {item for item in (supply_id, wb_supply_id) if item}
        if identities & explicit_supply_ids:
            coverage_sources["explicit_append_only_ff_debit"] += 1
            covered += 1
            continue
        if identities & baseline_supply_ids:
            coverage_sources["checkpoint_baseline_membership"] += 1
            covered += 1
            continue
        business_date = _supply_business_date(record, raw)
        if checkpoint_date and business_date and business_date <= checkpoint_date:
            coverage_sources["checkpoint_business_boundary"] += 1
            covered += 1
            continue
        blockers.append(supply_id or wb_supply_id or "missing_supply_id")
    if blockers:
        raise WarehouseFunctionalError(
            "WB supplies passed shipment gate without FF debit/checkpoint coverage: "
            + ",".join(sorted(blockers))
        )
    return {
        "checked_supply_count": checked,
        "covered_supply_count": covered,
        "coverage_sources": dict(sorted(coverage_sources.items())),
        "checkpoint_id": str(checkpoint.get("checkpoint_id") or ""),
        "checkpoint_created_at": str(checkpoint.get("created_at") or ""),
        "uncovered_supply_count": 0,
    }


def build_frozen_opening_cost_map(
    *,
    target_nm_ids: Iterable[int],
    primary_rows: Iterable[Mapping[str, Any]],
    purchase_price_by_nm: Mapping[int, Any],
    downstream_rows: Iterable[Mapping[str, Any]],
    primary_identity: Mapping[str, Any],
) -> dict[int, CostSeed]:
    """Build the frozen 24.06 map with explicit quality for every target SKU."""

    direct: dict[int, tuple[Decimal, Decimal, Decimal]] = {}
    bands: defaultdict[Decimal, list[tuple[Decimal, Decimal]]] = defaultdict(list)
    overall_qty = ZERO
    overall_capital = ZERO
    for raw in primary_rows:
        nm_id = int(raw.get("nm_id") or 0)
        quantity = _decimal(raw.get("qty") or raw.get("quantity"))
        price = _decimal(raw.get("invoice_unit_price_cny") or raw.get("purchase_price_cny"))
        cost = _decimal(raw.get("sku_ff_unit_cost_rub") or raw.get("ff_unit_cost_rub"))
        if nm_id <= 0 or min(quantity, price, cost) <= ZERO:
            continue
        old_qty, old_capital, _ = direct.get(nm_id, (ZERO, ZERO, ZERO))
        direct[nm_id] = (old_qty + quantity, old_capital + quantity * cost, price)
        bands[price].append((quantity, cost))
        overall_qty += quantity
        overall_capital += quantity * cost
    if overall_qty <= ZERO or not bands:
        raise WarehouseFunctionalError("frozen opening primary shipment has no positive cost bands")
    band_cost = {
        price: sum((qty * cost for qty, cost in rows), ZERO) / sum((qty for qty, _ in rows), ZERO)
        for price, rows in bands.items()
    }
    sorted_bands = sorted(band_cost)
    overall_cost = overall_capital / overall_qty

    downstream_rows = [dict(row) for row in downstream_rows]
    downstream_components = _supply_downstream_component_index(downstream_rows)
    downstream: defaultdict[int, list[tuple[Decimal, Decimal]]] = defaultdict(list)
    total_downstream_qty = ZERO
    total_downstream_capital = ZERO
    for raw in downstream_rows:
        nm_id = int(raw.get("nm_id") or 0)
        quantity = _decimal(raw.get("quantity") or raw.get("accepted_qty"))
        component = downstream_components.get((str(raw.get("wb_supply_id") or ""), nm_id))
        if nm_id <= 0 or quantity <= ZERO or component is None:
            continue
        downstream_unit_cost = component["pre_acceptance_addon"] + component["acceptance_addon"]
        downstream[nm_id].append((quantity, downstream_unit_cost))
        total_downstream_qty += quantity
        total_downstream_capital += quantity * downstream_unit_cost
    if total_downstream_qty <= ZERO:
        raise WarehouseFunctionalError("confirmed downstream FF to WB cost evidence is missing")
    weighted_downstream_unit_cost = total_downstream_capital / total_downstream_qty

    result: dict[int, CostSeed] = {}
    for nm_id in sorted({int(item) for item in target_nm_ids if int(item) > 0}):
        purchase_price = _optional_decimal(purchase_price_by_nm.get(nm_id))
        provenance: dict[str, Any] = {"primary": dict(primary_identity)}
        if nm_id in direct:
            qty, capital, _price = direct[nm_id]
            ff_cost = capital / qty
            quality = "direct_24_06"
        elif purchase_price is not None and purchase_price in band_cost:
            ff_cost = band_cost[purchase_price]
            quality = "same_purchase_price"
            provenance["purchase_price_cny"] = _text(purchase_price)
        elif purchase_price is not None and len(sorted_bands) >= 2:
            lower = max((price for price in sorted_bands if price <= purchase_price), default=None)
            upper = min((price for price in sorted_bands if price >= purchase_price), default=None)
            if lower is not None and upper is not None and lower != upper:
                ff_cost = _linear(purchase_price, lower, band_cost[lower], upper, band_cost[upper])
                quality = "interpolation"
                points = (lower, upper)
            elif lower is None:
                nearest = sorted_bands[0]
                points = (nearest,)
                ff_cost = purchase_price * band_cost[nearest] / nearest
                quality = "extrapolation"
            else:
                nearest = sorted_bands[-1]
                points = (nearest,)
                ff_cost = purchase_price * band_cost[nearest] / nearest
                quality = "extrapolation"
            provenance["purchase_price_cny"] = _text(purchase_price)
            provenance["price_band_points"] = [_text(item) for item in points]
        elif purchase_price is not None and len(sorted_bands) == 1:
            only = sorted_bands[0]
            ff_cost = purchase_price * band_cost[only] / only
            quality = "extrapolation"
            provenance["single_band_ratio"] = _text(band_cost[only] / only)
        else:
            ff_cost = overall_cost
            quality = "fallback_average"
            provenance["missing_purchase_price"] = True
        if ff_cost <= ZERO:
            raise WarehouseFunctionalError(f"non-positive frozen FF cost for nmId {nm_id}")
        direct_downstream = downstream.get(nm_id, [])
        if direct_downstream:
            downstream_unit_cost = sum((qty * cost for qty, cost in direct_downstream), ZERO) / sum(
                (qty for qty, _ in direct_downstream), ZERO
            )
            wb_cost = ff_cost + downstream_unit_cost
            downstream_quality = "direct_confirmed_downstream"
        else:
            downstream_unit_cost = weighted_downstream_unit_cost
            wb_cost = ff_cost + downstream_unit_cost
            downstream_quality = "confirmed_weighted_downstream_unit_cost"
        if wb_cost <= ZERO:
            raise WarehouseFunctionalError(f"non-positive frozen WB cost for nmId {nm_id}")
        result[nm_id] = CostSeed(
            nm_id=nm_id,
            ff_unit_cost=ff_cost,
            wb_unit_cost=wb_cost,
            quality=quality,
            provenance={
                **provenance,
                "quality": quality,
                "downstream_quality": downstream_quality,
                "downstream_unit_cost_rub": _text(downstream_unit_cost),
                "frozen": True,
            },
        )
    return result


def build_historical_wb_cost_projection(
    *,
    opening_cost_map: Iterable[Mapping[str, Any]],
    daily_quantity_rows: Iterable[Mapping[str, Any]],
    downstream_rows: Iterable[Mapping[str, Any]],
    cutover_date: str,
) -> list[dict[str, Any]]:
    """Build 01.07..cutover daily WAC without inventing historical stock.

    Quantity is reused only from persisted daily snapshot evidence.  Cost is
    replaced by the frozen opening map and then rolled with confirmed accepted
    supply layers on their effective dates.
    """

    seeds = {
        int(item["nm_id"]): {
            "ff_wac": _decimal(item["ff_unit_cost_rub"]),
            "wac": _decimal(item["wb_unit_cost_rub"]),
            "quality": str(item["quality"]),
            "provenance": dict(item.get("provenance") or {}),
        }
        for item in opening_cost_map
        if int(item.get("nm_id") or 0) > 0
    }
    quantities: defaultdict[str, dict[int, dict[str, Any]]] = defaultdict(dict)
    for row in daily_quantity_rows:
        day = str(row.get("as_of_date") or "")[:10]
        nm_id = int(row.get("nm_id") or 0)
        quantity = _decimal(row.get("physical_quantity") if row.get("physical_quantity") is not None else row.get("stock_qty"))
        if "2026-07-01" <= day < cutover_date and nm_id > 0 and quantity >= ZERO:
            quantities[day][nm_id] = {
                "quantity": quantity,
                "provenance": dict(row.get("quantity_provenance") or {}),
            }
    downstream_rows = [dict(row) for row in downstream_rows]
    downstream_components = _supply_downstream_component_index(downstream_rows)
    inbounds: defaultdict[str, defaultdict[int, list[tuple[Decimal, Decimal, str]]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for row in downstream_rows:
        day = str(row.get("accepted_date") or row.get("supply_date") or "")[:10]
        nm_id = int(row.get("nm_id") or 0)
        quantity = _decimal(row.get("quantity") or row.get("accepted_qty"))
        seed = seeds.get(nm_id)
        component = downstream_components.get((str(row.get("wb_supply_id") or ""), nm_id))
        cost = (
            _decimal(seed.get("ff_wac"))
            + component["pre_acceptance_addon"]
            + component["acceptance_addon"]
            if seed is not None and component is not None
            else ZERO
        )
        if "2026-07-01" <= day < cutover_date and nm_id > 0 and quantity > ZERO and cost > ZERO:
            inbounds[day][nm_id].append((quantity, cost, str(row.get("wb_supply_id") or "")))
    last_qty: defaultdict[int, Decimal] = defaultdict(Decimal)
    last_wac = {nm_id: dict(seed) for nm_id, seed in seeds.items()}
    result: list[dict[str, Any]] = []
    for day in sorted(quantities):
        for nm_id, quantity_row in sorted(quantities[day].items()):
            quantity = _decimal(quantity_row["quantity"])
            seed = last_wac.get(nm_id)
            if seed is None or _decimal(seed.get("wac")) <= ZERO:
                if quantity > ZERO:
                    raise WarehouseFunctionalError(f"historical WB quantity has no frozen cost for {day}:{nm_id}")
                # A later republished snapshot may legitimately declare a SKU
                # that did not exist at cutover and had zero stock on the
                # historical day. Preserve the exact-column identity and zero
                # capital, but mark the absent cost basis explicitly so Proxy
                # consumers do not mistake zero for a proven unit cost.
                provenance = {
                    "source": "persisted_historical_daily_quantity",
                    "quantity_evidence": dict(quantity_row.get("provenance") or {}),
                    "frozen_opening": {},
                    "previous_snapshot_quantity": _text(last_qty[nm_id]),
                    "inbound_quantity": "0",
                    "inbound_supply_ids": [],
                    "last_valid_wac_retained": False,
                    "zero_quantity_without_cost_basis": True,
                }
                last_qty[nm_id] = ZERO
                item = {
                    "as_of_date": day,
                    "nm_id": nm_id,
                    "quantity": "0",
                    "wac_rub": "0",
                    "capital_rub": "0",
                    "quality": "zero_quantity_without_cost_basis",
                    "provenance": provenance,
                }
                item["fingerprint"] = "sha256:" + _hash(item)
                result.append(item)
                continue
            previous_wac = _decimal(seed["wac"])
            previous_qty = last_qty[nm_id]
            inbound_rows = inbounds[day].get(nm_id, [])
            inbound_qty = sum((item[0] for item in inbound_rows), ZERO)
            inbound_capital = sum((item[0] * item[1] for item in inbound_rows), ZERO)
            if inbound_qty > ZERO:
                basis_qty = previous_qty if previous_qty > ZERO else max(quantity - inbound_qty, ZERO)
                basis_capital = basis_qty * previous_wac
                _, _, rolled = moving_weighted_average(
                    quantity=basis_qty,
                    capital=basis_capital,
                    inbound_quantity=inbound_qty,
                    inbound_capital=inbound_capital,
                )
                wac = rolled or previous_wac
                quality = "periodic_snapshot_wac"
            else:
                wac = previous_wac
                quality = str(seed["quality"])
            provenance = {
                "source": "persisted_historical_daily_quantity",
                "quantity_evidence": dict(quantity_row.get("provenance") or {}),
                "frozen_opening": seed.get("provenance") or {},
                "previous_snapshot_quantity": _text(previous_qty),
                "inbound_quantity": _text(inbound_qty),
                "inbound_supply_ids": [item[2] for item in inbound_rows],
                "last_valid_wac_retained": quantity == ZERO,
            }
            last_qty[nm_id] = quantity
            last_wac[nm_id] = {"wac": wac, "quality": quality, "provenance": provenance}
            item = {
                "as_of_date": day,
                "nm_id": nm_id,
                "quantity": _text(quantity),
                "wac_rub": _text(wac),
                "capital_rub": _text(quantity * wac),
                "quality": quality,
                "provenance": provenance,
            }
            item["fingerprint"] = "sha256:" + _hash(item)
            result.append(item)
    return result


def _historical_projection_business_rows(
    rows: Iterable[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Return only the arithmetic identity used to prove a correction is non-rewriting."""

    return sorted(
        (
            {
                "as_of_date": str(item.get("as_of_date") or "")[:10],
                "nm_id": int(item.get("nm_id") or 0),
                "quantity": _text(_decimal(item.get("quantity"))),
                "wac_rub": _text(_decimal(item.get("wac_rub"))),
                "capital_rub": _text(_decimal(item.get("capital_rub"))),
            }
            for item in rows
        ),
        key=lambda item: (item["as_of_date"], item["nm_id"]),
    )


def _historical_snapshot_manifest(
    cells_by_date: Mapping[str, Mapping[int, Mapping[str, Any]]],
    *,
    business_dates: Iterable[str],
) -> list[dict[str, Any]]:
    """Pin only the selected exact columns consumed by the correction."""

    result: list[dict[str, Any]] = []
    for day in sorted({str(value or "")[:10] for value in business_dates}):
        cells = cells_by_date.get(day) or {}
        if not cells:
            continue
        provenance = dict(next(iter(cells.values())).get("provenance") or {})
        result.append(
            {
                "business_date": day,
                "bundle_version": str(provenance.get("bundle_version") or ""),
                "snapshot_as_of_date": str(
                    provenance.get("snapshot_as_of_date") or ""
                ),
                "activated_at": str(provenance.get("snapshot_activated_at") or ""),
                "refreshed_at": str(provenance.get("snapshot_refreshed_at") or ""),
                "sku_count": len(cells),
                "exact_stock_total_sha256": str(
                    provenance.get("snapshot_exact_stock_total_sha256") or ""
                ),
            }
        )
    return result


def _historical_snapshot_manifest_digest(
    manifest: Iterable[Mapping[str, Any]],
) -> str:
    normalized = [
        [
            str(item.get("business_date") or ""),
            str(item.get("bundle_version") or ""),
            str(item.get("snapshot_as_of_date") or ""),
            str(item.get("activated_at") or ""),
            str(item.get("refreshed_at") or ""),
            int(item.get("sku_count") or 0),
            str(item.get("exact_stock_total_sha256") or ""),
        ]
        for item in manifest
    ]
    return "sha256:" + _hash(normalized)


def _historical_correction_manifest_from_rows(
    rows: Iterable[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Reconstruct the exact-column manifest bound into correction row provenance."""

    grouped: defaultdict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for item in rows:
        grouped[str(item.get("as_of_date") or "")[:10]].append(item)
    result: list[dict[str, Any]] = []
    for day, day_rows in sorted(grouped.items()):
        identities = {
            (
                str(evidence.get("bundle_version") or ""),
                str(evidence.get("snapshot_as_of_date") or ""),
                str(evidence.get("snapshot_activated_at") or ""),
                str(evidence.get("snapshot_refreshed_at") or ""),
                str(evidence.get("snapshot_exact_stock_total_sha256") or ""),
            )
            for item in day_rows
            for evidence in [
                dict(item.get("provenance") or {}).get("quantity_evidence") or {}
            ]
        }
        if len(identities) != 1:
            raise WarehouseFunctionalError(
                f"historical correction rows have mixed exact-column provenance: {day}"
            )
        bundle, as_of_date, activated_at, refreshed_at, evidence_digest = next(
            iter(identities)
        )
        if not bundle or not evidence_digest:
            raise WarehouseFunctionalError(
                f"historical correction rows have incomplete exact-column provenance: {day}"
            )
        result.append(
            {
                "business_date": day,
                "bundle_version": bundle,
                "snapshot_as_of_date": as_of_date,
                "activated_at": activated_at,
                "refreshed_at": refreshed_at,
                "sku_count": len(day_rows),
                "exact_stock_total_sha256": evidence_digest,
            }
        )
    return result


def _latest_exact_stock_total_cells_by_date(
    rows: Iterable[Mapping[str, Any]],
) -> dict[str, dict[int, dict[str, Any]]]:
    """Return one coherent newest ready-snapshot column for each business date."""

    candidates_by_date: defaultdict[
        str, list[tuple[dict[int, dict[str, Any]], dict[str, Any]]]
    ] = defaultdict(list)
    ordered = sorted(
        (dict(item) for item in rows),
        key=lambda item: (
            str(item.get("activated_at") or ""),
            str(item.get("refreshed_at") or ""),
            str(item.get("as_of_date") or ""),
            str(item.get("bundle_version") or ""),
        ),
    )
    for raw_snapshot in ordered:
        plan_json = str(raw_snapshot.get("plan_json") or "")
        plan = _loads(plan_json, {})
        if not isinstance(plan, Mapping):
            continue
        dates = [str(value or "") for value in plan.get("date_columns") or []]
        data_sheet = next(
            (
                item
                for item in plan.get("sheets") or []
                if isinstance(item, Mapping)
                and str(item.get("sheet_name") or "") == "DATA_VITRINA"
            ),
            None,
        )
        if not dates or not isinstance(data_sheet, Mapping):
            continue
        declared_nm_ids: set[int] = set()
        stock_rows: dict[int, list[Any]] = {}
        duplicate_nm_ids: set[int] = set()
        for row in data_sheet.get("rows") or []:
            if not isinstance(row, list) or len(row) < 2:
                continue
            row_id = str(row[1] or "")
            if row_id.startswith("SKU:") and "|" in row_id:
                try:
                    declared_nm_id = int(row_id[len("SKU:") :].split("|", 1)[0])
                except ValueError:
                    declared_nm_id = 0
                if declared_nm_id > 0:
                    declared_nm_ids.add(declared_nm_id)
            if not row_id.startswith("SKU:") or not row_id.endswith("|stock_total"):
                continue
            try:
                nm_id = int(row_id[len("SKU:") : -len("|stock_total")])
            except ValueError:
                continue
            if nm_id <= 0:
                continue
            if nm_id in stock_rows:
                duplicate_nm_ids.add(nm_id)
            stock_rows[nm_id] = row
        for index, day in enumerate(dates):
            if day < "2026-07-01":
                continue
            cells: dict[int, dict[str, Any]] = {}
            base_provenance = {
                "source": "persisted_ready_snapshot_exact_column",
                "metric_key": "stock_total",
                "column_date": day,
                "snapshot_as_of_date": str(raw_snapshot.get("as_of_date") or ""),
                "snapshot_activated_at": str(raw_snapshot.get("activated_at") or ""),
                "snapshot_refreshed_at": str(raw_snapshot.get("refreshed_at") or ""),
                "bundle_version": str(raw_snapshot.get("bundle_version") or ""),
            }
            for nm_id in sorted(declared_nm_ids):
                row = stock_rows.get(nm_id)
                quantity = (
                    None
                    if row is None
                    or nm_id in duplicate_nm_ids
                    or len(row) <= 2 + index
                    else _optional_decimal(row[2 + index])
                )
                cells[nm_id] = {
                    "quantity": quantity,
                    "provenance": {},
                }
            base_provenance["snapshot_exact_stock_total_sha256"] = "sha256:" + _hash(
                [
                    [
                        nm_id,
                        None
                        if cell.get("quantity") is None
                        else _text(_decimal(cell.get("quantity"))),
                    ]
                    for nm_id, cell in sorted(cells.items())
                ]
            )
            for cell in cells.values():
                cell["provenance"] = dict(base_provenance)
            candidates_by_date[day].append((cells, base_provenance))

    selected: dict[str, dict[int, dict[str, Any]]] = {}
    for day, candidates in candidates_by_date.items():
        # A later publication cannot silently shrink a historical day's SKU
        # universe.  The complete identity set is the union declared by every
        # persisted candidate carrying that exact business date.
        expected_nm_ids = set().union(*(set(cells) for cells, _ in candidates))
        chosen: dict[int, dict[str, Any]] | None = None
        diagnostic: dict[int, dict[str, Any]] = {}
        for cells, base_provenance in candidates:
            expanded = {
                nm_id: (
                    cells[nm_id]
                    if nm_id in cells
                    else {
                        "quantity": None,
                        "provenance": {
                            **base_provenance,
                            "missing_declared_sku_scope": True,
                        },
                    }
                )
                for nm_id in sorted(expected_nm_ids)
            }
            coherent = bool(expanded) and set(cells) == expected_nm_ids and all(
                cell.get("quantity") is not None
                and _decimal(cell.get("quantity")) >= ZERO
                for cell in expanded.values()
            )
            if coherent:
                # Candidates are oldest to newest. Only a later column with the
                # same complete historical SKU universe may replace an older
                # coherent source.
                chosen = expanded
            elif chosen is None:
                # Retain an expanded invalid candidate only for exact fail-closed
                # date/SKU diagnostics when no coherent source exists at all.
                diagnostic = expanded
        selected[day] = chosen if chosen is not None else diagnostic
    return selected


def _missing_pre_cutover_historical_dates(
    frozen_rows: Iterable[Mapping[str, Any]],
    *,
    cutover_date: str,
) -> list[str]:
    """Return whole business dates absent from the immutable pre-cutover calendar."""

    normalized_cutover_date = str(cutover_date or "")[:10]
    if not normalized_cutover_date:
        return []
    last_pre_cutover = (
        date.fromisoformat(normalized_cutover_date) - timedelta(days=1)
    ).isoformat()
    expected_dates = set(_date_range("2026-07-01", last_pre_cutover))
    frozen_dates = {
        str(item.get("as_of_date") or "")[:10]
        for item in frozen_rows
        if str(item.get("as_of_date") or "")[:10]
    }
    return sorted(expected_dates - frozen_dates)


def _build_versioned_historical_correction(
    *,
    cutover: Mapping[str, Any],
    opening_cost_map: Iterable[Mapping[str, Any]],
    frozen_rows: Iterable[Mapping[str, Any]],
    correction_quantity_rows: Iterable[Mapping[str, Any]],
    downstream_rows: Iterable[Mapping[str, Any]],
    ready_snapshot_rows: Iterable[Mapping[str, Any]],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Build an append-only correction for absent dates without rewriting frozen rows."""

    cutover_date = _business_date_value(cutover.get("cutover_at"))
    if not cutover_date:
        raise WarehouseFunctionalError("historical correction has no cutover date")
    frozen = _canonical_daily_projection_rows(frozen_rows)
    missing_dates = _missing_pre_cutover_historical_dates(
        frozen,
        cutover_date=cutover_date,
    )
    frozen_dates = {str(item["as_of_date"]) for item in frozen}
    snapshot_rows = [dict(item) for item in ready_snapshot_rows]
    snapshot_manifest: list[dict[str, Any]] = []
    snapshot_manifest_digest = _historical_snapshot_manifest_digest(snapshot_manifest)
    base = {
        "required": bool(missing_dates),
        "correction_id": None,
        "missing_dates": missing_dates,
        "row_count": 0,
        "row_fingerprints": [],
        "ready_snapshot_manifest": snapshot_manifest,
        "ready_snapshot_manifest_digest": snapshot_manifest_digest,
        "supersedes_cutover_id": str(cutover.get("cutover_id") or FUNCTIONAL_CUTOVER_ID),
        "supersedes_plan_fingerprint": str(cutover.get("plan_fingerprint") or ""),
        "method": "append_missing_dates_from_exact_persisted_snapshot_columns_v1",
    }
    if not missing_dates:
        return base, []
    if not snapshot_rows:
        raise WarehouseFunctionalError(
            "missing pre-cutover dates have no persisted exact-column snapshot evidence"
        )
    exact_cells_by_date = _latest_exact_stock_total_cells_by_date(snapshot_rows)
    incomplete_cells = sorted(
        (day, nm_id)
        for day in missing_dates
        for nm_id, cell in exact_cells_by_date.get(day, {}).items()
        if cell.get("quantity") is None or _decimal(cell.get("quantity")) < ZERO
    )
    absent_exact_dates = sorted(
        day for day in missing_dates if not exact_cells_by_date.get(day)
    )
    if absent_exact_dates or incomplete_cells:
        detail = [f"date:{day}" for day in absent_exact_dates]
        detail.extend(f"{day}:{nm_id}" for day, nm_id in incomplete_cells)
        raise WarehouseFunctionalError(
            "historical correction has incomplete exact stock_total evidence: "
            + ",".join(detail)
        )
    snapshot_manifest = _historical_snapshot_manifest(
        exact_cells_by_date,
        business_dates=missing_dates,
    )
    snapshot_manifest_digest = _historical_snapshot_manifest_digest(snapshot_manifest)
    base["ready_snapshot_manifest"] = snapshot_manifest
    base["ready_snapshot_manifest_digest"] = snapshot_manifest_digest
    correction_quantities = [dict(item) for item in correction_quantity_rows]
    supplied_missing_quantities = {
        (str(item.get("as_of_date") or "")[:10], int(item.get("nm_id") or 0)): _text(
            _decimal(item.get("physical_quantity"))
        )
        for item in correction_quantities
        if str(item.get("as_of_date") or "")[:10] in missing_dates
        and int(item.get("nm_id") or 0) > 0
    }
    exact_missing_quantities = {
        (day, nm_id): _text(_decimal(cell.get("quantity")))
        for day in missing_dates
        for nm_id, cell in exact_cells_by_date[day].items()
    }
    if supplied_missing_quantities != exact_missing_quantities:
        raise WarehouseFunctionalError(
            "historical correction quantity view differs from pinned exact stock_total columns"
        )
    replay_quantities = [
        {
            "as_of_date": str(item["as_of_date"]),
            "nm_id": int(item["nm_id"]),
            "physical_quantity": str(item["quantity"]),
            "quantity_provenance": {
                "source": "immutable_frozen_projection_overlap",
                "fingerprint": str(item.get("fingerprint") or ""),
            },
        }
        for item in frozen
    ]
    replay_quantities.extend(
        {
            "as_of_date": day,
            "nm_id": nm_id,
            "physical_quantity": _text(_decimal(cell.get("quantity"))),
            "quantity_provenance": dict(cell.get("provenance") or {}),
        }
        for day in missing_dates
        for nm_id, cell in sorted(exact_cells_by_date[day].items())
    )
    candidate = build_historical_wb_cost_projection(
        opening_cost_map=opening_cost_map,
        daily_quantity_rows=replay_quantities,
        downstream_rows=downstream_rows,
        cutover_date=cutover_date,
    )
    candidate_on_frozen_dates = [
        item for item in candidate if str(item.get("as_of_date") or "")[:10] in frozen_dates
    ]
    if _historical_projection_business_rows(candidate_on_frozen_dates) != (
        _historical_projection_business_rows(frozen)
    ):
        raise WarehouseFunctionalError(
            "historical correction evidence differs from existing frozen business values"
        )
    candidate_missing = [
        item for item in candidate if str(item.get("as_of_date") or "")[:10] in missing_dates
    ]
    candidate_nm_ids_by_date: defaultdict[str, set[int]] = defaultdict(set)
    for item in candidate_missing:
        candidate_nm_ids_by_date[str(item.get("as_of_date") or "")[:10]].add(
            int(item.get("nm_id") or 0)
        )
    identity_mismatches = []
    for day in missing_dates:
        expected_nm_ids = set(exact_cells_by_date[day])
        actual_nm_ids = candidate_nm_ids_by_date.get(day, set())
        if actual_nm_ids != expected_nm_ids:
            identity_mismatches.append(
                {
                    "date": day,
                    "missing_nm_ids": sorted(expected_nm_ids - actual_nm_ids),
                    "unexpected_nm_ids": sorted(actual_nm_ids - expected_nm_ids),
                }
            )
    if identity_mismatches:
        raise WarehouseFunctionalError(
            "historical correction exact stock_total SKU coverage mismatch: "
            + _json(identity_mismatches)
        )
    covered_dates = {str(item.get("as_of_date") or "")[:10] for item in candidate_missing}
    if covered_dates != set(missing_dates):
        absent = sorted(set(missing_dates) - covered_dates)
        raise WarehouseFunctionalError(
            "historical correction has no exact evidence for missing business dates: "
            + ",".join(absent)
        )
    correction_id = "whcorr_" + _hash(
        {
            "cutover_id": base["supersedes_cutover_id"],
            "supersedes": base["supersedes_plan_fingerprint"],
            "missing_dates": missing_dates,
            "snapshot_manifest_digest": snapshot_manifest_digest,
            "business_rows": _historical_projection_business_rows(candidate_missing),
        }
    )[:24]
    corrected_rows: list[dict[str, Any]] = []
    for item in candidate_missing:
        original_provenance = dict(item.get("provenance") or {})
        corrected_rows.append(
            _daily_wb_cost_row(
                day=str(item["as_of_date"]),
                nm_id=int(item["nm_id"]),
                quantity=_decimal(item["quantity"]),
                wac=_decimal(item["wac_rub"]),
                quality=str(item["quality"]),
                provenance={
                    **original_provenance,
                    "versioned_historical_correction": {
                        "correction_id": correction_id,
                        "method": base["method"],
                        "supersedes_cutover_id": base["supersedes_cutover_id"],
                        "supersedes_plan_fingerprint": base[
                            "supersedes_plan_fingerprint"
                        ],
                        "ready_snapshot_manifest_digest": snapshot_manifest_digest,
                        "original_projection_fingerprint": str(item.get("fingerprint") or ""),
                    },
                },
            )
        )
    result = {
        **base,
        "correction_id": correction_id,
        "row_count": len(corrected_rows),
        "row_fingerprints": [str(item["fingerprint"]) for item in corrected_rows],
    }
    return result, corrected_rows


def _validate_historical_correction_plan(
    correction: Mapping[str, Any],
    *,
    rows: Iterable[Mapping[str, Any]],
    cutover: Mapping[str, Any],
) -> None:
    normalized_rows = _canonical_daily_projection_rows(rows)
    fingerprints = [str(item["fingerprint"]) for item in normalized_rows]
    dates = sorted({str(item["as_of_date"]) for item in normalized_rows})
    if not str(correction.get("correction_id") or "").startswith("whcorr_"):
        raise WarehouseFunctionalError("historical correction id is invalid")
    if int(correction.get("row_count") or 0) != len(normalized_rows):
        raise WarehouseFunctionalError("historical correction row count mismatch")
    if list(correction.get("row_fingerprints") or []) != fingerprints:
        raise WarehouseFunctionalError("historical correction row fingerprint mismatch")
    if list(correction.get("missing_dates") or []) != dates:
        raise WarehouseFunctionalError("historical correction date identity mismatch")
    manifest = list(correction.get("ready_snapshot_manifest") or [])
    if not manifest or _historical_snapshot_manifest_digest(manifest) != str(
        correction.get("ready_snapshot_manifest_digest") or ""
    ):
        raise WarehouseFunctionalError("historical correction source manifest mismatch")
    if manifest != _historical_correction_manifest_from_rows(normalized_rows):
        raise WarehouseFunctionalError(
            "historical correction source manifest differs from row provenance"
        )
    if str(correction.get("supersedes_cutover_id") or "") != str(
        cutover.get("cutover_id") or ""
    ) or str(correction.get("supersedes_plan_fingerprint") or "") != str(
        cutover.get("plan_fingerprint") or ""
    ):
        raise WarehouseFunctionalError("historical correction supersedes identity mismatch")
    for item in normalized_rows:
        provenance = dict(item.get("provenance") or {}).get(
            "versioned_historical_correction"
        )
        if not isinstance(provenance, Mapping) or str(
            provenance.get("correction_id") or ""
        ) != str(correction["correction_id"]):
            raise WarehouseFunctionalError("historical correction provenance mismatch")
        if str(provenance.get("supersedes_cutover_id") or "") != str(
            correction.get("supersedes_cutover_id") or ""
        ) or str(provenance.get("supersedes_plan_fingerprint") or "") != str(
            correction.get("supersedes_plan_fingerprint") or ""
        ):
            raise WarehouseFunctionalError("historical correction row supersedes mismatch")
        if str(provenance.get("ready_snapshot_manifest_digest") or "") != str(
            correction.get("ready_snapshot_manifest_digest") or ""
        ):
            raise WarehouseFunctionalError(
                "historical correction row source manifest digest mismatch"
            )


def _validate_historical_correction_matches_derived(
    *,
    planned_correction: Mapping[str, Any],
    planned_rows: Iterable[Mapping[str, Any]],
    expected_correction: Mapping[str, Any],
    expected_rows: Iterable[Mapping[str, Any]],
) -> None:
    """Require a reviewed correction to equal the current deterministic derivation."""

    if _clone(planned_correction) != _clone(expected_correction):
        raise WarehouseFunctionalError(
            "historical correction plan differs from current persisted evidence"
        )
    if _canonical_daily_projection_rows(planned_rows) != (
        _canonical_daily_projection_rows(expected_rows)
    ):
        raise WarehouseFunctionalError(
            "historical correction rows differ from current persisted evidence"
        )


def replay_ff_cost_pools(*, opening_pools, operations, lines, supplier_flow_costs, cost_map,
                         boundary, expected_quantities, verified_dispatches=()):
    """Pure native Decimal fold, shared by current and dated cost consumers.

    Callers supply the immutable opening, actual operation prefix and exact
    supplier operands. No runtime, current physical detail or schema fallback.
    """
    from copy import deepcopy
    ff_pools = deepcopy(opening_pools)
    ff_outbound_wac_by_supply_nm = {}
    addressed = {(v['operation_id'], v['nm_id']): v for v in verified_dispatches}
    if len(addressed) != len(verified_dispatches):
        raise WarehouseFunctionalError("duplicate verified FBO dispatch line")
    separate_basis = set()
    valued_supplies = set()
    ff_lines_by_operation: defaultdict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for row in lines:
        ff_lines_by_operation[str(row.get("operation_id") or "")].append(row)
    for operation in _ff_operations_for_replay(
        operations,
        boundary=boundary,
    ):
        if str(operation.get("created_at") or "") <= boundary:
            continue
        operation_id = str(operation.get("operation_id") or "")
        source_type = str(operation.get("source_type") or "")
        source_object_id = str(operation.get("source_object_id") or "")
        for raw_line in ff_lines_by_operation.get(operation_id, []):
            nm_id = int(raw_line.get("nm_id") or 0)
            delta = _decimal(raw_line.get("quantity_delta"))
            cost_adjustment = _ff_ledger_line_cost_adjustment(raw_line)
            if nm_id <= 0 or (delta == ZERO and cost_adjustment is None):
                continue
            exact_cost = (
                _ff_ledger_line_cost_snapshot(raw_line)
                if delta != ZERO
                else None
            )
            dispatch = addressed.pop((operation_id, nm_id), None)
            dispatch_details = {}
            if dispatch is not None:
                snapshot = _loads(raw_line.get('raw_json'), {}).get('cost_snapshot')
                if (not exact_cost or delta >= ZERO or delta != dispatch['quantity_delta']
                        or source_type != 'wb_supply' or source_object_id != dispatch['supply_id']
                        or snapshot != dispatch['accounting'] or 'raw' in raw_line
                        or (source_object_id, nm_id) in ff_outbound_wac_by_supply_nm):
                    raise WarehouseFunctionalError("verified FBO dispatch changed before replay")
                separate_basis.add(nm_id)
                valued_supplies.add((source_object_id, nm_id))
            elif nm_id in separate_basis and delta != ZERO and exact_cost is None:
                raise WarehouseFunctionalError("addressed FF movement requires its own frozen cost")
            pool = ff_pools.setdefault(
                nm_id,
                {"quantity": ZERO, "capital": ZERO, "operations": [], "opening_version_id": ""},
            )
            current_qty = _decimal(pool["quantity"])
            current_capital = _decimal(pool["capital"])
            current_wac = current_capital / current_qty if current_qty > ZERO else None
            if cost_adjustment is not None:
                capital_delta = cost_adjustment["capital_delta_rub"]
                adjusted_capital, inbound_wac = _ff_cost_adjusted_state(
                    current_quantity=current_qty,
                    current_capital=current_capital,
                    adjustment=cost_adjustment,
                    operation_id=operation_id,
                    nm_id=nm_id,
                )
                pool["capital"] = adjusted_capital
                inbound_provenance = {
                    "quality": "audited_ff_cost_only_allocation",
                    "source": "append_only_ff_overhead_allocation",
                    **dict(cost_adjustment["provenance"]),
                }
                pool["operations"].append(
                    {
                        "operation_id": operation_id,
                        "created_at": operation.get("created_at"),
                        "business_effective_date": operation.get("business_effective_date"),
                        "source_type": source_type,
                        "source_object_id": source_object_id,
                        "quantity_delta": "0",
                        "capital_delta_rub": _text(capital_delta),
                        "unit_cost_rub": _text(inbound_wac),
                        "source": inbound_provenance,
                    }
                )
                continue
            if delta > ZERO:
                if exact_cost is not None:
                    inbound_wac = exact_cost["unit_cost_rub"]
                    inbound_provenance = {
                        "quality": exact_cost["quality"],
                        "source": "frozen_ff_ledger_cost_snapshot",
                        **dict(exact_cost["provenance"]),
                    }
                elif source_type == "supplier_shipment":
                    flow = supplier_flow_costs.get((source_object_id, nm_id))
                    if flow is None:
                        raise WarehouseFunctionalError(
                            f"FF supplier receipt {operation_id}:{nm_id} has no exact supplier-flow capital"
                        )
                    flow_qty, flow_capital, _quality, flow_provenance = flow
                    inbound_wac = flow_capital / flow_qty
                    inbound_provenance = flow_provenance
                else:
                    if current_wac is None:
                        seed = cost_map.get(nm_id)
                        if seed is None:
                            raise WarehouseFunctionalError(
                                f"positive FF adjustment {operation_id}:{nm_id} has no prior or source cost"
                            )
                        current_wac = seed.ff_unit_cost
                    inbound_wac = current_wac
                    inbound_provenance = {
                        "quality": "current_wac_adjustment",
                        "reason": "non_supplier_positive_FF_ledger_operation",
                    }
                pool["quantity"] = current_qty + delta
                if exact_cost is not None:
                    with localcontext() as exact_context:
                        exact_context.prec = 160
                        pool["capital"] = current_capital + exact_cost["capital_delta_rub"]
                else:
                    pool["capital"] = current_capital + delta * inbound_wac
            else:
                if current_wac is None:
                    raise WarehouseFunctionalError(
                        f"FF outbound {operation_id}:{nm_id} has no positive cost pool"
                    )
                outbound = abs(delta)
                if outbound > current_qty:
                    raise WarehouseFunctionalError(
                        f"canonical FF replay would be negative for nmId {nm_id} at {operation_id}"
                    )
                if exact_cost is None or dispatch is not None:
                    # The legacy fold never received every facility overhead.
                    # Consume its own capital only. The real stock comes from
                    # facility balances, and WB keeps the exact book debit.
                    (
                        remaining_qty,
                        remaining_capital,
                        outbound_wac,
                    ) = proportional_ff_outbound(
                        quantity=current_qty,
                        capital=current_capital,
                        outbound_quantity=outbound,
                    )
                    if dispatch is not None:
                        outbound_wac = exact_cost["unit_cost_rub"]
                        dispatch_details = {
                            "capital_delta_rub": dispatch["accounting"]["capital_delta_rub"],
                            "physical_capital_delta_rub": dispatch["physical"]["capital_delta_rub"],
                            "dispatch_fingerprint": dispatch["document_fingerprint"],
                        }
                else:
                    outbound_wac = exact_cost["unit_cost_rub"]
                    remaining_qty = current_qty - outbound
                    # The immutable amount is authoritative. Re-multiplying
                    # its rounded display ratio can strand a fractional tail
                    # on full depletion or lose it on a later replay.
                    with localcontext() as exact_context:
                        exact_context.prec = 160
                        remaining_capital = current_capital + exact_cost["capital_delta_rub"]
                if remaining_capital < ZERO or (
                    remaining_qty > ZERO and remaining_capital <= ZERO
                ) or (
                    remaining_qty == ZERO and remaining_capital != ZERO
                ):
                    raise WarehouseFunctionalError(
                        f"FF outbound {operation_id}:{nm_id} would make capital non-positive"
                    )
                pool["quantity"] = remaining_qty
                pool["capital"] = remaining_capital
                inbound_wac = outbound_wac
                inbound_provenance = (
                    {
                        "quality": exact_cost["quality"],
                        "source": "frozen_ff_ledger_cost_snapshot",
                        **dict(exact_cost["provenance"]),
                    }
                    if exact_cost is not None
                    else {"quality": "proportional_wac_outbound"}
                )
                if source_type in {"wb_supply", "wb_supply_targeted_reconciliation"} and source_object_id:
                    if dispatch is None and (source_object_id, nm_id) in valued_supplies:
                        raise WarehouseFunctionalError("duplicate verified FBO supply debit")
                    ff_outbound_wac_by_supply_nm[(source_object_id, nm_id)] = outbound_wac
            pool["operations"].append(
                {
                    "operation_id": operation_id,
                    "created_at": operation.get("created_at"),
                    "source_type": source_type,
                    "source_object_id": source_object_id,
                    "quantity_delta": _text(delta),
                    "unit_cost_rub": _text(inbound_wac),
                    **dispatch_details,
                    **({"capital_delta_rub": format(exact_cost["capital_delta_rub"], "f")}
                       if exact_cost is not None and exact_cost["provenance"].get("contract") == "current_fbo_supply_close_v1" else {}),
                    "source": inbound_provenance,
                }
            )
    if addressed:
        raise WarehouseFunctionalError("verified FBO dispatch absent from replay")
    for nm_id, expected_quantity in expected_quantities.items():
        actual_quantity = _decimal((ff_pools.get(nm_id) or {}).get("quantity"))
        if expected_quantity < ZERO or actual_quantity != expected_quantity:
            raise WarehouseFunctionalError(
                f"canonical FF replay mismatch for nmId {nm_id}: {actual_quantity} != {expected_quantity}"
            )
    return ff_pools, ff_outbound_wac_by_supply_nm


class WarehouseFunctionalBlock:
    def __init__(
        self,
        *,
        runtime: RegistryUploadDbBackedRuntime,
        stocks_block: StocksBlock | None = None,
        timestamp_factory: Callable[[], str] | None = None,
        now_factory: Callable[[], datetime] | None = None,
    ) -> None:
        self.runtime = runtime
        self.runtime.runtime_dir.mkdir(parents=True, exist_ok=True)
        self.timestamp_factory = timestamp_factory or _now
        self.now_factory = now_factory or (lambda: datetime.now(timezone.utc))
        self.opening = WarehouseStocksBlock(
            runtime=runtime,
            stocks_block=stocks_block,
            timestamp_factory=self.timestamp_factory,
            now_factory=self.now_factory,
        )
        self.canonical_cost = CanonicalCostEngine(
            runtime=runtime,
            timestamp_factory=self.timestamp_factory,
        )
        self.calculation_parameters = CalculationParametersBlock(runtime=runtime)
        with _connect(self.runtime.db_path) as conn:
            ensure_warehouse_functional_schema(conn)
            conn.commit()

    def build_cutover_plan(self) -> dict[str, Any]:
        existing = self.readback()
        if existing.get("status") == "ready":
            return {
                "status": "already_applied",
                "idempotent": True,
                "cutover": existing["cutover"],
                "plan_fingerprint": existing["cutover"]["plan_fingerprint"],
            }
        return self._build_plan(kind="functional_cutover")

    def build_sync_plan(self, *, use_external_api: bool = True, before_capture=None) -> dict[str, Any]:
        if not use_external_api:
            raise WarehouseFunctionalError("bounded WB sync requires a fresh official snapshot")
        if self.readback().get("status") != "ready":
            raise WarehouseFunctionalError("functional cutover must be applied before hourly sync")
        return self._build_plan(kind="hourly_wb_sync", before_capture=before_capture)

    def build_emergency_rebuild_plan(self) -> dict[str, Any]:
        """Rebuild from persisted sources only; never call an external API."""

        if self.readback().get("status") != "ready":
            raise WarehouseFunctionalError("functional cutover must be applied before emergency rebuild")
        return self._build_plan(kind="emergency_rebuild", wb_payload=self._last_good_wb_payload())

    def wb_warehouse_exclusion_options(
        self,
        *,
        excluded_warehouse_ids: Iterable[int] = (),
    ) -> dict[str, Any]:
        """Read compact warehouse options from the active immutable WB snapshot.

        This method is deliberately local-only: opening the warehouse page must
        never trigger an official WB fetch or publish a new functional version.
        """

        selected = sorted(
            {
                int(warehouse_id)
                for warehouse_id in excluded_warehouse_ids
                if int(warehouse_id) >= 0
            }
        )
        with _connect_readonly(self.runtime.db_path) as conn:
            active_version_id = self._active_version_id(connection=conn)
            row = conn.execute(
                """SELECT *
                   FROM sheet_vitrina_v1_warehouse_wb_option_read_models
                   WHERE version_id=?""",
                (active_version_id,),
            ).fetchone()
        if row is None:
            raise WarehouseFunctionalError(
                "active warehouse version has no compact WB option read model; "
                "run the canonical warehouse functional publication"
            )
        payload = dict(_loads(row["payload_json"], {}))
        options = [dict(item) for item in payload.get("options") or []]
        selected_set = set(selected)
        seen_ids: set[int] = set()
        for option in options:
            warehouse_id = int(option.get("warehouse_id") or 0)
            seen_ids.add(warehouse_id)
            option["selected"] = warehouse_id in selected_set
        missing_selected = sorted(selected_set - seen_ids)
        for warehouse_id in missing_selected:
            service_group = warehouse_id == 0
            options.append(
                {
                    "warehouse_id": warehouse_id,
                    "warehouse_name": (
                        "Остальные — служебная группа WB"
                        if service_group
                        else f"warehouseId {warehouse_id}"
                    ),
                    "stock_quantity": 0.0,
                    "in_way_to_client": 0.0,
                    "in_way_from_client": 0.0,
                    "total_contour": 0.0,
                    "temporarily_missing": True,
                    "selected": True,
                    "destination_eligible": not service_group,
                    "service_group": service_group,
                    "message": (
                        "Агрегированные остатки, которые WB не привязал к конкретному складу"
                        if service_group
                        else "Склад временно отсутствует в текущем снимке"
                    ),
                }
            )
        options.sort(
            key=lambda item: (
                -float(item.get("stock_quantity") or 0.0),
                str(item.get("warehouse_name") or "").casefold(),
                int(item.get("warehouse_id") or 0),
            )
        )
        return {
            **payload,
            "contract_version": 2,
            "active_version_id": active_version_id,
            "read_model_etag": str(row["etag"]),
            "excluded_wb_warehouse_ids": selected,
            "temporarily_missing_selected_ids": missing_selected,
            "options": options,
        }

    def build_targeted_recovery_plan(
        self,
        *,
        affected_nm_ids: Iterable[int],
        stable_source_ids: Iterable[str],
        targeted_recalc_requests: Iterable[Mapping[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Reconcile bounded local mutations against the immutable last-good WB snapshot."""

        if self.readback().get("status") != "ready":
            raise WarehouseFunctionalError(
                "functional cutover must be applied before targeted recovery"
            )
        nm_ids = sorted(
            {int(value) for value in affected_nm_ids if int(value) > 0}
        )
        if not nm_ids:
            raise WarehouseFunctionalError(
                "targeted recovery requires affected SKU identities"
            )
        plan = self._build_plan(
            kind="targeted_recovery",
            wb_payload=self._last_good_wb_payload(),
        )
        expected_requests = (
            [
                _targeted_recalc_request_identity(item)
                for item in targeted_recalc_requests
            ]
            if targeted_recalc_requests is not None
            else None
        )
        if expected_requests is not None:
            expected_by_queue = {
                str(item["queue_id"]): item for item in expected_requests
            }
            if len(expected_by_queue) != len(expected_requests):
                raise WarehouseFunctionalError(
                    "targeted recovery has duplicate exact queue identities"
                )
            captured_requests = [
                _targeted_recalc_request_identity(item)
                for item in plan.get("targeted_recalc_requests") or []
            ]
            captured_by_queue = {
                str(item["queue_id"]): item for item in captured_requests
            }
            if any(
                captured_by_queue.get(queue_id) != expected
                for queue_id, expected in expected_by_queue.items()
            ):
                raise WarehouseFunctionalError(
                    "targeted recalculation request drifted during exact planning"
                )
            selected_requests = [
                captured_by_queue[queue_id]
                for queue_id in sorted(expected_by_queue)
            ]
            selected_nm_ids = {
                int(value)
                for item in selected_requests
                for value in item["affected_nm_ids"]
            }
            if not selected_requests or selected_nm_ids != set(nm_ids):
                raise WarehouseFunctionalError(
                    "exact targeted queue SKU closure does not match affected SKU scope"
                )
            stable_sources = {
                str(value).strip()
                for value in stable_source_ids
                if str(value).strip()
            }
            if any(
                str(item["stable_source_id"]) not in stable_sources
                for item in selected_requests
            ):
                raise WarehouseFunctionalError(
                    "exact targeted queue source is outside the approved source scope"
                )
            excluded_overlap = [
                item
                for item in captured_requests
                if str(item["queue_id"]) not in expected_by_queue
                and set(item["affected_nm_ids"]) & set(nm_ids)
            ]
            if excluded_overlap:
                raise WarehouseFunctionalError(
                    "another pending recalculation overlaps the exact target SKU scope: "
                    + ",".join(
                        str(item["queue_id"]) for item in excluded_overlap[:20]
                    )
                )
            plan["targeted_recalc_requests"] = selected_requests
        unrelated = [
            dict(item)
            for item in (plan.get("diff") or {}).get("lines") or []
            if int(item.get("nm_id") or 0) not in set(nm_ids)
        ]
        if unrelated:
            raise WarehouseFunctionalError(
                "targeted recovery would change non-target warehouse rows: "
                + ",".join(
                    f"{item.get('warehouse_key')}:{item.get('nm_id')}"
                    for item in unrelated[:20]
                )
            )
        plan["target_scope"] = {
            "affected_nm_ids": nm_ids,
            "stable_source_ids": sorted(
                {
                    str(value).strip()
                    for value in stable_source_ids
                    if str(value).strip()
                }
            ),
            "non_target_changed_line_count": 0,
            "wb_snapshot_source": "last_good_immutable",
            "finance_raw_rows_read": 0,
            "copy_bytes": 0,
            "full_database_copy": False,
            "complexity": "O(operational warehouse sources + affected publication)",
        }
        if expected_requests is not None:
            plan["target_scope"]["targeted_recalc_queue_ids"] = [
                str(item["queue_id"])
                for item in plan["targeted_recalc_requests"]
            ]
            plan["target_scope"]["excluded_pending_queue_count"] = (
                len(captured_requests) - len(expected_requests)
            )
        plan["plan_fingerprint"] = _fingerprint(plan)
        return plan

    def _build_plan(
        self,
        *,
        kind: str,
        wb_payload: Mapping[str, Any] | None = None,
        before_capture=None,
    ) -> dict[str, Any]:
        if wb_payload is None:
            nomenclature = self.opening._opening_nomenclature_request()  # noqa: SLF001
            wb_payload = self.opening._fetch_wb_stock_snapshot(nomenclature)  # noqa: SLF001
        capture = self._capture_sources(
            captured_at=None,
            wb_payload=wb_payload,
            include_historical_correction=kind == "emergency_rebuild",
        )
        if before_capture is not None:
            before_capture(self.now_factory())
        captured_at = str(capture["captured_at"])
        ff_debit_coverage = (
            validate_cutover_ff_debit_coverage(capture) if kind == "functional_cutover" else None
        )
        base_active_version_id = self._active_version_id()
        previous = self._active_lines()
        if kind == "hourly_wb_sync":
            from packages.application.wb_initial_fbs_cost_sources import capture as capture_initial_fbs_cost
            capture["initial_fbs_cost_basis"] = capture_initial_fbs_cost(
                self.runtime, day=str(capture["wb_snapshot"]["snapshot_date"])[:10],
                fetched_at=str(capture["wb_snapshot"]["fetched_at"]),
                previous_version=base_active_version_id,
            )
        capture["base_active_version_id"] = base_active_version_id
        cutover = self._cutover_row()
        pending_ff = []
        lines, unmatched, events, opening_cost_map, movement_documents = self._calculate_lines(
            capture=capture,
            previous=previous,
            cutover=cutover,
            cutover_mode=kind == "functional_cutover",
            pending_ff=pending_ff if kind == "hourly_wb_sync" else None,
        )
        supplier_cost_states = _supplier_cost_version_states(capture)
        effective_date = _current_snapshot_effective_date(
            captured_at=captured_at,
            snapshot_date=capture["wb_snapshot"]["snapshot_date"],
        )
        projection_cutoff = (
            effective_date
            if kind == "functional_cutover"
            else (
                business_date_from_timestamp(str((cutover or {}).get("cutover_at")))
                if str((cutover or {}).get("cutover_at") or "")
                else effective_date
            )
        )
        if cutover is None:
            pre_cutover_wb_cost_projection = build_historical_wb_cost_projection(
                opening_cost_map=opening_cost_map,
                daily_quantity_rows=capture["historical_wb_daily_quantities"],
                downstream_rows=capture["downstream_cost_rows"],
                cutover_date=projection_cutoff,
            )
        else:
            # The cutover materializes the exact pre-cutover replay.  Later
            # ready snapshots are mutable publication artifacts, so an hourly
            # sync must reuse these frozen rows instead of reconstructing old
            # business dates from a newly published snapshot.
            pre_cutover_wb_cost_projection = list(
                capture.get("frozen_pre_cutover_wb_cost_projection") or []
            )
        historical_correction = {
            "required": False,
            "correction_id": None,
            "missing_dates": [],
            "row_count": 0,
            "row_fingerprints": [],
            "ready_snapshot_manifest": [],
            "ready_snapshot_manifest_digest": None,
            "supersedes_cutover_id": None,
            "supersedes_plan_fingerprint": None,
        }
        if cutover is not None and kind == "emergency_rebuild":
            historical_correction, correction_rows = _build_versioned_historical_correction(
                cutover=cutover,
                opening_cost_map=opening_cost_map,
                frozen_rows=pre_cutover_wb_cost_projection,
                correction_quantity_rows=capture.get(
                    "historical_correction_wb_daily_quantities"
                )
                or [],
                downstream_rows=capture["downstream_cost_rows"],
                ready_snapshot_rows=capture.get("historical_correction_ready_snapshots")
                or [],
            )
            pre_cutover_wb_cost_projection.extend(correction_rows)
            pre_cutover_wb_cost_projection = _canonical_daily_projection_rows(
                pre_cutover_wb_cost_projection
            )
        post_cutover_wb_cost_projection = self._build_post_cutover_daily_cost_projection(
            captured_at=captured_at,
            candidate_lines=lines,
            candidate_snapshot=capture["wb_snapshot"],
            new_events=events,
            opening_cost_map=opening_cost_map,
            cutover_mode=kind == "functional_cutover",
            allow_partial=kind == "hourly_wb_sync",
        )
        forward_cost_updates = []
        forward_state = capture.get("fbo_forward_cost_policy") or {}
        if forward_state and kind != "functional_cutover":
            from packages.application.fbo_forward_costs import apply_pending
            if kind == "hourly_wb_sync":
                from packages.application.warehouse_fbo_intake import restore
                with _connect(self.runtime.db_path) as intake_conn:
                    lines = restore(intake_conn, lines, post_cutover_wb_cost_projection,
                                    capture["wb_snapshot"], events, unmatched, self.runtime.runtime_dir)
                lines, forward_cost_updates = apply_pending(lines, forward_state,
                    snapshot=capture["wb_snapshot"], posted_at=captured_at, business_date=effective_date)
                from packages.application.warehouse_wb_receipt_cost import record_fees
                record_fees(capture["watermarks"], forward_cost_updates)
            for effect in forward_cost_updates:
                if effect["status"] == "posted":
                    saved = _loads(effect["snapshot_json"], {})
                    events.append({"event_id":effect["effect_id"],"event_type":"wb_late_fulfillment_cost",
                        "source_id":effect["upload_id"],"source_fingerprint":effect["source_revision"],
                        "business_date":effective_date,"nm_id":effect["nm_id"],"quantity":"0",
                        "capital_rub":effect["amount_rub"],"provenance":saved})
            # The current incremental pool is authoritative after activation.
            # Historical rows remain exactly as published; no late fee enters replay.
            with _connect(self.runtime.db_path) as forward_conn:
                persisted = forward_conn.execute(
                    "SELECT * FROM sheet_vitrina_v1_warehouse_wb_daily_cost WHERE cutover_id=? AND as_of_date<?",
                    (FUNCTIONAL_CUTOVER_ID,effective_date)).fetchall()
            frozen = {(str(row["as_of_date"]),int(row["nm_id"])):{
                "as_of_date":str(row["as_of_date"]),"nm_id":int(row["nm_id"]),
                "quantity":str(row["quantity"]),"wac_rub":str(row["wac_rub"]),
                "capital_rub":str(row["capital_rub"]),"quality":str(row["quality"]),
                "provenance":_loads(row["provenance_json"],{}),"fingerprint":str(row["fingerprint"])} for row in persisted}
            post_cutover_wb_cost_projection = [frozen.get((row["as_of_date"],int(row["nm_id"])),row)
                for row in post_cutover_wb_cost_projection if row["as_of_date"] != effective_date]
            post_cutover_wb_cost_projection.extend(_daily_wb_cost_row(
                day=effective_date,nm_id=line.nm_id,quantity=line.quantity,wac=line.wac,
                quality=line.quality,provenance={**line.provenance,"forward_cost_policy":"fbo_forward_cost_v1"})
                for line in lines if line.warehouse_key==STAGE_WB and line.wac is not None)
        historical_wb_cost_projection = (
            pre_cutover_wb_cost_projection + post_cutover_wb_cost_projection
        )
        historical_calendar = _validate_historical_projection_calendar(
            historical_wb_cost_projection,
            effective_date=effective_date,
        )
        lines = _replace_current_wb_costs(
            lines,
            daily_projection=post_cutover_wb_cost_projection,
            current_date=effective_date,
        )
        summaries = _summaries(lines)
        positive = [line for line in lines if line.quantity > ZERO]
        gaps = [line for line in positive if line.wac is None or line.wac <= ZERO or line.capital <= ZERO]
        negatives = [line for line in lines if min(line.quantity, line.capital) < ZERO]
        if gaps and (kind != "hourly_wb_sync" or any(
            not (line.warehouse_key == STAGE_WB and line.quality == "wb_cost_unavailable")
            and not _verified_pending_discrepancy(line, pending_ff) for line in gaps
        )):
            raise WarehouseFunctionalError(
                "positive warehouse balances have no positive cost coverage: "
                + ",".join(f"{line.warehouse_key}:{line.nm_id}" for line in gaps)
            )
        if negatives:
            raise WarehouseFunctionalError("negative warehouse quantity or capital is forbidden")
        wb_valuation = _wb_valuation_report(lines)
        if pending_ff:
            wb_valuation["pending_ff_dispatches"] = pending_ff
        capture["watermarks"]["wb_valuation"] = wb_valuation
        plan = {
            "contract_name": CONTRACT_NAME,
            "contract_version": CONTRACT_VERSION,
            "status": "dry_run_ready",
            "wb_valuation": wb_valuation,
            "kind": kind,
            "cutover_id": FUNCTIONAL_CUTOVER_ID,
            "captured_at": captured_at,
            "effective_date": effective_date,
            "base_active_version_id": base_active_version_id,
            "local_source_digest": capture["local_source_digest"],
            "wb_supply_source_digest": capture["wb_supply_source_digest"],
            # Computed outside the writer; native local_source_digest CAS guards
            # precisely these inputs before publication. No formula changes.
            "operator_supplier_cost_projection_digest": "sha256:" + _hash(capture["downstream_cost_rows"]),
            "source_watermarks": capture["watermarks"],
            "absorbed_supply_revisions": capture["supply_revisions"] if kind == "functional_cutover" else {},
            "wb_snapshot": capture["wb_snapshot"],
            "opening_cost_map": opening_cost_map if kind == "functional_cutover" else [],
            "historical_correction": historical_correction,
            "historical_wb_cost_projection": historical_wb_cost_projection,
            "lines": [_line_payload(line) for line in lines],
            "summaries": summaries,
            "unmatched_doprinato": unmatched,
            "new_events": events,
            "fbo_forward_cost_updates": forward_cost_updates,
            "fbo_forward_cost_policy_active": bool(forward_state),
            "movement_documents": movement_documents,
            "supplier_cost_states": supplier_cost_states,
            "targeted_recalc_requests": [
                dict(item) for item in capture.get("targeted_recalc_requests") or []
            ],
            "ff_reservations": _ff_reservation_snapshot_rows(capture),
            "diff": _balance_diff(previous, lines),
            "invariants": {
                "warehouse_count": len(STAGES),
                "negative_balance_count": len(negatives),
                "positive_cost_gap_count": len(gaps),
                "historical_wb_cost_gap_count": sum(
                    1
                    for item in historical_wb_cost_projection
                    if _decimal(item["quantity"]) > ZERO and _decimal(item["wac_rub"]) <= ZERO
                ),
                "historical_wb_calendar": historical_calendar,
                "wb_quantity_source": "official_snapshot_only",
                "discrepancy_opening_zero": (
                    summaries[STAGE_DISCREPANCY]["quantity"] == "0"
                    if kind == "functional_cutover" else None
                ),
                "ff_debit_coverage": ff_debit_coverage,
            },
        }
        plan["calculation_digest"] = _calculation_digest(plan)
        plan["plan_fingerprint"] = _fingerprint(plan)
        return plan

    def apply_plan(
        self,
        plan: Mapping[str, Any],
        *,
        confirm_fingerprint: str,
        backup_dir: Path | None = None,
    ) -> dict[str, Any]:
        """Publish at the common serialized boundary used by every caller."""

        with warehouse_functional_write_lock(self.runtime.runtime_dir):
            return self._apply_plan_locked(
                plan,
                confirm_fingerprint=confirm_fingerprint,
                backup_dir=backup_dir,
            )

    def _apply_plan_locked(
        self,
        plan: Mapping[str, Any],
        *,
        confirm_fingerprint: str,
        backup_dir: Path | None = None,
    ) -> dict[str, Any]:
        normalized = _clone(plan)
        fingerprint = str(normalized.get("plan_fingerprint") or "")
        if not fingerprint or fingerprint != str(confirm_fingerprint or ""):
            raise WarehouseFunctionalError("exact reviewed plan fingerprint is required")
        if fingerprint != _fingerprint({key: value for key, value in normalized.items() if key != "plan_fingerprint"}):
            raise WarehouseFunctionalError("functional plan fingerprint mismatch")
        kind = str(normalized.get("kind") or "")
        existing = self._cutover_row()
        if kind == "functional_cutover" and existing is not None:
            if existing["plan_fingerprint"] != fingerprint:
                raise WarehouseFunctionalError("functional cutover already exists with another fingerprint")
            return {**self.readback(), "idempotent": True}
        if self._version_exists(fingerprint):
            return {**self.readback(), "idempotent": True}
        planned_effective_date = _current_snapshot_effective_date(
            captured_at=str(normalized.get("captured_at") or ""),
            snapshot_date=(normalized.get("wb_snapshot") or {}).get("snapshot_date"),
        )
        if planned_effective_date != str(normalized.get("effective_date") or "")[:10]:
            raise WarehouseFunctionalError(
                "functional plan effective date differs from its coherent source capture"
            )
        apply_business_date = business_date_from_timestamp(self.timestamp_factory())
        if apply_business_date != planned_effective_date:
            raise WarehouseBusinessDateBoundaryError(
                "functional plan crossed the canonical business-date boundary before apply: "
                f"planned={planned_effective_date}, apply={apply_business_date}"
            )
        if kind != "functional_cutover" and self._active_version_id() != str(
            normalized.get("base_active_version_id") or ""
        ):
            raise WarehouseFunctionalError(
                "active functional warehouse version drifted after bounded calculation"
            )
        initial_anchors = [
            anchor for item in normalized.get("lines") or []
            if (anchor := _initial_valuation_anchor(item.get("provenance") or {}))
            and anchor.get("snapshot_id") == (normalized.get("wb_snapshot") or {}).get("snapshot_id")
        ]
        if initial_anchors:
            from packages.application.wb_initial_fbs_cost_sources import capture as capture_initial_fbs_cost
            from packages.application.wb_initial_fbs_cost import resolve as resolve_initial_fbs_cost
            snapshot = normalized["wb_snapshot"]
            basis = capture_initial_fbs_cost(self.runtime, day=planned_effective_date,
                fetched_at=str(snapshot["fetched_at"]), previous_version=str(normalized["base_active_version_id"]))
            items = {int(item["nm_id"]): item for item in snapshot["items"]}
            for anchor in initial_anchors:
                checked = resolve_initial_fbs_cost(int(anchor["nm_id"]), items[int(anchor["nm_id"])], basis,
                    business_date=planned_effective_date, snapshot_id=str(snapshot["snapshot_id"]),
                    fetched_at=str(snapshot["fetched_at"]), previous_version=str(normalized["base_active_version_id"]))
                if not checked.get("available") or checked["anchor"] != anchor:
                    raise WarehouseFunctionalError("accepted FBS initial valuation proof drifted before publication")
        recovery_end_date = str(normalized.get("effective_date") or "")[:10]
        include_historical_correction = kind == "emergency_rebuild"
        current_digest = self._local_source_digest(
            recovery_end_date=recovery_end_date,
            include_historical_correction=include_historical_correction,
        )
        if current_digest != str(normalized.get("local_source_digest") or ""):
            raise WarehouseFunctionalError("local sources drifted after dry-run")
        if kind != "functional_cutover" and self._wb_supply_source_digest() != str(
            normalized.get("wb_supply_source_digest") or ""
        ):
            raise WarehouseFunctionalError("WB supply sources drifted after bounded capture")
        if kind == "emergency_rebuild":
            with _connect(self.runtime.db_path) as correction_conn:
                ensure_warehouse_functional_schema(correction_conn)
                self._validate_emergency_correction_against_current(
                    normalized,
                    connection=correction_conn,
                    recovery_end_date=recovery_end_date,
                )
        recovery_registry = WarehouseRecoveryRegistry(
            runtime_dir=self.runtime.runtime_dir,
            db_path=self.runtime.db_path,
        )
        recovery: dict[str, Any] | None = None
        if kind == "functional_cutover":
            if backup_dir is None or not Path(backup_dir).is_absolute():
                raise WarehouseFunctionalError(
                    f"absolute backup_dir is required for {kind.replace('_', ' ')}"
                )
            Path(backup_dir).mkdir(parents=True, exist_ok=True)
            timestamp = self.timestamp_factory().replace(":", "").replace("-", "")
            destination = (
                Path(backup_dir) / f"{FUNCTIONAL_CUTOVER_ID}-{timestamp}.sqlite3"
            )
            recovery = recovery_registry.prepare_t3(
                runtime=self.runtime,
                mutation_kind="schema_migration",
                migration_id=FUNCTIONAL_CUTOVER_ID,
                plan_fingerprint=fingerprint,
                scope={
                    "cutover_id": FUNCTIONAL_CUTOVER_ID,
                    "effective_date": planned_effective_date,
                },
                destination=destination,
                source_digest=current_digest,
            )
        elif kind in {"emergency_rebuild", "hourly_wb_sync"}:
            recovery = recovery_registry.prepare_t2(
                mutation_kind=(
                    "emergency_warehouse_rebuild"
                    if kind == "emergency_rebuild"
                    else "hourly_warehouse_sync"
                ),
                plan_fingerprint=fingerprint,
                scope={
                    "effective_date": planned_effective_date,
                    "base_active_version_id": str(
                        normalized.get("base_active_version_id") or ""
                    ),
                },
                source_digest=current_digest,
                non_target_digest=str(
                    (normalized.get("invariants") or {}).get(
                        "non_target_digest"
                    )
                    or ""
                ),
                source_watermarks={
                    "local_source_digest": current_digest,
                    "wb_supply_source_digest": str(
                        normalized.get("wb_supply_source_digest") or ""
                    ),
                    "base_active_version_id": str(
                        normalized.get("base_active_version_id") or ""
                    ),
                    "effective_date": planned_effective_date,
                },
                schema_revision=CONTRACT_VERSION,
            )
        elif kind == "targeted_recovery":
            target_scope = dict(normalized.get("target_scope") or {})
            target_nm_ids = sorted(
                {
                    int(value)
                    for value in target_scope.get("affected_nm_ids") or []
                }
            )
            target_queries = [
                BeforeImageQuery(
                    table="sheet_vitrina_v1_warehouse_functional_active",
                    query=(
                        "SELECT * FROM "
                        "sheet_vitrina_v1_warehouse_functional_active WHERE slot=1"
                    ),
                    key_columns=("slot",),
                )
            ]
            if target_nm_ids:
                placeholders = ",".join("?" for _ in target_nm_ids)
                target_queries.append(
                    BeforeImageQuery(
                        table="sheet_vitrina_v1_warehouse_functional_balances",
                        query=(
                            "SELECT balance.* FROM "
                            "sheet_vitrina_v1_warehouse_functional_active active "
                            "JOIN sheet_vitrina_v1_warehouse_functional_balances balance "
                            "ON balance.version_id=active.version_id "
                            f"WHERE active.slot=1 AND balance.nm_id IN ({placeholders}) "
                            "ORDER BY balance.version_id,balance.warehouse_key,balance.nm_id"
                        ),
                        parameters=tuple(target_nm_ids),
                        key_columns=("version_id", "warehouse_key", "nm_id"),
                    )
                )
            recovery = recovery_registry.prepare_t1_from_queries(
                mutation_kind="targeted_warehouse_publication",
                closure_kind="sku_date",
                plan_fingerprint=fingerprint,
                scope=target_scope,
                queries=target_queries,
                source_digest=current_digest,
                non_target_digest=str(
                    (normalized.get("invariants") or {}).get(
                        "non_target_digest"
                    )
                    or ""
                ),
            )
        if recovery is not None and recovery.get("lifecycle") == RecoveryState.VERIFIED.value:
            recovery = recovery_registry.begin_mutation(
                str(recovery["operation_id"]),
                expected_source_digest=current_digest,
            )
        if recovery is not None and recovery.get("lifecycle") != RecoveryState.MUTATION_RUNNING.value:
            raise WarehouseFunctionalError(
                "functional recovery operation is terminal; capture and review a new plan"
            )
        backup = recovery
        now = self.timestamp_factory()
        # ``effective_at`` remains a compatibility audit timestamp.  Functional
        # history is selected by the explicit business date below.
        publication_effective_at = (
            now if kind == "functional_cutover" else str(normalized["captured_at"])
        )
        business_effective_date = _business_date_value(
            normalized.get("effective_date")
            or dict(normalized.get("wb_snapshot") or {}).get("snapshot_date")
        )
        version_id = "whfv_" + fingerprint.removeprefix("sha256:")[:24]
        business_projection: dict[str, Any] | None = None
        with _connect(self.runtime.db_path) as conn:
            ensure_warehouse_functional_schema(conn)
            ensure_warehouse_business_projection_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            try:
                duplicate = conn.execute(
                    "SELECT version_id FROM sheet_vitrina_v1_warehouse_functional_versions WHERE plan_fingerprint=?",
                    (fingerprint,),
                ).fetchone()
                if duplicate is not None:
                    conn.rollback()
                    _discard_uncommitted_backup(backup)
                    return {**self.readback(), "idempotent": True}
                if kind != "functional_cutover" and self._active_version_id(connection=conn) != str(
                    normalized.get("base_active_version_id") or ""
                ):
                    raise WarehouseFunctionalError(
                        "active functional warehouse version drifted while acquiring apply lock"
                    )
                locked_apply_business_date = business_date_from_timestamp(
                    self.timestamp_factory()
                )
                if locked_apply_business_date != planned_effective_date:
                    raise WarehouseBusinessDateBoundaryError(
                        "functional plan crossed the canonical business-date boundary "
                        "while acquiring apply lock"
                    )
                if self._local_source_digest(
                    connection=conn,
                    recovery_end_date=recovery_end_date,
                    include_historical_correction=include_historical_correction,
                ) != current_digest:
                    raise WarehouseFunctionalError("local sources drifted while acquiring apply lock")
                if kind != "functional_cutover" and self._wb_supply_source_digest(connection=conn) != str(
                    normalized.get("wb_supply_source_digest") or ""
                ):
                    raise WarehouseFunctionalError("WB supply sources drifted while acquiring apply lock")
                if kind == "hourly_wb_sync":
                    from packages.application.warehouse_fbo_intake import validate_settlements
                    validate_settlements(conn, normalized, self.runtime.runtime_dir)
                if kind == "emergency_rebuild":
                    self._validate_emergency_correction_against_current(
                        normalized,
                        connection=conn,
                        recovery_end_date=recovery_end_date,
                    )
                if kind == "functional_cutover":
                    conn.execute(
                        """INSERT INTO sheet_vitrina_v1_warehouse_functional_cutovers(
                               cutover_id,cutover_at,status,plan_fingerprint,source_watermarks_json,
                               absorbed_supply_revisions_json,backup_json,created_at,updated_at
                           ) VALUES(?,?,?,?,?,?,?,?,?)""",
                        (
                            FUNCTIONAL_CUTOVER_ID,
                            publication_effective_at,
                            "posted",
                            fingerprint,
                            _json(normalized.get("source_watermarks") or {}),
                            _json(normalized.get("absorbed_supply_revisions") or {}),
                            _json(backup or {}),
                            now,
                            now,
                        ),
                    )
                    self.calculation_parameters.ensure_initial_version(
                        connection=conn,
                        created_at=now,
                    )
                    for item in normalized.get("opening_cost_map") or []:
                        conn.execute(
                            """INSERT INTO sheet_vitrina_v1_warehouse_opening_cost_map(
                                   cutover_id,nm_id,ff_unit_cost_rub,wb_unit_cost_rub,quality,
                                   provenance_json,fingerprint,created_at
                               ) VALUES(?,?,?,?,?,?,?,?)""",
                            (
                                FUNCTIONAL_CUTOVER_ID,
                                int(item["nm_id"]),
                                str(item["ff_unit_cost_rub"]),
                                str(item["wb_unit_cost_rub"]),
                                str(item["quality"]),
                                _json(item["provenance"]),
                                str(item["fingerprint"]),
                                now,
                            ),
                        )
                cutover_date = ""
                if kind != "functional_cutover":
                    cutover_date_row = conn.execute(
                        "SELECT cutover_at FROM sheet_vitrina_v1_warehouse_functional_cutovers WHERE cutover_id=?",
                        (FUNCTIONAL_CUTOVER_ID,),
                    ).fetchone()
                    if cutover_date_row is None:
                        raise WarehouseFunctionalError("functional daily replay has no cutover row")
                    cutover_date = _business_date_value(cutover_date_row["cutover_at"])
                    planned_frozen = _canonical_daily_projection_rows(
                        item
                        for item in normalized.get("historical_wb_cost_projection") or []
                        if str(item.get("as_of_date") or "")[:10] < cutover_date
                    )
                    persisted_frozen = _frozen_pre_cutover_wb_cost_projection(
                        conn,
                        cutover_date=cutover_date,
                    )
                    correction = dict(normalized.get("historical_correction") or {})
                    correction_fingerprints = {
                        str(value) for value in correction.get("row_fingerprints") or []
                    }
                    planned_correction = [
                        item
                        for item in planned_frozen
                        if str(item.get("fingerprint") or "") in correction_fingerprints
                    ]
                    planned_existing = [
                        item
                        for item in planned_frozen
                        if str(item.get("fingerprint") or "") not in correction_fingerprints
                    ]
                    if planned_existing != persisted_frozen:
                        raise WarehouseFunctionalError(
                            "pre-cutover WB daily cost projection differs from the frozen cutover history"
                        )
                    if bool(correction.get("required")):
                        if kind != "emergency_rebuild":
                            raise WarehouseFunctionalError(
                                "historical correction is allowed only in an emergency rebuild"
                            )
                        _validate_historical_correction_plan(
                            correction,
                            rows=planned_correction,
                            cutover=existing or {},
                        )
                        for item in planned_correction:
                            conn.execute(
                                """INSERT INTO sheet_vitrina_v1_warehouse_wb_daily_cost(
                                       cutover_id,as_of_date,nm_id,quantity,wac_rub,capital_rub,
                                       quality,provenance_json,fingerprint,created_at
                                   ) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                                (
                                    FUNCTIONAL_CUTOVER_ID,
                                    str(item["as_of_date"]),
                                    int(item["nm_id"]),
                                    str(item["quantity"]),
                                    str(item["wac_rub"]),
                                    str(item["capital_rub"]),
                                    str(item["quality"]),
                                    _json(item.get("provenance") or {}),
                                    str(item["fingerprint"]),
                                    now,
                                ),
                            )
                        conn.execute(
                            """INSERT INTO sheet_vitrina_v1_warehouse_wb_daily_cost_corrections(
                                   correction_id,cutover_id,version_id,supersedes_plan_fingerprint,
                                   correction_plan_fingerprint,missing_dates_json,row_fingerprints_json,
                                   ready_snapshot_manifest_json,ready_snapshot_manifest_digest,
                                   provenance_json,backup_json,created_at
                               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (
                                str(correction["correction_id"]),
                                FUNCTIONAL_CUTOVER_ID,
                                version_id,
                                str(correction["supersedes_plan_fingerprint"]),
                                fingerprint,
                                _json(correction["missing_dates"]),
                                _json(correction["row_fingerprints"]),
                                _json(correction["ready_snapshot_manifest"]),
                                str(correction["ready_snapshot_manifest_digest"]),
                                _json(correction),
                                _json(backup or {}),
                                now,
                            ),
                        )
                    elif planned_correction:
                        raise WarehouseFunctionalError(
                            "unexpected historical correction rows in emergency plan"
                        )
                    conn.execute(
                        """DELETE FROM sheet_vitrina_v1_warehouse_wb_daily_cost
                           WHERE cutover_id=? AND as_of_date>=?""",
                        (FUNCTIONAL_CUTOVER_ID, str(normalized["effective_date"])[:10] if normalized.get("fbo_forward_cost_policy_active") else cutover_date),
                    )
                for item in normalized.get("historical_wb_cost_projection") or []:
                    if normalized.get("fbo_forward_cost_policy_active") and str(item.get("as_of_date") or "") < str(normalized["effective_date"])[:10]:
                        continue
                    if cutover_date and str(item.get("as_of_date") or "")[:10] < cutover_date:
                        continue
                    conn.execute(
                        """INSERT INTO sheet_vitrina_v1_warehouse_wb_daily_cost(
                               cutover_id,as_of_date,nm_id,quantity,wac_rub,capital_rub,
                               quality,provenance_json,fingerprint,created_at
                           ) VALUES(?,?,?,?,?,?,?,?,?,?)
                           ON CONFLICT(cutover_id,as_of_date,nm_id) DO UPDATE SET
                               quantity=excluded.quantity,wac_rub=excluded.wac_rub,
                               capital_rub=excluded.capital_rub,quality=excluded.quality,
                               provenance_json=excluded.provenance_json,
                               fingerprint=excluded.fingerprint,created_at=excluded.created_at""",
                        (
                            FUNCTIONAL_CUTOVER_ID,
                            str(item["as_of_date"]),
                            int(item["nm_id"]),
                            str(item["quantity"]),
                            str(item["wac_rub"]),
                            str(item["capital_rub"]),
                            str(item["quality"]),
                            _json(item.get("provenance") or {}),
                            str(item["fingerprint"]),
                            now,
                        ),
                    )
                self._upsert_supplier_flows(conn, normalized.get("lines") or [], created_at=now)
                conn.execute(
                    """INSERT INTO sheet_vitrina_v1_warehouse_functional_versions(
                           version_id,cutover_id,version_kind,effective_at,
                           business_effective_date,published_at,status,plan_fingerprint,
                           local_source_digest,source_watermarks_json,created_at
                       ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        version_id,
                        FUNCTIONAL_CUTOVER_ID,
                        kind,
                        publication_effective_at,
                        business_effective_date,
                        now,
                        "good",
                        fingerprint,
                        current_digest,
                        _json(normalized.get("source_watermarks") or {}),
                        now,
                    ),
                )
                self._insert_snapshot(conn, version_id=version_id, payload=normalized["wb_snapshot"])
                for item in normalized.get("supplier_cost_states") or []:
                    conn.execute(
                        """INSERT INTO sheet_vitrina_v1_warehouse_supplier_cost_states(
                               version_id,shipment_id,source_fingerprint,calculation_fingerprint,
                               expenses_complete,calculation_available,created_at
                           ) VALUES(?,?,?,?,?,?,?)""",
                        (
                            version_id,
                            str(item["shipment_id"]),
                            str(item["source_fingerprint"]),
                            str(item["calculation_fingerprint"]),
                            int(bool(item["expenses_complete"])),
                            int(bool(item["calculation_available"])),
                            now,
                        ),
                    )
                for item in normalized["lines"]:
                    conn.execute(
                        """INSERT INTO sheet_vitrina_v1_warehouse_functional_balances(
                               version_id,warehouse_key,nm_id,quantity,wac_rub,capital_rub,
                               cost_covered_quantity,quality,certified,wb_quantity,
                               wb_in_way_to_client,wb_in_way_from_client,provenance_json
                           ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            version_id,
                            item["warehouse_key"],
                            int(item["nm_id"]),
                            item["quantity"],
                            item["wac_rub"],
                            item["capital_rub"],
                            item["cost_covered_quantity"],
                            item["quality"],
                            int(bool(item["certified"])),
                            item["wb_quantity"],
                            item["wb_in_way_to_client"],
                            item["wb_in_way_from_client"],
                            _json(item["provenance"]),
                        ),
                    )
                for item in normalized.get("ff_reservations") or []:
                    conn.execute(
                        """INSERT INTO sheet_vitrina_v1_warehouse_functional_ff_reservations(
                               version_id,supply_id,nm_id,quantity
                           ) VALUES(?,?,?,?)""",
                        (
                            version_id,
                            str(item["supply_id"]),
                            int(item["nm_id"]),
                            str(item["quantity"]),
                        ),
                    )
                for item in normalized.get("unmatched_doprinato") or []:
                    conn.execute(
                        """INSERT INTO sheet_vitrina_v1_warehouse_unmatched_doprinato(
                               unmatched_id,version_id,source_id,business_date,nm_id,quantity,
                               matched_quantity,reason,provenance_json,created_at
                        ) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                        (
                            _stable_id(
                                "unmatched",
                                {"version_id": version_id, "evidence": item},
                            ),
                            version_id,
                            str(item.get("source_id") or ""),
                            str(item.get("business_date") or ""),
                            int(item["nm_id"]),
                            str(item["quantity"]),
                            str(item.get("matched_quantity") or "0"),
                            str(item.get("reason") or ""),
                            _json(item),
                            now,
                        ),
                    )
                for event in normalized.get("new_events") or []:
                    # A repeated plan already returned above. Never publish a
                    # changed balance if its acceptance journal insert collides.
                    inserted = conn.execute(
                        """INSERT OR IGNORE INTO sheet_vitrina_v1_warehouse_functional_events(
                               event_id,version_id,event_type,source_id,source_fingerprint,
                               business_date,nm_id,quantity,capital_rub,provenance_json,created_at
                           ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            str(event["event_id"]),
                            version_id,
                            event["event_type"],
                            event["source_id"],
                            event["source_fingerprint"],
                            event["business_date"],
                            int(event["nm_id"]),
                            event["quantity"],
                            event["capital_rub"],
                            _json(event.get("provenance") or {}),
                            now,
                        ),
                    )
                    if (not inserted.rowcount and kind == "hourly_wb_sync"
                            and event["event_type"] == "wb_final_acceptance"):
                        raise WarehouseFunctionalError("duplicate WB acceptance journal transition")
                from packages.application.fbo_forward_costs import commit_updates as commit_forward_cost_updates
                commit_forward_cost_updates(conn, normalized.get("fbo_forward_cost_updates") or [])
                conn.execute(
                    """INSERT INTO sheet_vitrina_v1_warehouse_functional_active(slot,version_id,updated_at)
                       VALUES(1,?,?) ON CONFLICT(slot) DO UPDATE SET version_id=excluded.version_id,
                       updated_at=excluded.updated_at""",
                    (version_id, now),
                )
                if kind == "emergency_rebuild":
                    conn.execute(
                        """INSERT INTO sheet_vitrina_v1_warehouse_wb_sync_status(
                               slot,last_attempt_at,last_success_at,last_error,active_version_id,updated_at
                           ) VALUES(1,NULL,NULL,NULL,?,?) ON CONFLICT(slot) DO UPDATE SET
                               active_version_id=excluded.active_version_id,updated_at=excluded.updated_at""",
                        (version_id, now),
                    )
                else:
                    conn.execute(
                        """INSERT INTO sheet_vitrina_v1_warehouse_wb_sync_status(
                               slot,last_attempt_at,last_success_at,last_error,active_version_id,updated_at
                           ) VALUES(1,?,?,NULL,?,?) ON CONFLICT(slot) DO UPDATE SET
                               last_attempt_at=excluded.last_attempt_at,last_success_at=excluded.last_success_at,
                               last_error=NULL,active_version_id=excluded.active_version_id,updated_at=excluded.updated_at""",
                        (now, now, version_id, now),
                    )
                self._insert_documents(conn, version_id=version_id, plan=normalized, created_at=now)
                _materialize_compact_warehouse_read_models(
                    conn,
                    version_id=version_id,
                    plan=normalized,
                    created_at=now,
                    effective_at=publication_effective_at,
                    business_effective_date=business_effective_date,
                )
                _verify_version(conn, version_id=version_id, expected=normalized)
                if kind in {
                    "hourly_wb_sync",
                    "emergency_rebuild",
                    "targeted_recovery",
                }:
                    business_projection = (
                        publish_functional_version_business_projection(
                            conn,
                            published_version_id=version_id,
                            business_effective_date=business_effective_date,
                            published_at=now,
                            source_revision=fingerprint,
                        )
                    )
                for request in normalized.get("targeted_recalc_requests") or []:
                    updated = conn.execute(
                        """UPDATE sheet_vitrina_v1_warehouse_targeted_recalc_queue
                           SET status='complete',finished_at=?,error=NULL
                           WHERE queue_id=? AND stable_source_id=? AND source_revision=?
                             AND status IN ('queued','running')""",
                        (
                            now,
                            str(request.get("queue_id") or ""),
                            str(request.get("stable_source_id") or ""),
                            str(request.get("source_revision") or ""),
                        ),
                    )
                    if updated.rowcount != 1:
                        raise WarehouseFunctionalError(
                            "targeted recalculation request drifted before exact publication"
                        )
                    from packages.application.operator_warehouse_documents import record_functional_publication
                    record_functional_publication(conn, request=request, version_id=version_id, plan_fingerprint=fingerprint)
                from packages.application.operator_fulfillment_services import record_functional_publication as record_fulfillment_publication
                record_fulfillment_publication(conn, plan=normalized, version_id=version_id)
                from packages.application.operator_supplier_processing import record_functional_publication as record_supplier_publication
                record_supplier_publication(conn, plan=normalized, version_id=version_id)
                if business_date_from_timestamp(self.timestamp_factory()) != planned_effective_date:
                    raise WarehouseBusinessDateBoundaryError(
                        "functional plan crossed the canonical business-date boundary before commit"
                    )
                conn.commit()
            except Exception as exc:
                conn.rollback()
                if recovery is not None:
                    failed_recovery = recovery_registry.fail_recoverable(
                        str(recovery["operation_id"]),
                        error=f"{kind} transaction failed: {type(exc).__name__}: {exc}",
                        next_action=f"resume_or_rollback_{kind}",
                    )
                    if kind == "hourly_wb_sync" and isinstance(exc, WarehouseBusinessDateBoundaryError):
                        # SQLite's successful rollback is authoritative only
                        # here, before leaving the serialized native writer.
                        # Keep this cycle failed and all recovery artifacts;
                        # terminalize the proven no-commit operation so the
                        # next cycle can capture the new business date.
                        if conn.in_transaction:
                            raise WarehouseFunctionalError("warehouse rollback did not finish") from exc
                        recovery_registry.complete_hourly_transaction_rollback(
                            str(recovery["operation_id"]),
                            expected_state_version=int(failed_recovery["state_version"]),
                            plan_fingerprint=fingerprint,
                            base_active_version_id=str(normalized.get("base_active_version_id") or ""),
                            evidence={
                                "contract": "hourly_business_date_rollback_v1",
                                "sqlite_rollback_completed": True,
                                "planned_business_date": planned_effective_date,
                                "error": str(exc),
                            },
                        )
                raise
        readback = self.readback()
        if recovery is not None:
            recovery = recovery_registry.retain(
                str(recovery["operation_id"]),
                after_digest=str(
                    (readback.get("active_version") or {}).get(
                        "plan_fingerprint"
                    )
                    or fingerprint
                ),
                non_target_digest=str(
                    (normalized.get("invariants") or {}).get(
                        "non_target_digest"
                    )
                    or ""
                ),
            )
            backup = recovery
        return {
            **readback,
            "idempotent": False,
            "backup": backup,
            "recovery_policy": recovery,
            "business_projection": business_projection,
        }

    def rollback_functional_cutover(
        self,
        *,
        confirm_fingerprint: str,
        backup_dir: Path,
    ) -> dict[str, Any]:
        with warehouse_functional_write_lock(self.runtime.runtime_dir):
            return self._rollback_functional_cutover_locked(
                confirm_fingerprint=confirm_fingerprint,
                backup_dir=backup_dir,
            )

    def _rollback_functional_cutover_locked(
        self,
        *,
        confirm_fingerprint: str,
        backup_dir: Path,
    ) -> dict[str, Any]:
        """Remove only derived functional state after exact confirmation.

        Primary supplier, CNY, FF and WB records are never touched.  A coherent
        pre-rollback backup is retained for recovery and audit.
        """

        cutover = self._cutover_row()
        if cutover is None:
            return {"status": "not_initialized", "idempotent": True}
        if str(cutover["plan_fingerprint"]) != str(confirm_fingerprint or ""):
            raise WarehouseFunctionalError("functional rollback fingerprint mismatch")
        with _connect(self.runtime.db_path) as conn:
            ensure_warehouse_functional_schema(conn)
            archival_active = conn.execute(
                """SELECT version_id
                   FROM sheet_vitrina_v1_warehouse_archival_estimate_active
                   WHERE slot=1"""
            ).fetchone()
        if archival_active is not None:
            raise WarehouseFunctionalError(
                "active archival estimate must be rolled back before functional cutover rollback"
            )
        recovery_registry = WarehouseRecoveryRegistry(
            runtime_dir=self.runtime.runtime_dir,
            db_path=self.runtime.db_path,
        )
        rollback_fingerprint = "sha256:" + hashlib.sha256(
            (
                f"functional-cutover-rollback:{confirm_fingerprint}:"
                f"{cutover['cutover_at']}"
            ).encode("utf-8")
        ).hexdigest()
        recovery = recovery_registry.prepare_t2(
            mutation_kind="emergency_warehouse_rebuild",
            plan_fingerprint=rollback_fingerprint,
            scope={
                "action": "functional_cutover_rollback",
                "cutover_id": FUNCTIONAL_CUTOVER_ID,
            },
            source_digest=str(confirm_fingerprint),
            non_target_digest="",
            source_watermarks={
                "cutover_fingerprint": str(confirm_fingerprint),
                "cutover_at": str(cutover["cutover_at"]),
                "active_version_id": str(
                    (self.readback().get("active_version") or {}).get(
                        "version_id"
                    )
                    or ""
                ),
            },
            schema_revision=CONTRACT_VERSION,
        )
        if recovery.get("lifecycle") == RecoveryState.VERIFIED.value:
            recovery = recovery_registry.begin_mutation(
                str(recovery["operation_id"]),
                expected_source_digest=str(confirm_fingerprint),
            )
        with _connect(self.runtime.db_path) as conn:
            ensure_warehouse_functional_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            try:
                version_ids = [
                    str(row[0])
                    for row in conn.execute(
                        "SELECT version_id FROM sheet_vitrina_v1_warehouse_functional_versions WHERE cutover_id=?",
                        (FUNCTIONAL_CUTOVER_ID,),
                    ).fetchall()
                ]
                for version_id in version_ids:
                    conn.execute(
                        """DELETE FROM sheet_vitrina_v1_warehouse_supplier_cost_state_replay_rollbacks
                           WHERE replay_id IN(
                               SELECT replay_id
                               FROM sheet_vitrina_v1_warehouse_supplier_cost_state_replays
                               WHERE version_id=?
                           )""",
                        (version_id,),
                    )
                    conn.execute(
                        "DELETE FROM sheet_vitrina_v1_warehouse_supplier_cost_state_corrections WHERE version_id=?",
                        (version_id,),
                    )
                    conn.execute(
                        "DELETE FROM sheet_vitrina_v1_warehouse_supplier_cost_state_replays WHERE version_id=?",
                        (version_id,),
                    )
                    conn.execute(
                        "DELETE FROM sheet_vitrina_v1_warehouse_functional_document_lines WHERE version_id=?",
                        (version_id,),
                    )
                    conn.execute(
                        "DELETE FROM sheet_vitrina_v1_warehouse_functional_balances WHERE version_id=?",
                        (version_id,),
                    )
                    conn.execute(
                        "DELETE FROM sheet_vitrina_v1_warehouse_functional_ff_reservations WHERE version_id=?",
                        (version_id,),
                    )
                    conn.execute(
                        "DELETE FROM sheet_vitrina_v1_warehouse_wb_snapshots WHERE version_id=?",
                        (version_id,),
                    )
                    conn.execute(
                        "DELETE FROM sheet_vitrina_v1_warehouse_wb_option_read_models WHERE version_id=?",
                        (version_id,),
                    )
                    conn.execute(
                        "DELETE FROM sheet_vitrina_v1_warehouse_unmatched_doprinato WHERE version_id=?",
                        (version_id,),
                    )
                    conn.execute(
                        "DELETE FROM sheet_vitrina_v1_warehouse_functional_events WHERE version_id=?",
                        (version_id,),
                    )
                    conn.execute(
                        "DELETE FROM sheet_vitrina_v1_warehouse_functional_documents WHERE version_id=?",
                        (version_id,),
                    )
                    conn.execute(
                        "DELETE FROM sheet_vitrina_v1_warehouse_functional_read_models WHERE version_id=?",
                        (version_id,),
                    )
                    conn.execute(
                        "DELETE FROM sheet_vitrina_v1_warehouse_supplier_cost_states WHERE version_id=?",
                        (version_id,),
                    )
                conn.execute("DELETE FROM sheet_vitrina_v1_warehouse_functional_active WHERE slot=1")
                conn.execute("DELETE FROM sheet_vitrina_v1_warehouse_wb_sync_status WHERE slot=1")
                conn.execute("DELETE FROM sheet_vitrina_v1_warehouse_targeted_recalc_queue")
                conn.execute("DELETE FROM sheet_vitrina_v1_warehouse_functional_versions WHERE cutover_id=?", (FUNCTIONAL_CUTOVER_ID,))
                conn.execute("DELETE FROM sheet_vitrina_v1_warehouse_wb_daily_cost_corrections WHERE cutover_id=?", (FUNCTIONAL_CUTOVER_ID,))
                conn.execute("DELETE FROM sheet_vitrina_v1_warehouse_wb_daily_cost WHERE cutover_id=?", (FUNCTIONAL_CUTOVER_ID,))
                conn.execute("DELETE FROM sheet_vitrina_v1_warehouse_opening_cost_map WHERE cutover_id=?", (FUNCTIONAL_CUTOVER_ID,))
                conn.execute("DELETE FROM sheet_vitrina_v1_warehouse_supplier_flows")
                conn.execute("DELETE FROM sheet_vitrina_v1_warehouse_functional_cutovers WHERE cutover_id=?", (FUNCTIONAL_CUTOVER_ID,))
                conn.execute(
                    """DELETE FROM sheet_vitrina_v1_calculation_parameter_versions
                       WHERE version_id=? AND source='functional_cutover_initial_version'
                         AND NOT EXISTS(
                           SELECT 1 FROM sheet_vitrina_v1_calculation_parameter_versions
                           WHERE block_key='proxy_profit_margin' AND version_id<>?
                         )""",
                    ("calculation_parameters_proxy_v1_20260701", "calculation_parameters_proxy_v1_20260701"),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                recovery_registry.fail_recoverable(
                    str(recovery["operation_id"]),
                    error="functional cutover rollback transaction failed",
                    next_action="resume_or_restore_domain_checkpoint",
                )
                raise
        recovery = recovery_registry.retain(
            str(recovery["operation_id"]),
            after_digest="sha256:"
            + hashlib.sha256(b"functional-cutover-rolled-back").hexdigest(),
        )
        return {
            "status": "rolled_back",
            "idempotent": False,
            "cutover_id": FUNCTIONAL_CUTOVER_ID,
            "plan_fingerprint": confirm_fingerprint,
            "backup": recovery,
            "recovery_policy": recovery,
            "primary_sources_changed": False,
        }

    def record_failed_sync(self, error: Exception) -> None:
        now = self.timestamp_factory()
        with _connect(self.runtime.db_path) as conn:
            ensure_warehouse_functional_schema(conn)
            conn.execute(
                """INSERT INTO sheet_vitrina_v1_warehouse_wb_sync_status(
                       slot,last_attempt_at,last_success_at,last_error,active_version_id,updated_at
                   ) VALUES(1,?,NULL,?,NULL,?) ON CONFLICT(slot) DO UPDATE SET
                       last_attempt_at=excluded.last_attempt_at,last_error=excluded.last_error,
                       updated_at=excluded.updated_at""",
                (now, str(error)[:2000], now),
            )
            conn.commit()

    def overview(self) -> dict[str, Any]:
        readback = self.readback()
        if readback.get("status") != "ready":
            return readback
        lines = _revalidate_balance_certifications(
            runtime=self.runtime,
            balances=readback["balances"],
            active_version_id=str((readback.get("active_version") or {}).get("version_id") or ""),
        )
        summaries = _summaries([_line_from_payload(item) for item in lines])
        ff_reservations = dict(readback.get("ff_reservations") or {})
        return {
            "contract_name": CONTRACT_NAME,
            "contract_version": CONTRACT_VERSION,
            "status": "ready",
            "cutover": readback["cutover"],
            "active_version": readback["active_version"],
            "sync": readback["sync"],
            "warehouses": [
                {
                    "warehouse_key": key,
                    "warehouse_name": STAGE_NAMES[key],
                    **summaries[key],
                    "updated_at": readback["active_version"]["effective_at"],
                    "status": _summary_status(lines, key, readback["sync"]),
                    "ff_reservations": ff_reservations if key == STAGE_FF else None,
                }
                for key in STAGES
            ],
            "total": _total_summary(summaries),
        }

    def compact_warehouse_detail(self, warehouse_key: str, *, fbs_inventory_snapshot=None) -> dict[str, Any]:
        """Read one active compact model without duplicate global readback."""

        if warehouse_key == STAGE_FF and fbs_inventory_snapshot is not None:
            return fbs_inventory_snapshot.warehouse_detail()

        if warehouse_key not in STAGES:
            raise WarehouseFunctionalError(f"unknown warehouse: {warehouse_key}")
        with _connect_readonly(self.runtime.db_path) as conn:
            active = conn.execute(
                """
                SELECT version.* FROM sheet_vitrina_v1_warehouse_functional_active active
                JOIN sheet_vitrina_v1_warehouse_functional_versions version
                  ON version.version_id=active.version_id WHERE active.slot=1
                """
            ).fetchone()
            if active is None:
                return {
                    "contract_name": CONTRACT_NAME,
                    "contract_version": CONTRACT_VERSION,
                    "status": "not_initialized",
                    "balances": [],
                    "documents": [],
                }
            version_id = str(active["version_id"])
            model = conn.execute(
                """
                SELECT * FROM sheet_vitrina_v1_warehouse_functional_read_models
                WHERE version_id=? AND warehouse_key=?
                """,
                (version_id, warehouse_key),
            ).fetchone()
            if model is not None:
                payload = dict(_loads(model["payload_json"], {}))
                stored_etag = str(model["etag"] or "")
            else:
                rows = [
                    dict(row)
                    for row in conn.execute(
                        """
                        SELECT version_id,warehouse_key,nm_id,quantity,wac_rub,
                               capital_rub,cost_covered_quantity,quality,certified,
                               wb_quantity,wb_in_way_to_client,wb_in_way_from_client
                        FROM sheet_vitrina_v1_warehouse_functional_balances
                        WHERE version_id=? AND warehouse_key=? ORDER BY nm_id
                        """,
                        (version_id, warehouse_key),
                    ).fetchall()
                ]
                public_rows = [
                    {
                        **_public_line_payload(item),
                        "line_id": f"{version_id}:{warehouse_key}:{int(item['nm_id'])}",
                        "average_unit_cost_rub": item.get("wac_rub"),
                        "physical_quantity": item.get("quantity"),
                        "reserved_quantity": "0",
                        "available_quantity": item.get("quantity"),
                        "unsecured_reservation_quantity": "0",
                        "reservation_supply_ids": [],
                        "quality_presentation": _warehouse_quality_presentation(item.get("quality")),
                        "cost_status_presentation": _warehouse_balance_status_presentation(
                            item.get("quality"), certified=bool(item.get("certified"))
                        ),
                        "provenance_available": True,
                    }
                    for item in rows
                ]
                summaries = _summaries([_line_from_payload(item) for item in rows])
                summary = summaries[warehouse_key]
                payload = {
                    "contract_name": CONTRACT_NAME,
                    "contract_version": CONTRACT_VERSION,
                    "status": "ready",
                    "read_model": "compact_fallback_v1",
                    "active_version": _version_public(active),
                    "warehouse": {
                        "warehouse_key": warehouse_key,
                        "warehouse_name": STAGE_NAMES[warehouse_key],
                        **summary,
                        "sku_count": summary["sku_count"],
                        "total_quantity": summary["quantity"],
                        "total_capital_rub": summary["capital_rub"],
                        "average_unit_cost_rub": summary["wac_rub"],
                        "updated_at": str(active["effective_at"]),
                        "source_basis": "canonical compact functional warehouse projection",
                    },
                    "balances": public_rows,
                    "documents": [],
                    "documents_page": {"loaded": False, "page": 1, "limit": 25},
                }
                stored_etag = ""
            sync = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_warehouse_wb_sync_status WHERE slot=1"
            ).fetchone()
            reservation_rows = [
                dict(row)
                for row in conn.execute(
                    """
                    SELECT supply_id,nm_id,quantity
                    FROM sheet_vitrina_v1_warehouse_functional_ff_reservations
                    WHERE version_id=? ORDER BY supply_id,nm_id
                    """,
                    (version_id,),
                ).fetchall()
            ]
            document_count = int(
                conn.execute(
                    """
                    SELECT COUNT(*) FROM sheet_vitrina_v1_warehouse_functional_documents
                    WHERE warehouse_key=?
                    """,
                    (warehouse_key,),
                ).fetchone()[0]
            )
            names = _nomenclature_names_from_connection(conn)
        ff_reservations = _ff_reservation_public_state_from_snapshot(
            reservations=reservation_rows,
            balances=[
                item for item in payload.get("balances") or []
                if str(item.get("warehouse_key") or "") == STAGE_FF
            ],
        ) if warehouse_key == STAGE_FF else {"by_nm": {}, "rows": []}
        reservations_by_nm = dict(ff_reservations.get("by_nm") or {})
        balances: list[dict[str, Any]] = []
        balance_nm_ids: set[int] = set()
        for raw in payload.get("balances") or []:
            item = dict(raw)
            nm_id = int(item.get("nm_id") or 0)
            balance_nm_ids.add(nm_id)
            identity = names.get(nm_id, {})
            reservation = reservations_by_nm.get(str(nm_id), {})
            physical = _decimal(item.get("quantity"))
            reserved = _decimal(reservation.get("quantity")) if warehouse_key == STAGE_FF else ZERO
            cost_status = dict(item.get("cost_status_presentation") or {})
            identity_warning = str(identity.get("warning") or "")
            balances.append(
                {
                    **item,
                    "sku": identity.get("sku") or str(nm_id),
                    "nomenclature_name": identity.get("name") or "",
                    "barcode": identity.get("barcode") or "",
                    "identity_source": identity.get("source") or "nm_id",
                    "physical_quantity": _text(physical),
                    "reserved_quantity": _text(reserved),
                    "available_quantity": _text(max(physical - reserved, ZERO)),
                    "unsecured_reservation_quantity": _text(max(reserved - physical, ZERO)),
                    "reservation_supply_ids": list(reservation.get("supply_ids") or []),
                    "identity_warning": identity_warning,
                    "quality_tone": "warning" if identity_warning else str(cost_status.get("tone") or "warning"),
                    "warning": " · ".join(
                        value for value in (
                            str(cost_status.get("label_ru") or ""), identity_warning
                        ) if value
                    ),
                    "provenance": None,
                    "human_evidence": None,
                    "provenance_available": True,
                }
            )
        if warehouse_key == STAGE_FF:
            for nm_key, reservation in sorted(reservations_by_nm.items(), key=lambda item: int(item[0])):
                nm_id = int(nm_key)
                if nm_id in balance_nm_ids:
                    continue
                identity = names.get(nm_id, {})
                quantity = _text(_decimal(reservation.get("quantity")))
                balances.append(
                    {
                        "line_id": f"reservation:{nm_id}",
                        "version_id": version_id,
                        "warehouse_key": STAGE_FF,
                        "nm_id": nm_id,
                        "sku": identity.get("sku") or str(nm_id),
                        "nomenclature_name": identity.get("name") or "",
                        "barcode": identity.get("barcode") or "",
                        "quantity": "0",
                        "physical_quantity": "0",
                        "reserved_quantity": quantity,
                        "available_quantity": "0",
                        "unsecured_reservation_quantity": quantity,
                        "capital_rub": "0",
                        "wac_rub": None,
                        "average_unit_cost_rub": None,
                        "certified": False,
                        "quality": "reservation_waiting_for_receipt",
                        "quality_tone": "warning",
                        "warning": "Ожидает поступления",
                        "reservation_supply_ids": list(reservation.get("supply_ids") or []),
                        "provenance_available": False,
                    }
                )
        sync_payload = dict(sync) if sync is not None else {}
        status = _summary_status(balances, warehouse_key, sync_payload)
        status_presentation = _warehouse_status_presentation(status=status, sync=sync_payload)
        warehouse = dict(payload.get("warehouse") or {})
        warehouse.update(
            {
                "status": status,
                "status_label": status_presentation["label_ru"],
                "status_description": status_presentation["description_ru"],
                "ff_reservations": ff_reservations if warehouse_key == STAGE_FF else None,
            }
        )
        if warehouse_key == STAGE_WB:
            warehouse["wb_contour"] = {
                "quantity": warehouse.get("wb_quantity") or "0",
                "in_way_to_client": warehouse.get("wb_in_way_to_client") or "0",
                "in_way_from_client": warehouse.get("wb_in_way_from_client") or "0",
                "total": warehouse.get("total_quantity") or warehouse.get("quantity") or "0",
                "formula_ru": "Всего в контуре WB = На складах WB + В пути к покупателям + В пути возврата на WB.",
            }
        result = {
            **payload,
            "probe_shape": {
                "warehouse_key": warehouse_key,
                "required_collections": ["balances"],
                "documents_lazy": True,
                "provenance_lazy": True,
            },
            "active_version": _version_public(active),
            "sync": sync_payload,
            "sync_presentation": status_presentation,
            "warehouse": warehouse,
            "balances": balances,
            "documents": [],
            "documents_page": {
                "loaded": False,
                "page": 1,
                "limit": 25,
                "total_count": document_count,
            },
            "legacy_ff_route": "/v1/sheet-vitrina-v1/supply/ff-stocks" if warehouse_key == STAGE_FF else None,
        }
        if warehouse_key == STAGE_FF:
            result["documents_page"]["total_count"] = FfWarehouseDocumentView(
                db_path=self.runtime.db_path
            ).count_business_documents()
        result["etag"] = stored_etag or (
            '"sha256:'
            + _hash({"version_id": version_id, "warehouse_key": warehouse_key})
            + '"'
        )
        result["payload_bytes"] = len(_json(result).encode("utf-8"))
        return result

    def warehouse_documents_page(
        self,
        warehouse_key: str,
        *,
        page: int = 1,
        limit: int = 25,
        effect: str = "all",
        reason: str = "all",
        business_date_from: str = "",
        business_date_to: str = "",
        search: str = "",
        include_technical: bool = False,
    ) -> dict[str, Any]:
        if warehouse_key not in STAGES:
            raise WarehouseFunctionalError(f"unknown warehouse: {warehouse_key}")
        if warehouse_key == STAGE_FF:
            return FfWarehouseDocumentView(db_path=self.runtime.db_path).page(
                page=page,
                limit=limit,
                effect=effect,
                reason=reason,
                business_date_from=business_date_from,
                business_date_to=business_date_to,
                search=search,
                include_technical=include_technical,
            )
        normalized_limit = min(100, max(1, int(limit)))
        normalized_page = max(1, int(page))
        offset = (normalized_page - 1) * normalized_limit
        with _connect_readonly(self.runtime.db_path) as conn:
            total = int(conn.execute(
                "SELECT COUNT(*) FROM sheet_vitrina_v1_warehouse_functional_documents WHERE warehouse_key=?",
                (warehouse_key,),
            ).fetchone()[0])
            rows = [dict(row) for row in conn.execute(
                """
                SELECT document.*,
                       (SELECT COUNT(line.line_id)
                        FROM sheet_vitrina_v1_warehouse_functional_document_lines line
                        WHERE line.document_id=document.document_id
                          AND line.version_id=document.version_id) AS sku_count
                FROM (
                    SELECT document_id,version_id,warehouse_key,document_type,
                           occurred_at,source_id,source_fingerprint,quantity,
                           capital_rub,created_at,
                           json_extract(provenance_json,'$.valuation_complete') AS cost_complete
                    FROM sheet_vitrina_v1_warehouse_functional_documents
                    WHERE warehouse_key=?
                    ORDER BY occurred_at DESC,created_at DESC,document_id
                    LIMIT ? OFFSET ?
                ) document
                ORDER BY document.occurred_at DESC,document.created_at DESC,document.document_id
                """,
                (warehouse_key, normalized_limit, offset),
            ).fetchall()]
        labels = {
            "functional_cutover": "Функциональный cutover",
            "warehouse_sync": "Почасовая версия склада",
            "wb_final_acceptance_discrepancy": "Расхождение финальной приёмки",
            "wb_doprinato": "Доприёмка WB",
            "wb_unmatched_doprinato_audit": "Неразнесённая доприёмка",
            "wb_pre_cutover_unmatched_audit": "Доприёмка до границы учёта",
        }
        documents = []
        directions = {
            "wb_final_acceptance_discrepancy": (STAGE_FF_TO_WB, STAGE_DISCREPANCY),
            "wb_doprinato": (STAGE_DISCREPANCY, STAGE_WB),
            "wb_unmatched_doprinato_audit": ("transitional_audit", "non_stock"),
            "wb_pre_cutover_unmatched_audit": ("pre_cutover_audit", "non_stock"),
        }
        for item in rows:
            quantity = _decimal(item.get("quantity"))
            if item.pop("cost_complete", None) == 0:
                item.update(known_capital_rub=item["capital_rub"], capital_rub=None, valuation_complete=False)
            capital = _optional_decimal(item.get("capital_rub"))
            warehouse_from, warehouse_to = directions.get(
                str(item.get("document_type") or ""), ("source", warehouse_key)
            )
            documents.append(
                {
                    **item,
                    "document_number": str(item.get("document_id") or ""),
                    "document_type_label": labels.get(str(item.get("document_type") or ""), str(item.get("document_type") or "")),
                    "warehouse_name": STAGE_NAMES[warehouse_key],
                    "warehouse_from_key": warehouse_from,
                    "warehouse_to_key": warehouse_to,
                    "source_basis": str(item.get("source_id") or ""),
                    "total_quantity": _text(quantity),
                    "total_cost_rub": _text(capital / quantity) if quantity and capital is not None else None,
                    "total_capital_rub": _text(capital) if capital is not None else None,
                    "status_label": "Стоимость не подтверждена" if capital is None else "Проведено",
                    "detail_loaded": False,
                    "lines": [],
                }
            )
        payload = {
            "contract_name": CONTRACT_NAME,
            "status": "ready",
            "warehouse_key": warehouse_key,
            "documents": documents,
            "page": {
                "page": normalized_page,
                "limit": normalized_limit,
                "total_count": total,
                "page_count": max(1, (total + normalized_limit - 1) // normalized_limit),
                "has_next": offset + normalized_limit < total,
            },
        }
        payload["etag"] = '"sha256:' + _hash(payload) + '"'
        payload["payload_bytes"] = len(_json(payload).encode("utf-8"))
        return payload

    def warehouse_document_detail(
        self,
        warehouse_key: str,
        document_id: str,
    ) -> dict[str, Any]:
        if warehouse_key not in STAGES:
            raise WarehouseFunctionalError(f"unknown warehouse: {warehouse_key}")
        if warehouse_key == STAGE_FF:
            return FfWarehouseDocumentView(db_path=self.runtime.db_path).detail(document_id)
        with _connect_readonly(self.runtime.db_path) as conn:
            names = _nomenclature_names_from_connection(conn)
            document = conn.execute(
                """
                SELECT * FROM sheet_vitrina_v1_warehouse_functional_documents
                WHERE warehouse_key=? AND document_id=?
                ORDER BY created_at DESC,version_id DESC LIMIT 1
                """,
                (warehouse_key, document_id),
            ).fetchone()
            if document is None:
                raise WarehouseFunctionalError("warehouse document not found")
            lines = [dict(row) for row in conn.execute(
                """
                SELECT * FROM sheet_vitrina_v1_warehouse_functional_document_lines
                WHERE document_id=? AND version_id=? ORDER BY nm_id,line_id
                """,
                (document_id, str(document["version_id"])),
            ).fetchall()]
        item = _document_public(document)
        public_lines = []
        parent_quality = str((item.get("provenance") or {}).get("quality") or "")
        for line in lines:
            provenance = _loads(line.get("provenance_json"), {})
            if provenance.get("valuation_complete") is False:
                line.update(known_capital_rub=line["capital_rub"], capital_rub=None, wac_rub=None)
            nm_id = int(line.get("nm_id") or 0)
            identity = names.get(nm_id, {})
            quality = str(provenance.get("quality") or parent_quality)
            public_lines.append(
                {
                    **line,
                    "provenance": provenance,
                    "sku": identity.get("sku") or str(nm_id),
                    "nomenclature_name": identity.get("name") or "",
                    "barcode": identity.get("barcode") or "",
                    "average_unit_cost_rub": line.get("wac_rub"),
                    "quality_presentation": _warehouse_quality_presentation(quality),
                    "human_evidence": _warehouse_human_evidence(
                        provenance,
                        quantity=line.get("quantity"),
                        capital_rub=line.get("capital_rub"),
                        quality=quality,
                        fallback_date=item.get("occurred_at"),
                    ),
                }
            )
        payload = {
            "contract_name": CONTRACT_NAME,
            "status": "ready",
            "document": {
                **item,
                "document_number": document_id,
                "warehouse_name": STAGE_NAMES[warehouse_key],
                "source_basis": str(item.get("source_id") or ""),
                "human_evidence": _warehouse_human_evidence(
                    item.get("provenance"),
                    quantity=item.get("quantity"),
                    capital_rub=item.get("capital_rub"),
                    quality=(item.get("provenance") or {}).get("quality"),
                    fallback_date=item.get("occurred_at"),
                ),
                "detail_loaded": True,
                "lines": public_lines,
            },
        }
        payload["etag"] = '"sha256:' + _hash(payload) + '"'
        return payload

    def warehouse_document_source_file(
        self,
        warehouse_key: str,
        document_id: str,
    ) -> tuple[bytes, str, str]:
        if warehouse_key != STAGE_FF:
            raise WarehouseFunctionalError("warehouse document source file not found")
        return FfWarehouseDocumentView(db_path=self.runtime.db_path).source_file(document_id)

    def warehouse_balance_detail(self, warehouse_key: str, nm_id: int) -> dict[str, Any]:
        if warehouse_key not in STAGES or int(nm_id) <= 0:
            raise WarehouseFunctionalError("invalid warehouse balance identity")
        with _connect_readonly(self.runtime.db_path) as conn:
            row = conn.execute(
                """
                SELECT balance.* FROM sheet_vitrina_v1_warehouse_functional_active active
                JOIN sheet_vitrina_v1_warehouse_functional_balances balance
                  ON balance.version_id=active.version_id
                WHERE active.slot=1 AND balance.warehouse_key=? AND balance.nm_id=?
                """,
                (warehouse_key, int(nm_id)),
            ).fetchone()
            if row is None:
                raise WarehouseFunctionalError("warehouse balance not found")
        item = _balance_public(dict(row))
        return {
            "contract_name": CONTRACT_NAME,
            "status": "ready",
            "warehouse_key": warehouse_key,
            "nm_id": int(nm_id),
            "provenance": item["provenance"],
            "human_evidence": _warehouse_human_evidence(
                item["provenance"],
                quantity=item.get("quantity"),
                capital_rub=item.get("capital_rub"),
                quality=item.get("quality"),
            ),
        }

    def warehouse_detail(self, warehouse_key: str) -> dict[str, Any]:
        if warehouse_key not in STAGES:
            raise WarehouseFunctionalError(f"unknown warehouse: {warehouse_key}")
        compact = self.compact_warehouse_detail(warehouse_key)
        if compact.get("status") == "ready":
            return compact
        readback = self.readback()
        if readback.get("status") != "ready":
            return readback
        balances = _revalidate_balance_certifications(
            runtime=self.runtime,
            balances=[
                item for item in readback["balances"] if item["warehouse_key"] == warehouse_key
            ],
            active_version_id=str((readback.get("active_version") or {}).get("version_id") or ""),
        )
        summary = _summaries([_line_from_payload(item) for item in balances])[warehouse_key]
        names = self._nomenclature_names()
        documents = self._warehouse_documents(warehouse_key)
        ff_reservations = (
            dict(readback.get("ff_reservations") or {})
            if warehouse_key == STAGE_FF
            else {"by_nm": {}, "rows": []}
        )
        ff_reservations_by_nm = dict(ff_reservations.get("by_nm") or {})
        public_balances = []
        balance_nm_ids: set[int] = set()
        for item in balances:
            nm_id = int(item["nm_id"])
            balance_nm_ids.add(nm_id)
            identity = names.get(nm_id, {})
            quality_presentation = _warehouse_quality_presentation(item.get("quality"))
            cost_status_presentation = _warehouse_balance_status_presentation(
                (
                    "source_changed_provisional"
                    if item.get("certification_revalidation_failed")
                    else item.get("quality")
                ),
                certified=bool(item.get("certified")),
            )
            warning_parts = [cost_status_presentation["label_ru"]]
            if quality_presentation["label_ru"] != cost_status_presentation["label_ru"]:
                warning_parts.append(quality_presentation["label_ru"])
            identity_warning = str(identity.get("warning") or "")
            if identity_warning:
                warning_parts.append(identity_warning)
            public_balances.append(
                {
                    **item,
                    "line_id": f"{item['version_id']}:{warehouse_key}:{nm_id}",
                    "sku": identity.get("sku") or str(nm_id),
                    "nomenclature_name": identity.get("name") or "",
                    "barcode": identity.get("barcode") or "",
                    "identity_source": identity.get("source") or "nm_id",
                    "average_unit_cost_rub": item.get("wac_rub"),
                    "physical_quantity": item.get("quantity"),
                    "reserved_quantity": _text(
                        _decimal((ff_reservations_by_nm.get(str(nm_id)) or {}).get("quantity"))
                    ) if warehouse_key == STAGE_FF else "0",
                    "available_quantity": _text(
                        max(
                            _decimal(item.get("quantity"))
                            - _decimal((ff_reservations_by_nm.get(str(nm_id)) or {}).get("quantity")),
                            ZERO,
                        )
                    ) if warehouse_key == STAGE_FF else item.get("quantity"),
                    "unsecured_reservation_quantity": _text(
                        max(
                            _decimal((ff_reservations_by_nm.get(str(nm_id)) or {}).get("quantity"))
                            - _decimal(item.get("quantity")),
                            ZERO,
                        )
                    ) if warehouse_key == STAGE_FF else "0",
                    "reservation_supply_ids": list(
                        (ff_reservations_by_nm.get(str(nm_id)) or {}).get("supply_ids") or []
                    ),
                    "quality_presentation": quality_presentation,
                    "cost_status_presentation": cost_status_presentation,
                    "identity_warning": identity_warning,
                    "quality_tone": (
                        "warning" if identity_warning else cost_status_presentation["tone"]
                    ),
                    "human_evidence": _warehouse_human_evidence(
                        item.get("provenance"),
                        quantity=item.get("quantity"),
                        capital_rub=item.get("capital_rub"),
                        quality=item.get("quality"),
                    ),
                    "warning": " · ".join(warning_parts),
                }
            )
        if warehouse_key == STAGE_FF:
            for nm_key, reservation in sorted(
                ff_reservations_by_nm.items(),
                key=lambda item: int(item[0]),
            ):
                nm_id = int(nm_key)
                if nm_id in balance_nm_ids:
                    continue
                identity = names.get(nm_id, {})
                quantity = _text(_decimal(reservation.get("quantity")))
                public_balances.append(
                    {
                        "line_id": f"reservation:{nm_id}",
                        "version_id": str(readback["active_version"]["version_id"]),
                        "warehouse_key": STAGE_FF,
                        "nm_id": nm_id,
                        "sku": identity.get("sku") or str(nm_id),
                        "nomenclature_name": identity.get("name") or "",
                        "barcode": identity.get("barcode") or "",
                        "quantity": "0",
                        "physical_quantity": "0",
                        "reserved_quantity": quantity,
                        "available_quantity": "0",
                        "unsecured_reservation_quantity": quantity,
                        "capital_rub": "0",
                        "wac_rub": None,
                        "average_unit_cost_rub": None,
                        "certified": False,
                        "quality": "reservation_waiting_for_receipt",
                        "quality_tone": "warning",
                        "quality_presentation": {
                            "code": "reservation_waiting_for_receipt",
                            "label_ru": "Ожидает поступления",
                            "description_ru": "Товар зарезервирован для WB-поставки, но физически ещё не списан со склада FF.",
                            "tone": "warning",
                        },
                        "cost_status_presentation": {
                            "code": "reservation_waiting_for_receipt",
                            "label_ru": "Ожидает поступления",
                            "description_ru": "Резерв не входит в физический остаток и товарный капитал.",
                            "tone": "warning",
                        },
                        "reservation_supply_ids": list(reservation.get("supply_ids") or []),
                        "human_evidence": [],
                        "warning": "Ожидает поступления",
                    }
                )
        public_documents = []
        for item in documents:
            document_lines = []
            parent_quality = str((item.get("provenance") or {}).get("quality") or "")
            for line in item.get("lines") or []:
                nm_id = int(line["nm_id"])
                identity = names.get(nm_id, {})
                line_quality = str((line.get("provenance") or {}).get("quality") or parent_quality)
                if (line.get("provenance") or {}).get("valuation_complete") is False:
                    line = {**line, "known_capital_rub": line.get("capital_rub"), "capital_rub": None, "wac_rub": None}
                document_lines.append(
                    {
                        **line,
                        "sku": identity.get("sku") or str(nm_id),
                        "nomenclature_name": identity.get("name") or "",
                        "barcode": identity.get("barcode") or "",
                        "average_unit_cost_rub": line.get("wac_rub"),
                        "quality_presentation": _warehouse_quality_presentation(line_quality),
                        "human_evidence": _warehouse_human_evidence(
                            line.get("provenance"),
                            quantity=line.get("quantity"),
                            capital_rub=line.get("capital_rub"),
                            quality=line_quality,
                            fallback_date=item.get("occurred_at"),
                        ),
                    }
                )
            document_type = str(item.get("document_type") or "")
            labels = {
                "functional_cutover": "Функциональный cutover",
                "warehouse_sync": "Почасовая версия склада",
                "wb_final_acceptance_discrepancy": "Расхождение финальной приёмки",
                "wb_doprinato": "Доприёмка WB",
                "wb_unmatched_doprinato_audit": "Неразнесённая доприёмка",
                "wb_pre_cutover_unmatched_audit": "Доприёмка до границы учёта",
            }
            directions = {
                "wb_final_acceptance_discrepancy": (STAGE_FF_TO_WB, STAGE_DISCREPANCY),
                "wb_doprinato": (STAGE_DISCREPANCY, STAGE_WB),
                "wb_unmatched_doprinato_audit": ("transitional_audit", "non_stock"),
                "wb_pre_cutover_unmatched_audit": ("pre_cutover_audit", "non_stock"),
            }
            warehouse_from, warehouse_to = directions.get(document_type, ("source", warehouse_key))
            quantity = _decimal(item.get("quantity"))
            capital = _optional_decimal(item.get("capital_rub"))
            public_documents.append(
                {
                    **item,
                    "document_number": str(item.get("document_id") or ""),
                    "document_type_label": labels.get(document_type, document_type),
                    "warehouse_name": STAGE_NAMES[warehouse_key],
                    "warehouse_from_key": warehouse_from,
                    "warehouse_to_key": warehouse_to,
                    "source_basis": str(item.get("source_id") or ""),
                    "sku_count": len(document_lines),
                    "total_quantity": _text(quantity),
                    "total_cost_rub": _text(capital / quantity) if quantity != ZERO and capital is not None else None,
                    "total_capital_rub": _text(capital) if capital is not None else None,
                    "status_label": ("Стоимость не подтверждена" if capital is None else
                                     "Аудит · не склад" if document_type in {"wb_unmatched_doprinato_audit", "wb_pre_cutover_unmatched_audit"} else "Проведено"),
                    "human_evidence": _warehouse_human_evidence(
                        item.get("provenance"),
                        quantity=item.get("quantity"),
                        capital_rub=item.get("capital_rub"),
                        quality=(item.get("provenance") or {}).get("quality"),
                        fallback_date=item.get("occurred_at"),
                    ),
                    "lines": document_lines,
                }
            )
        status = _summary_status(balances, warehouse_key, readback["sync"])
        status_presentation = _warehouse_status_presentation(
            status=status,
            sync=readback["sync"],
        )
        return {
            "contract_name": CONTRACT_NAME,
            "contract_version": CONTRACT_VERSION,
            "status": "ready",
            "probe_shape": {
                "warehouse_key": warehouse_key,
                "required_collections": ["balances", "documents"],
            },
            "cutover": readback["cutover"],
            "active_version": readback["active_version"],
            "sync": readback["sync"],
            "sync_presentation": status_presentation,
            "warehouse": {
                "warehouse_key": warehouse_key,
                "warehouse_name": STAGE_NAMES[warehouse_key],
                **summary,
                "sku_count": summary["sku_count"],
                "total_quantity": summary["quantity"],
                "total_capital_rub": summary["capital_rub"],
                "average_unit_cost_rub": summary["wac_rub"],
                "updated_at": readback["active_version"]["effective_at"],
                "source_basis": "canonical functional warehouse projection",
                "status": status,
                "status_label": status_presentation["label_ru"],
                "status_description": status_presentation["description_ru"],
                "wb_contour": {
                    "quantity": summary["wb_quantity"],
                    "in_way_to_client": summary["wb_in_way_to_client"],
                    "in_way_from_client": summary["wb_in_way_from_client"],
                    "total": summary["quantity"],
                    "formula_ru": (
                        "Всего в контуре WB = На складах WB + В пути к покупателям "
                        "+ В пути возврата на WB."
                    ),
                } if warehouse_key == STAGE_WB else None,
                "ff_reservations": ff_reservations if warehouse_key == STAGE_FF else None,
            },
            "balances": public_balances,
            "documents": public_documents,
            "unmatched_doprinato": readback["unmatched_doprinato"] if warehouse_key == STAGE_DISCREPANCY else [],
            "document_type_catalog": [
                {"key": "wb_final_acceptance_discrepancy", "label": "Расхождение финальной приёмки", "enabled": True},
                {"key": "wb_doprinato", "label": "Доприёмка WB", "enabled": True},
                {"key": "wb_unmatched_doprinato_audit", "label": "Неразнесённая доприёмка", "enabled": True},
                {"key": "wb_pre_cutover_unmatched_audit", "label": "Доприёмка до границы учёта", "enabled": True},
                {"key": "wb_discrepancy_writeoff", "label": "Списание расхождения", "enabled": False},
            ] if warehouse_key == STAGE_DISCREPANCY else [],
            "legacy_ff_route": "/v1/sheet-vitrina-v1/supply/ff-stocks" if warehouse_key == STAGE_FF else None,
        }

    def _nomenclature_names(self) -> dict[int, dict[str, str]]:
        try:
            with _connect_readonly(self.runtime.db_path) as conn:
                return _nomenclature_names_from_connection(conn)
        except Exception:
            return {}

    def _warehouse_documents(self, warehouse_key: str) -> list[dict[str, Any]]:
        with _connect_readonly(self.runtime.db_path) as conn:
            rows = conn.execute(
                """SELECT document.*
                   FROM sheet_vitrina_v1_warehouse_functional_documents document
                   JOIN sheet_vitrina_v1_warehouse_functional_versions version
                     ON version.version_id=document.version_id
                   WHERE version.cutover_id=? AND document.warehouse_key=?
                   ORDER BY document.occurred_at DESC,document.created_at DESC,document.document_id
                   LIMIT 200""",
                (FUNCTIONAL_CUTOVER_ID, warehouse_key),
            ).fetchall()
            result = []
            for row in rows:
                item = _document_public(row)
                line_rows = conn.execute(
                    """SELECT * FROM sheet_vitrina_v1_warehouse_functional_document_lines
                       WHERE document_id=? ORDER BY nm_id,line_id""",
                    (row["document_id"],),
                ).fetchall()
                item["lines"] = [
                    {**dict(line), "provenance": _loads(line["provenance_json"], {})}
                    for line in line_rows
                ]
                result.append(item)
        return result

    def readback(self) -> dict[str, Any]:
        with _connect(self.runtime.db_path) as conn:
            ensure_warehouse_functional_schema(conn)
            cutover_row = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_warehouse_functional_cutovers WHERE cutover_id=?",
                (FUNCTIONAL_CUTOVER_ID,),
            ).fetchone()
            active = conn.execute(
                """SELECT version.* FROM sheet_vitrina_v1_warehouse_functional_active active
                   JOIN sheet_vitrina_v1_warehouse_functional_versions version
                     ON version.version_id=active.version_id WHERE active.slot=1"""
            ).fetchone()
            if cutover_row is None or active is None:
                return {
                    "contract_name": CONTRACT_NAME,
                    "contract_version": CONTRACT_VERSION,
                    "status": "not_initialized",
                    "cutover": None,
                    "balances": [],
                    "documents": [],
                }
            balances = [dict(row) for row in conn.execute(
                "SELECT * FROM sheet_vitrina_v1_warehouse_functional_balances WHERE version_id=? ORDER BY warehouse_key,nm_id",
                (active["version_id"],),
            ).fetchall()]
            ff_reservation_rows = [
                dict(row)
                for row in conn.execute(
                    """SELECT supply_id,nm_id,quantity
                       FROM sheet_vitrina_v1_warehouse_functional_ff_reservations
                       WHERE version_id=? ORDER BY supply_id,nm_id""",
                    (active["version_id"],),
                ).fetchall()
            ]
            documents = [dict(row) for row in conn.execute(
                "SELECT * FROM sheet_vitrina_v1_warehouse_functional_documents WHERE version_id=? ORDER BY occurred_at,document_id",
                (active["version_id"],),
            ).fetchall()]
            unmatched = [dict(row) for row in conn.execute(
                "SELECT * FROM sheet_vitrina_v1_warehouse_unmatched_doprinato WHERE version_id=? ORDER BY business_date,unmatched_id",
                (active["version_id"],),
            ).fetchall()]
            historical_cost = conn.execute(
                """SELECT MIN(as_of_date) date_from,MAX(as_of_date) date_to,
                          COUNT(DISTINCT as_of_date) day_count,COUNT(*) row_count,
                          SUM(CASE WHEN CAST(quantity AS NUMERIC)>0 AND CAST(wac_rub AS NUMERIC)<=0 THEN 1 ELSE 0 END) gap_count
                   FROM sheet_vitrina_v1_warehouse_wb_daily_cost WHERE cutover_id=?""",
                (FUNCTIONAL_CUTOVER_ID,),
            ).fetchone()
            historical_dates = [
                str(row["as_of_date"])
                for row in conn.execute(
                    """SELECT DISTINCT as_of_date
                       FROM sheet_vitrina_v1_warehouse_wb_daily_cost
                       WHERE cutover_id=? ORDER BY as_of_date""",
                    (FUNCTIONAL_CUTOVER_ID,),
                ).fetchall()
            ]
            quantity_snapshots = [dict(row) for row in conn.execute(
                """WITH latest AS (
                       SELECT version.version_id, snapshot.snapshot_date,
                              ROW_NUMBER() OVER (PARTITION BY snapshot.snapshot_date
                                ORDER BY version.effective_at DESC,version.created_at DESC,version.rowid DESC) rank
                       FROM sheet_vitrina_v1_warehouse_functional_versions version
                       JOIN sheet_vitrina_v1_warehouse_wb_snapshots snapshot ON snapshot.version_id=version.version_id
                       WHERE version.cutover_id=? AND version.status='good')
                   SELECT latest.snapshot_date,snapshot.items_json FROM latest
                   JOIN sheet_vitrina_v1_warehouse_wb_snapshots snapshot ON snapshot.version_id=latest.version_id
                   WHERE latest.rank=1 ORDER BY latest.snapshot_date""", (FUNCTIONAL_CUTOVER_ID,)).fetchall()]
            historical_quantity_rows = [
                dict(row)
                for row in conn.execute(
                    """SELECT as_of_date,nm_id,quantity
                       FROM sheet_vitrina_v1_warehouse_wb_daily_cost
                       WHERE cutover_id=? ORDER BY as_of_date,nm_id""",
                    (FUNCTIONAL_CUTOVER_ID,),
                ).fetchall()
            ]
            historical_corrections = [
                {
                    **dict(row),
                    "missing_dates": _loads(row["missing_dates_json"], []),
                    "row_fingerprints": _loads(row["row_fingerprints_json"], []),
                    "ready_snapshot_manifest": _loads(
                        row["ready_snapshot_manifest_json"], []
                    ),
                    "provenance": _loads(row["provenance_json"], {}),
                    "backup": _loads(row["backup_json"], {}),
                }
                for row in conn.execute(
                    """SELECT *
                       FROM sheet_vitrina_v1_warehouse_wb_daily_cost_corrections
                       WHERE cutover_id=? ORDER BY created_at,correction_id""",
                    (FUNCTIONAL_CUTOVER_ID,),
                ).fetchall()
            ]
            cutover_version = conn.execute(
                """SELECT version_id,effective_at FROM sheet_vitrina_v1_warehouse_functional_versions
                   WHERE cutover_id=? AND version_kind='functional_cutover'
                   ORDER BY created_at LIMIT 1""",
                (FUNCTIONAL_CUTOVER_ID,),
            ).fetchone()
            cutover_discrepancy_rows = (
                conn.execute(
                    """SELECT quantity,capital_rub FROM sheet_vitrina_v1_warehouse_functional_balances
                       WHERE version_id=? AND warehouse_key=?""",
                    (cutover_version["version_id"], STAGE_DISCREPANCY),
                ).fetchall()
                if cutover_version is not None
                else []
            )
            active_snapshot = conn.execute(
                """SELECT *
                   FROM sheet_vitrina_v1_warehouse_wb_snapshots
                   WHERE version_id=? ORDER BY created_at DESC LIMIT 1""",
                (active["version_id"],),
            ).fetchone()
            recent_versions = [
                dict(row)
                for row in conn.execute(
                    """SELECT version.version_id,version.version_kind,version.effective_at,
                              version.created_at,version.status,version.plan_fingerprint,
                              snapshot.snapshot_date,snapshot.snapshot_id
                       FROM sheet_vitrina_v1_warehouse_functional_versions version
                       LEFT JOIN sheet_vitrina_v1_warehouse_wb_snapshots snapshot
                         ON snapshot.version_id=version.version_id
                       WHERE version.cutover_id=?
                       ORDER BY version.created_at DESC,version.version_id DESC LIMIT 24""",
                    (FUNCTIONAL_CUTOVER_ID,),
                ).fetchall()
            ]
            sync = conn.execute("SELECT * FROM sheet_vitrina_v1_warehouse_wb_sync_status WHERE slot=1").fetchone()
        public_balances = [_balance_public(item) for item in balances]
        expected_historical_dates = _date_range(
            "2026-07-01",
            (
                str(active_snapshot["snapshot_date"])
                if active_snapshot is not None
                else business_date_from_timestamp(str(active["effective_at"]))
            ),
        )
        missing_historical_dates = sorted(
            set(expected_historical_dates) - set(historical_dates)
        )
        historical_public = dict(historical_cost) if historical_cost else {}
        value_gap_count = int(historical_public.get("gap_count") or 0)
        contour_quantities_by_date: dict[str, dict[str, str]] = {}
        for row in historical_quantity_rows:
            day = str(row.get("as_of_date") or "")[:10]
            if not day:
                continue
            day_values = contour_quantities_by_date.setdefault(day, {})
            day_values[f"SKU:{int(row.get('nm_id') or 0)}"] = _text(
                _decimal(row.get("quantity"))
            )
        for snapshot in quantity_snapshots:
            day = str(snapshot["snapshot_date"])[:10]
            contour_quantities_by_date[day] = {
                f"SKU:{nm_id}": _text(quantity)
                for nm_id, quantity in _wb_snapshot_quantities(_loads(snapshot["items_json"], [])).items()
            }
        for day_values in contour_quantities_by_date.values():
            day_values["TOTAL"] = _text(
                sum((_decimal(value) for value in day_values.values()), ZERO)
            )
        historical_public.update(
            {
                "expected_day_count": len(expected_historical_dates),
                "missing_day_count": len(missing_historical_dates),
                "missing_dates": missing_historical_dates,
                "value_gap_count": value_gap_count,
                "gap_count": value_gap_count + len(missing_historical_dates),
                "contour_quantities_by_date": contour_quantities_by_date,
            }
        )
        active_version = _version_public(active)
        valuation = _wb_valuation_report([_line_from_payload(item) for item in public_balances])
        published = active_version["source_watermarks"].get("wb_valuation") or {}
        if published.get("pending_ff_dispatches"):
            valuation["pending_ff_dispatches"] = published["pending_ff_dispatches"]
        return {
            "contract_name": CONTRACT_NAME,
            "contract_version": CONTRACT_VERSION,
            "status": "ready",
            "cutover": _cutover_public(cutover_row),
            "active_version": active_version,
            "sync": dict(sync) if sync else {},
            "recent_versions": recent_versions,
            "wb_snapshot": (
                _wb_snapshot_integrity(dict(active_snapshot))
                if active_snapshot is not None
                else {}
            ),
            "balances": public_balances,
            "wb_valuation": valuation,
            "documents": [_document_public(item) for item in documents],
            "unmatched_doprinato": [_unmatched_public(item) for item in unmatched],
            "historical_wb_cost_projection": historical_public,
            "historical_wb_cost_corrections": historical_corrections,
            "ff_reservations": _ff_reservation_public_state_from_snapshot(
                reservations=ff_reservation_rows,
                balances=[
                    item for item in public_balances if item["warehouse_key"] == STAGE_FF
                ],
            ),
            "cutover_opening_discrepancy": {
                "quantity": _text(sum((_decimal(row["quantity"]) for row in cutover_discrepancy_rows), ZERO)),
                "capital_rub": _text(sum((_decimal(row["capital_rub"]) for row in cutover_discrepancy_rows), ZERO)),
                "version_id": str(cutover_version["version_id"]) if cutover_version is not None else "",
                "effective_at": str(cutover_version["effective_at"]) if cutover_version is not None else "",
            },
            "reconciliation": {
                "warehouse_count": len(STAGES),
                "negative_balance_count": sum(
                    1 for item in public_balances if _decimal(item["quantity"]) < ZERO
                ),
                "positive_cost_gap_count": sum(
                    1
                    for item in public_balances
                    if _decimal(item["quantity"]) > ZERO
                    and (_decimal(item["capital_rub"]) <= ZERO or _optional_decimal(item["wac_rub"]) is None)
                ),
            },
        }

    def _capture_sources(
        self,
        *,
        captured_at: str | None,
        wb_payload: Mapping[str, Any],
        include_historical_correction: bool = False,
    ) -> dict[str, Any]:
        capture_started_at = captured_at or self.timestamp_factory()
        snapshot_business_date = str(wb_payload.get("snapshot_date") or "").strip()
        if not snapshot_business_date:
            snapshot_business_date = business_date_from_timestamp(capture_started_at)
        with _connect(self.runtime.db_path) as conn:
            ensure_warehouse_functional_schema(conn)
            conn.execute("BEGIN")
            sources = _source_rows(
                conn,
                recovery_end_date=snapshot_business_date,
                include_historical_correction=include_historical_correction,
            )
            from packages.application.fulfillment_recalc_intents import require_current_cost_layers
            require_current_cost_layers(conn)
            from packages.application.vitrina_fbo_intake_cost import capture_list_receipt
            vitrina_fbo_list_receipt = capture_list_receipt(conn)
            conn.commit()
        # The version timestamp describes the completed coherent local capture,
        # not the instant before the (potentially slow) WB fetch or DB read.  A
        # midnight boundary therefore fails closed against snapshot_date.
        captured_at = captured_at or self.timestamp_factory()
        sources = _functional_local_source_view(sources)
        local_digest = "sha256:" + _hash(_guarded_local_sources(sources))
        wb_data = dict(wb_payload.get("data") or {})
        raw_rows = list(wb_data.get("raw_rows") or wb_data.get("rows") or [])
        wb_items = list(wb_payload.get("canonical_items") or [])
        wb_snapshot = {
            "snapshot_id": "wbsnap_" + _hash(
                {
                    "fetched_at": wb_data.get("fetched_at"),
                    "requested_nm_ids": wb_payload.get("requested_nm_ids"),
                    "rows_digest": wb_data.get("raw_rows_digest"),
                }
            )[:24],
            "fetched_at": str(wb_data.get("fetched_at") or captured_at),
            "snapshot_date": snapshot_business_date,
            "requested_nm_ids": list(wb_payload.get("requested_nm_ids") or []),
            "pagination_complete": bool(wb_data.get("pagination_complete")),
            "page_count": int(wb_data.get("page_count") or 0),
            "page_offsets": list(wb_data.get("page_offsets") or []),
            "raw_row_count": len(raw_rows),
            "raw_rows_digest": str(wb_data.get("raw_rows_digest") or ("sha256:" + _hash(raw_rows))),
            "raw_rows": raw_rows,
            "items": wb_items,
        }
        if not wb_snapshot["pagination_complete"]:
            raise WarehouseFunctionalError("official WB snapshot pagination is incomplete")
        supply_revisions = _supply_revisions(sources["wb_supplies"])
        return {
            **sources,
            "captured_at": captured_at,
            "local_source_digest": local_digest,
            "wb_supply_source_digest": "sha256:" + _hash(supply_revisions),
            "supply_revisions": supply_revisions,
            "vitrina_fbo_list_receipt": vitrina_fbo_list_receipt,
            "wb_snapshot": wb_snapshot,
            "watermarks": {
                "captured_at": captured_at,
                "local_source_digest": local_digest,
                "supplier_shipments": _watermark(sources["shipments"], "updated_at"),
                "cny_ledger": _watermark(sources["cny_operations"], "updated_at"),
                "financial_documents": _watermark(sources["financial_documents"], "updated_at"),
                "nomenclature_purchase_prices": _watermark(
                    sources["nomenclature_purchase_prices"], "updated_at"
                ),
                "fulfillment_service_uploads": _watermark(
                    sources["fulfillment_service_uploads"], "updated_at"
                ),
                "ff_ledger": _watermark(sources["ff_operations"], "created_at"),
                "ff_pool_detail": _watermark(
                    sources.get("ff_pool_balances") or [], "updated_at"
                ),
                "ff_auto_writeoff_checkpoint": _watermark(
                    sources["ff_auto_writeoff_checkpoint"], "created_at"
                ),
                "wb_supplies": _watermark(sources["wb_supplies"], "last_list_synced_at", "synced_at"),
                "wb_snapshot": {
                    "snapshot_id": wb_snapshot["snapshot_id"],
                    "fetched_at": wb_snapshot["fetched_at"],
                    "requested_count": len(wb_snapshot["requested_nm_ids"]),
                    "raw_row_count": wb_snapshot["raw_row_count"],
                    "digest": wb_snapshot["raw_rows_digest"],
                    "pagination_complete": True,
                },
            },
        }

    def _calculate_lines(
        self,
        *,
        capture: Mapping[str, Any],
        previous: Mapping[tuple[str, int], WarehouseLine],
        cutover: Mapping[str, Any] | None,
        cutover_mode: bool,
        pending_ff: list[dict[str, Any]] | None = None,
    ) -> tuple[
        list[WarehouseLine],
        list[dict[str, Any]],
        list[dict[str, Any]],
        list[dict[str, Any]],
        list[dict[str, Any]],
    ]:
        captured_at = str(capture["captured_at"])
        wb_items = {int(item["nm_id"]): dict(item) for item in capture["wb_snapshot"]["items"]}
        target_nm_ids = set(wb_items)
        target_nm_ids.update(int(row["nm_id"]) for row in capture["primary_cost_rows"] if int(row["nm_id"] or 0) > 0)
        target_nm_ids.update(int(row["nm_id"]) for row in capture["ff_lines"] if int(row["nm_id"] or 0) > 0)
        target_nm_ids.update(
            int(row["nm_id"])
            for row in capture.get("ff_pool_balances") or []
            if int(row.get("nm_id") or 0) > 0
        )
        target_nm_ids.update(
            int(row["nm_id"])
            for row in capture["historical_wb_daily_quantities"]
            if int(row.get("nm_id") or 0) > 0
        )
        for raw_supply in capture["wb_supplies"]:
            record = _normalized_wb_record(raw_supply)
            for good in _validated_wb_goods(record):
                target_nm_ids.add(int(good["nm_id"]))
        purchase_price = _nomenclature_purchase_prices(capture["nomenclature_purchase_prices"])
        if cutover_mode:
            cost_map = build_frozen_opening_cost_map(
                target_nm_ids=target_nm_ids,
                primary_rows=capture["primary_cost_rows"],
                purchase_price_by_nm=purchase_price,
                downstream_rows=capture["downstream_cost_rows"],
                primary_identity=capture["primary_identity"],
            )
        else:
            cost_map = self._load_opening_cost_map()

        buckets: defaultdict[tuple[str, int], dict[str, Any]] = defaultdict(
            lambda: {"quantity": ZERO, "capital": ZERO, "covered": ZERO, "quality": [], "provenance": []}
        )
        supplier_flow_costs: dict[tuple[str, int], tuple[Decimal, Decimal, str, dict[str, Any]]] = {}
        for shipment_id, allocation in _supplier_cost_allocations(capture).items():
            if allocation.get("blockers"):
                if str(allocation.get("first_payment_date") or ""):
                    blocker_codes = ",".join(
                        sorted(
                            str(item.get("code") or "unknown")
                            for item in allocation.get("blockers") or []
                        )
                    )
                    raise WarehouseFunctionalError(
                        "activated supplier shipment "
                        f"{shipment_id} has unavailable canonical cost proof: {blocker_codes}"
                    )
                continue
            stage = str(allocation["stage"])
            lines_by_nm: defaultdict[int, list[dict[str, Any]]] = defaultdict(list)
            for line in allocation.get("lines") or []:
                lines_by_nm[int(line["nm_id"])].append(dict(line))
            flow_id = _supplier_flow_id(shipment_id)
            for nm_id, line_rows in lines_by_nm.items():
                quantity = sum((_decimal(row["quantity"]) for row in line_rows), ZERO)
                capital = sum((_decimal(row["capital_rub"]) for row in line_rows), ZERO)
                if quantity <= ZERO or capital <= ZERO:
                    raise WarehouseFunctionalError(f"activated supplier flow {flow_id} has incomplete capital")
                quality = (
                    "certified"
                    if bool(allocation.get("expenses_complete"))
                    else "confirmed_payments_provisional_expenses"
                )
                payment_components = [
                    component
                    for row in line_rows
                    for component in row.get("components") or []
                    if component.get("component_key") == "supplier_payment"
                ]
                bank_fee_components = [
                    component
                    for row in line_rows
                    for component in row.get("components") or []
                    if component.get("component_key") == "bank_fee"
                ]
                china_components = [
                    component
                    for row in line_rows
                    for component in row.get("components") or []
                    if component.get("component_key") not in {"supplier_payment", "bank_fee"}
                ]
                flow_provenance = {
                    "supplier_flow_id": flow_id,
                    "shipment_id": shipment_id,
                    "invoice_no": str(allocation.get("invoice_no") or ""),
                    "invoice_date": str(allocation.get("invoice_date") or "")[:10],
                    "business_date": (
                        str(allocation.get("actual_shipment_date") or "")[:10]
                        if stage == STAGE_CHINA_TO_FF
                        else str(allocation.get("first_payment_date") or allocation.get("invoice_date") or "")[:10]
                    ),
                    "actual_shipment_date": str(allocation.get("actual_shipment_date") or "")[:10],
                    "flow_quantity": _text(quantity),
                    "flow_capital_rub": _text(capital),
                    "quality": quality,
                    "expenses_complete_certification": bool(allocation.get("expenses_complete")),
                    "source_fingerprint": str(allocation["source_fingerprint"]),
                    "calculation_fingerprint": str(allocation["calculation_fingerprint"]),
                    "certified_source_fingerprint": (
                        str(allocation["source_fingerprint"])
                        if bool(allocation.get("expenses_complete"))
                        else None
                    ),
                    "certified_calculation_fingerprint": (
                        str(allocation["calculation_fingerprint"])
                        if bool(allocation.get("expenses_complete"))
                        else None
                    ),
                    "payment_operation_ids": sorted(
                        {str(item["source_component_id"]).split(":", 1)[-1] for item in payment_components}
                    ),
                    "bank_fee_source_ids": sorted(
                        {str(item["source_component_id"]) for item in bank_fee_components}
                    ),
                    "china_expense_sources": sorted(
                        {str(item["source_component_id"]) for item in china_components}
                    ),
                    "allocation": "supplier/payment/bank fee by invoice value; logistics/1010 by quantity; 2010/5010 by invoice value",
                    "line_cost_breakdown": line_rows,
                    "conservation_controls": allocation.get("controls") or {},
                }
                supplier_flow_costs[(shipment_id, nm_id)] = (quantity, capital, quality, flow_provenance)
                if str(allocation.get("actual_ff_acceptance_date") or "")[:10]:
                    continue
                _add_bucket(
                    buckets,
                    stage=stage,
                    nm_id=nm_id,
                    quantity=quantity,
                    capital=capital,
                    covered=quantity,
                    quality=quality,
                    provenance=flow_provenance,
                )

        ff_qty: defaultdict[int, Decimal] = defaultdict(Decimal)
        for row in capture["ff_lines"]:
            ff_qty[int(row["nm_id"])] += _decimal(row.get("quantity_delta"))
        ff_outbound_wac_by_supply_nm: dict[tuple[str, int], Decimal] = {}
        current_pool_projection = (
            None if cutover_mode else _current_ff_pool_projection(capture)
        )
        if cutover_mode:
            for nm_id, quantity in ff_qty.items():
                if quantity < ZERO:
                    raise WarehouseFunctionalError(f"canonical FF ledger is negative for nmId {nm_id}")
                if quantity == ZERO:
                    continue
                seed = cost_map[nm_id]
                _add_bucket(
                    buckets,
                    stage=STAGE_FF,
                    nm_id=nm_id,
                    quantity=quantity,
                    capital=quantity * seed.ff_unit_cost,
                    covered=quantity,
                    quality=seed.quality,
                    provenance={"source": "canonical_append_only_ff_ledger_cutover_opening", **dict(seed.provenance)},
                )
        else:
            ff_pools: dict[int, dict[str, Any]] = {
                nm_id: {
                    "quantity": line.quantity,
                    "capital": line.capital,
                    "operations": [],
                    "opening_version_id": line.provenance.get("version_id") or "",
                }
                for nm_id, line in self._cutover_stage_lines(STAGE_FF).items()
            }
            ff_pools, ff_outbound_wac_by_supply_nm = replay_ff_cost_pools(
                opening_pools=ff_pools, operations=capture["ff_operations"], lines=capture["ff_lines"],
                supplier_flow_costs=supplier_flow_costs, cost_map=cost_map,
                verified_dispatches=(capture.get("ff_verified_dispatches", ()) if current_pool_projection is not None else ()),
                boundary=str((cutover or {}).get("cutover_at") or ""), expected_quantities=ff_qty)
            projection_pools = (
                {
                    int(nm_id): dict(pool)
                    for nm_id, pool in current_pool_projection["by_nm"].items()
                }
                if current_pool_projection is not None
                else ff_pools
            )
            for nm_id, pool in projection_pools.items():
                quantity = _decimal(pool["quantity"])
                capital = _decimal(pool["capital"])
                if quantity == ZERO:
                    continue
                if capital <= ZERO:
                    raise WarehouseFunctionalError(f"FF replay has no capital for nmId {nm_id}")
                if current_pool_projection is not None:
                    legacy_pool = ff_pools.get(nm_id)
                    quality = (
                        "moving_weighted_average"
                        if legacy_pool is not None
                        else "facility_pool_exact_projection"
                    )
                    provenance = {
                        "source": (
                            "canonical_append_only_ff_ledger_replay"
                            if legacy_pool is not None
                            else "current_facility_pool_exact_projection"
                        ),
                        "physical_projection_source": (
                            "current_facility_pool_exact_projection"
                        ),
                        "cutover_id": str(current_pool_projection["cutover_id"]),
                        "feature_epoch": int(current_pool_projection["feature_epoch"]),
                        "detail_source_digest": str(
                            current_pool_projection["source_digest"]
                        ),
                        "locations": list(pool["locations"]),
                        "aggregate_equals_sum_of_facility_pool": True,
                        "cutover_opening": True,
                        "cutover_date": _business_date_value(
                            (cutover or {}).get("cutover_at")
                        ),
                        "opening_version_id": str(
                            (legacy_pool or {}).get("opening_version_id") or ""
                        ),
                        "operations": list(
                            (legacy_pool or {}).get("operations") or []
                        ),
                    }
                else:
                    quality = "moving_weighted_average"
                    provenance = {
                        "source": "canonical_append_only_ff_ledger_replay",
                        "cutover_opening": True,
                        "cutover_date": _business_date_value(
                            (cutover or {}).get("cutover_at")
                        ),
                        "opening_version_id": str(
                            pool.get("opening_version_id") or ""
                        ),
                        "operations": pool["operations"],
                    }
                _add_bucket(
                    buckets,
                    stage=STAGE_FF,
                    nm_id=nm_id,
                    quantity=quantity,
                    capital=capital,
                    covered=quantity,
                    quality=quality,
                    provenance=provenance,
                )

        forward_state = capture.get("fbo_forward_cost_policy") or {}
        forward_supply_ids = {str(value) for row in forward_state.get("lifecycle", [])
            for value in (row.get("supply_id"),row.get("cache_key"),_loads(row.get("state_json"),{}).get("wb_supply_id")) if value}
        downstream_components = _supply_downstream_component_index(
            capture["downstream_cost_rows"], forward_supply_ids=forward_supply_ids)
        active_reservations = _active_ff_reservation_index(
            capture.get("ff_reservation_operations") or [],
            capture.get("ff_reservation_lines") or [],
        )
        cutover_revisions = dict((cutover or {}).get("absorbed_supply_revisions") or {})
        discrepancy_receipts: list[dict[str, Any]] = []
        doprinato_rows: list[dict[str, Any]] = []
        transitional_unmatched: list[dict[str, Any]] = []
        new_events: list[dict[str, Any]] = []
        final_layers = defaultdict(dict)
        from packages.application import warehouse_wb_receipt_cost as receipt_cost
        receipt_observations = defaultdict(dict)
        forward_receipts = bool(forward_state and not cutover_mode)
        accepted_event_totals = self._accepted_event_totals()
        open_movements = _open_wb_movements(previous) if forward_receipts else {}
        prior_pending = {
            item["provenance"]["supply_id"]
            for (stage, _), line in previous.items() if stage == STAGE_DISCREPANCY
            for group in line.provenance.get("source_records", []) for item in group.get("receipts", [])
            if item.get("provenance", {}).get("pending_ff_assignment")
        }
        pending_dispatches = capture.get("pending_fbo_dispatches", {})
        for raw in _wb_supplies_for_current_replay(capture):
            record = _normalized_wb_record(raw)
            supply_id = str(record.get("supply_id") or "")
            revision = _supply_revision(raw)
            absorbed = cutover_revisions.get(supply_id) == revision
            status_id = int(record.get("status_id") or 0)
            is_doprinato = _is_doprinato(record)
            goods = _validated_wb_goods(record)
            expected = open_movements.pop(supply_id, set())
            incomplete = (raw.get("enrichment_status") or record.get("enrichment_status")) in ("partial", "failed")
            # An omitted SKU never visits the per-row checks. Compare the
            # entire prior movement before replacing the accepted version.
            if expected and (incomplete or expected.difference(g["nm_id"] for g in goods)):
                raise WarehouseFunctionalError(f"unconfirmed WB composition would erase open movement {supply_id}")
            waiting = _awaits_fbo_dispatch(record, goods, pending_dispatches.get(supply_id))
            business_date = _supply_business_date(record, raw)
            before_boundary = bool(
                cutover and business_date
                and business_date < business_date_from_timestamp(str(cutover["cutover_at"]))
            )
            receiving = status_id in (4, 5, 6) or (status_id == 3 and (
                record.get("fact_date") or record.get("actual_acceptance_date")
                or any(_decimal(g.get("accepted_quantity")) > ZERO for g in goods)))
            monitor = forward_receipts and not absorbed and not before_boundary and not is_doprinato and receiving
            shortage = capture.get("unposted_fbo_shortages", {}).get(supply_id) if pending_ff is not None else None
            if supply_id in prior_pending:
                from packages.application.fbo_supply_lifecycle import settled_discrepancy_basis
                proof = shortage or settled_discrepancy_basis(
                    raw, forward_state.get("lifecycle", []), ff_outbound_wac_by_supply_nm)
                if (not monitor or raw.get("box_correction") or not proof or not expected
                        or not _same_pending_discrepancy(previous, expected, proof, supply_id)):
                    raise WarehouseFunctionalError(f"unconfirmed change to pending FF discrepancy {supply_id}")
                prior_pending.remove(supply_id)
            if monitor:
                goods = receipt_cost.receipt_goods(goods)
                if shortage:
                    accepted_by_nm = shortage.get("accepted_by_nm", {})
                    # Keep WB receipt observations below. A missing FF posting
                    # cannot create transit or erase a previous movement.
                    if (incomplete or raw.get("box_correction")
                            or (expected and not _same_pending_discrepancy(previous, expected, shortage, supply_id))
                            or record["cache_key"] != shortage["cache_key"]
                            or status_id != shortage["status_id"]
                            or any(g.get("unconfirmed_quantity")
                                   or _decimal(g["accepted_quantity"]) != accepted_by_nm.get(str(g["nm_id"]), 0)
                                   for g in goods)
                            or {str(g["nm_id"]): _decimal(g["quantity"]) for g in goods} != shortage["composition"]
                            or any(sid == supply_id for sid, _ in ff_outbound_wac_by_supply_nm)
                            or any(source.startswith(supply_id + ":") for source, _ in accepted_event_totals)):
                        raise WarehouseFunctionalError(f"conflicting FF shortage evidence for WB supply {supply_id}")
                    pending_ff.append({**shortage, "supply_id": supply_id, "source_revision": revision,
                                       "quantity": sum(shortage["composition"].values())})
                    # A settled receipt still contributes its actual discrepancy.
                    # WB quantity and the receipt register follow their normal paths.
                    waiting = not accepted_by_nm
            for good in goods:
                nm_id = int(good["nm_id"])
                if monitor:
                    # The snapshot can already include the delivery while
                    # its FF debit is waiting for the current book.
                    observation = {
                        "fact_at": record.get("fact_date") or record.get("actual_acceptance_date"),
                        "revision": revision, "accepted": None, "unit": None, "priced": False,
                        "closed": False, "watch": True,
                    }
                    receipt_observations[nm_id][supply_id] = observation
                    if incomplete or good.get("unconfirmed_quantity"):
                        if nm_id in expected:
                            raise WarehouseFunctionalError(
                                f"unconfirmed WB quantity would erase open movement {supply_id}:{nm_id}")
                        continue
                    observation["packed"] = int(_decimal(good["quantity"]))
                    observation["accepted"] = min(observation["packed"],
                                                  int(_decimal(good["accepted_quantity"])))
                if waiting:
                    continue
                packed = _decimal(good.get("quantity"))
                accepted = _decimal(good.get("accepted_quantity"))
                wb_supply_id = str(record.get("wb_supply_id") or "")
                provenance = {
                    "supply_id": supply_id,
                    "wb_supply_id": str(record.get("wb_supply_id") or ""),
                    "source_revision": revision,
                    "status_id": status_id,
                    "packed_quantity": _text(packed),
                    "accepted_quantity": _text(accepted),
                    **({"wb_identity_confirmation": good["wb_identity_confirmation"]} if "wb_identity_confirmation" in good else {}),
                }
                if "barcode_rows" in good:
                    provenance["barcode_rows"] = good["barcode_rows"]
                needs_supply_cost = bool(
                    not is_doprinato
                    and (
                        status_id in WB_POST_SHIPMENT_GATE_STATUS_IDS
                        or (
                            status_id == WB_FINAL_ACCEPTED_STATUS_ID
                            and not cutover_mode
                            and not absorbed
                            and not before_boundary
                        )
                    )
                )
                reservation_quantity = active_reservations.get((supply_id, nm_id), ZERO)
                if reservation_quantity == ZERO and wb_supply_id:
                    reservation_quantity = active_reservations.get((wb_supply_id, nm_id), ZERO)
                outbound_ff_wac = ff_outbound_wac_by_supply_nm.get((supply_id, nm_id))
                if outbound_ff_wac is None:
                    outbound_ff_wac = ff_outbound_wac_by_supply_nm.get((wb_supply_id, nm_id))
                reservation_only = bool(
                    needs_supply_cost
                    and outbound_ff_wac is None
                    and reservation_quantity >= packed
                    and packed > ZERO
                )
                if reservation_only:
                    provenance.update(
                        {
                            "reservation_only": True,
                            "reservation_quantity": _text(reservation_quantity),
                            "reservation_status": "waiting_for_goods",
                            "physical_movement": False,
                        }
                    )
                    needs_supply_cost = False
                accepted_cost = ZERO
                pre_acceptance_cost = ZERO
                supply_cost_quality = "supply_specific_downstream_cost"
                supply_cost_covered = False
                if needs_supply_cost:
                    component = downstream_components.get((wb_supply_id, nm_id))
                    if component is None:
                        component = downstream_components.get((supply_id, nm_id))
                    if outbound_ff_wac is None and (cutover_mode or absorbed):
                        seed = cost_map.get(nm_id)
                        outbound_ff_wac = seed.ff_unit_cost if seed is not None else None
                    if outbound_ff_wac is None or outbound_ff_wac <= ZERO:
                        supply_cost_quality = "physical_movement_cost_unavailable"
                        provenance.update(
                            {
                                "ff_wac_at_ledger_debit_rub": None,
                                "downstream_cost_status": (
                                    "available_without_base_cost"
                                    if component is not None
                                    else "pending"
                                ),
                                "cost_freshness": "unavailable",
                                "cost_blockers": ["ff_base_cost_unavailable"],
                                "known_capital_rub": "0",
                                "synthetic_zero_cost": False,
                            }
                        )
                    elif component is None:
                        # Quantity follows physical evidence.  Carry the known
                        # FF capital and mark only the missing add-ons as
                        # preliminary; a later cost revision enriches this
                        # same supply without another quantity movement.
                        pre_acceptance_cost = outbound_ff_wac
                        accepted_cost = outbound_ff_wac
                        supply_cost_quality = "physical_movement_costs_pending"
                        supply_cost_covered = True
                        provenance.update(
                            {
                                "ff_wac_at_ledger_debit_rub": _text(outbound_ff_wac),
                                "downstream_cost_status": "pending",
                                "cost_freshness": "preliminary",
                                "missing_cost_components": ["transit_or_downstream_services"],
                            }
                        )
                    else:
                        pre_acceptance_cost, accepted_cost = compose_supply_costs(
                            outbound_ff_wac=outbound_ff_wac,
                            pre_acceptance_addon=component["pre_acceptance_addon"],
                            acceptance_addon=component["acceptance_addon"],
                        )
                        provenance.update(
                            {
                                "ff_wac_at_ledger_debit_rub": _text(outbound_ff_wac),
                                "downstream_pre_acceptance_addon_rub": _text(component["pre_acceptance_addon"]),
                                "wb_paid_acceptance_addon_rub": _text(component["acceptance_addon"]),
                                "downstream_cost_layer_fingerprint": component["inputs_hash"],
                                "cost_freshness": "current",
                            }
                        )
                        if component.get("historical_ff_unit_cost_rub") is not None and _decimal(component["historical_ff_unit_cost_rub"]) != outbound_ff_wac:
                            raise WarehouseFunctionalError("historical downstream frozen FF basis changed")
                        if component.get("historical_native_plan_digest"):
                            provenance["historical_native_plan_digest"] = component["historical_native_plan_digest"]
                        if component.get("missing_cost_components"):
                            supply_cost_quality = "physical_movement_costs_pending"
                            provenance.update(cost_freshness="preliminary", downstream_cost_status="partially_available",
                                missing_cost_components=list(component["missing_cost_components"]))
                        supply_cost_covered = True
                if monitor:
                    observation.update(unit=_text(accepted_cost) if supply_cost_covered else None,
                                       closed=status_id == WB_FINAL_ACCEPTED_STATUS_ID and not reservation_only,
                                       priced=provenance.get("cost_freshness") == "current",
                                       watch=status_id != WB_FINAL_ACCEPTED_STATUS_ID or reservation_only)
                source_fingerprint = _hash(
                    {
                        "revision": revision,
                        "nm_id": nm_id,
                        "good": good,
                        "accepted_unit_cost_rub": _text(accepted_cost),
                        "pre_acceptance_unit_cost_rub": _text(pre_acceptance_cost),
                    }
                )
                source_id = f"{supply_id}:{nm_id}"
                if not cutover_mode and not absorbed and before_boundary:
                    audit_quantity = (
                        accepted if is_doprinato and accepted > ZERO
                        else packed if is_doprinato
                        else max(packed - accepted, ZERO)
                    )
                    if audit_quantity > ZERO:
                        transitional_unmatched.append(
                            {
                                "source_id": source_id,
                                "source_fingerprint": source_fingerprint,
                                "business_date": business_date,
                                "nm_id": nm_id,
                                "quantity": _text(audit_quantity),
                                "matched_quantity": "0",
                                "reason": "pre_cutover_business_state_discovered_late",
                                "provenance": {
                                    **provenance,
                                    "non_stock_audit": True,
                                    "source_kind": "doprinato" if is_doprinato else "final_acceptance_discrepancy",
                                },
                            }
                        )
                    continue
                if reservation_only:
                    continue
                if status_id in WB_POST_SHIPMENT_GATE_STATUS_IDS and not is_doprinato:
                    open_qty = max(packed - accepted, ZERO)
                    if open_qty > ZERO:
                        _add_bucket(
                            buckets,
                            stage=STAGE_FF_TO_WB,
                            nm_id=nm_id,
                            quantity=open_qty,
                            capital=open_qty * pre_acceptance_cost,
                            covered=open_qty if supply_cost_covered else ZERO,
                            quality=supply_cost_quality,
                            provenance={
                                **provenance,
                                "formula": "max(packed-accepted,0)",
                                "business_date": business_date,
                                "pre_acceptance_unit_cost_rub": _text(pre_acceptance_cost),
                                "flow_quantity": _text(open_qty),
                                "flow_capital_rub": _text(open_qty * pre_acceptance_cost),
                                "cost_covered_quantity": _text(
                                    open_qty if supply_cost_covered else ZERO
                                ),
                            },
                        )
                    continue
                if cutover_mode or absorbed:
                    continue
                if is_doprinato:
                    quantity = accepted if accepted > ZERO else packed
                    doprinato_rows.append(
                        {
                            "source_id": source_id,
                            "source_fingerprint": source_fingerprint,
                            "business_date": business_date,
                            "nm_id": nm_id,
                            "quantity": _text(quantity),
                            "reason": "pre_cutover_business_state_discovered_late" if before_boundary else "",
                            "provenance": provenance,
                        }
                    )
                elif status_id == WB_FINAL_ACCEPTED_STATUS_ID:
                    if monitor and shortage:
                        fact = _pending_discrepancy_fact(shortage)
                        source_fingerprint = _hash([supply_id, nm_id, fact])
                        provenance.update(valuation_complete=False, pending_ff_assignment=shortage["assignment_id"],
                                          pending_ff_fact=fact,
                                          quality="pooled_discrepancy_cost_unavailable")
                    final_layers[nm_id][supply_id] = dict(provenance, business_date=business_date)
                    quantity = max(packed - accepted, ZERO)
                    if quantity > ZERO:
                        discrepancy_receipts.append(
                            {
                                "source_id": source_id,
                                "source_fingerprint": source_fingerprint,
                                "business_date": business_date,
                                "nm_id": nm_id,
                                "quantity": _text(quantity),
                                "capital": _text(quantity * pre_acceptance_cost),
                                "wac": (
                                    _text(pre_acceptance_cost)
                                    if supply_cost_covered
                                    else None
                                ),
                                "cost_covered_quantity": _text(
                                    quantity if supply_cost_covered else ZERO
                                ),
                                "provenance": {**provenance, "paid_acceptance_excluded": True},
                            }
                        )
                    if monitor and not supply_cost_covered and observation["accepted"]:
                        # Quantity belongs to the snapshot. Never stage a
                        # zero-capital receipt or erase a previously priced one.
                        observation["watch"] = True
                        continue
                    previous_event = accepted_event_totals.get(
                        (source_id, nm_id),
                        {"quantity": ZERO, "capital": ZERO},
                    )
                    previously_posted = _decimal(previous_event["quantity"])
                    previously_posted_capital = _decimal(previous_event["capital"])
                    accepted_delta = accepted_quantity_delta(
                        packed=packed,
                        accepted=accepted,
                        previously_posted=previously_posted,
                    )
                    cumulative_accepted = previously_posted + accepted_delta
                    accepted_capital_delta_value = accepted_capital_delta(
                        packed=packed,
                        accepted=accepted,
                        unit_cost=accepted_cost,
                        previously_posted_capital=previously_posted_capital,
                    )
                    target_accepted_capital = previously_posted_capital + accepted_capital_delta_value
                    quantity_capital_delta = accepted_delta * accepted_cost
                    cost_correction_delta = accepted_capital_delta_value - quantity_capital_delta
                    previous_wb_quantity = (
                        previous[(STAGE_WB, nm_id)].quantity
                        if (STAGE_WB, nm_id) in previous
                        else ZERO
                    )
                    retained_ratio = (
                        min(previous_wb_quantity / previously_posted, Decimal("1"))
                        if previously_posted > ZERO
                        else ZERO
                    )
                    current_pool_capital_delta = (
                        quantity_capital_delta + cost_correction_delta * retained_ratio
                    )
                    # A -> B -> A is a new transition even when the source
                    # fingerprint returns to the exact original value.
                    if previous_event.get("event_id"):
                        provenance["previous_event_id"] = previous_event["event_id"]
                        source_fingerprint = _hash([source_fingerprint, previous_event["event_id"]])
                    event_key = ("wb_final_acceptance", source_fingerprint, nm_id, _text(accepted_delta))
                    if not before_boundary and (accepted_delta != ZERO or accepted_capital_delta_value != ZERO):
                        event_id = "whfe_" + _hash(event_key)[:24]
                        new_events.append(
                            {
                                "event_id": event_id,
                                "event_type": "wb_final_acceptance",
                                "source_id": source_id,
                                "source_fingerprint": source_fingerprint,
                                "business_date": business_date,
                                "nm_id": nm_id,
                                "quantity": _text(accepted_delta),
                                "capital_rub": _text(accepted_capital_delta_value),
                                "provenance": {
                                    **provenance,
                                    "cumulative_accepted_quantity": _text(cumulative_accepted),
                                    "previously_posted_accepted_quantity": _text(previously_posted),
                                    "accepted_quantity_delta": _text(accepted_delta),
                                    "previously_posted_accepted_capital_rub": _text(previously_posted_capital),
                                    "target_accepted_capital_rub": _text(target_accepted_capital),
                                    "accepted_capital_delta_rub": _text(accepted_capital_delta_value),
                                    "current_pool_retained_ratio": _text(retained_ratio),
                                    "current_pool_capital_delta_rub": _text(current_pool_capital_delta),
                                    "source_correction": accepted_delta < ZERO,
                                    "cost_source_correction": accepted_capital_delta_value != accepted_delta * accepted_cost,
                                },
                            }
                        )

        if prior_pending:
            raise WarehouseFunctionalError(f"missing pending FF discrepancy {sorted(prior_pending)}")
        closed = {r["supply_id"] for r in capture.get("current_fbo_warehouse_closures") or []}
        if missing := set(open_movements) - closed:
            raise WarehouseFunctionalError(f"absent WB supply would erase open movement {sorted(missing)}")
        # Never apportion a partially known pool to a supplemental acceptance.
        unpriced = {r["nm_id"] for r in discrepancy_receipts if r["provenance"].get("pending_ff_assignment")}
        if any(row["nm_id"] in unpriced and _decimal(row["quantity"]) > ZERO for row in doprinato_rows):
            raise WarehouseFunctionalError("supplemental acceptance needs the unresolved FF discrepancy basis")
        doprinato_audit: list[dict[str, Any]] = []
        discrepancy_balances, unmatched = reconcile_discrepancies(
            discrepancies=discrepancy_receipts,
            doprinato=doprinato_rows,
            audit=doprinato_audit,
        )
        from packages.application.fbo_forward_costs import doprinato_events
        new_events.extend(doprinato_events(doprinato_audit, forward_state,
            posted_at=captured_at, business_date=business_date_from_timestamp(captured_at), accepted_events=new_events))
        unmatched.extend(transitional_unmatched)
        if cutover_mode and discrepancy_balances:
            raise WarehouseFunctionalError("functional cutover discrepancy opening must be zero")
        for item in discrepancy_balances:
            _add_bucket(
                buckets,
                stage=STAGE_DISCREPANCY,
                nm_id=int(item["nm_id"]),
                quantity=_decimal(item["quantity"]),
                capital=_decimal(item["capital"]),
                covered=_decimal(item.get("cost_covered_quantity")),
                quality=(
                    "pooled_final_acceptance_discrepancy"
                    if _decimal(item.get("cost_covered_quantity"))
                    >= _decimal(item["quantity"])
                    else "pooled_discrepancy_cost_unavailable"
                ),
                provenance={
                    "receipts": item["receipts"],
                    "doprinato_matches": item["matches"],
                    "paid_acceptance_excluded": True,
                },
            )

        decisions = {}
        if forward_receipts:
            with closing(_connect_readonly(self.runtime.db_path)) as receipt_conn:
                receipt_conn.execute("BEGIN")
                if pending_ff:
                    _, register = receipt_cost._base(receipt_conn, capture["base_active_version_id"])
                    pending_ids = {row["supply_id"]: row for row in pending_ff}
                    for nm, state in register.items():
                        # Also guard any SKU omitted from the latest composition.
                        for sid, lot in state["lots"].items():
                            if sid in pending_ids and (lot["accepted"] != 0 or Decimal(lot["weight"]) != ZERO):
                                if (pending_ids[sid].get("accepted_by_nm", {}).get(str(nm)) == lot["accepted"]
                                        and lot.get("closed") and not lot.get("priced") and lot.get("unit") is None):
                                    continue
                                raise WarehouseFunctionalError(f"prior WB receipt for FF shortage {sid}")
                decisions = receipt_cost.calculate(
                    receipt_conn, capture, previous, receipt_observations,
                    wb_items, new_events, cost_map)
        inbound_by_nm: defaultdict[int, tuple[Decimal, Decimal]] = defaultdict(lambda: (ZERO, ZERO))
        for event in new_events:
            qty, capital = inbound_by_nm[int(event["nm_id"])]
            inbound_by_nm[int(event["nm_id"])] = (
                qty + _decimal(event["quantity"]),
                capital
                + _decimal(
                    (event.get("provenance") or {}).get("current_pool_capital_delta_rub")
                    if isinstance(event.get("provenance"), Mapping)
                    else event["capital_rub"]
                ),
            )
        for nm_id, item in wb_items.items():
            physical = _decimal(item.get("quantity"))
            to_client = _decimal(item.get("in_way_to_client"))
            from_client = _decimal(item.get("in_way_from_client"))
            contour = physical + to_client + from_client
            if contour == ZERO:
                continue
            if cutover_mode:
                wac = cost_map[nm_id].wb_unit_cost
                quality = cost_map[nm_id].quality
                provenance = dict(cost_map[nm_id].provenance)
            else:
                previous_line = previous.get((STAGE_WB, nm_id))
                # An undercovered predecessor is quantity evidence, never a zero-cost layer.
                valid_previous = previous_line is not None and previous_line.wac is not None
                previous_qty = previous_line.quantity if valid_previous else ZERO
                previous_capital = previous_line.capital if valid_previous else ZERO
                inbound_qty, inbound_capital = inbound_by_nm[nm_id]
                unresolved_opening = previous_line is not None and previous_line.quantity > ZERO and not valid_previous
                decision = decisions.get(nm_id)
                if decision:
                    rolled = decision[0]
                elif unresolved_opening:
                    if previous_line.quantity + inbound_qty < ZERO:
                        raise WarehouseFunctionalError(f"WB correction exceeds unresolved quantity for nmId {nm_id}")
                    rolled = None
                else:
                    _, _, rolled = roll_periodic_wac(
                        quantity=previous_qty,
                        capital=previous_capital,
                        quantity_delta=inbound_qty,
                        capital_delta=inbound_capital,
                    )
                wac = rolled if rolled is not None and rolled > ZERO else None
                seed = cost_map.get(nm_id)
                if wac is None and seed is not None and not unresolved_opening and not decision:
                    wac = seed.wb_unit_cost
                quality = "periodic_snapshot_wac"
                provenance = {
                    "previous_quantity": _text(previous_qty),
                    "previous_capital": _text(previous_capital),
                    "new_accepted_quantity": _text(inbound_qty),
                    "new_accepted_capital": _text(inbound_capital),
                    "last_valid_wac_fallback": rolled is None and wac is not None,
                }
                if decision:
                    provenance[receipt_cost.REGISTER] = decision[1]
                    if decision[1]["reasons"]:
                        quality = receipt_cost.ESTIMATE
                elif valid_previous and previous_line.quality == receipt_cost.ESTIMATE:
                    quality = receipt_cost.ESTIMATE
                    provenance[receipt_cost.REGISTER] = {"reasons": ["prior_receipt_estimate"]}
                prior_anchor = _initial_valuation_anchor(previous_line.provenance) if valid_previous else None
                if prior_anchor:
                    provenance["initial_valuation_anchor"] = prior_anchor
                from packages.application.warehouse_fbo_intake import carry_settlement
                if valid_previous and not carry_settlement(
                        previous_line, final_layers.get(nm_id, {}), contour, inbound_qty, provenance,
                        runtime_dir=self.runtime.runtime_dir, day=capture["wb_snapshot"]["snapshot_date"],
                        events=new_events):
                    # A failed initial-intake verification must be recovered
                    # by its own evidence, even on the next hourly refresh.
                    capture["watermarks"].get(receipt_cost.REGISTER, {}).pop(str(nm_id), None)
                    decision = None
                    wac = None
                if wac is None and decision:
                    quality = "wb_cost_unavailable"
                    provenance["missing_cost_reason"] = "wb_receipt_cost_unproved"
                elif wac is None:
                    from packages.application.wb_initial_fbs_cost import resolve as resolve_initial_fbs_cost
                    fbo_source_present = any(
                        int(good["nm_id"]) == nm_id
                        for raw in capture["wb_supplies"]
                        for good in _validated_wb_goods(_normalized_wb_record(raw))
                    )
                    basis = capture.get("initial_fbs_cost_basis") or {}
                    if fbo_source_present:
                        basis = {"available": False, "reason": "initial_wb_fbo_source_unresolved"}
                    bridge = resolve_initial_fbs_cost(nm_id, item, basis,
                        business_date=str(capture["wb_snapshot"]["snapshot_date"])[:10],
                        snapshot_id=str(capture["wb_snapshot"]["snapshot_id"]),
                        fetched_at=str(capture["wb_snapshot"]["fetched_at"]),
                        previous_version=str(capture.get("base_active_version_id") or ""))
                    if bridge.get("available"):
                        wac = _decimal(bridge["wac_rub"])
                        quality = "snapshot_fbs_wb_initial_provisional"
                        provenance["initial_valuation_anchor"] = bridge["anchor"]
                    else:
                        quality = "wb_cost_unavailable"
                        provenance["missing_cost_reason"] = str(bridge["reason"])
                        from packages.application.vitrina_fbo_intake_cost import INTAKE_REASONS, intake_provenance
                        if fbo_source_present and bridge["reason"] in INTAKE_REASONS:
                            transit = previous.get((STAGE_FF_TO_WB, nm_id))
                            provenance.update(intake_provenance(
                                nm_id, capture, ff_outbound_wac_by_supply_nm,
                                previous=previous_line.provenance if previous_line else None,
                                transit=transit.provenance if transit else None,
                                posted=accepted_event_totals, events=new_events,
                            ))
                        from packages.application.warehouse_fbo_intake import track_intake
                        track_intake(provenance, previous_line, contour, capture["wb_snapshot"]["snapshot_date"],
                                     final_layers.get(nm_id, {}))
            _add_bucket(
                buckets,
                stage=STAGE_WB,
                nm_id=nm_id,
                quantity=contour,
                capital=contour * wac if wac is not None else ZERO,
                covered=contour if wac is not None else ZERO,
                quality=quality,
                provenance={
                    "source": "official_wb_snapshot",
                    "snapshot_id": capture["wb_snapshot"]["snapshot_id"],
                    "snapshot_date": capture["wb_snapshot"]["snapshot_date"],
                    "fetched_at": capture["wb_snapshot"]["fetched_at"],
                    **provenance,
                },
                wb_quantity=physical,
                wb_to_client=to_client,
                wb_from_client=from_client,
            )

        lines = [_bucket_line(key, value) for key, value in sorted(buckets.items()) if value["quantity"] > ZERO]
        opening_payload = [
            {
                "nm_id": seed.nm_id,
                "ff_unit_cost_rub": _text(seed.ff_unit_cost),
                "wb_unit_cost_rub": _text(seed.wb_unit_cost),
                "quality": seed.quality,
                "provenance": dict(seed.provenance),
                "fingerprint": "sha256:" + _hash(
                    {
                        "nm_id": seed.nm_id,
                        "ff": _text(seed.ff_unit_cost),
                        "wb": _text(seed.wb_unit_cost),
                        "quality": seed.quality,
                        "provenance": seed.provenance,
                    }
                ),
            }
            for seed in cost_map.values()
        ]
        movement_documents = [
            {
                "document_type": "wb_final_acceptance_discrepancy",
                "warehouse_key": STAGE_DISCREPANCY,
                "occurred_at": str(item.get("business_date") or captured_at),
                "source_id": str(item.get("source_id") or ""),
                "source_fingerprint": str(item.get("source_fingerprint") or ""),
                "quantity": str(item["quantity"]),
                "capital_rub": str(item["capital"]),
                "provenance": dict(item.get("provenance") or {}),
                "lines": [
                    {
                        "nm_id": int(item["nm_id"]),
                        "quantity": str(item["quantity"]),
                        "wac_rub": (
                            str(item["wac"])
                            if item.get("wac") is not None
                            else None
                        ),
                        "capital_rub": str(item["capital"]),
                        "provenance": dict(item.get("provenance") or {}),
                    }
                ],
            }
            for item in discrepancy_receipts
        ]
        for item in doprinato_audit:
            matched = _decimal(item.get("matched_quantity"))
            unmatched_quantity = _decimal(item.get("unmatched_quantity"))
            if matched > ZERO:
                matched_capital = _decimal(item.get("matched_capital_rub"))
                movement_documents.append(
                    {
                        "document_type": "wb_doprinato",
                        "warehouse_key": STAGE_DISCREPANCY,
                        "occurred_at": str(item.get("business_date") or captured_at),
                        "source_id": str(item.get("source_id") or ""),
                        "source_fingerprint": str(item.get("source_fingerprint") or ""),
                        "quantity": _text(-matched),
                        "capital_rub": _text(-matched_capital),
                        "provenance": {**dict(item.get("provenance") or {}), "pooled_by_sku": True},
                        "lines": [
                            {
                                "nm_id": int(item["nm_id"]),
                                "quantity": _text(-matched),
                                "wac_rub": str(item.get("matched_wac_rub") or ""),
                                "capital_rub": _text(-matched_capital),
                                "provenance": {**dict(item.get("provenance") or {}), "pooled_by_sku": True},
                            }
                        ],
                    }
                )
            if unmatched_quantity > ZERO:
                movement_documents.append(
                    {
                        "document_type": "wb_unmatched_doprinato_audit",
                        "warehouse_key": STAGE_DISCREPANCY,
                        "occurred_at": str(item.get("business_date") or captured_at),
                        "source_id": str(item.get("source_id") or ""),
                        "source_fingerprint": str(item.get("source_fingerprint") or ""),
                        "quantity": _text(unmatched_quantity),
                        "capital_rub": "0",
                        "provenance": {
                            **dict(item.get("provenance") or {}),
                            "non_stock_audit": True,
                            "reason": str(item.get("reason") or "no_positive_discrepancy_for_sku"),
                        },
                        "lines": [
                            {
                                "nm_id": int(item["nm_id"]),
                                "quantity": _text(unmatched_quantity),
                                "wac_rub": None,
                                "capital_rub": "0",
                                "provenance": {"non_stock_audit": True},
                            }
                        ],
                    }
                )
        for item in transitional_unmatched:
            movement_documents.append(
                {
                    "document_type": "wb_pre_cutover_unmatched_audit",
                    "warehouse_key": STAGE_DISCREPANCY,
                    "occurred_at": str(item.get("business_date") or captured_at),
                    "source_id": str(item.get("source_id") or ""),
                    "source_fingerprint": str(item.get("source_fingerprint") or ""),
                    "quantity": str(item["quantity"]),
                    "capital_rub": "0",
                    "provenance": dict(item.get("provenance") or {}),
                    "lines": [
                        {
                            "nm_id": int(item["nm_id"]),
                            "quantity": str(item["quantity"]),
                            "wac_rub": None,
                            "capital_rub": "0",
                            "provenance": dict(item.get("provenance") or {}),
                        }
                    ],
                }
            )
        return lines, unmatched, new_events, opening_payload, movement_documents

    def _load_opening_cost_map(self) -> dict[int, CostSeed]:
        with _connect(self.runtime.db_path) as conn:
            raw_rows = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_warehouse_opening_cost_map WHERE cutover_id=? ORDER BY nm_id",
                (FUNCTIONAL_CUTOVER_ID,),
            ).fetchall()
            rows = overlay_opening_cost_rows(
                conn,
                (
                    {
                        **dict(row),
                        "provenance": _loads(row["provenance_json"], {}),
                    }
                    for row in raw_rows
                ),
            )
        return {
            int(row["nm_id"]): CostSeed(
                nm_id=int(row["nm_id"]),
                ff_unit_cost=_decimal(row["ff_unit_cost_rub"]),
                wb_unit_cost=_decimal(row["wb_unit_cost_rub"]),
                quality=str(row["quality"]),
                provenance=dict(row.get("provenance") or {}),
            )
            for row in rows
        }

    def _build_post_cutover_daily_cost_projection(
        self,
        *,
        captured_at: str,
        candidate_lines: Iterable[WarehouseLine],
        candidate_snapshot: Mapping[str, Any],
        new_events: Iterable[Mapping[str, Any]],
        opening_cost_map: Iterable[Mapping[str, Any]],
        cutover_mode: bool,
        allow_partial: bool = False,
        connection: sqlite3.Connection | None = None,
        replay_nm_ids: Iterable[int] | None = None,
    ) -> list[dict[str, Any]]:
        """Replay versioned post-cutover WB WAC through the current snapshot day.

        Snapshot quantities are periodic physical evidence.  Accepted supply
        events contribute signed quantity/capital layers on their effective
        business date, so a late expense or accepted-quantity correction
        deterministically rewrites only the derived daily cost history.
        """

        current_date = str(candidate_snapshot.get("snapshot_date") or "")[:10]
        if len(current_date) != 10:
            current_date = business_date_from_timestamp(captured_at)
        opening_cost_rows = [dict(item) for item in opening_cost_map]
        seed_wac = {
            int(item["nm_id"]): _decimal(item["wb_unit_cost_rub"])
            for item in opening_cost_rows
            if int(item.get("nm_id") or 0) > 0
        }
        seed_meta = {
            int(item["nm_id"]): {
                "quality": str(item.get("quality") or ""),
                "provenance": dict(item.get("provenance") or {}),
            }
            for item in opening_cost_rows
            if int(item.get("nm_id") or 0) > 0
        }
        estimate_seed_wac = {
            int(item["nm_id"]): _decimal(item["wb_unit_cost_rub"])
            for item in opening_cost_rows
            if int(item.get("nm_id") or 0) > 0
            and str(item.get("quality") or "")
            == BUSINESS_APPROVED_ARCHIVAL_ESTIMATE_QUALITY
        }
        candidate_quantities = _wb_snapshot_quantities(candidate_snapshot.get("items") or [])
        candidate_wac = {
            item.nm_id: item.wac
            for item in candidate_lines
            if item.warehouse_key == STAGE_WB and item.wac is not None
        }
        if cutover_mode:
            rows = []
            for nm_id in sorted(set(seed_wac) | set(candidate_quantities) | set(candidate_wac)):
                quantity = candidate_quantities.get(nm_id, ZERO)
                wac = candidate_wac.get(nm_id) or seed_wac.get(nm_id)
                if wac is None or wac <= ZERO:
                    if quantity > ZERO:
                        raise WarehouseFunctionalError(
                            f"cutover WB snapshot has no daily WAC for nmId {nm_id}"
                        )
                    continue
                rows.append(
                    _daily_wb_cost_row(
                        day=current_date,
                        nm_id=nm_id,
                        quantity=quantity,
                        wac=wac,
                        quality="periodic_snapshot_wac_provisional",
                        provenance={
                            "source": "functional_cutover_official_wb_snapshot",
                            "snapshot_id": str(candidate_snapshot.get("snapshot_id") or ""),
                            "opening_cost": seed_meta.get(nm_id, {}),
                            "last_valid_wac_retained": quantity == ZERO,
                        },
                    )
                )
            return rows

        if connection is not None and (not connection.in_transaction
                or connection.execute("PRAGMA query_only").fetchone()[0] != 1):
            raise WarehouseFunctionalError("daily WB replay requires an owned query-only snapshot")
        with (nullcontext(connection) if connection is not None else _connect(self.runtime.db_path)) as conn:
            cutover = conn.execute(
                "SELECT cutover_at FROM sheet_vitrina_v1_warehouse_functional_cutovers WHERE cutover_id=?",
                (FUNCTIONAL_CUTOVER_ID,),
            ).fetchone()
            cutover_version = conn.execute(
                """SELECT version_id,effective_at,created_at
                   FROM sheet_vitrina_v1_warehouse_functional_versions
                   WHERE cutover_id=? AND version_kind='functional_cutover' AND status='good'
                   ORDER BY created_at LIMIT 1""",
                (FUNCTIONAL_CUTOVER_ID,),
            ).fetchone()
            version_snapshots = conn.execute(
                """SELECT version.version_id,version.effective_at,version.created_at,snapshot.items_json,
                          snapshot.snapshot_id,snapshot.snapshot_date
                   FROM sheet_vitrina_v1_warehouse_functional_versions version
                   JOIN sheet_vitrina_v1_warehouse_wb_snapshots snapshot
                     ON snapshot.version_id=version.version_id
                   WHERE version.cutover_id=? AND version.status='good'
                   ORDER BY version.effective_at,version.created_at,version.rowid""",
                (FUNCTIONAL_CUTOVER_ID,),
            ).fetchall()
            opening_rows = (
                conn.execute(
                    """SELECT nm_id,quantity,wac_rub FROM sheet_vitrina_v1_warehouse_functional_balances
                       WHERE version_id=? AND warehouse_key=? ORDER BY nm_id""",
                    (cutover_version["version_id"], STAGE_WB),
                ).fetchall()
                if cutover_version is not None
                else []
            )
            anchor_rows = conn.execute(
                """WITH first_anchor AS (
                       SELECT balance.version_id,balance.nm_id,
                         ROW_NUMBER() OVER (PARTITION BY balance.nm_id
                           ORDER BY version.effective_at,version.created_at,version.rowid) rank
                       FROM sheet_vitrina_v1_warehouse_functional_versions version
                       JOIN sheet_vitrina_v1_warehouse_functional_balances balance ON balance.version_id=version.version_id
                       WHERE version.cutover_id=? AND version.status='good' AND balance.warehouse_key=?
                         AND balance.provenance_json LIKE '%initial_valuation_anchor%')
                   SELECT balance.nm_id,balance.quantity,balance.capital_rub,balance.cost_covered_quantity,
                          balance.provenance_json,version.version_id,version.effective_at,snapshot.snapshot_id,snapshot.snapshot_date
                   FROM first_anchor first
                   JOIN sheet_vitrina_v1_warehouse_functional_versions version ON version.version_id=first.version_id
                   JOIN sheet_vitrina_v1_warehouse_functional_balances balance ON balance.version_id=first.version_id
                      AND balance.nm_id=first.nm_id AND balance.warehouse_key='wb'
                   JOIN sheet_vitrina_v1_warehouse_wb_snapshots snapshot ON snapshot.version_id=first.version_id
                   WHERE first.rank=1 ORDER BY balance.nm_id""",
                (FUNCTIONAL_CUTOVER_ID, STAGE_WB),
            ).fetchall()
            persisted_events = conn.execute(
                """SELECT event_id,business_date,nm_id,quantity,capital_rub,source_id,
                          source_fingerprint,provenance_json
                   FROM sheet_vitrina_v1_warehouse_functional_events
                   WHERE event_type='wb_final_acceptance'
                   ORDER BY business_date,created_at,event_id"""
            ).fetchall()
        if cutover is None or cutover_version is None:
            raise WarehouseFunctionalError("functional daily WAC replay has no cutover baseline")
        cutover_date = business_date_from_timestamp(str(cutover["cutover_at"]))
        if current_date < cutover_date:
            raise WarehouseFunctionalError("functional daily WAC replay date precedes cutover")

        from packages.application.wb_initial_fbs_cost import valid_anchor
        anchors: dict[int, dict[str, Any]] = {}
        for row in anchor_rows:
            anchor = _initial_valuation_anchor(_loads(row["provenance_json"], {}))
            if not anchor or int(anchor.get("nm_id") or 0) != int(row["nm_id"]) or not valid_anchor(anchor):
                raise WarehouseFunctionalError("persisted initial WB valuation proof is invalid")
            nm_id = int(row["nm_id"])
            if nm_id in anchors:
                if anchors[nm_id] != anchor:
                    raise WarehouseFunctionalError("conflicting immutable initial WB valuation proofs")
                continue
            if (_stable_id("wbsnapv", {"source_snapshot_id": anchor["snapshot_id"], "version_id": row["version_id"]}) != row["snapshot_id"]
                or anchor["business_date"] != str(row["snapshot_date"])[:10]
                or _decimal(row["quantity"]) <= ZERO
                or _decimal(row["cost_covered_quantity"]) < _decimal(row["quantity"])
                or _decimal(row["capital_rub"]) != _decimal(row["quantity"]) * _decimal(anchor["wac_rub"])):
                raise WarehouseFunctionalError("initial WB valuation proof differs from its immutable first balance")
            anchors[nm_id] = anchor
        for line in candidate_lines:
            anchor = _initial_valuation_anchor(line.provenance)
            if not anchor:
                continue
            if line.nm_id in anchors:
                if anchor != anchors[line.nm_id]:
                    raise WarehouseFunctionalError("candidate conflicts with immutable initial WB valuation proof")
                continue
            if (not valid_anchor(anchor) or int(anchor["nm_id"]) != line.nm_id
                or anchor["business_date"] != current_date
                or anchor["snapshot_id"] != candidate_snapshot["snapshot_id"]):
                raise WarehouseFunctionalError("candidate initial WB valuation proof is invalid")
            anchors[line.nm_id] = anchor

        opening_quantity = {int(row["nm_id"]): _decimal(row["quantity"]) for row in opening_rows}
        opening_wac = {
            int(row["nm_id"]): _decimal(row["wac_rub"])
            for row in opening_rows
            if row["wac_rub"] not in (None, "")
        }
        if not seed_wac:
            loaded_seeds = self._load_opening_cost_map()
            seed_wac = {nm_id: seed.wb_unit_cost for nm_id, seed in loaded_seeds.items()}
            seed_meta = {
                nm_id: {"quality": seed.quality, "provenance": dict(seed.provenance)}
                for nm_id, seed in loaded_seeds.items()
            }

        snapshots_by_day: dict[str, dict[str, Any]] = {}
        for row in version_snapshots:
            day = str(row["snapshot_date"] or "")[:10]
            if len(day) != 10:
                day = business_date_from_timestamp(str(row["effective_at"]))
            if not cutover_date <= day <= current_date:
                continue
            snapshots_by_day[day] = {
                "quantities": _wb_snapshot_quantities(_loads(row["items_json"], [])),
                "snapshot_id": str(row["snapshot_id"]),
                "version_id": str(row["version_id"]),
            }
        snapshots_by_day[current_date] = {
            "quantities": candidate_quantities,
            "snapshot_id": str(candidate_snapshot.get("snapshot_id") or ""),
            "version_id": "candidate",
        }

        events_by_day: defaultdict[str, list[dict[str, Any]]] = defaultdict(list)
        seen_event_ids: set[str] = set()
        for row in persisted_events:
            item = dict(row)
            item["provenance"] = _loads(item.pop("provenance_json"), {})
            event_id = str(item.get("event_id") or "")
            seen_event_ids.add(event_id)
            day = str(item.get("business_date") or "")[:10]
            if not cutover_date <= day <= current_date:
                raise WarehouseFunctionalError(
                    f"functional acceptance event {event_id} has invalid replay date {day!r}"
                )
            events_by_day[day].append(item)
        for raw in new_events:
            item = dict(raw)
            event_id = str(item.get("event_id") or "")
            if event_id in seen_event_ids:
                continue
            seen_event_ids.add(event_id)
            day = str(item.get("business_date") or "")[:10]
            if not cutover_date <= day <= current_date:
                raise WarehouseFunctionalError(
                    f"new functional acceptance event {event_id} has invalid replay date {day!r}"
                )
            events_by_day[day].append(item)

        target_nm_ids = set(seed_wac) | set(opening_quantity) | set(candidate_quantities)
        for snapshot in snapshots_by_day.values():
            target_nm_ids.update(snapshot["quantities"])
        for rows in events_by_day.values():
            target_nm_ids.update(int(item.get("nm_id") or 0) for item in rows)
        target_nm_ids.discard(0)
        if replay_nm_ids is not None:
            requested = {int(nm) for nm in replay_nm_ids}
            if not requested or any(nm <= 0 for nm in requested):
                raise WarehouseFunctionalError("daily WB replay SKU scope is invalid")
            target_nm_ids.intersection_update(requested)

        previous_quantity = {
            nm_id: opening_quantity.get(nm_id, ZERO) for nm_id in target_nm_ids
        }
        previous_wac = {
            nm_id: estimate_seed_wac.get(nm_id)
            or opening_wac.get(nm_id)
            or seed_wac.get(nm_id)
            for nm_id in target_nm_ids
        }
        previous_quality = {
            nm_id: (
                BUSINESS_APPROVED_ARCHIVAL_ESTIMATE_QUALITY
                if nm_id in estimate_seed_wac
                else ""
            )
            for nm_id in target_nm_ids
        }
        result: list[dict[str, Any]] = []
        historical_uncertainty: dict[int, dict[str, Any]] = {}
        carried_dates: list[str] = []
        for day in _date_range(cutover_date, current_date):
            snapshot = snapshots_by_day.get(day)
            if snapshot is None:
                carried_dates.append(day)
            event_groups: defaultdict[int, list[Mapping[str, Any]]] = defaultdict(list)
            for event in events_by_day.get(day, []):
                event_groups[int(event.get("nm_id") or 0)].append(event)
            for nm_id in sorted(target_nm_ids):
                prior_qty = previous_quantity.get(nm_id, ZERO)
                prior_wac = previous_wac.get(nm_id)
                event_rows = event_groups.get(nm_id, [])
                if snapshot is None and nm_id in historical_uncertainty:
                    historical_uncertainty[nm_id]["missing_quantity_dates"] = sorted(set(historical_uncertainty[nm_id]["missing_quantity_dates"]) | {day})
                historical = [e for e in event_rows if (e.get("provenance") or {}).get("historical_native_plan_digest")]
                if historical:
                    uncertainty = historical_uncertainty.setdefault(nm_id, {"missing_quantity_dates": [], "missing_cost_components": []})
                    uncertainty["missing_quantity_dates"] = sorted(set(uncertainty["missing_quantity_dates"]) | set(carried_dates))
                    if any((e.get("provenance") or {}).get("cost_freshness") == "preliminary" for e in historical):
                        uncertainty["missing_cost_components"] = ["transit_or_downstream_services"]
                quantity_delta = sum((_decimal(item.get("quantity")) for item in event_rows), ZERO)
                capital_delta = sum((_decimal(item.get("capital_rub")) for item in event_rows), ZERO)
                if prior_wac is None and prior_qty > ZERO and (quantity_delta != ZERO or capital_delta != ZERO):
                    if prior_qty + quantity_delta < ZERO:
                        raise WarehouseFunctionalError(f"daily WB correction exceeds unresolved quantity for {day}:{nm_id}")
                    # A newly priced receipt cannot price unknown older stock.
                    previous_quality[nm_id] = "wb_cost_unavailable"
                elif quantity_delta != ZERO or capital_delta != ZERO:
                    if prior_wac is None:
                        if quantity_delta <= ZERO or capital_delta <= ZERO:
                            raise WarehouseFunctionalError(
                                f"daily WB replay has no opening WAC for correction {day}:{nm_id}"
                            )
                        rolled_qty = quantity_delta
                        rolled_capital = capital_delta
                    else:
                        rolled_qty = prior_qty + quantity_delta
                        rolled_capital = prior_qty * prior_wac + capital_delta
                    if rolled_qty < ZERO or rolled_capital < ZERO:
                        raise WarehouseFunctionalError(
                            f"daily WB replay correction makes pool negative for {day}:{nm_id}"
                        )
                    if rolled_qty > ZERO:
                        if rolled_capital <= ZERO:
                            raise WarehouseFunctionalError(
                                f"daily WB replay loses positive capital for {day}:{nm_id}"
                            )
                        prior_wac = rolled_capital / rolled_qty
                    previous_quality[nm_id] = "periodic_snapshot_wac_closed"
                quantity = (
                    snapshot["quantities"].get(nm_id, ZERO)
                    if snapshot is not None
                    else prior_qty
                )
                anchor = anchors.get(nm_id)
                if (prior_wac is None or prior_wac <= ZERO) and anchor and anchor["business_date"] == day:
                    prior_wac = _decimal(anchor["wac_rub"])
                    previous_quality[nm_id] = "snapshot_fbs_wb_initial_provisional"
                if prior_wac is None or prior_wac <= ZERO:
                    if quantity > ZERO and not allow_partial:
                        raise WarehouseFunctionalError(f"daily WB snapshot has no WAC for {day}:{nm_id}")
                    # Missing valuation does not erase the official quantity or create a zero WAC.
                    previous_quantity[nm_id] = quantity
                    continue
                quality = (
                    "snapshot_fbs_wb_initial_provisional"
                    if previous_quality.get(nm_id) == "snapshot_fbs_wb_initial_provisional"
                    else BUSINESS_APPROVED_ARCHIVAL_ESTIMATE_QUALITY
                    if previous_quality.get(nm_id)
                    == BUSINESS_APPROVED_ARCHIVAL_ESTIMATE_QUALITY
                    else "periodic_snapshot_wac_provisional"
                    if day == current_date
                    else "periodic_snapshot_wac_closed"
                )
                uncertainty = historical_uncertainty.get(nm_id)
                if uncertainty and (uncertainty["missing_quantity_dates"] or uncertainty["missing_cost_components"]):
                    quality = "periodic_snapshot_wac_provisional"
                result.append(
                    _daily_wb_cost_row(
                        day=day,
                        nm_id=nm_id,
                        quantity=quantity,
                        wac=prior_wac,
                        quality=quality,
                        provenance={
                            **({"initial_valuation_anchor": anchor} if anchor else {}),
                            **({"historical_fbo_quality": {k:list(v) for k,v in uncertainty.items()}} if uncertainty else {}),
                            "source": "versioned_functional_wb_daily_replay",
                            "snapshot_id": str((snapshot or {}).get("snapshot_id") or "carried_last_good"),
                            "snapshot_version_id": str((snapshot or {}).get("version_id") or "carried_last_good"),
                            "previous_snapshot_quantity": _text(prior_qty),
                            "accepted_quantity_delta": _text(quantity_delta),
                            "accepted_capital_delta_rub": _text(capital_delta),
                            "accepted_event_ids": [str(item.get("event_id") or "") for item in event_rows],
                            "opening_cost": seed_meta.get(nm_id, {}),
                            "last_valid_wac_retained": quantity == ZERO,
                            "snapshot_carried_forward": snapshot is None,
                        },
                    )
                )
                previous_quantity[nm_id] = quantity
                previous_wac[nm_id] = prior_wac
                previous_quality[nm_id] = quality
        return result

    def _active_version_id(self, *, connection: sqlite3.Connection | None = None) -> str:
        if connection is not None:
            row = connection.execute(
                "SELECT version_id FROM sheet_vitrina_v1_warehouse_functional_active WHERE slot=1"
            ).fetchone()
            return str(row["version_id"]) if row is not None else ""
        with _connect(self.runtime.db_path) as conn:
            return self._active_version_id(connection=conn)

    def _version_exists(self, plan_fingerprint: str) -> bool:
        with _connect(self.runtime.db_path) as conn:
            row = conn.execute(
                "SELECT 1 FROM sheet_vitrina_v1_warehouse_functional_versions WHERE plan_fingerprint=?",
                (plan_fingerprint,),
            ).fetchone()
        return row is not None

    def _active_lines(self) -> dict[tuple[str, int], WarehouseLine]:
        readback = self.readback()
        return {
            (str(item["warehouse_key"]), int(item["nm_id"])): _line_from_payload(item)
            for item in readback.get("balances") or []
        }

    def _cutover_stage_lines(self, stage: str) -> dict[int, WarehouseLine]:
        with _connect(self.runtime.db_path) as conn:
            version = conn.execute(
                """SELECT version_id FROM sheet_vitrina_v1_warehouse_functional_versions
                   WHERE cutover_id=? AND version_kind='functional_cutover'
                   ORDER BY created_at LIMIT 1""",
                (FUNCTIONAL_CUTOVER_ID,),
            ).fetchone()
            rows = (
                conn.execute(
                    """SELECT * FROM sheet_vitrina_v1_warehouse_functional_balances
                       WHERE version_id=? AND warehouse_key=? ORDER BY nm_id""",
                    (version["version_id"], stage),
                ).fetchall()
                if version is not None
                else []
            )
        result: dict[int, WarehouseLine] = {}
        for row in rows:
            payload = _balance_public(dict(row))
            payload["provenance"] = {
                **dict(payload.get("provenance") or {}),
                "version_id": str(row["version_id"]),
            }
            result[int(row["nm_id"])] = _line_from_payload(payload)
        return result

    def _processed_event_fingerprints(self) -> set[tuple[str, str, int]]:
        with _connect(self.runtime.db_path) as conn:
            rows = conn.execute(
                "SELECT event_type,source_fingerprint,nm_id FROM sheet_vitrina_v1_warehouse_functional_events"
            ).fetchall()
        return {(str(row[0]), str(row[1]), int(row[2])) for row in rows}

    def _accepted_event_totals(self) -> dict[tuple[str, int], dict[str, Any]]:
        with _connect(self.runtime.db_path) as conn:
            rows = conn.execute(
                """SELECT source_id,nm_id,quantity,capital_rub,event_id
                   FROM sheet_vitrina_v1_warehouse_functional_events
                   WHERE event_type='wb_final_acceptance'
                   ORDER BY rowid"""
            ).fetchall()
        totals: defaultdict[tuple[str, int], dict[str, Any]] = defaultdict(
            lambda: {"quantity": ZERO, "capital": ZERO}
        )
        for row in rows:
            item = totals[(str(row["source_id"]), int(row["nm_id"]))]
            item["event_id"] = str(row["event_id"])
            item["quantity"] += _decimal(row["quantity"])
            item["capital"] += _decimal(row["capital_rub"])
        return {key: dict(value) for key, value in totals.items()}

    def _cutover_row(self) -> dict[str, Any] | None:
        with _connect(self.runtime.db_path) as conn:
            row = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_warehouse_functional_cutovers WHERE cutover_id=?",
                (FUNCTIONAL_CUTOVER_ID,),
            ).fetchone()
        return _cutover_public(row) if row else None

    def _local_source_digest(
        self,
        *,
        connection: sqlite3.Connection | None = None,
        recovery_end_date: str | None = None,
        include_historical_correction: bool = False,
    ) -> str:
        if connection is not None:
            sources = _functional_local_source_view(
                _source_rows(
                    connection,
                    recovery_end_date=recovery_end_date,
                    include_historical_correction=include_historical_correction,
                )
            )
            return "sha256:" + _hash(_guarded_local_sources(sources))
        with _connect(self.runtime.db_path) as conn:
            sources = _functional_local_source_view(
                _source_rows(
                    conn,
                    recovery_end_date=recovery_end_date,
                    include_historical_correction=include_historical_correction,
                )
            )
            return "sha256:" + _hash(_guarded_local_sources(sources))

    def _validate_emergency_correction_against_current(
        self,
        plan: Mapping[str, Any],
        *,
        connection: sqlite3.Connection,
        recovery_end_date: str,
    ) -> None:
        """Re-derive the only admissible frozen correction from current evidence."""

        sources = _functional_local_source_view(
            _source_rows(
                connection,
                recovery_end_date=recovery_end_date,
                include_historical_correction=True,
            )
        )
        cutover_row = connection.execute(
            "SELECT * FROM sheet_vitrina_v1_warehouse_functional_cutovers WHERE cutover_id=?",
            (FUNCTIONAL_CUTOVER_ID,),
        ).fetchone()
        if cutover_row is None:
            raise WarehouseFunctionalError("historical correction has no persisted cutover")
        expected_correction, expected_rows = _build_versioned_historical_correction(
            cutover=_cutover_public(cutover_row),
            opening_cost_map=_frozen_opening_cost_map_rows(connection),
            frozen_rows=sources.get("frozen_pre_cutover_wb_cost_projection") or [],
            correction_quantity_rows=sources.get(
                "historical_correction_wb_daily_quantities"
            )
            or [],
            downstream_rows=sources.get("downstream_cost_rows") or [],
            ready_snapshot_rows=sources.get(
                "historical_correction_ready_snapshots"
            )
            or [],
        )
        planned_correction = dict(plan.get("historical_correction") or {})
        correction_fingerprints = {
            str(value)
            for value in planned_correction.get("row_fingerprints") or []
        }
        planned_rows = [
            item
            for item in plan.get("historical_wb_cost_projection") or []
            if str(item.get("fingerprint") or "") in correction_fingerprints
        ]
        _validate_historical_correction_matches_derived(
            planned_correction=planned_correction,
            planned_rows=planned_rows,
            expected_correction=expected_correction,
            expected_rows=expected_rows,
        )

    def _wb_supply_source_digest(self, *, connection: sqlite3.Connection | None = None) -> str:
        if connection is not None:
            return "sha256:" + _hash(
                _current_wb_supply_revisions(connection)
            )
        with _connect(self.runtime.db_path) as conn:
            return "sha256:" + _hash(_current_wb_supply_revisions(conn))

    def _last_good_wb_payload(self) -> dict[str, Any]:
        with _connect(self.runtime.db_path) as conn:
            row = conn.execute(
                """SELECT snapshot.* FROM sheet_vitrina_v1_warehouse_wb_snapshots snapshot
                   JOIN sheet_vitrina_v1_warehouse_functional_versions version
                     ON version.version_id=snapshot.version_id
                   WHERE version.status='good'
                   ORDER BY version.effective_at DESC,snapshot.created_at DESC LIMIT 1"""
            ).fetchone()
        if row is None:
            raise WarehouseFunctionalError("no last-good WB snapshot is available")
        return {
            "snapshot_date": str(row["snapshot_date"]),
            "requested_nm_ids": _loads(row["requested_nm_ids_json"], []),
            "canonical_items": _loads(row["items_json"], []),
            "data": {
                "fetched_at": str(row["fetched_at"]),
                "pagination_complete": bool(row["pagination_complete"]),
                "page_count": int(row["page_count"]),
                "page_offsets": _loads(row["page_offsets_json"], []),
                "raw_rows_digest": str(row["raw_rows_digest"]),
                "rows": _loads(row["raw_rows_json"], []),
            },
        }

    def _upsert_supplier_flows(
        self,
        conn: sqlite3.Connection,
        lines: Iterable[Mapping[str, Any]],
        *,
        created_at: str,
    ) -> None:
        flows: dict[str, dict[str, str]] = {}
        for line in lines:
            if str(line.get("warehouse_key") or "") not in {STAGE_PRODUCTION, STAGE_CHINA_TO_FF}:
                continue
            provenance = dict(line.get("provenance") or {})
            for source in provenance.get("source_records") or []:
                flow_id = str(source.get("supplier_flow_id") or "")
                shipment_id = str(source.get("shipment_id") or "")
                if not flow_id or not shipment_id:
                    continue
                flows[flow_id] = {
                    "shipment_id": shipment_id,
                    "invoice_no": str(source.get("invoice_no") or ""),
                    "source_fingerprint": "sha256:" + _hash(source),
                }
        for flow_id, item in sorted(flows.items()):
            conn.execute(
                """INSERT INTO sheet_vitrina_v1_warehouse_supplier_flows(
                       supplier_flow_id,shipment_id,invoice_no,created_at,source_fingerprint
                   ) VALUES(?,?,?,?,?) ON CONFLICT(supplier_flow_id) DO UPDATE SET
                       invoice_no=excluded.invoice_no,source_fingerprint=excluded.source_fingerprint""",
                (
                    flow_id,
                    item["shipment_id"],
                    item["invoice_no"],
                    created_at,
                    item["source_fingerprint"],
                ),
            )

    def _insert_snapshot(self, conn: sqlite3.Connection, *, version_id: str, payload: Mapping[str, Any]) -> None:
        stored_snapshot_id = _stable_id(
            "wbsnapv",
            {"source_snapshot_id": payload["snapshot_id"], "version_id": version_id},
        )
        conn.execute(
            """INSERT INTO sheet_vitrina_v1_warehouse_wb_snapshots(
                   snapshot_id,version_id,fetched_at,snapshot_date,requested_nm_ids_json,
                   pagination_complete,page_count,page_offsets_json,raw_row_count,raw_rows_digest,
                   raw_rows_json,items_json,created_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                stored_snapshot_id,
                version_id,
                payload["fetched_at"],
                payload["snapshot_date"],
                _json(payload["requested_nm_ids"]),
                int(bool(payload["pagination_complete"])),
                int(payload["page_count"]),
                _json(payload["page_offsets"]),
                int(payload["raw_row_count"]),
                payload["raw_rows_digest"],
                _json(payload["raw_rows"]),
                _json(payload["items"]),
                self.timestamp_factory(),
            ),
        )
        compact_options = _compact_wb_option_read_model(payload)
        compact_etag = '"' + _hash(compact_options) + '"'
        conn.execute(
            """INSERT INTO sheet_vitrina_v1_warehouse_wb_option_read_models(
                   version_id,etag,payload_json,payload_bytes,created_at
               ) VALUES(?,?,?,?,?)""",
            (
                version_id,
                compact_etag,
                _json(compact_options),
                len(_json(compact_options).encode("utf-8")),
                self.timestamp_factory(),
            ),
        )

    def _insert_documents(
        self, conn: sqlite3.Connection, *, version_id: str, plan: Mapping[str, Any], created_at: str
    ) -> None:
        document_type = "functional_cutover" if plan["kind"] == "functional_cutover" else "warehouse_sync"
        for stage in STAGES:
            summary = plan["summaries"][stage]
            document_id = _stable_id(
                "whdoc",
                {"version_id": version_id, "warehouse_key": stage, "type": document_type},
            )
            source_fingerprint = "sha256:" + _hash(
                [item for item in plan["lines"] if item["warehouse_key"] == stage]
            )
            conn.execute(
                """INSERT INTO sheet_vitrina_v1_warehouse_functional_documents(
                       document_id,version_id,warehouse_key,document_type,occurred_at,source_id,
                       source_fingerprint,quantity,capital_rub,provenance_json,created_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    document_id,
                    version_id,
                    stage,
                    document_type,
                    created_at if document_type == "functional_cutover" else plan["captured_at"],
                    FUNCTIONAL_CUTOVER_ID if document_type == "functional_cutover" else plan["wb_snapshot"]["snapshot_id"],
                    source_fingerprint,
                    summary["quantity"],
                    summary.get("known_capital_rub", summary["capital_rub"]),
                    _json({"valuation_complete": summary.get("valuation_complete", True), "source_watermarks": plan["source_watermarks"], "quality": summary["quality"]}),
                    created_at,
                ),
            )
            for item in plan["lines"]:
                if item["warehouse_key"] != stage:
                    continue
                self._insert_document_line(
                    conn,
                    document_id=document_id,
                    version_id=version_id,
                    item=item,
                    created_at=created_at,
                )
        for item in plan.get("movement_documents") or []:
            document_id = _stable_id(
                "whdoc",
                {
                    "warehouse_key": item["warehouse_key"],
                    "type": item["document_type"],
                    "source_id": item["source_id"],
                    "source_fingerprint": item["source_fingerprint"],
                },
            )
            inserted = conn.execute(
                """INSERT OR IGNORE INTO sheet_vitrina_v1_warehouse_functional_documents(
                       document_id,version_id,warehouse_key,document_type,occurred_at,source_id,
                       source_fingerprint,quantity,capital_rub,provenance_json,created_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    document_id,
                    version_id,
                    item["warehouse_key"],
                    item["document_type"],
                    item["occurred_at"],
                    item["source_id"],
                    item["source_fingerprint"],
                    item["quantity"],
                    item["capital_rub"],
                    _json(item.get("provenance") or {}),
                    created_at,
                ),
            ).rowcount
            if not inserted:
                continue
            for line in item.get("lines") or []:
                self._insert_document_line(
                    conn,
                    document_id=document_id,
                    version_id=version_id,
                    item=line,
                    created_at=created_at,
                )

    @staticmethod
    def _insert_document_line(
        conn: sqlite3.Connection,
        *,
        document_id: str,
        version_id: str,
        item: Mapping[str, Any],
        created_at: str,
    ) -> None:
        nm_id = int(item["nm_id"])
        line_id = _stable_id("whdocline", {"document_id": document_id, "nm_id": nm_id})
        provenance = dict(item.get("provenance") or {})
        if "cost_covered_quantity" in item:
            provenance["cost_covered_quantity"] = item["cost_covered_quantity"]
            provenance["valuation_complete"] = _public_line_payload(item)["valuation_complete"]
        if str(item.get("quality") or "") and not str(provenance.get("quality") or ""):
            provenance["quality"] = str(item["quality"])
        conn.execute(
            """INSERT OR IGNORE INTO sheet_vitrina_v1_warehouse_functional_document_lines(
                   line_id,document_id,version_id,nm_id,quantity,wac_rub,capital_rub,
                   provenance_json,created_at
               ) VALUES(?,?,?,?,?,?,?,?,?)""",
            (
                line_id,
                document_id,
                version_id,
                nm_id,
                str(item["quantity"]),
                item.get("wac_rub"),
                str(item["capital_rub"]),
                _json(provenance),
                created_at,
            ),
        )


def ensure_warehouse_functional_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_warehouse_functional_cutovers(
            cutover_id TEXT PRIMARY KEY,cutover_at TEXT NOT NULL,status TEXT NOT NULL,
            plan_fingerprint TEXT NOT NULL UNIQUE,source_watermarks_json TEXT NOT NULL,
            absorbed_supply_revisions_json TEXT NOT NULL,backup_json TEXT NOT NULL,
            created_at TEXT NOT NULL,updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_warehouse_opening_cost_map(
            cutover_id TEXT NOT NULL REFERENCES sheet_vitrina_v1_warehouse_functional_cutovers(cutover_id),
            nm_id INTEGER NOT NULL,ff_unit_cost_rub TEXT NOT NULL,wb_unit_cost_rub TEXT NOT NULL,
            quality TEXT NOT NULL,provenance_json TEXT NOT NULL,fingerprint TEXT NOT NULL,
            created_at TEXT NOT NULL,PRIMARY KEY(cutover_id,nm_id)
        );
        CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_warehouse_wb_daily_cost(
            cutover_id TEXT NOT NULL,as_of_date TEXT NOT NULL,nm_id INTEGER NOT NULL,
            quantity TEXT NOT NULL,wac_rub TEXT NOT NULL,capital_rub TEXT NOT NULL,
            quality TEXT NOT NULL,provenance_json TEXT NOT NULL,fingerprint TEXT NOT NULL,
            created_at TEXT NOT NULL,PRIMARY KEY(cutover_id,as_of_date,nm_id)
        );
        CREATE INDEX IF NOT EXISTS warehouse_wb_daily_cost_by_date
        ON sheet_vitrina_v1_warehouse_wb_daily_cost(as_of_date,nm_id);
        CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_warehouse_wb_daily_cost_corrections(
            correction_id TEXT PRIMARY KEY,cutover_id TEXT NOT NULL,version_id TEXT NOT NULL,
            supersedes_plan_fingerprint TEXT NOT NULL,correction_plan_fingerprint TEXT NOT NULL UNIQUE,
            missing_dates_json TEXT NOT NULL,row_fingerprints_json TEXT NOT NULL,
            ready_snapshot_manifest_json TEXT NOT NULL,ready_snapshot_manifest_digest TEXT NOT NULL,
            provenance_json TEXT NOT NULL,
            backup_json TEXT NOT NULL,created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_warehouse_functional_versions(
            version_id TEXT PRIMARY KEY,cutover_id TEXT NOT NULL,version_kind TEXT NOT NULL,
            effective_at TEXT NOT NULL,status TEXT NOT NULL,plan_fingerprint TEXT NOT NULL UNIQUE,
            local_source_digest TEXT NOT NULL,source_watermarks_json TEXT NOT NULL,created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_warehouse_functional_active(
            slot INTEGER PRIMARY KEY CHECK(slot=1),version_id TEXT NOT NULL,updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_warehouse_functional_balances(
            version_id TEXT NOT NULL,warehouse_key TEXT NOT NULL,nm_id INTEGER NOT NULL,
            quantity TEXT NOT NULL,wac_rub TEXT,capital_rub TEXT NOT NULL,cost_covered_quantity TEXT NOT NULL,
            quality TEXT NOT NULL,certified INTEGER NOT NULL,wb_quantity TEXT NOT NULL,
            wb_in_way_to_client TEXT NOT NULL,wb_in_way_from_client TEXT NOT NULL,
            provenance_json TEXT NOT NULL,PRIMARY KEY(version_id,warehouse_key,nm_id)
        );
        CREATE INDEX IF NOT EXISTS warehouse_functional_balance_stage
        ON sheet_vitrina_v1_warehouse_functional_balances(version_id,warehouse_key,nm_id);
        CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_warehouse_functional_ff_reservations(
            version_id TEXT NOT NULL,supply_id TEXT NOT NULL,nm_id INTEGER NOT NULL,
            quantity TEXT NOT NULL,PRIMARY KEY(version_id,supply_id,nm_id)
        );
        CREATE INDEX IF NOT EXISTS warehouse_functional_ff_reservation_stage
        ON sheet_vitrina_v1_warehouse_functional_ff_reservations(version_id,nm_id,supply_id);
        CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_warehouse_supplier_cost_states(
            version_id TEXT NOT NULL,shipment_id TEXT NOT NULL,
            source_fingerprint TEXT NOT NULL,calculation_fingerprint TEXT NOT NULL,
            expenses_complete INTEGER NOT NULL,calculation_available INTEGER NOT NULL,
            created_at TEXT NOT NULL,PRIMARY KEY(version_id,shipment_id)
        );
        CREATE INDEX IF NOT EXISTS warehouse_supplier_cost_state_shipment
        ON sheet_vitrina_v1_warehouse_supplier_cost_states(shipment_id,version_id);
        CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_warehouse_supplier_cost_state_replays(
            replay_id TEXT PRIMARY KEY,version_id TEXT NOT NULL,sequence_no INTEGER NOT NULL,
            supersedes_version_plan_fingerprint TEXT NOT NULL,
            replay_plan_fingerprint TEXT NOT NULL UNIQUE,source_manifest_digest TEXT NOT NULL,
            target_shipment_ids_json TEXT NOT NULL,state_fingerprints_json TEXT NOT NULL,
            provenance_json TEXT NOT NULL,backup_json TEXT NOT NULL,created_at TEXT NOT NULL,
            UNIQUE(version_id,sequence_no)
        );
        CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_warehouse_supplier_cost_state_corrections(
            correction_id TEXT PRIMARY KEY,replay_id TEXT NOT NULL,version_id TEXT NOT NULL,
            shipment_id TEXT NOT NULL,source_fingerprint TEXT NOT NULL,
            calculation_fingerprint TEXT NOT NULL,expenses_complete INTEGER NOT NULL,
            calculation_available INTEGER NOT NULL,supersedes_state_fingerprint TEXT NOT NULL,
            state_fingerprint TEXT NOT NULL,created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS warehouse_supplier_cost_state_correction_lookup
        ON sheet_vitrina_v1_warehouse_supplier_cost_state_corrections(
            version_id,shipment_id,replay_id
        );
        CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_warehouse_supplier_cost_state_replay_rollbacks(
            rollback_id TEXT PRIMARY KEY,replay_id TEXT NOT NULL UNIQUE,
            replay_plan_fingerprint TEXT NOT NULL,rollback_fingerprint TEXT NOT NULL UNIQUE,
            reason TEXT NOT NULL,primary_source_digest TEXT NOT NULL,
            backup_json TEXT NOT NULL,created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_warehouse_wb_snapshots(
            snapshot_id TEXT PRIMARY KEY,version_id TEXT NOT NULL,fetched_at TEXT NOT NULL,
            snapshot_date TEXT NOT NULL,requested_nm_ids_json TEXT NOT NULL,pagination_complete INTEGER NOT NULL,
            page_count INTEGER NOT NULL,page_offsets_json TEXT NOT NULL,raw_row_count INTEGER NOT NULL,
            raw_rows_digest TEXT NOT NULL,raw_rows_json TEXT NOT NULL,items_json TEXT NOT NULL,created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_warehouse_wb_option_read_models(
            version_id TEXT PRIMARY KEY,etag TEXT NOT NULL,payload_json TEXT NOT NULL,
            payload_bytes INTEGER NOT NULL,created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_warehouse_unmatched_doprinato(
            unmatched_id TEXT PRIMARY KEY,version_id TEXT NOT NULL,source_id TEXT NOT NULL,
            business_date TEXT,nm_id INTEGER NOT NULL,quantity TEXT NOT NULL,matched_quantity TEXT NOT NULL,
            reason TEXT NOT NULL,provenance_json TEXT NOT NULL,created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_warehouse_functional_events(
            event_id TEXT PRIMARY KEY,version_id TEXT NOT NULL,event_type TEXT NOT NULL,source_id TEXT NOT NULL,
            source_fingerprint TEXT NOT NULL,business_date TEXT,nm_id INTEGER NOT NULL,quantity TEXT NOT NULL,
            capital_rub TEXT NOT NULL,provenance_json TEXT NOT NULL,created_at TEXT NOT NULL,
            UNIQUE(event_type,source_fingerprint,nm_id)
        );
        CREATE INDEX IF NOT EXISTS warehouse_functional_event_cost_lookup
        ON sheet_vitrina_v1_warehouse_functional_events(event_type,nm_id,business_date);
        CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_warehouse_functional_documents(
            document_id TEXT PRIMARY KEY,version_id TEXT NOT NULL,warehouse_key TEXT NOT NULL,
            document_type TEXT NOT NULL,occurred_at TEXT NOT NULL,source_id TEXT NOT NULL,
            source_fingerprint TEXT NOT NULL,quantity TEXT NOT NULL,capital_rub TEXT NOT NULL,
            provenance_json TEXT NOT NULL,created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_warehouse_functional_document_lines(
            line_id TEXT PRIMARY KEY,document_id TEXT NOT NULL,version_id TEXT NOT NULL,
            nm_id INTEGER NOT NULL,quantity TEXT NOT NULL,wac_rub TEXT,capital_rub TEXT NOT NULL,
            provenance_json TEXT NOT NULL,created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS warehouse_functional_document_lines_document
        ON sheet_vitrina_v1_warehouse_functional_document_lines(document_id,nm_id);
        CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_warehouse_functional_read_models(
            version_id TEXT NOT NULL,warehouse_key TEXT NOT NULL,
            etag TEXT NOT NULL,payload_json TEXT NOT NULL,payload_bytes INTEGER NOT NULL,
            created_at TEXT NOT NULL,PRIMARY KEY(version_id,warehouse_key)
        );
        CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_warehouse_supplier_flows(
            supplier_flow_id TEXT PRIMARY KEY,shipment_id TEXT NOT NULL UNIQUE,invoice_no TEXT,
            created_at TEXT NOT NULL,source_fingerprint TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_warehouse_wb_sync_status(
            slot INTEGER PRIMARY KEY CHECK(slot=1),last_attempt_at TEXT,last_success_at TEXT,
            last_error TEXT,active_version_id TEXT,updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_warehouse_targeted_recalc_queue(
            queue_id TEXT PRIMARY KEY,stable_source_id TEXT NOT NULL,source_revision TEXT NOT NULL,
            effective_date TEXT NOT NULL,affected_nm_ids_json TEXT NOT NULL,status TEXT NOT NULL,
            requested_at TEXT NOT NULL,started_at TEXT,finished_at TEXT,error TEXT,
            UNIQUE(stable_source_id,source_revision)
        );
        """
    )
    ensure_functional_version_business_time_schema(conn)
    ensure_wb_supply_box_correction_schema(conn)
    ensure_archival_estimate_schema(conn)
    from packages.application.warehouse_business_projection import (
        ensure_warehouse_projection_source_outbox,
    )

    ensure_warehouse_projection_source_outbox(conn)
    from packages.application.ready_publication import ensure_material_revisions
    ensure_material_revisions(conn)


# The same numeric native operands are retained by operator publication proof.
_DOWNSTREAM_COST_ROWS_SQL = 'SELECT wb_supply_id,nm_id,accepted_qty quantity,accepted_date,supply_date,sku_ff_unit_cost_rub ff_unit_cost_rub,transit_cost_status,transit_per_unit_rub,qty_denominator,ff_services_amount_total,ff_storage_amount_total,ff_services_per_unit_rub,ff_storage_per_unit_rub,pre_acceptance_unit_cost_rub,wb_acceptance_amount_total,wb_acceptance_per_accepted_unit_rub,our_wb_unit_cost_rub wb_unit_cost_rub,source_status,component_status_json,inputs_hash FROM sheet_vitrina_v1_wb_supply_cost_layers WHERE is_current=1 ORDER BY wb_supply_id,nm_id'


def _source_rows(
    conn: sqlite3.Connection,
    *,
    recovery_end_date: str | None = None,
    include_historical_correction: bool = False,
) -> dict[str, Any]:
    tables = {str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    required = {
        "sheet_vitrina_v1_supplier_shipments",
        "sheet_vitrina_v1_supplier_shipment_lines",
        "sheet_vitrina_v1_cny_ledger_operations",
        "sheet_vitrina_v1_supplier_financial_documents",
        "sheet_vitrina_v1_supplier_financial_expense_lines",
        "sheet_vitrina_v1_ff_stock_operations",
        "sheet_vitrina_v1_ff_stock_operation_lines",
        "sheet_vitrina_v1_ff_stock_reservation_operations",
        "sheet_vitrina_v1_ff_stock_reservation_lines",
        "sheet_vitrina_v1_ff_stock_wb_auto_writeoff_checkpoint",
        "sheet_vitrina_v1_wb_supplies",
        "sheet_vitrina_v1_wb_supply_cost_layers",
        "sheet_vitrina_v1_fulfillment_service_uploads",
        "sheet_vitrina_v1_fulfillment_service_lines",
        "sheet_vitrina_v1_canonical_cost_baseline_versions",
        "sheet_vitrina_v1_canonical_cost_baseline_lines",
        "sheet_vitrina_v1_canonical_cost_daily_state",
        "sheet_vitrina_v1_supplier_ff_cost_layer_lines",
        "sheet_vitrina_v1_nomenclature_items",
        "sheet_vitrina_v1_warehouse_archival_estimate_versions",
        "sheet_vitrina_v1_warehouse_archival_estimate_rows",
        "sheet_vitrina_v1_warehouse_archival_estimate_active",
    }
    missing = sorted(required - tables)
    if missing:
        raise WarehouseFunctionalError("required source tables are missing: " + ",".join(missing))
    baseline = conn.execute(
        "SELECT * FROM sheet_vitrina_v1_canonical_cost_baseline_versions WHERE is_current=1"
    ).fetchone()
    if baseline is None:
        raise WarehouseFunctionalError("frozen canonical baseline is not materialized")
    report = _loads(baseline["report_json"], {})
    primary_id = str(baseline["primary_shipment_id"])
    cutover_row = conn.execute(
        "SELECT cutover_at FROM sheet_vitrina_v1_warehouse_functional_cutovers WHERE cutover_id=?",
        (FUNCTIONAL_CUTOVER_ID,),
    ).fetchone()
    recovery_boundary = (
        _business_date_value(cutover_row["cutover_at"])
        if cutover_row is not None
        else str(recovery_end_date or "")[:10]
    )
    if not recovery_boundary:
        latest_snapshot = conn.execute(
            "SELECT MAX(as_of_date) AS as_of_date FROM sheet_vitrina_v1_ready_snapshots"
        ).fetchone()
        recovery_boundary = str(
            latest_snapshot["as_of_date"]
            if latest_snapshot is not None and latest_snapshot["as_of_date"]
            else date.today().isoformat()
        )[:10]
    queries = {
        "shipments": "SELECT * FROM sheet_vitrina_v1_supplier_shipments ORDER BY shipment_id",
        "shipment_lines": "SELECT * FROM sheet_vitrina_v1_supplier_shipment_lines ORDER BY shipment_id,sort_order,line_id",
        "cny_operations": "SELECT * FROM sheet_vitrina_v1_cny_ledger_operations ORDER BY sequence_key,operation_id",
        "financial_documents": "SELECT * FROM sheet_vitrina_v1_supplier_financial_documents ORDER BY document_date,document_id",
        "financial_expense_lines": "SELECT * FROM sheet_vitrina_v1_supplier_financial_expense_lines ORDER BY supplier_order_id,financial_document_id,sort_order,line_id",
        "ff_operations": "SELECT * FROM sheet_vitrina_v1_ff_stock_operations ORDER BY created_at,operation_id",
        "ff_lines": "SELECT * FROM sheet_vitrina_v1_ff_stock_operation_lines ORDER BY operation_id,line_no",
        "ff_reservation_operations": "SELECT * FROM sheet_vitrina_v1_ff_stock_reservation_operations ORDER BY created_at,operation_id",
        "ff_reservation_lines": "SELECT * FROM sheet_vitrina_v1_ff_stock_reservation_lines ORDER BY operation_id,line_no",
        "ff_auto_writeoff_checkpoint": "SELECT * FROM sheet_vitrina_v1_ff_stock_wb_auto_writeoff_checkpoint ORDER BY slot",
        "wb_supplies": "SELECT * FROM sheet_vitrina_v1_wb_supplies ORDER BY supply_id",
        "fulfillment_service_uploads": "SELECT * FROM sheet_vitrina_v1_fulfillment_service_uploads ORDER BY upload_id",
        "fulfillment_service_lines": "SELECT * FROM sheet_vitrina_v1_fulfillment_service_lines ORDER BY upload_id,row_index,id",
        "nomenclature_purchase_prices": "SELECT item_id,nm_id,purchase_price_yuan,updated_at FROM sheet_vitrina_v1_nomenclature_items WHERE is_active=1 AND nm_id IS NOT NULL ORDER BY nm_id,item_id",
        "downstream_cost_rows": _DOWNSTREAM_COST_ROWS_SQL,
        "historical_wb_daily_quantities": "SELECT as_of_date,nm_id,physical_quantity FROM sheet_vitrina_v1_canonical_cost_daily_state WHERE stage='WB' AND as_of_date>='2026-07-01' ORDER BY as_of_date,nm_id",
        "archival_estimate_active": "SELECT version.version_id,version.effective_date,version.unit_cost_rub,version.quality,version.owner_approval_reference,version.manifest_digest,version.production_dry_run_plan_sha256,version.source_digest,version.plan_fingerprint,row.nm_id,row.unit_cost_rub row_unit_cost_rub,row.quality row_quality,row.lineage_json,row.row_fingerprint FROM sheet_vitrina_v1_warehouse_archival_estimate_active active JOIN sheet_vitrina_v1_warehouse_archival_estimate_versions version ON version.version_id=active.version_id JOIN sheet_vitrina_v1_warehouse_archival_estimate_rows row ON row.version_id=version.version_id WHERE active.slot=1 ORDER BY row.nm_id",
        "targeted_recalc_requests": "SELECT queue_id,stable_source_id,source_revision,effective_date,affected_nm_ids_json,status,requested_at,started_at FROM sheet_vitrina_v1_warehouse_targeted_recalc_queue WHERE status IN ('queued','running') ORDER BY requested_at,queue_id",
        "box_corrections": f"SELECT * FROM {BOX_CORRECTION_TABLE} WHERE status='applied' ORDER BY supply_id,applied_at,correction_id",
    }
    if "sheet_vitrina_v1_cny_documents" in tables:
        queries["cny_documents"] = (
            "SELECT * FROM sheet_vitrina_v1_cny_documents "
            "ORDER BY operation_date,operation_datetime,document_id"
        )
    if "sheet_vitrina_v1_supplier_bank_operation_assignments" in tables:
        queries["bank_operation_assignments"] = (
            "SELECT * FROM sheet_vitrina_v1_supplier_bank_operation_assignments "
            "ORDER BY supplier_order_id,semantic_operation_id"
        )
    if "sheet_vitrina_v1_supplier_payment_fee_confirmations" in tables:
        queries["payment_fee_confirmations"] = (
            "SELECT * FROM sheet_vitrina_v1_supplier_payment_fee_confirmations "
            "ORDER BY supplier_order_id,payment_document_id,confirmation_id"
        )
    if "sheet_vitrina_v1_ff_guided_acceptance_replays" in tables:
        queries["guided_acceptance_replays"] = (
            "SELECT * FROM sheet_vitrina_v1_ff_guided_acceptance_replays "
            "ORDER BY replayed_at,request_id"
        )
    if "sheet_vitrina_v1_ff_guided_acceptance_recoveries" in tables:
        queries["guided_acceptance_recoveries"] = (
            "SELECT * FROM sheet_vitrina_v1_ff_guided_acceptance_recoveries "
            "ORDER BY recovered_at,recovery_request_id"
        )
    if "sheet_vitrina_v1_ff_pool_feature_epochs" in tables:
        queries["ff_pool_feature_epochs"] = (
            "SELECT epoch,writer_enabled,reader_enabled,source_revision,created_at "
            "FROM sheet_vitrina_v1_ff_pool_feature_epochs ORDER BY epoch"
        )
    if "sheet_vitrina_v1_ff_pool_cutover_manifests" in tables:
        queries["ff_pool_cutover_manifests"] = (
            "SELECT cutover_id,manifest_digest,deployed_sha,cutover_at,business_date,"
            "feature_epoch,aggregate_revision,detail_digest,opening_document_id "
            "FROM sheet_vitrina_v1_ff_pool_cutover_manifests "
            "ORDER BY cutover_at,cutover_id"
        )
    if "sheet_vitrina_v1_ff_pool_balances" in tables:
        queries["ff_pool_balances"] = (
            "SELECT facility_id,pool,nm_id,projection_epoch,quantity,capital_rub,"
            "wac_rub,source_watermark,updated_at "
            "FROM sheet_vitrina_v1_ff_pool_balances "
            "ORDER BY facility_id,pool,nm_id"
        )
    result = {
        key: [dict(row) for row in conn.execute(sql).fetchall()]
        for key, sql in queries.items()
    }
    from packages.application.supplier_invoice_versions import select_sources
    select_sources(conn, result, day=recovery_end_date)
    from packages.application.fbo_dispatch_valuation import capture_warehouse_replay
    capture_warehouse_replay(conn, result)
    from packages.application.fbo_supply_lifecycle import pending_warehouse_dispatches
    pending_dispatches = pending_warehouse_dispatches(conn)
    if pending_dispatches:
        result["pending_fbo_dispatches"] = pending_dispatches
    if "sheet_vitrina_v1_ff_pool_current_supply_close_receipts" in tables:
        from packages.application.current_fbo_supply_cost_source import capture_warehouse_closures
        closures=capture_warehouse_closures(conn)
        if closures:
            # Included unchanged by _guarded_local_sources in capture/apply CAS.
            # Absent/empty receipt tables preserve legacy source digests.
            result["current_fbo_warehouse_closures"]=closures
    from packages.application.fbo_forward_costs import capture as capture_forward_costs
    forward_cost_state = capture_forward_costs(conn)
    if forward_cost_state:
        result["fbo_forward_cost_policy"] = forward_cost_state
        from packages.application.fbo_supply_lifecycle import unposted_warehouse_shortages
        shortages = unposted_warehouse_shortages(conn)
        if shortages:
            result["unposted_fbo_shortages"] = shortages
    result["ff_operations"] = sorted(
        result["ff_operations"],
        key=_ff_operation_replay_sort_key,
    )
    result.setdefault("cny_documents", [])
    result.setdefault("guided_acceptance_replays", [])
    result.setdefault("guided_acceptance_recoveries", [])
    result.setdefault("ff_pool_feature_epochs", [])
    result.setdefault("ff_pool_cutover_manifests", [])
    result.setdefault("ff_pool_balances", [])
    ready_snapshots, frozen_projection = _historical_recovery_source_rows(
        conn,
        cutover_at=(str(cutover_row["cutover_at"]) if cutover_row is not None else ""),
        recovery_boundary=recovery_boundary,
    )
    result["ready_snapshots"] = ready_snapshots
    result["frozen_pre_cutover_wb_cost_projection"] = frozen_projection
    correction_missing_dates = (
        _missing_pre_cutover_historical_dates(
            frozen_projection,
            cutover_date=_business_date_value(cutover_row["cutover_at"]),
        )
        if cutover_row is not None
        else []
    )
    result["historical_correction_ready_snapshots"] = (
        _ready_snapshot_historical_correction_rows(
            conn,
            missing_dates=correction_missing_dates,
        )
        if include_historical_correction
        and cutover_row is not None
        and correction_missing_dates
        else []
    )
    result["historical_correction_missing_dates"] = correction_missing_dates
    result["primary_cost_rows"] = [dict(row) for row in conn.execute(
        """SELECT line.nm_id,line.qty,line.invoice_unit_price_cny,line.sku_ff_unit_cost_rub,
                  line.layer_line_id,line.source_status
           FROM sheet_vitrina_v1_supplier_ff_cost_layer_lines line
           WHERE line.supplier_shipment_id=? AND line.nm_id IS NOT NULL ORDER BY line.nm_id""",
        (primary_id,),
    ).fetchall()]
    result["primary_identity"] = {
        "shipment_id": primary_id,
        "accepted_ff_date": str(baseline["primary_accepted_ff_date"]),
        "baseline_fingerprint": str(baseline["fingerprint"]),
        "ff_cost_layer_id": str((report.get("primary_shipment") or {}).get("ff_cost_layer_id") or ""),
    }
    return result


def _ready_snapshot_recovery_rows(
    conn: sqlite3.Connection,
    *,
    recovery_boundary: str,
) -> list[dict[str, Any]]:
    """Load only snapshots that can contribute an exact pre-cutover column.

    The outer snapshot date is capped at the immutable cutover boundary, so
    daily post-cutover snapshots cannot make the hourly source scan grow.
    """

    return [
        dict(row)
        for row in conn.execute(
            """SELECT snapshot.bundle_version,snapshot.as_of_date,snapshot.activated_at,
                      snapshot.refreshed_at,snapshot.plan_json
               FROM sheet_vitrina_v1_ready_snapshots snapshot
               WHERE snapshot.as_of_date <= ?
                 AND json_valid(snapshot.plan_json)
                 AND EXISTS (
                       SELECT 1
                       FROM json_each(snapshot.plan_json, '$.date_columns') day
                       WHERE CAST(day.value AS TEXT) >= '2026-07-01'
                         AND CAST(day.value AS TEXT) < ?
                 )
               ORDER BY snapshot.activated_at,snapshot.refreshed_at,
                        snapshot.as_of_date,snapshot.bundle_version""",
            (recovery_boundary, recovery_boundary),
        ).fetchall()
    ]


def _ready_snapshot_historical_correction_rows(
    conn: sqlite3.Connection,
    *,
    missing_dates: Iterable[str],
) -> list[dict[str, Any]]:
    """Load every persisted bundle carrying an exact missing-date column.

    Unlike the ordinary pre-cutover source scan, the outer snapshot date is not
    a business-date boundary here: a later publication may legitimately retain
    the only persisted exact column for a date omitted by cutover.
    """

    dates = sorted({str(value or "")[:10] for value in missing_dates if value})
    if not dates:
        return []
    placeholders = ",".join("?" for _ in dates)
    return [
        dict(row)
        for row in conn.execute(
            f"""SELECT snapshot.bundle_version,snapshot.as_of_date,snapshot.activated_at,
                       snapshot.refreshed_at,snapshot.plan_json
                FROM sheet_vitrina_v1_ready_snapshots snapshot
                WHERE json_valid(snapshot.plan_json)
                  AND EXISTS (
                        SELECT 1
                        FROM json_each(snapshot.plan_json, '$.date_columns') day
                        WHERE CAST(day.value AS TEXT) IN ({placeholders})
                  )
                ORDER BY snapshot.activated_at,snapshot.refreshed_at,
                         snapshot.as_of_date,snapshot.bundle_version""",
            dates,
        ).fetchall()
    ]


def _historical_recovery_source_rows(
    conn: sqlite3.Connection,
    *,
    cutover_at: str,
    recovery_boundary: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Select mutable snapshot evidence only before the immutable cutover."""

    if not str(cutover_at or "").strip():
        return (
            _ready_snapshot_recovery_rows(
                conn,
                recovery_boundary=recovery_boundary,
            ),
            [],
        )
    # Ready snapshots can legitimately be republished for old outer dates.
    # After cutover they are no longer an admissible historical input: the
    # versioned daily rows written by cutover are the immutable replay boundary.
    return (
        [],
        _frozen_pre_cutover_wb_cost_projection(
            conn,
            cutover_date=_business_date_value(cutover_at),
        ),
    )


def _canonical_daily_projection_rows(
    rows: Iterable[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Normalize derived daily rows for immutable-history comparisons."""

    result = [
        {
            "as_of_date": str(item.get("as_of_date") or "")[:10],
            "nm_id": int(item.get("nm_id") or 0),
            "quantity": str(item.get("quantity") or "0"),
            "wac_rub": str(item.get("wac_rub") or "0"),
            "capital_rub": str(item.get("capital_rub") or "0"),
            "quality": str(item.get("quality") or ""),
            "provenance": dict(item.get("provenance") or {}),
            "fingerprint": str(item.get("fingerprint") or ""),
        }
        for item in rows
    ]
    return sorted(result, key=lambda item: (item["as_of_date"], item["nm_id"]))


def _frozen_pre_cutover_wb_cost_projection(
    conn: sqlite3.Connection,
    *,
    cutover_date: str,
) -> list[dict[str, Any]]:
    rows = conn.execute(
        """SELECT as_of_date,nm_id,quantity,wac_rub,capital_rub,quality,
                  provenance_json,fingerprint
           FROM sheet_vitrina_v1_warehouse_wb_daily_cost
           WHERE cutover_id=? AND as_of_date<?
           ORDER BY as_of_date,nm_id""",
        (FUNCTIONAL_CUTOVER_ID, str(cutover_date)[:10]),
    ).fetchall()
    return _canonical_daily_projection_rows(
        {
            **dict(row),
            "provenance": _loads(row["provenance_json"], {}),
        }
        for row in rows
    )


def _frozen_opening_cost_map_rows(
    conn: sqlite3.Connection,
) -> list[dict[str, Any]]:
    rows = [
        {
            **dict(row),
            "provenance": _loads(row["provenance_json"], {}),
        }
        for row in conn.execute(
            """SELECT nm_id,ff_unit_cost_rub,wb_unit_cost_rub,quality,
                      provenance_json,fingerprint
               FROM sheet_vitrina_v1_warehouse_opening_cost_map
               WHERE cutover_id=? ORDER BY nm_id""",
            (FUNCTIONAL_CUTOVER_ID,),
        ).fetchall()
    ]
    return overlay_opening_cost_rows(conn, rows)


def _merge_historical_wb_quantity_evidence(
    *,
    canonical_rows: Iterable[Mapping[str, Any]],
    ready_snapshot_rows: Iterable[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Fill exact historical WB quantity dates from persisted ready columns.

    Canonical daily rows remain first priority.  A ready snapshot is used only
    for an exact ``stock_total`` column that was already materialized for the
    requested business date; no current value or preceding date is carried
    backward or forward.
    """

    merged: dict[tuple[str, int], dict[str, Any]] = {}
    ordered_snapshots = sorted(
        (dict(item) for item in ready_snapshot_rows),
        key=lambda item: (
            str(item.get("activated_at") or ""),
            str(item.get("refreshed_at") or ""),
            str(item.get("as_of_date") or ""),
            str(item.get("bundle_version") or ""),
        ),
    )
    for raw_snapshot in ordered_snapshots:
        plan_json = str(raw_snapshot.get("plan_json") or "")
        plan = _loads(plan_json, {})
        if not isinstance(plan, Mapping):
            continue
        dates = [str(value or "") for value in plan.get("date_columns") or []]
        data_sheet = next(
            (
                item
                for item in plan.get("sheets") or []
                if isinstance(item, Mapping)
                and str(item.get("sheet_name") or "") == "DATA_VITRINA"
            ),
            None,
        )
        if not dates or not isinstance(data_sheet, Mapping):
            continue
        snapshot_fingerprint = "sha256:" + hashlib.sha256(plan_json.encode("utf-8")).hexdigest()
        for row in data_sheet.get("rows") or []:
            if not isinstance(row, list) or len(row) < 2:
                continue
            row_id = str(row[1] or "")
            if not row_id.startswith("SKU:") or not row_id.endswith("|stock_total"):
                continue
            try:
                nm_id = int(row_id[len("SKU:") : -len("|stock_total")])
            except ValueError:
                continue
            if nm_id <= 0:
                continue
            for index, day in enumerate(dates):
                if day < "2026-07-01" or len(row) <= 2 + index:
                    continue
                quantity = _optional_decimal(row[2 + index])
                if quantity is None or quantity < ZERO:
                    continue
                merged[(day, nm_id)] = {
                    "as_of_date": day,
                    "nm_id": nm_id,
                    "physical_quantity": _text(quantity),
                    "quantity_provenance": {
                        "source": "persisted_ready_snapshot_exact_column",
                        "metric_key": "stock_total",
                        "column_date": day,
                        "snapshot_as_of_date": str(raw_snapshot.get("as_of_date") or ""),
                        "bundle_version": str(raw_snapshot.get("bundle_version") or ""),
                        "snapshot_plan_fingerprint": snapshot_fingerprint,
                    },
                }
    for row in canonical_rows:
        day = str(row.get("as_of_date") or "")[:10]
        nm_id = int(row.get("nm_id") or 0)
        if day < "2026-07-01" or nm_id <= 0:
            continue
        merged[(day, nm_id)] = {
            **dict(row),
            "as_of_date": day,
            "nm_id": nm_id,
            "quantity_provenance": {
                "source": "canonical_cost_daily_state",
                "stage": "WB",
                "as_of_date": day,
            },
        }
    return [merged[key] for key in sorted(merged)]


def _coherent_historical_wb_quantity_evidence(
    ready_snapshot_rows: Iterable[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Materialize each date only from its selected single coherent column."""

    result: list[dict[str, Any]] = []
    for day, cells in sorted(
        _latest_exact_stock_total_cells_by_date(ready_snapshot_rows).items()
    ):
        if not cells or any(
            cell.get("quantity") is None or _decimal(cell.get("quantity")) < ZERO
            for cell in cells.values()
        ):
            continue
        for nm_id, cell in sorted(cells.items()):
            quantity = _decimal(cell["quantity"])
            result.append(
                {
                    "as_of_date": day,
                    "nm_id": nm_id,
                    "physical_quantity": _text(quantity),
                    "quantity_provenance": dict(cell.get("provenance") or {}),
                }
            )
    return result


def _awaits_fbo_dispatch(record, goods, permission):
    """A permission to ship enters transit only after a physical dispatch."""
    if not permission or int(record["status_id"]) != 3 or record["cache_key"] != permission["cache_key"]:
        return False
    if _is_doprinato(record) or record.get("fact_date") or _decimal(record.get("accepted_quantity")) != ZERO:
        return False
    quantities = {}
    for good in goods:
        if good["accepted_quantity"] in (None, "") or _decimal(good["accepted_quantity"]) != ZERO:
            return False
        nm = str(good["nm_id"])
        quantities[nm] = quantities.get(nm, ZERO) + _decimal(good["quantity"])
    return bool(quantities) and quantities == permission["composition"]


def _wb_supplies_for_current_replay(capture):
    # Only verified, source-revision-bound current closeout receipts grant this
    # exception. Their native FF debit remains in the fold; WB stock/cost was
    # already observed and must not acquire historical acceptance layers.
    closed={row['supply_id'] for row in capture.get('current_fbo_warehouse_closures') or []}
    return [row for row in capture['wb_supplies']
            if str(_normalized_wb_record(row).get('supply_id') or '') not in closed]


def _functional_local_source_view(sources: Mapping[str, Any]) -> dict[str, Any]:
    """Return the deterministic source representation used by plan and apply.

    Exact period columns are a derived view of persisted ready snapshots.  Both
    the dry-run capture and the optimistic apply gate must hash that same view;
    hashing raw canonical rows at apply would reject an unchanged reviewed plan.
    """

    normalized = dict(sources)
    corrections_by_supply = {
        str(item.get("supply_id") or ""): dict(item)
        for item in normalized.get("box_corrections") or []
    }
    corrected_supplies: list[dict[str, Any]] = []
    for raw_supply in normalized.get("wb_supplies") or []:
        supply = dict(raw_supply)
        correction = corrections_by_supply.get(str(supply.get("supply_id") or ""))
        if correction is not None:
            composition = {
                int(key): int(value)
                for key, value in _loads(
                    correction.get("corrected_composition_json"), {}
                ).items()
            }
            goods = (
                list(supply.get("raw_goods") or [])
                if isinstance(supply.get("raw_goods"), list)
                else _loads(supply.get("raw_goods_json"), [])
            )
            from packages.application.wb_goods_identity import resolved_goods
            adjusted = corrected_goods(goods, composition, identified_goods=resolved_goods(supply, goods, strict=True))
            supply["raw_goods"] = adjusted
            supply["raw_goods_json"] = _json(adjusted)
            supply["box_correction"] = {
                "correction_id": str(correction.get("correction_id") or ""),
                "plan_fingerprint": str(
                    correction.get("plan_fingerprint") or ""
                ),
            }
        corrected_supplies.append(supply)
    normalized["wb_supplies"] = corrected_supplies
    active_financial_documents = [
        dict(item)
        for item in normalized.get("financial_documents") or []
        if str(item.get("parse_status") or "") != "excluded"
    ]
    active_financial_document_ids = {
        str(item.get("document_id") or "") for item in active_financial_documents
    }
    normalized["financial_documents"] = active_financial_documents
    normalized["financial_expense_lines"] = [
        dict(item)
        for item in normalized.get("financial_expense_lines") or []
        if str(item.get("financial_document_id") or "")
        in active_financial_document_ids
    ]
    normalized["historical_wb_daily_quantities"] = _merge_historical_wb_quantity_evidence(
        canonical_rows=normalized.get("historical_wb_daily_quantities") or [],
        ready_snapshot_rows=normalized.get("ready_snapshots") or [],
    )
    correction_quantities = (
        # A post-cutover correction is deliberately narrower than the normal
        # canonical replay. Every date comes from one selected coherent exact
        # column; neither canonical rows nor per-SKU snapshot stitching enter.
        _coherent_historical_wb_quantity_evidence(
            normalized.get("historical_correction_ready_snapshots") or []
        )
    )
    missing_dates_value = normalized.get("historical_correction_missing_dates")
    if missing_dates_value is not None:
        missing_dates = {str(value or "")[:10] for value in missing_dates_value or []}
        correction_quantities = [
            item
            for item in correction_quantities
            if str(item.get("as_of_date") or "")[:10] in missing_dates
        ]
    normalized["historical_correction_wb_daily_quantities"] = correction_quantities
    normalized.setdefault("ready_snapshots", [])
    normalized.setdefault("historical_correction_ready_snapshots", [])
    normalized.setdefault("historical_correction_missing_dates", [])
    return normalized


def _guarded_local_sources(sources: Mapping[str, Any]) -> dict[str, Any]:
    """Apply guard for production sources that cutover is not allowed to mutate.

    Fresh WB supply evidence is captured into the reviewed plan from a disposable
    coherent database copy.  Its own digest stays in the plan, while all other
    supplier/CNY/financial/FF/cost evidence is optimistically rechecked against
    production immediately before atomic apply.
    """

    return {
        key: value
        for key, value in sources.items()
        if key
        not in {
            "wb_supplies",
            "downstream_cost_rows",
            # Raw ready-snapshot JSON contains unrelated publication rows and
            # metadata. The derived exact-column view below is the only
            # correction evidence consumed by arithmetic and therefore the
            # only snapshot state admitted to the optimistic drift digest.
            "historical_correction_ready_snapshots",
        }
    }


def _current_ff_pool_projection(
    capture: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Return the active post-cutover FF aggregate from exact pool detail.

    The append-only legacy FF ledger remains necessary for historical replay
    and WB-supply outbound cost evidence.  Once the separately owner-gated
    facility/pool cutover is active, however, physical FF truth is the current
    facility x FBS/FBO balance set.  Hourly functional publication must not
    discard FBS lifecycle debits by rebuilding the public aggregate from the
    legacy ledger alone.
    """

    manifests = [dict(item) for item in capture.get("ff_pool_cutover_manifests") or []]
    balances = [dict(item) for item in capture.get("ff_pool_balances") or []]
    epochs = [dict(item) for item in capture.get("ff_pool_feature_epochs") or []]
    if not manifests:
        if balances:
            raise WarehouseFunctionalError(
                "FF pool balances exist without an applied cutover manifest"
            )
        return None
    if not epochs or not balances:
        raise WarehouseFunctionalError(
            "active FF pool cutover lacks its feature epoch or current balances"
        )
    manifest = max(
        manifests,
        key=lambda item: (
            str(item.get("cutover_at") or ""),
            str(item.get("cutover_id") or ""),
        ),
    )
    latest_epoch = max(epochs, key=lambda item: int(item.get("epoch") or 0))
    feature_epoch = int(manifest.get("feature_epoch") or 0)
    if (
        feature_epoch <= 0
        or int(latest_epoch.get("epoch") or 0) != feature_epoch
        or not bool(latest_epoch.get("writer_enabled"))
    ):
        raise WarehouseFunctionalError(
            "active FF pool cutover and writer epoch are not exact"
        )

    normalized_rows: list[dict[str, Any]] = []
    grouped: dict[int, dict[str, Any]] = {}
    seen: set[tuple[str, str, int]] = set()
    with localcontext() as context:
        context.prec = 160
        for raw in balances:
            facility_id = str(raw.get("facility_id") or "").strip()
            pool = str(raw.get("pool") or "").strip().upper()
            nm_id = int(raw.get("nm_id") or 0)
            projection_epoch = int(raw.get("projection_epoch") or 0)
            raw_quantity = _decimal(raw.get("quantity"))
            capital = _decimal(raw.get("capital_rub"))
            if (
                not facility_id
                or pool not in {"FBS", "FBO"}
                or nm_id <= 0
                or projection_epoch != feature_epoch
                or raw_quantity != raw_quantity.to_integral_value()
                or raw_quantity < ZERO
                or capital < ZERO
                or (raw_quantity == ZERO) != (capital == ZERO)
            ):
                raise WarehouseFunctionalError(
                    "current FF pool detail is not an exact non-negative physical projection"
                )
            key = (facility_id, pool, nm_id)
            if key in seen:
                raise WarehouseFunctionalError(
                    "current FF pool detail contains a duplicate location/SKU row"
                )
            seen.add(key)
            quantity = int(raw_quantity)
            normalized = {
                "facility_id": facility_id,
                "pool": pool,
                "nm_id": nm_id,
                "projection_epoch": projection_epoch,
                "quantity": quantity,
                "capital_rub": _text(capital),
                "source_watermark": str(raw.get("source_watermark") or ""),
                "updated_at": str(raw.get("updated_at") or ""),
            }
            normalized_rows.append(normalized)
            cell = grouped.setdefault(
                nm_id,
                {"quantity": 0, "capital": ZERO, "locations": []},
            )
            cell["quantity"] = int(cell["quantity"]) + quantity
            cell["capital"] = _decimal(cell["capital"]) + capital
            cell["locations"].append(
                {
                    "facility_id": facility_id,
                    "pool": pool,
                    "quantity": quantity,
                    "capital_rub": _text(capital),
                }
            )
    normalized_rows.sort(
        key=lambda item: (item["facility_id"], item["pool"], item["nm_id"])
    )
    # Decimal.normalize() observes the active context.  Keep final aggregate
    # serialization inside the same high-precision boundary as the location
    # fold so long fractional-kopeck tails cannot be rounded back to the
    # process-default 28 digits after exact addition has already succeeded.
    with localcontext() as context:
        context.prec = 160
        by_nm = {
            nm_id: {
                "quantity": int(item["quantity"]),
                "capital": _text(item["capital"]),
                "locations": sorted(
                    item["locations"],
                    key=lambda value: (value["facility_id"], value["pool"]),
                ),
            }
            for nm_id, item in sorted(grouped.items())
            if int(item["quantity"]) or _decimal(item["capital"]) != ZERO
        }
    return {
        "cutover_id": str(manifest.get("cutover_id") or ""),
        "feature_epoch": feature_epoch,
        "row_count": len(normalized_rows),
        "source_digest": "sha256:" + _hash(normalized_rows),
        "by_nm": by_nm,
    }


def _ff_reservation_snapshot_rows(capture: Mapping[str, Any]) -> list[dict[str, Any]]:
    active = _active_ff_reservation_index(
        capture.get("ff_reservation_operations") or [],
        capture.get("ff_reservation_lines") or [],
    )
    return [
        {"supply_id": supply_id, "nm_id": nm_id, "quantity": _text(quantity)}
        for (supply_id, nm_id), quantity in sorted(active.items())
    ]


def _ff_reservation_public_state_from_snapshot(
    *,
    reservations: Iterable[Mapping[str, Any]],
    balances: Iterable[Mapping[str, Any]],
) -> dict[str, Any]:
    reservation_rows = [dict(item) for item in reservations]
    balances_by_nm = {
        int(item.get("nm_id") or 0): _decimal(item.get("quantity"))
        for item in balances
    }
    by_nm: dict[str, dict[str, Any]] = {}
    for item in reservation_rows:
        nm_id = int(item.get("nm_id") or 0)
        key = str(nm_id)
        current = by_nm.setdefault(key, {"quantity": ZERO, "supply_ids": []})
        current["quantity"] = _decimal(current["quantity"]) + _decimal(item.get("quantity"))
        supply_id = str(item.get("supply_id") or "")
        if supply_id and supply_id not in current["supply_ids"]:
            current["supply_ids"].append(supply_id)
    reserved = sum((_decimal(item["quantity"]) for item in by_nm.values()), ZERO)
    physical = sum(balances_by_nm.values(), ZERO)
    available = sum(
        (max(quantity - _decimal((by_nm.get(str(nm_id)) or {}).get("quantity")), ZERO)
         for nm_id, quantity in balances_by_nm.items()),
        ZERO,
    )
    unsecured = sum(
        (
            max(
                _decimal(item["quantity"])
                - max(balances_by_nm.get(int(nm_id), ZERO), ZERO),
                ZERO,
            )
            for nm_id, item in by_nm.items()
        ),
        ZERO,
    )
    public_by_nm = {
        nm_id: {
            "quantity": _text(_decimal(item["quantity"])),
            "supply_ids": sorted(item["supply_ids"]),
        }
        for nm_id, item in by_nm.items()
    }
    return {
        "physical_quantity": _text(physical),
        "reserved_quantity": _text(reserved),
        "available_quantity": _text(available),
        "unsecured_reservation_quantity": _text(unsecured),
        "reservation_supply_count": len(
            {str(item.get("supply_id") or "") for item in reservation_rows}
        ),
        "reservation_sku_count": len(public_by_nm),
        "by_nm": public_by_nm,
        "rows": reservation_rows,
        "formula_ru": "Доступно = max(физический остаток − резерв, 0); необеспеченный резерв не создаёт отрицательный остаток или капитал.",
    }


def _pending_discrepancy_fact(proof):
    # An updatedDate change alone does not create another physical receipt.
    return _hash({key: proof[key] for key in ("assignment_id", "fact_date", "composition", "accepted_by_nm")})


def _same_pending_discrepancy(previous, expected, shortage, supply_id):
    """A replay must preserve the previously unpriced SKU and exact quantities."""
    accepted = shortage.get("accepted_by_nm", {})
    for nm in expected:
        if not accepted or str(nm) not in accepted:
            return False
        prior_transit = previous.get((STAGE_FF_TO_WB, nm))
        if prior_transit and any(r.get("supply_id") == supply_id
                                 for r in prior_transit.provenance.get("source_records", [])):
            return False
        prior = previous.get((STAGE_DISCREPANCY, nm))
        if not prior:
            return False
        receipts = [r for rec in prior.provenance.get("source_records", []) for r in rec.get("receipts", [])
                    if r.get("provenance", {}).get("supply_id") == supply_id]
        if len(receipts) != 1:
            return False
        source = receipts[0]["provenance"]
        if (source.get("pending_ff_assignment") != shortage["assignment_id"]
                or source.get("pending_ff_fact") != _pending_discrepancy_fact(shortage)
                or source.get("valuation_complete") is not False
                or _decimal(source.get("packed_quantity")) != shortage["composition"][str(nm)]
                or _decimal(source.get("accepted_quantity")) != accepted[str(nm)]):
            return False
    return True


def _verified_pending_discrepancy(line, pending_ff):
    """Only the proven shortfall may lack a unit price. Keep all known capital."""
    if line.warehouse_key != STAGE_DISCREPANCY or line.quality != "pooled_discrepancy_cost_unavailable":
        return False
    nm = str(line.nm_id)
    missing = sum(row["composition"][nm] - row["accepted_by_nm"][nm] for row in pending_ff
                  if nm in row.get("accepted_by_nm", {}))
    return (missing > 0 and line.quantity - line.cost_covered_quantity == missing
            and (line.capital > ZERO or line.cost_covered_quantity == ZERO))


def _open_wb_movements(previous):
    pending = defaultdict(set)
    for (stage, nm), line in previous.items():
        if stage not in (STAGE_FF_TO_WB, STAGE_DISCREPANCY):
            continue
        for row in line.provenance.get("source_records", []):
            if stage == STAGE_FF_TO_WB and row.get("supply_id"):
                pending[row["supply_id"]].add(nm)
            elif stage == STAGE_DISCREPANCY:
                for item in row.get("receipts", []):
                    sid = item.get("provenance", {}).get("supply_id")
                    if sid:
                        pending[sid].add(nm)
    return pending


def _active_ff_reservation_index(
    operations: Iterable[Mapping[str, Any]],
    lines: Iterable[Mapping[str, Any]],
) -> dict[tuple[str, int], Decimal]:
    supply_by_operation = {
        str(item.get("operation_id") or ""): str(item.get("supply_id") or "")
        for item in operations
    }
    result: dict[tuple[str, int], Decimal] = {}
    for line in lines:
        supply_id = supply_by_operation.get(str(line.get("operation_id") or ""), "")
        nm_id = int(line.get("nm_id") or 0)
        if not supply_id or nm_id <= 0:
            continue
        key = (supply_id, nm_id)
        result[key] = result.get(key, ZERO) + _decimal(line.get("quantity_delta"))
    return {key: quantity for key, quantity in result.items() if quantity > ZERO}


def _supply_downstream_component_index(
    rows: Iterable[Mapping[str, Any]],
    *, forward_supply_ids: set[str] | None = None,
) -> dict[tuple[str, int], dict[str, Any]]:
    """Return validated non-FF supply components using Decimal arithmetic."""

    forward_supply_ids = {alias for identity in (forward_supply_ids or set())
        for alias in (str(identity),str(identity).removeprefix("supply:"))}
    result: dict[tuple[str, int], dict[str, Any]] = {}
    for row in rows:
        supply_id = str(row.get("wb_supply_id") or "")
        nm_id = int(row.get("nm_id") or 0)
        if not supply_id or nm_id <= 0:
            continue
        transit_status = str(row.get("transit_cost_status") or "")
        historical = _loads(row.get("component_status_json"), {}).get("historical_fbo_native_source") or {}
        if historical.get("contract") == "historical_fbo_frozen_native_cost_layers_v1":
            # This typed source has immutable FF money and independently
            # accepted fees. Unknown WB add-ons must not erase known FF fees.
            missing = []
            denominator = _decimal(row.get("qty_denominator"))
            if denominator <= ZERO or row.get("ff_services_amount_total") is None or row.get("ff_storage_amount_total") is None:
                raise WarehouseFunctionalError("historical supply exact fee allocation is missing")
            pre = (_decimal(row["ff_services_amount_total"]) + _decimal(row["ff_storage_amount_total"])) / denominator
            if transit_status in {"transit_confirmed", "direct_zero_confirmed"} and row.get("transit_per_unit_rub") is not None:
                pre += _decimal(row["transit_per_unit_rub"])
            else:
                missing.append("wb_transit")
            acceptance = ZERO
            if row.get("wb_acceptance_per_accepted_unit_rub") is not None:
                acceptance = _decimal(row["wb_acceptance_per_accepted_unit_rub"])
            else:
                missing.append("wb_paid_acceptance")
            if min(pre, acceptance) < ZERO or row.get("ff_services_per_unit_rub") is None or row.get("ff_storage_per_unit_rub") is None:
                raise WarehouseFunctionalError("historical supply has invalid known downstream fees")
            result[(supply_id, nm_id)] = {"pre_acceptance_addon": pre, "acceptance_addon": acceptance,
                "inputs_hash": str(row.get("inputs_hash") or ""), "missing_cost_components": missing,
                "historical_ff_unit_cost_rub": abs(_decimal(historical["capital_delta_rub"]) / _decimal(historical["quantity_delta"])),
                "historical_native_plan_digest": historical.get("plan_digest")}
            continue
        if supply_id in (forward_supply_ids or set()):
            missing = []
            known = {}
            for field, label in (("ff_services_per_unit_rub", "ff_services"),
                    ("ff_storage_per_unit_rub", "ff_storage"),
                    ("transit_per_unit_rub", "wb_transit"),
                    ("wb_acceptance_per_accepted_unit_rub", "wb_paid_acceptance")):
                value = row.get(field)
                if value is None or (label == "wb_transit" and transit_status not in {"transit_confirmed", "direct_zero_confirmed"}):
                    missing.append(label)
                    known[label] = ZERO
                else:
                    known[label] = _decimal(value)
                    if known[label] < ZERO:
                        raise WarehouseFunctionalError("negative known forward FBO fee")
            result[(supply_id,nm_id)] = {
                "pre_acceptance_addon": known["ff_services"] + known["ff_storage"] + known["wb_transit"],
                "acceptance_addon": known["wb_paid_acceptance"],
                "missing_cost_components": missing,"inputs_hash": str(row.get("inputs_hash") or "")}
            continue
        if transit_status not in {"transit_confirmed", "direct_zero_confirmed"}:
            continue
        transit = _decimal(row.get("transit_per_unit_rub"))
        services = _decimal(row.get("ff_services_per_unit_rub"))
        storage = _decimal(row.get("ff_storage_per_unit_rub"))
        acceptance = _decimal(row.get("wb_acceptance_per_accepted_unit_rub"))
        if min(transit, services, storage, acceptance) < ZERO:
            raise WarehouseFunctionalError(
                f"WB supply {supply_id}:{nm_id} has a negative downstream component"
            )
        if row.get("wb_acceptance_per_accepted_unit_rub") is None:
            # Existing physical-movement handling retains known FF capital
            # and marks downstream costs pending, without inventing zero.
            continue
        result[(supply_id, nm_id)] = {
            "pre_acceptance_addon": transit + services + storage,
            "acceptance_addon": acceptance,
            "inputs_hash": str(row.get("inputs_hash") or ""),
        }
    return result


def compose_supply_costs(
    *,
    outbound_ff_wac: Any,
    pre_acceptance_addon: Any,
    acceptance_addon: Any,
) -> tuple[Decimal, Decimal]:
    """Compose supply cost without carrying a legacy FF-cost baseline forward."""

    ff_wac = _decimal(outbound_ff_wac)
    pre_addon = _decimal(pre_acceptance_addon)
    acceptance = _decimal(acceptance_addon)
    if ff_wac <= ZERO or min(pre_addon, acceptance) < ZERO:
        raise WarehouseFunctionalError("invalid FF WAC or downstream supply cost component")
    pre_acceptance = ff_wac + pre_addon
    return pre_acceptance, pre_acceptance + acceptance


def _nomenclature_purchase_prices(
    rows: Iterable[Mapping[str, Any]],
) -> dict[int, Decimal]:
    """Resolve price bands from the active nomenclature at cutover time."""

    candidates: defaultdict[int, set[Decimal]] = defaultdict(set)
    for row in rows:
        nm_id = int(row.get("nm_id") or 0)
        price = _optional_decimal(row.get("purchase_price_yuan"))
        if nm_id > 0 and price is not None and price > ZERO:
            candidates[nm_id].add(price)
    conflicts = {nm_id: values for nm_id, values in candidates.items() if len(values) > 1}
    if conflicts:
        raise WarehouseFunctionalError(
            "active nomenclature has conflicting CNY purchase prices for nmIds: "
            + ",".join(str(nm_id) for nm_id in sorted(conflicts))
        )
    return {nm_id: next(iter(values)) for nm_id, values in candidates.items()}


def _add_bucket(
    buckets: defaultdict[tuple[str, int], dict[str, Any]],
    *,
    stage: str,
    nm_id: int,
    quantity: Decimal,
    capital: Decimal,
    covered: Decimal,
    quality: str,
    provenance: Mapping[str, Any],
    wb_quantity: Decimal = ZERO,
    wb_to_client: Decimal = ZERO,
    wb_from_client: Decimal = ZERO,
) -> None:
    if stage not in STAGES or nm_id <= 0 or min(quantity, capital, covered) < ZERO:
        raise WarehouseFunctionalError("invalid warehouse bucket contribution")
    target = buckets[(stage, nm_id)]
    # The facility/pool publisher can carry authoritative capital at the
    # 80-character storage boundary.  Adding even one contribution to the
    # zero-valued warehouse bucket under Decimal's process-default precision
    # would silently round that exact source before publication.
    with localcontext() as context:
        context.prec = 160
        target["quantity"] = _decimal(target["quantity"]) + _decimal(quantity)
        target["capital"] = _decimal(target["capital"]) + _decimal(capital)
        target["covered"] = _decimal(target["covered"]) + min(
            _decimal(covered), _decimal(quantity)
        )
        target["wb_quantity"] = _decimal(
            target.get("wb_quantity", ZERO)
        ) + _decimal(wb_quantity)
        target["wb_to_client"] = _decimal(
            target.get("wb_to_client", ZERO)
        ) + _decimal(wb_to_client)
        target["wb_from_client"] = _decimal(
            target.get("wb_from_client", ZERO)
        ) + _decimal(wb_from_client)
    target["quality"].append(quality)
    target["provenance"].append(dict(provenance))


def _bucket_line(key: tuple[str, int], value: Mapping[str, Any]) -> WarehouseLine:
    stage, nm_id = key
    quality = sorted(set(value["quality"]))
    return WarehouseLine(
        warehouse_key=stage,
        nm_id=nm_id,
        quantity=_decimal(value["quantity"]),
        capital=_decimal(value["capital"]),
        cost_covered_quantity=min(_decimal(value["covered"]), _decimal(value["quantity"])),
        quality=quality[0] if len(quality) == 1 else "mixed:" + ",".join(quality),
        certified=all(item in {"direct_24_06", "primary_documents", "certified"} for item in quality),
        provenance={"source_records": list(value["provenance"])},
        wb_quantity=_decimal(value.get("wb_quantity")),
        wb_in_way_to_client=_decimal(value.get("wb_to_client")),
        wb_in_way_from_client=_decimal(value.get("wb_from_client")),
    )


def _initial_valuation_anchor(provenance: Mapping[str, Any]) -> dict[str, Any] | None:
    direct = provenance.get("initial_valuation_anchor")
    found = dict(direct) if isinstance(direct, Mapping) else None
    for record in provenance.get("source_records") or []:
        if isinstance(record, Mapping) and (anchor := _initial_valuation_anchor(record)):
            if found is not None and anchor != found:
                raise WarehouseFunctionalError("conflicting initial WB valuation proofs in one balance")
            found = anchor
    return found


def _wb_valuation_report(lines: Iterable[WarehouseLine]) -> dict[str, Any]:
    missing, provisional = [], []
    for line in sorted(lines, key=lambda item: item.nm_id):
        if line.warehouse_key != STAGE_WB or line.quantity <= ZERO:
            continue
        if line.wac is None:
            records = line.provenance.get("source_records") or [line.provenance]
            missing.append({"nm_id": line.nm_id, "reason": next(
                (str(item["missing_cost_reason"]) for item in records if item.get("missing_cost_reason")),
                "wb_cost_coverage_missing"), "quantity": _text(line.quantity),
                "components": {"quantity": _text(line.wb_quantity),
                    "in_way_to_client": _text(line.wb_in_way_to_client),
                    "in_way_from_client": _text(line.wb_in_way_from_client)}})
            for record in records:
                if record.get("fbo_intake_discrepancy"):
                    missing[-1]["fbo_intake_discrepancy"] = dict(record["fbo_intake_discrepancy"])
        elif line.quality == "wb_receipt_wac_estimate":
            record = line.provenance["source_records"][0]
            provisional.append({"nm_id": line.nm_id, "quantity": _text(line.quantity), "quality": line.quality,
                                "reasons": record["wb_receipt_valuation_v1"]["reasons"],
                                "proof_digest": "sha256:" + _hash(record)})
        elif anchor := _initial_valuation_anchor(line.provenance):
            provisional.append({"nm_id": line.nm_id, "quantity": _text(line.quantity),
                "quality": anchor["quality"], "proof_digest": anchor["proof_digest"],
                "book_version": anchor["book_version"], "proves_physical_movement": False})
    return {"status": "partial" if missing else "complete", "missing": missing, "provisional": provisional}


def _public_line_payload(item: Mapping[str, Any]) -> dict[str, Any]:
    result = dict(item)
    complete = (_decimal(item.get("quantity")) <= ZERO or (
        _decimal(item.get("cost_covered_quantity")) >= _decimal(item.get("quantity"))
        and _optional_decimal(item.get("wac_rub")) is not None
        and _decimal(item.get("capital_rub")) > ZERO))
    result["known_capital_rub"] = item.get("known_capital_rub", item.get("capital_rub"))
    result["valuation_complete"] = complete
    if not complete:
        result["capital_rub"] = None
        result["wac_rub"] = None
    return result


def _line_payload(line: WarehouseLine) -> dict[str, Any]:
    return {
        "warehouse_key": line.warehouse_key,
        "nm_id": line.nm_id,
        "quantity": _text(line.quantity),
        "wac_rub": _text(line.wac) if line.wac is not None else None,
        "capital_rub": _text(line.capital),
        "cost_covered_quantity": _text(line.cost_covered_quantity),
        "coverage_share": _text(line.cost_covered_quantity / line.quantity) if line.quantity > ZERO else None,
        "quality": line.quality,
        "certified": line.certified,
        "wb_quantity": _text(line.wb_quantity),
        "wb_in_way_to_client": _text(line.wb_in_way_to_client),
        "wb_in_way_from_client": _text(line.wb_in_way_from_client),
        "provenance": dict(line.provenance),
    }


def _line_from_payload(item: Mapping[str, Any]) -> WarehouseLine:
    return WarehouseLine(
        warehouse_key=str(item["warehouse_key"]),
        nm_id=int(item["nm_id"]),
        quantity=_decimal(item["quantity"]),
        capital=_decimal(item.get("known_capital_rub", item["capital_rub"])),
        cost_covered_quantity=_decimal(item["cost_covered_quantity"]),
        quality=str(item["quality"]),
        certified=bool(item.get("certified")),
        provenance=dict(item.get("provenance") or {}),
        wb_quantity=_decimal(item.get("wb_quantity")),
        wb_in_way_to_client=_decimal(item.get("wb_in_way_to_client")),
        wb_in_way_from_client=_decimal(item.get("wb_in_way_from_client")),
    )


def _summaries(lines: Iterable[WarehouseLine]) -> dict[str, dict[str, Any]]:
    grouped: defaultdict[str, list[WarehouseLine]] = defaultdict(list)
    for line in lines:
        grouped[line.warehouse_key].append(line)
    result = {}
    for stage in STAGES:
        rows = grouped[stage]
        quantity = sum((item.quantity for item in rows), ZERO)
        capital = sum((item.capital for item in rows), ZERO)
        covered = sum((item.cost_covered_quantity for item in rows), ZERO)
        complete = all(item.quantity <= ZERO or item.wac is not None for item in rows)
        result[stage] = {
            "quantity": _text(quantity),
            "wac_rub": _text(capital / quantity) if quantity > ZERO and complete else None,
            "capital_rub": _text(capital) if complete else None,
            "known_capital_rub": _text(capital),
            "valuation_complete": complete,
            "cost_covered_quantity": _text(covered),
            "coverage_share": _text(covered / quantity) if quantity > ZERO else None,
            "sku_count": len(rows),
            "quality": sorted(set(item.quality for item in rows)),
            "certified": bool(rows) and all(item.certified for item in rows),
            "wb_quantity": _text(sum((item.wb_quantity for item in rows), ZERO)),
            "wb_in_way_to_client": _text(sum((item.wb_in_way_to_client for item in rows), ZERO)),
            "wb_in_way_from_client": _text(sum((item.wb_in_way_from_client for item in rows), ZERO)),
        }
    return result


def _materialize_compact_warehouse_read_models(
    conn: sqlite3.Connection,
    *,
    version_id: str,
    plan: Mapping[str, Any],
    created_at: str,
    effective_at: str,
    business_effective_date: str,
) -> None:
    """Freeze compact active-tab payloads without raw provenance/documents."""

    plan_lines = [dict(item) for item in plan.get("lines") or []]
    summaries = _summaries([_line_from_payload(item) for item in plan_lines])
    reservations = [dict(item) for item in plan.get("ff_reservations") or []]
    reservations_by_nm: defaultdict[int, dict[str, Any]] = defaultdict(
        lambda: {"quantity": ZERO, "supply_ids": []}
    )
    for item in reservations:
        nm_id = int(item.get("nm_id") or 0)
        if nm_id <= 0:
            continue
        reservations_by_nm[nm_id]["quantity"] += _decimal(item.get("quantity"))
        supply_id = str(item.get("supply_id") or "")
        if supply_id and supply_id not in reservations_by_nm[nm_id]["supply_ids"]:
            reservations_by_nm[nm_id]["supply_ids"].append(supply_id)
    version = {
        "version_id": version_id,
        "version_kind": str(plan.get("plan_kind") or "hourly_wb_sync"),
        "effective_at": effective_at,
        "business_effective_date": business_effective_date,
        "plan_fingerprint": str(plan.get("plan_fingerprint") or ""),
    }
    for stage in STAGES:
        compact_lines: list[dict[str, Any]] = []
        for item in plan_lines:
            if str(item.get("warehouse_key") or "") != stage:
                continue
            nm_id = int(item.get("nm_id") or 0)
            reservation = reservations_by_nm.get(nm_id, {})
            physical = _decimal(item.get("quantity"))
            reserved = _decimal(reservation.get("quantity")) if stage == STAGE_FF else ZERO
            compact_lines.append(
                {
                    "line_id": f"{version_id}:{stage}:{nm_id}",
                    "version_id": version_id,
                    "warehouse_key": stage,
                    "nm_id": nm_id,
                    "quantity": _text(physical),
                    "physical_quantity": _text(physical),
                    "reserved_quantity": _text(reserved),
                    "available_quantity": _text(max(physical - reserved, ZERO)),
                    "unsecured_reservation_quantity": _text(max(reserved - physical, ZERO)),
                    "reservation_supply_ids": sorted(reservation.get("supply_ids") or []),
                    "wac_rub": item.get("wac_rub"),
                    "average_unit_cost_rub": item.get("wac_rub"),
                    "capital_rub": _public_line_payload(item).get("capital_rub"),
                    "known_capital_rub": item.get("capital_rub"),
                    "cost_covered_quantity": item.get("cost_covered_quantity"),
                    "coverage_share": item.get("coverage_share"),
                    "quality": item.get("quality"),
                    "certified": bool(item.get("certified")),
                    "quality_presentation": _warehouse_quality_presentation(item.get("quality")),
                    "cost_status_presentation": _warehouse_balance_status_presentation(
                        item.get("quality"), certified=bool(item.get("certified"))
                    ),
                    "provenance_available": True,
                }
            )
        summary = dict(summaries[stage])
        compact_unmatched = []
        if stage == STAGE_DISCREPANCY:
            for item in plan.get("unmatched_doprinato") or []:
                provenance = dict(item.get("provenance") or {})
                compact_unmatched.append(
                    {
                        "source_id": str(item.get("source_id") or ""),
                        "source_fingerprint": str(item.get("source_fingerprint") or ""),
                        "business_date": str(item.get("business_date") or ""),
                        "nm_id": int(item.get("nm_id") or 0),
                        "quantity": item.get("quantity"),
                        "matched_quantity": item.get("matched_quantity"),
                        "reason": str(item.get("reason") or ""),
                        "human_evidence": _warehouse_human_evidence(
                            provenance,
                            quantity=item.get("quantity"),
                            capital_rub=None,
                            quality=str(provenance.get("quality") or "unmatched_audit"),
                            fallback_date=str(item.get("business_date") or ""),
                        ),
                        "provenance": None,
                        "provenance_available": True,
                    }
                )
        payload = {
            "contract_name": CONTRACT_NAME,
            "contract_version": CONTRACT_VERSION,
            "status": "ready",
            "read_model": "compact_v1",
            "active_version": version,
            "warehouse": {
                "warehouse_key": stage,
                "warehouse_name": STAGE_NAMES[stage],
                **summary,
                "sku_count": summary["sku_count"],
                "total_quantity": summary["quantity"],
                "total_capital_rub": summary["capital_rub"],
                "average_unit_cost_rub": summary["wac_rub"],
                "updated_at": version["effective_at"],
                "source_basis": "canonical compact functional warehouse projection",
            },
            "balances": compact_lines,
            "documents": [],
            "documents_page": {
                "loaded": False,
                "limit": 25,
                "page": 1,
            },
            "unmatched_doprinato": compact_unmatched,
        }
        body = _json(payload)
        etag = '"sha256:' + hashlib.sha256(body.encode("utf-8")).hexdigest() + '"'
        conn.execute(
            """
            INSERT INTO sheet_vitrina_v1_warehouse_functional_read_models(
                version_id,warehouse_key,etag,payload_json,payload_bytes,created_at
            ) VALUES(?,?,?,?,?,?)
            ON CONFLICT(version_id,warehouse_key) DO UPDATE SET
                etag=excluded.etag,payload_json=excluded.payload_json,
                payload_bytes=excluded.payload_bytes,created_at=excluded.created_at
            """,
            (version_id, stage, etag, body, len(body.encode("utf-8")), created_at),
        )


def _validate_historical_projection_calendar(
    projection: Iterable[Mapping[str, Any]],
    *,
    effective_date: str,
) -> dict[str, Any]:
    """Fail closed before activation when any required business day is absent."""

    expected_dates = _date_range("2026-07-01", str(effective_date or "")[:10])
    projected_dates = {
        str(item.get("as_of_date") or "")[:10]
        for item in projection
        if str(item.get("as_of_date") or "").strip()
    }
    missing_dates = sorted(set(expected_dates) - projected_dates)
    if missing_dates:
        raise WarehouseFunctionalError(
            "historical WB cost projection has missing business dates: "
            + ",".join(missing_dates)
        )
    return {
        "date_from": expected_dates[0] if expected_dates else None,
        "date_to": expected_dates[-1] if expected_dates else None,
        "expected_day_count": len(expected_dates),
        "projected_day_count": len(projected_dates & set(expected_dates)),
        "missing_day_count": 0,
        "missing_dates": [],
    }


def _wb_snapshot_quantities(items: Iterable[Mapping[str, Any]]) -> dict[int, Decimal]:
    result: dict[int, Decimal] = {}
    for item in items:
        nm_id = int(item.get("nm_id") or 0)
        if nm_id <= 0:
            continue
        quantity = _decimal(item.get("wb_contour_quantity"))
        if quantity < ZERO:
            raise WarehouseFunctionalError(f"negative official WB contour quantity for nmId {nm_id}")
        result[nm_id] = quantity
    return result


def _compact_wb_option_read_model(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    """Materialize the incident selector without retaining per-SKU detail."""

    raw_rows = [
        dict(row)
        for row in snapshot.get("raw_rows") or []
        if isinstance(row, Mapping)
    ]
    if not bool(snapshot.get("pagination_complete")):
        raise WarehouseFunctionalError(
            "cannot materialize compact WB warehouse options from an incomplete snapshot"
        )
    snapshot_date = str(snapshot.get("snapshot_date") or "")
    latest_timestamp_by_nm: dict[int, str] = {}
    for row in raw_rows:
        row_date = str(row.get("snapshot_date") or snapshot_date)
        if row_date != snapshot_date:
            continue
        nm_id = int(row.get("nmId") or row.get("nm_id") or 0)
        row_timestamp = str(row.get("snapshot_ts") or "")
        if nm_id > 0 and row_timestamp:
            latest_timestamp_by_nm[nm_id] = max(
                latest_timestamp_by_nm.get(nm_id, ""), row_timestamp
            )
    options_by_id: dict[int, dict[str, Any]] = {}
    actual_stock_total = ZERO
    warehouse_granularity_complete = True
    for row in raw_rows:
        row_date = str(row.get("snapshot_date") or snapshot_date)
        if row_date != snapshot_date:
            continue
        nm_id = int(row.get("nmId") or row.get("nm_id") or 0)
        row_timestamp = str(row.get("snapshot_ts") or "")
        if row_timestamp and row_timestamp != latest_timestamp_by_nm.get(nm_id):
            continue
        raw_warehouse_id = row.get(
            "warehouseId", row.get("warehouseID", row.get("warehouse_id"))
        )
        if raw_warehouse_id in (None, "") or isinstance(raw_warehouse_id, bool):
            continue
        try:
            warehouse_id = int(str(raw_warehouse_id).strip())
        except ValueError:
            continue
        if warehouse_id < 0 and not is_wb_aggregate(row):
            continue
        quantity = max(
            _decimal(
                row.get("stockCount")
                if row.get("stockCount") is not None
                else row.get("quantity")
            ),
            ZERO,
        )
        actual_stock_total += quantity
        if warehouse_id < 0:
            # Aggregate stock belongs to the total but cannot be selected
            # as a physical warehouse for an incident.
            warehouse_granularity_complete = False
            continue
        to_client = max(
            _decimal(
                row.get("inWayToClient")
                if row.get("inWayToClient") is not None
                else row.get("in_way_to_client")
            ),
            ZERO,
        )
        from_client = max(
            _decimal(
                row.get("inWayFromClient")
                if row.get("inWayFromClient") is not None
                else row.get("in_way_from_client")
            ),
            ZERO,
        )
        service_group = warehouse_id == 0
        option = options_by_id.setdefault(
            warehouse_id,
            {
                "warehouse_id": warehouse_id,
                "warehouse_name": (
                    "Остальные — служебная группа WB"
                    if service_group
                    else str(
                        row.get("warehouseName")
                        or row.get("warehouse_name")
                        or f"warehouseId {warehouse_id}"
                    ).strip()
                ),
                "stock_quantity": ZERO,
                "in_way_to_client": ZERO,
                "in_way_from_client": ZERO,
                "temporarily_missing": False,
                "destination_eligible": not service_group,
                "service_group": service_group,
                "message": (
                    "Агрегированные остатки, которые WB не привязал к конкретному складу"
                    if service_group
                    else ""
                ),
            },
        )
        option["stock_quantity"] += quantity
        option["in_way_to_client"] += to_client
        option["in_way_from_client"] += from_client
    options: list[dict[str, Any]] = []
    for option in options_by_id.values():
        total_contour = (
            option["stock_quantity"]
            + option["in_way_to_client"]
            + option["in_way_from_client"]
        )
        if total_contour <= ZERO:
            continue
        options.append(
            {
                **option,
                "stock_quantity": float(option["stock_quantity"]),
                "in_way_to_client": float(option["in_way_to_client"]),
                "in_way_from_client": float(option["in_way_from_client"]),
                "total_contour": float(total_contour),
            }
        )
    options.sort(
        key=lambda item: (
            -float(item["stock_quantity"]),
            str(item["warehouse_name"]).casefold(),
            int(item["warehouse_id"]),
        )
    )
    return {
        "contract_name": "wb_warehouse_calculation_exclusion",
        "contract_version": 2,
        "snapshot_date": snapshot_date,
        "fetched_at": str(snapshot.get("fetched_at") or ""),
        "pagination_complete": True,
        "raw_rows_digest": str(snapshot.get("raw_rows_digest") or ""),
        "actual_stock_total_mp": float(actual_stock_total),
        "warehouse_granularity_complete": warehouse_granularity_complete,
        "options": options,
    }


def _wb_snapshot_integrity(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    raw_rows = [dict(item) for item in _loads(snapshot.get("raw_rows_json"), [])]
    items = [dict(item) for item in _loads(snapshot.get("items_json"), [])]
    raw_by_nm: defaultdict[int, dict[str, Decimal]] = defaultdict(
        lambda: {"physical": ZERO, "to_client": ZERO, "from_client": ZERO}
    )
    exact_rows: set[str] = set()
    source_keys: set[tuple[int, int, int, str, str]] = set()
    exact_duplicate_count = 0
    source_key_duplicate_count = 0
    for row in raw_rows:
        nm_id = int(row.get("nmId") or row.get("nm_id") or 0)
        if nm_id <= 0:
            continue
        raw_by_nm[nm_id]["physical"] += _decimal(
            row.get("stockCount")
            if row.get("stockCount") is not None
            else row.get("quantity")
        )
        raw_by_nm[nm_id]["to_client"] += _decimal(
            row.get("inWayToClient") if row.get("inWayToClient") is not None else row.get("in_way_to_client")
        )
        raw_by_nm[nm_id]["from_client"] += _decimal(
            row.get("inWayFromClient") if row.get("inWayFromClient") is not None else row.get("in_way_from_client")
        )
        exact_key = _json(row)
        exact_duplicate_count += int(exact_key in exact_rows)
        exact_rows.add(exact_key)
        warehouse_id = int(row.get("warehouseId") or row.get("warehouse_id") or 0)
        warehouse_name = str(row.get("warehouseName") or row.get("warehouse_name") or "").strip()
        region_name = str(row.get("regionName") or row.get("region_name") or "").strip()
        source_key = (
            nm_id,
            int(row.get("chrtId") or row.get("chrt_id") or 0),
            warehouse_id,
            warehouse_name.casefold() if warehouse_id == 0 else "",
            region_name.casefold() if warehouse_id == 0 else "",
        )
        source_key_duplicate_count += int(source_key in source_keys)
        source_keys.add(source_key)
    canonical_by_nm = {
        int(item.get("nm_id") or 0): {
            "physical": _decimal(item.get("quantity")),
            "to_client": _decimal(item.get("in_way_to_client")),
            "from_client": _decimal(item.get("in_way_from_client")),
        }
        for item in items
        if int(item.get("nm_id") or 0) > 0
    }
    zero_components = {"physical": ZERO, "to_client": ZERO, "from_client": ZERO}
    normalized_raw_by_nm = {
        nm_id: dict(raw_by_nm.get(nm_id, zero_components))
        for nm_id in canonical_by_nm
    }
    mapping_matches = (
        set(raw_by_nm).issubset(canonical_by_nm)
        and normalized_raw_by_nm == canonical_by_nm
    )
    physical = sum((item["physical"] for item in canonical_by_nm.values()), ZERO)
    to_client = sum((item["to_client"] for item in canonical_by_nm.values()), ZERO)
    from_client = sum((item["from_client"] for item in canonical_by_nm.values()), ZERO)
    contour = physical + to_client + from_client
    return {
        "snapshot_id": str(snapshot.get("snapshot_id") or ""),
        "version_id": str(snapshot.get("version_id") or ""),
        "snapshot_date": str(snapshot.get("snapshot_date") or ""),
        "fetched_at": str(snapshot.get("fetched_at") or ""),
        "pagination_complete": bool(snapshot.get("pagination_complete")),
        "page_count": int(snapshot.get("page_count") or 0),
        "page_offsets": _loads(snapshot.get("page_offsets_json"), []),
        "raw_row_count": len(raw_rows),
        "raw_rows_digest": str(snapshot.get("raw_rows_digest") or ""),
        "sku_count": len(canonical_by_nm),
        "physical_quantity": _text(physical),
        "in_way_to_client": _text(to_client),
        "in_way_from_client": _text(from_client),
        "wb_contour_quantity": _text(contour),
        "arithmetic": (
            f"{_text(physical)} + {_text(to_client)} + {_text(from_client)} = {_text(contour)}"
        ),
        "exact_duplicate_count": exact_duplicate_count,
        "source_key_duplicate_count": source_key_duplicate_count,
        "raw_to_canonical_mapping_matches": mapping_matches,
    }


def _daily_wb_cost_row(
    *,
    day: str,
    nm_id: int,
    quantity: Decimal,
    wac: Decimal,
    quality: str,
    provenance: Mapping[str, Any],
) -> dict[str, Any]:
    item = {
        "as_of_date": day,
        "nm_id": nm_id,
        "quantity": _text(quantity),
        "wac_rub": _text(wac),
        "capital_rub": _text(quantity * wac),
        "quality": quality,
        "provenance": dict(provenance),
    }
    item["fingerprint"] = "sha256:" + _hash(item)
    return item


def _date_range(start: str, end: str) -> list[str]:
    first = date.fromisoformat(start)
    last = date.fromisoformat(end)
    return [
        (first + timedelta(days=offset)).isoformat()
        for offset in range((last - first).days + 1)
    ]


def _replace_current_wb_costs(
    lines: Iterable[WarehouseLine],
    *,
    daily_projection: Iterable[Mapping[str, Any]],
    current_date: str,
) -> list[WarehouseLine]:
    current = {
        int(item["nm_id"]): dict(item)
        for item in daily_projection
        if str(item.get("as_of_date") or "") == current_date
    }
    result: list[WarehouseLine] = []
    for line in lines:
        if line.warehouse_key != STAGE_WB:
            result.append(line)
            continue
        daily = current.get(line.nm_id)
        if daily is None and line.quality == "wb_cost_unavailable":
            result.append(line)
            continue
        if daily is None:
            raise WarehouseFunctionalError(
                f"current functional WB balance has no daily WAC replay for nmId {line.nm_id}"
            )
        wac = _decimal(daily["wac_rub"])
        result.append(
            WarehouseLine(
                warehouse_key=line.warehouse_key,
                nm_id=line.nm_id,
                quantity=line.quantity,
                capital=line.quantity * wac,
                cost_covered_quantity=line.quantity,
                quality=str(daily["quality"]),
                provenance={
                    **dict(line.provenance),
                    **({"initial_valuation_anchor": daily["provenance"]["initial_valuation_anchor"]}
                       if (daily.get("provenance") or {}).get("initial_valuation_anchor") else {}),
                    "daily_wac_replay": dict(daily.get("provenance") or {}),
                    "daily_wac_fingerprint": str(daily.get("fingerprint") or ""),
                },
                certified=line.certified,
                wb_quantity=line.wb_quantity,
                wb_in_way_to_client=line.wb_in_way_to_client,
                wb_in_way_from_client=line.wb_in_way_from_client,
            )
        )
    return result


def _total_summary(summaries: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    quantity = sum((_decimal(item["quantity"]) for item in summaries.values()), ZERO)
    capital = sum((_decimal(item.get("known_capital_rub", item["capital_rub"])) for item in summaries.values()), ZERO)
    complete = all(item.get("valuation_complete", item.get("capital_rub") is not None) for item in summaries.values())
    return {
        "quantity": _text(quantity),
        "capital_rub": _text(capital) if complete else None,
        "known_capital_rub": _text(capital),
        "valuation_complete": complete,
        "wac_rub": _text(capital / quantity) if quantity > ZERO and complete else None,
    }


def _balance_diff(
    previous: Mapping[tuple[str, int], WarehouseLine],
    current: Iterable[WarehouseLine],
) -> dict[str, Any]:
    current_lookup = {(item.warehouse_key, item.nm_id): item for item in current}
    changed: list[dict[str, Any]] = []
    for warehouse_key, nm_id in sorted(set(previous) | set(current_lookup)):
        before = previous.get((warehouse_key, nm_id))
        after = current_lookup.get((warehouse_key, nm_id))
        before_qty = before.quantity if before else ZERO
        before_capital = before.capital if before else ZERO
        after_qty = after.quantity if after else ZERO
        after_capital = after.capital if after else ZERO
        if before_qty == after_qty and before_capital == after_capital:
            continue
        changed.append(
            {
                "warehouse_key": warehouse_key,
                "nm_id": nm_id,
                "quantity_before": _text(before_qty),
                "quantity_after": _text(after_qty),
                "quantity_delta": _text(after_qty - before_qty),
                "capital_before": _text(before_capital) if before is None or before.quantity <= ZERO or before.wac is not None else None,
                "capital_after": _text(after_capital) if after is None or after.quantity <= ZERO or after.wac is not None else None,
                "capital_delta": (_text(after_capital - before_capital)
                    if (before is None or before.quantity <= ZERO or before.wac is not None)
                    and (after is None or after.quantity <= ZERO or after.wac is not None) else None),
                "known_capital_before": _text(before_capital),
                "known_capital_after": _text(after_capital),
            }
        )
    return {
        "changed_line_count": len(changed),
        "lines": changed,
    }


def _summary_status(rows: Iterable[Mapping[str, Any]], stage: str, sync: Mapping[str, Any]) -> str:
    selected = [row for row in rows if str(row.get("warehouse_key") or "") == stage]
    if sync.get("last_error"):
        return "stale_error"
    if not selected or all(_decimal(row.get("quantity")) == ZERO for row in selected):
        return "empty"
    if selected and all(bool(row.get("certified")) for row in selected):
        return "certified"
    return "provisional"


def _warehouse_quality_presentation(value: Any) -> dict[str, str]:
    quality = str(value or "provisional").strip()
    if quality.startswith("mixed:"):
        child_codes = [item for item in quality.split(":", 1)[1].split(",") if item]
        child_labels = [
            _warehouse_quality_presentation(item)["label_ru"]
            for item in child_codes
        ]
        return {
            "code": quality,
            "label_ru": "Смешанные источники",
            "description_ru": (
                "Объединены партии с разным уровнем подтверждения: "
                + "; ".join(child_labels)
                if child_labels
                else "Объединены партии с разным уровнем подтверждения."
            ),
        }
    label, description = WAREHOUSE_QUALITY_PRESENTATIONS.get(
        quality,
        (
            "Расчётная себестоимость",
            "Статус сохранён в техническом аудите; пользовательское значение рассчитано каноническим контуром.",
        ),
    )
    return {
        "code": quality,
        "label_ru": label,
        "description_ru": description,
    }


def _warehouse_balance_status_presentation(
    value: Any,
    *,
    certified: bool,
) -> dict[str, str]:
    """Central row-level cost status; quality remains supporting provenance."""

    quality = _warehouse_quality_presentation(value)
    if certified:
        return {
            "code": "certified",
            "tone": "success",
            "label_ru": "Все расходы учтены / Подтверждено документами",
            "description_ru": (
                "Сертифицированный source fingerprint совпадает с текущим расчётом. "
                + quality["description_ru"]
            ),
        }
    return {
        **quality,
        "tone": "warning",
    }


def _warehouse_status_presentation(
    *,
    status: str,
    sync: Mapping[str, Any],
) -> dict[str, str]:
    if status == "stale_error":
        attempt = str(sync.get("last_attempt_at") or "")
        success = str(sync.get("last_success_at") or "")
        reason = _warehouse_sync_error_reason(sync.get("last_error"))
        description = f"Попытка: {attempt or 'время не записано'}. Причина: {reason}."
        if success:
            description += f" Показана последняя успешная версия от {success}."
        return {
            "code": status,
            "tone": "error",
            "label_ru": "Ошибка последней синхронизации",
            "description_ru": description,
        }
    if status == "certified":
        return {
            "code": status,
            "tone": "success",
            "label_ru": "Все расходы учтены / Подтверждено документами",
            "description_ru": (
                "Все строки склада подтверждены применимыми документами."
                + _warehouse_sync_success_suffix(sync)
            ),
        }
    if status == "empty":
        return {
            "code": status,
            "tone": "neutral",
            "label_ru": "Остаток отсутствует",
            "description_ru": (
                "Количество и товарный капитал на выбранном срезе равны нулю."
                + _warehouse_sync_success_suffix(sync)
            ),
        }
    return {
        "code": status,
        "tone": "warning",
        "label_ru": "Предварительный расчёт",
        "description_ru": (
            "Часть расходов ещё не закрыта; учтены только подтверждённые на текущий момент факты."
            + _warehouse_sync_success_suffix(sync)
        ),
    }


def _warehouse_sync_success_suffix(sync: Mapping[str, Any]) -> str:
    success = str(sync.get("last_success_at") or "")
    return f" Последняя успешная синхронизация: {success}." if success else ""


def _warehouse_sync_error_reason(value: Any) -> str:
    text = str(value or "").strip().lower()
    if "warehouse_unmatched_doprinato.unmatched_id" in text:
        return "коллизия идентификатора строки аудита доприёмки"
    if not text:
        return "причина не записана"
    if (
        "warehouse recovery contains unresolved protected t2 evidence" in text
        or "another domain checkpoint is blocked" in text
    ):
        return (
            "публикация остановлена: Recovery Policy обнаружила незавершённое "
            "защищённое T2-восстановление склада; сохранена последняя успешная версия"
        )
    if any(token in text for token in ("401", "403", "unauthorized", "forbidden", "authentication", "authorization")):
        return "источник отклонил авторизацию; требуется проверка служебной сессии"
    if "429" in text or "rate limit" in text or "too many requests" in text:
        return "WB временно ограничил частоту запросов; сохранена последняя успешная версия"
    if any(token in text for token in ("pagination", "coverage is incomplete", "missing_nm_ids")):
        return "WB вернул неполный снимок; публикация отклонена проверкой полноты"
    if any(
        token in text
        for token in (
            "aggregate sentinel",
            "warehouse granularity",
            "source contract",
            "raw-to-canonical",
            "official wb snapshot",
        )
    ):
        return "снимок WB не прошёл проверку source-contract; последняя успешная версия сохранена"
    if any(
        token in text
        for token in (
            "exact dependency changed after snapshot planning",
            "target changed after snapshot planning",
            "source changed after snapshot planning",
        )
    ):
        return (
            "Finance dependency изменилась во время lock-free расчёта; "
            "публикация отклонена exact CAS, последняя успешная версия сохранена"
        )
    if any(token in text for token in ("drifted", "fingerprint mismatch", "source digest")):
        return "источники изменились после dry-run; требуется новый согласованный план"
    if any(token in text for token in ("negative", "cost gap", "invariant")):
        return "расчёт остановлен проверкой целостности складских данных"
    if any(token in text for token in ("sqlite", "database is locked", "operationalerror", "integrity_check")):
        return "временная ошибка хранилища; сохранена последняя успешная версия"
    if "timeout" in text or "timed out" in text:
        return "источник не ответил за допустимое время; сохранена последняя успешная версия"
    if any(token in text for token in ("status 5", "http 5", "bad gateway", "service unavailable")):
        return "внешний сервис временно недоступен; сохранена последняя успешная версия"
    return "синхронизация остановлена; техническая причина доступна в журнале аудита"


def _warehouse_human_evidence(
    provenance: Any,
    *,
    quantity: Any,
    capital_rub: Any,
    quality: Any,
    fallback_date: Any = None,
) -> dict[str, Any]:
    raw = dict(provenance or {}) if isinstance(provenance, Mapping) else {}
    records = _warehouse_evidence_records(
        raw,
        aggregate_quantity=quantity,
        aggregate_capital=capital_rub,
    )
    quality_presentation = _warehouse_quality_presentation(quality)
    items = []
    for record in records:
        invoice = str(record.get("invoice_no") or "")
        operation = str(record.get("operation_id") or "")
        supply = str(
            record.get("wb_supply_id")
            or record.get("shipment_id")
            or record.get("supplier_flow_id")
            or record.get("source_id")
            or ""
        )
        document = (
            str(record.get("document_label") or "")
            or invoice
            or supply
            or operation
            or str(record.get("snapshot_id") or "")
            or "Каноническая проекция"
        )
        business_date = next(
            (
                str(record.get(key) or "")[:10]
                for key in (
                    "business_date",
                    "invoice_date",
                    "accepted_date",
                    "supply_date",
                    "actual_ff_acceptance_date",
                    "snapshot_date",
                    "fetched_at",
                    "created_at",
                    "cutover_date",
                )
                if str(record.get(key) or "")
            ),
            "",
        )
        if not business_date:
            business_date = str(fallback_date or "")[:10]
        record_quality = str(record.get("quality") or "")
        if not record_quality and "expenses_complete_certification" in record:
            record_quality = (
                "certified"
                if bool(record.get("expenses_complete_certification"))
                else "confirmed_payments_provisional_expenses"
            )
        record_quality_presentation = _warehouse_quality_presentation(record_quality or quality)
        allocation = str(record.get("allocation") or "")
        if not allocation:
            if record.get("source") == "canonical_append_only_ff_ledger_replay":
                allocation = "Скользящая средневзвешенная по append-only FF ledger"
            elif record.get("daily_wac_replay") or raw.get("daily_wac_replay"):
                allocation = "Периодическая средневзвешенная по точной бизнес-дате"
            else:
                allocation = "Капитал партии / положительное количество"
        quantity_contribution, capital_contribution = _warehouse_evidence_contribution(
            record,
            aggregate_quantity=quantity,
            aggregate_capital=capital_rub,
            record_count=len(records),
        )
        items.append(
            {
                "document": document,
                "date": business_date or "—",
                "invoice_or_supply": invoice or supply or operation or "—",
                "quantity_source": (
                    "Полное количество строки invoice после первого подтверждённого платежа"
                    if invoice
                    else "Изменение количества в append-only FF ledger"
                    if operation
                    else "Открытый остаток конкретной поставки FF → WB"
                    if supply and record.get("packed_quantity") is not None
                    else str(record.get("source") or "Канонический складской источник")
                ),
                "cost_source": _warehouse_cost_source_label(record),
                "confirmation_status": record_quality_presentation["label_ru"],
                "allocation_method": allocation,
                "quantity_contribution": str(quantity_contribution),
                "capital_contribution_rub": str(capital_contribution),
            }
        )
    return {
        "status": quality_presentation,
        "items": items,
    }


def _warehouse_evidence_records(
    raw: Mapping[str, Any],
    *,
    aggregate_quantity: Any,
    aggregate_capital: Any,
) -> list[dict[str, Any]]:
    source_records = raw.get("source_records")
    records = [dict(item) for item in source_records or [] if isinstance(item, Mapping)]
    if records:
        expanded: list[dict[str, Any]] = []
        for record in records:
            if not record.get("operations"):
                expanded.append(record)
                continue
            record_quantity = record.get("flow_quantity")
            record_capital = record.get("flow_capital_rub")
            if len(records) == 1:
                record_quantity = (
                    aggregate_quantity if record_quantity is None else record_quantity
                )
                record_capital = aggregate_capital if record_capital is None else record_capital
            if record_quantity is None or record_capital is None:
                expanded.append(record)
                continue
            expanded.extend(
                _expand_ff_ledger_evidence_record(
                    record,
                    aggregate_quantity=record_quantity,
                    aggregate_capital=record_capital,
                )
            )
        return expanded
    operations = [dict(item) for item in raw.get("operations") or [] if isinstance(item, Mapping)]
    if not operations:
        return [dict(raw)]

    return _expand_ff_ledger_evidence_record(
        raw,
        aggregate_quantity=aggregate_quantity,
        aggregate_capital=aggregate_capital,
    )


def _expand_ff_ledger_evidence_record(
    raw: Mapping[str, Any],
    *,
    aggregate_quantity: Any,
    aggregate_capital: Any,
) -> list[dict[str, Any]]:
    operations = [dict(item) for item in raw.get("operations") or [] if isinstance(item, Mapping)]

    common = {
        key: value
        for key, value in raw.items()
        if key not in {"operations", "source_records"}
    }
    operation_records: list[dict[str, Any]] = []
    operation_quantity = ZERO
    operation_capital = ZERO
    complete_capital = True
    for operation in operations:
        delta = _optional_decimal(operation.get("quantity_delta"))
        unit_cost = _optional_decimal(operation.get("unit_cost_rub"))
        explicit_capital_delta = _optional_decimal(operation.get("capital_delta_rub"))
        if (raw.get("physical_projection_source") == "current_facility_pool_exact_projection"
                and operation.get("dispatch_fingerprint")):
            explicit_capital_delta = _decimal(operation["physical_capital_delta_rub"])
        capital_delta = (
            explicit_capital_delta
            if explicit_capital_delta is not None
            else delta * unit_cost
            if delta is not None and unit_cost is not None
            else None
        )
        if delta is not None:
            operation_quantity += delta
        if capital_delta is None:
            complete_capital = False
        else:
            operation_capital += capital_delta
        operation_id = str(operation.get("operation_id") or "")
        operation_records.append(
            {
                **common,
                **operation,
                "document_label": f"Операция FF {operation_id}" if operation_id else "Операция FF ledger",
                "business_date": str(operation.get("created_at") or "")[:10],
                "flow_quantity": _text(delta) if delta is not None else None,
                "flow_capital_rub": _text(capital_delta) if capital_delta is not None else None,
                "quality": "moving_weighted_average",
            }
        )

    opening_quantity = _decimal(aggregate_quantity) - operation_quantity
    opening_capital = (
        _decimal(aggregate_capital) - operation_capital
        if complete_capital
        else None
    )
    opening = {
        **common,
        "document_label": "Остаток FF на cutover",
        "business_date": str(raw.get("cutover_date") or "")[:10],
        "flow_quantity": _text(opening_quantity),
        "flow_capital_rub": _text(opening_capital) if opening_capital is not None else None,
        "quality": "moving_weighted_average",
    }
    return [opening, *operation_records]


def _warehouse_evidence_contribution(
    record: Mapping[str, Any],
    *,
    aggregate_quantity: Any,
    aggregate_capital: Any,
    record_count: int,
) -> tuple[str, str]:
    quantity = _optional_decimal(record.get("flow_quantity"))
    capital = _optional_decimal(record.get("flow_capital_rub"))
    if quantity is None and record.get("packed_quantity") is not None:
        packed = _decimal(record.get("packed_quantity"))
        accepted = _decimal(record.get("accepted_quantity"))
        quantity = max(packed - accepted, ZERO)
    if capital is None and quantity is not None:
        unit_cost = _optional_decimal(record.get("pre_acceptance_unit_cost_rub"))
        if unit_cost is None:
            ff_wac = _optional_decimal(record.get("ff_wac_at_ledger_debit_rub"))
            addon = _optional_decimal(record.get("downstream_pre_acceptance_addon_rub"))
            if ff_wac is not None and addon is not None:
                unit_cost = ff_wac + addon
        if unit_cost is not None:
            capital = quantity * unit_cost
    if record_count == 1:
        quantity = quantity if quantity is not None else _optional_decimal(aggregate_quantity)
        capital = capital if capital is not None else _optional_decimal(aggregate_capital)
    return (
        _text(quantity) if quantity is not None else "—",
        _text(capital) if capital is not None else "—",
    )


def _warehouse_cost_source_label(record: Mapping[str, Any]) -> str:
    if record.get("payment_operation_ids") or record.get("cny_fee_operation_ids"):
        parts = ["Фактические CNY-платежи в RUB"]
        if (
            record.get("bank_fee_source_ids")
            or record.get("cny_fee_operation_ids")
            or _decimal(record.get("direct_rub_bank_fees")) > ZERO
        ):
            parts.append("связанные банковские комиссии")
        if record.get("china_expense_sources"):
            parts.append("документы расходов этапа Китай → FF")
        return ", ".join(parts)
    if record.get("ff_wac_at_ledger_debit_rub") is not None:
        return "WAC FF на момент списания и расходы этапа FF → WB"
    if record.get("operation_id"):
        return "Себестоимость на момент операции append-only FF ledger"
    source = str(record.get("source") or "")
    if source == "canonical_append_only_ff_ledger_replay":
        return "SKU-стоимость базовой приёмки и replay канонического FF ledger"
    if "snapshot" in source or record.get("snapshot_id"):
        return "Официальный snapshot WB и каноническая предыдущая WAC"
    return source or "Каноническая складская стоимость"


def _balance_public(item: Mapping[str, Any]) -> dict[str, Any]:
    return _public_line_payload({
        **dict(item),
        "certified": bool(item.get("certified")),
        "provenance": _loads(item.get("provenance_json"), {}),
    })


def _cutover_public(row: Mapping[str, Any] | sqlite3.Row) -> dict[str, Any]:
    return {
        "cutover_id": str(row["cutover_id"]),
        "cutover_at": str(row["cutover_at"]),
        "status": str(row["status"]),
        "plan_fingerprint": str(row["plan_fingerprint"]),
        "source_watermarks": _loads(row["source_watermarks_json"], {}),
        "absorbed_supply_revisions": _loads(row["absorbed_supply_revisions_json"], {}),
        "backup": _loads(row["backup_json"], {}),
    }


def _version_public(row: Mapping[str, Any] | sqlite3.Row) -> dict[str, Any]:
    return {
        "version_id": str(row["version_id"]),
        "version_kind": str(row["version_kind"]),
        "effective_at": str(row["effective_at"]),
        "status": str(row["status"]),
        "plan_fingerprint": str(row["plan_fingerprint"]),
        "local_source_digest": str(row["local_source_digest"]),
        "source_watermarks": _loads(row["source_watermarks_json"], {}),
    }


def _document_public(item: Mapping[str, Any]) -> dict[str, Any]:
    value = dict(item)
    provenance = _loads(value.get("provenance_json"), {})
    if provenance.get("valuation_complete") is False:
        value["known_capital_rub"] = value.get("capital_rub")
        value["capital_rub"] = None
        value.update(valuation_complete=False, status_label="Стоимость не подтверждена")
    return {**value, "provenance": provenance}


def _unmatched_public(item: Mapping[str, Any]) -> dict[str, Any]:
    value = dict(item)
    provenance = _loads(value.get("provenance_json"), {})
    quality = (
        str(provenance.get("quality") or "")
        if isinstance(provenance, Mapping)
        else ""
    ) or "pooled_final_acceptance_discrepancy"
    return {
        **value,
        "provenance": provenance,
        "human_evidence": _warehouse_human_evidence(
            provenance,
            quantity=value.get("quantity"),
            capital_rub="0",
            quality=quality,
            fallback_date=value.get("business_date"),
        ),
    }


def _verify_version(conn: sqlite3.Connection, *, version_id: str, expected: Mapping[str, Any]) -> None:
    stored = conn.execute(
        "SELECT warehouse_key,nm_id,quantity,wac_rub,capital_rub,cost_covered_quantity FROM sheet_vitrina_v1_warehouse_functional_balances WHERE version_id=? ORDER BY warehouse_key,nm_id",
        (version_id,),
    ).fetchall()
    actual = [list(row) for row in stored]
    wanted = [
        [item["warehouse_key"], int(item["nm_id"]), item["quantity"], item["wac_rub"], item["capital_rub"], item["cost_covered_quantity"]]
        for item in sorted(expected["lines"], key=lambda item: (item["warehouse_key"], int(item["nm_id"])))
    ]
    if actual != wanted:
        raise WarehouseFunctionalError("functional apply readback mismatch")
    stored_reservations = [
        list(row)
        for row in conn.execute(
            """SELECT supply_id,nm_id,quantity
               FROM sheet_vitrina_v1_warehouse_functional_ff_reservations
               WHERE version_id=? ORDER BY supply_id,nm_id""",
            (version_id,),
        ).fetchall()
    ]
    wanted_reservations = [
        [str(item["supply_id"]), int(item["nm_id"]), str(item["quantity"])]
        for item in sorted(
            expected.get("ff_reservations") or [],
            key=lambda item: (str(item["supply_id"]), int(item["nm_id"])),
        )
    ]
    if stored_reservations != wanted_reservations:
        raise WarehouseFunctionalError("functional FF reservation readback mismatch")
    if len(expected["summaries"]) != 6:
        raise WarehouseFunctionalError("functional apply did not publish six warehouses")


def _supply_revision(row: Mapping[str, Any]) -> str:
    return "sha256:" + _hash(
        {
            "supply_id": row.get("supply_id"),
            "status_id": row.get("status_id"),
            "normalized": _stable_supply_normalized(row.get("normalized_row_json")),
            "goods_hash": row.get("raw_goods_hash"),
            "goods": row.get("raw_goods_json"),
            "updated": row.get("updated_date"),
        }
    )


def _stable_supply_normalized(value: Any) -> Any:
    normalized = _loads(value, value)
    if not isinstance(normalized, Mapping):
        return normalized
    business_state = dict(normalized)
    for key in ("synced_at", "last_list_synced_at", "last_enriched_at"):
        business_state.pop(key, None)
    return business_state


def _supply_revisions(rows: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    return {
        str(row.get("supply_id") or ""): _supply_revision(row)
        for row in rows
        if str(row.get("supply_id") or "")
    }


def _current_wb_supply_revisions(
    conn: sqlite3.Connection,
) -> dict[str, str]:
    supplies = [
        dict(row)
        for row in conn.execute(
            "SELECT * FROM sheet_vitrina_v1_wb_supplies ORDER BY supply_id"
        ).fetchall()
    ]
    corrections = [
        dict(row)
        for row in conn.execute(
            f"""
            SELECT * FROM {BOX_CORRECTION_TABLE}
            WHERE status='applied'
            ORDER BY supply_id,applied_at,correction_id
            """
        ).fetchall()
    ]
    normalized = _functional_local_source_view(
        {
            "wb_supplies": supplies,
            "box_corrections": corrections,
        }
    )
    return _supply_revisions(normalized["wb_supplies"])


def _supply_business_date(record: Mapping[str, Any], row: Mapping[str, Any]) -> str:
    for key in (
        "actual_acceptance_date",
        "acceptance_date",
        "fact_date",
        "closed_at",
        "updated_date",
    ):
        value = str(record.get(key) or row.get(key) or "")
        if len(value) >= 10:
            return value[:10]
    return ""


def _validated_financial_expense(
    *,
    document: Mapping[str, Any],
    expense: Mapping[str, Any],
) -> bool:
    """Only reviewed parser output can enter canonical warehouse capital."""

    return (
        str(document.get("parse_status") or "") in {"parsed", "confirmed"}
        and str(expense.get("status") or "parsed") in {"parsed", "confirmed"}
    )


def _counted_cny_operation(
    operation: Mapping[str, Any],
    *,
    document: Mapping[str, Any] | None = None,
) -> bool:
    """Mirror ledger replay while excluding genuinely reviewable documents."""

    operation_status = str(operation.get("status") or "").strip().lower()
    document_status = str(
        operation.get("document_status")
        or (document or {}).get("status")
        or ""
    ).strip().lower()
    error_reason = str(operation.get("error_reason") or "").strip().lower()
    if document_status not in {"", "posted"}:
        return False
    if operation_status == "posted":
        return True
    return (
        operation_status == "needs_review"
        and document_status == "posted"
        and error_reason == "date_only_deterministic_sequence"
    )


def _line_value(row: Mapping[str, Any]) -> Decimal:
    raw_amount = row.get("amount")
    if raw_amount is not None and str(raw_amount).strip():
        # A parser-supplied amount is primary invoice evidence.  In particular,
        # an explicit zero/negative amount must fail closed upstream rather than
        # being silently reconstructed from quantity and unit price.
        return _decimal(raw_amount)
    return _decimal(row.get("qty")) * _decimal(row.get("unit_price"))


def _supplier_flow_id(shipment_id: str) -> str:
    return "supplier_flow_" + hashlib.sha256(str(shipment_id).encode("utf-8")).hexdigest()[:20]


def _linear(x: Decimal, x1: Decimal, y1: Decimal, x2: Decimal, y2: Decimal) -> Decimal:
    if x1 == x2:
        return y1
    return y1 + (x - x1) * (y2 - y1) / (x2 - x1)


def _watermark(rows: Iterable[Mapping[str, Any]], key: str, fallback: str = "") -> dict[str, Any]:
    values = [str(row.get(key) or row.get(fallback) or "") for row in rows]
    return {
        "row_count": len(values),
        "max": max(values, default=""),
        "digest": "sha256:" + _hash(list(rows)),
    }


def _stable_id(prefix: str, payload: Any) -> str:
    return f"{prefix}_" + _hash(payload)[:24]


def _fingerprint(payload: Mapping[str, Any]) -> str:
    normalized = {key: value for key, value in payload.items() if key != "plan_fingerprint"}
    return "sha256:" + _hash(normalized)


def _calculation_digest(plan: Mapping[str, Any]) -> str:
    """Hash derived business state without volatile source-capture identities.

    A fresh official WB fetch intentionally has a new ``snapshot_id`` and
    ``fetched_at`` even when every quantity and calculated rouble value is
    unchanged.  Those capture facts remain protected by the external source
    guards and the exact plan fingerprint, but must not make the independent
    semantic recheck report a false calculation drift.
    """

    projection = [
        {
            key: item.get(key)
            for key in (
                "as_of_date",
                "nm_id",
                "quantity",
                "wac_rub",
                "capital_rub",
                "quality",
            )
        }
        for item in plan.get("historical_wb_cost_projection") or []
    ]
    lines = [
        {
            key: item.get(key)
            for key in (
                "warehouse_key",
                "nm_id",
                "quantity",
                "wac_rub",
                "capital_rub",
                "cost_covered_quantity",
                "coverage_share",
                "quality",
                "certified",
                "wb_quantity",
                "wb_in_way_to_client",
                "wb_in_way_from_client",
            )
        }
        for item in plan.get("lines") or []
    ]
    unmatched = [
        {
            key: item.get(key)
            for key in (
                "source_id",
                "source_fingerprint",
                "business_date",
                "nm_id",
                "quantity",
                "matched_quantity",
                "reason",
            )
        }
        for item in plan.get("unmatched_doprinato") or []
    ]
    events = [
        {
            key: item.get(key)
            for key in (
                "event_type",
                "source_id",
                "source_fingerprint",
                "business_date",
                "nm_id",
                "quantity",
                "capital_rub",
            )
        }
        for item in plan.get("new_events") or []
    ]
    movement_documents = [
        {
            key: item.get(key)
            for key in (
                "document_type",
                "warehouse_key",
                "occurred_at",
                "source_id",
                "source_fingerprint",
                "quantity",
                "capital_rub",
            )
        }
        | {
            "lines": [
                {
                    key: line.get(key)
                    for key in ("nm_id", "quantity", "wac_rub", "capital_rub")
                }
                for line in item.get("lines") or []
            ]
        }
        for item in plan.get("movement_documents") or []
    ]
    payload = {
        # The opening map is itself frozen primary evidence; retain its exact
        # provenance and quality in the semantic guard.
        "opening_cost_map": plan.get("opening_cost_map") or [],
        "historical_wb_cost_projection": projection,
        "lines": lines,
        "summaries": plan.get("summaries") or {},
        "unmatched_doprinato": unmatched,
        "new_events": events,
        **({"wb_receipts": plan["source_watermarks"]["wb_receipt_valuation_v1"]}
           if "wb_receipt_valuation_v1" in (plan.get("source_watermarks") or {}) else {}),
        "movement_documents": movement_documents,
        "supplier_cost_states": plan.get("supplier_cost_states") or [],
        "ff_reservations": plan.get("ff_reservations") or [],
        "invariants": plan.get("invariants") or {},
    }
    return "sha256:" + _hash(payload)


def _hash(value: Any) -> str:
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _loads(value: Any, default: Any) -> Any:
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(str(value or ""))
    except (TypeError, ValueError, json.JSONDecodeError):
        return default


def _clone(value: Any) -> Any:
    return json.loads(_json(value))


def _ff_ledger_line_cost_snapshot(
    row: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Return an exact immutable line cost, never a synthetic fallback."""

    raw = row.get("raw")
    if not isinstance(raw, Mapping):
        raw = _loads(row.get("raw_json"), {})
    snapshot = raw.get("cost_snapshot") if isinstance(raw, Mapping) else None
    if not isinstance(snapshot, Mapping):
        return None
    unit_cost = _optional_decimal(snapshot.get("unit_cost_rub"))
    capital_delta = _optional_decimal(snapshot.get("capital_delta_rub"))
    quantity_delta = _decimal(row.get("quantity_delta"))
    if (
        quantity_delta == ZERO
        or unit_cost is None
        or unit_cost <= ZERO
        or capital_delta is None
    ):
        raise WarehouseFunctionalError("invalid frozen FF ledger cost snapshot")
    if abs(capital_delta - quantity_delta * unit_cost) > Decimal("0.000000000000000001"):
        raise WarehouseFunctionalError("frozen FF ledger cost snapshot does not conserve capital")
    quality = str(snapshot.get("quality") or "").strip()
    if not quality:
        raise WarehouseFunctionalError("frozen FF ledger cost snapshot quality is missing")
    return {
        # Capital is the authoritative immutable money amount. Re-derive the
        # ratio so repeating Decimal division cannot leave a sub-audit residue.
        "unit_cost_rub": abs(capital_delta / quantity_delta),
        "capital_delta_rub": capital_delta,
        "quality": quality,
        "provenance": dict(snapshot.get("provenance") or {}),
    }


def _ff_ledger_line_cost_adjustment(
    row: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Return an exact zero-quantity capital delta for audited FF overhead."""

    raw = row.get("raw")
    if not isinstance(raw, Mapping):
        raw = _loads(row.get("raw_json"), {})
    adjustment = raw.get("cost_adjustment") if isinstance(raw, Mapping) else None
    if not isinstance(adjustment, Mapping):
        return None
    if _decimal(row.get("quantity_delta")) != ZERO:
        raise WarehouseFunctionalError("FF cost-only adjustment must not change quantity")
    capital_delta = _optional_decimal(adjustment.get("capital_delta_rub"))
    basis_quantity = _optional_decimal(adjustment.get("allocation_basis_quantity"))
    if capital_delta is None or capital_delta == ZERO or basis_quantity is None or basis_quantity <= ZERO:
        raise WarehouseFunctionalError("invalid FF cost-only allocation snapshot")
    document_id = str(adjustment.get("document_id") or "").strip()
    business_date = str(adjustment.get("business_date") or "").strip()
    source_revision = str(adjustment.get("source_revision") or "").strip()
    if not document_id or len(business_date) != 10 or not source_revision:
        raise WarehouseFunctionalError("incomplete FF cost-only allocation provenance")
    return {
        "capital_delta_rub": capital_delta,
        "allocation_basis_quantity": basis_quantity,
        "provenance": dict(adjustment),
    }


def _ff_cost_adjusted_state(
    *,
    current_quantity: Decimal,
    current_capital: Decimal,
    adjustment: Mapping[str, Any],
    operation_id: str,
    nm_id: int,
) -> tuple[Decimal, Decimal]:
    basis_quantity = _decimal(adjustment.get("allocation_basis_quantity"))
    capital_delta = _decimal(adjustment.get("capital_delta_rub"))
    if current_quantity <= ZERO or current_quantity != basis_quantity:
        raise WarehouseFunctionalError(
            "FF cost-only allocation basis changed for "
            f"{operation_id}:{nm_id}: {current_quantity} != {basis_quantity}"
        )
    adjusted_capital = current_capital + capital_delta
    if adjusted_capital <= ZERO:
        raise WarehouseFunctionalError(
            f"FF cost-only adjustment {operation_id}:{nm_id} would make capital non-positive"
        )
    return adjusted_capital, adjusted_capital / current_quantity


def _ff_operations_for_replay(
    operations: Iterable[Mapping[str, Any]],
    *,
    boundary: str,
) -> list[dict[str, Any]]:
    """Insert cost-only FF documents at end-of-business-date without reordering quantity history."""

    normalized = [
        dict(item)
        for item in operations
        if str(item.get("created_at") or "") > boundary
    ]
    adjustment_types = {"ff_overhead_allocation", "ff_overhead_reversal"}
    base = [
        item for item in normalized
        if str(item.get("operation_type") or "") not in adjustment_types
    ]
    adjustments = [
        item for item in normalized
        if str(item.get("operation_type") or "") in adjustment_types
    ]
    if not adjustments:
        return base

    def business_date(item: Mapping[str, Any]) -> str:
        return str(
            item.get("business_effective_date")
            or str(item.get("created_at") or "")[:10]
        )[:10]

    buckets: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for adjustment in sorted(
        adjustments,
        key=lambda item: (
            business_date(item),
            str(item.get("created_at") or ""),
            str(item.get("operation_id") or ""),
        ),
    ):
        target_date = business_date(adjustment)
        later_seen = False
        eligible_count = 0
        ambiguous: list[str] = []
        for item in base:
            item_date = business_date(item)
            if item_date <= target_date:
                if later_seen:
                    ambiguous.append(str(item.get("operation_id") or ""))
                eligible_count += 1
            else:
                later_seen = True
        if ambiguous:
            raise WarehouseFunctionalError(
                "FF cost-only business chronology is ambiguous for "
                f"{adjustment.get('operation_id')}: {','.join(ambiguous[:20])}"
            )
        buckets[eligible_count].append(adjustment)

    result: list[dict[str, Any]] = []
    result.extend(buckets.get(0, []))
    for index, item in enumerate(base, start=1):
        result.append(item)
        result.extend(buckets.get(index, []))
    return result


def _decimal(value: Any) -> Decimal:
    if isinstance(value, Decimal):
        return value
    if value in (None, ""):
        return ZERO
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise WarehouseFunctionalError(f"invalid decimal: {value!r}") from exc
    if not result.is_finite():
        raise WarehouseFunctionalError(f"non-finite decimal: {value!r}")
    return result


def _optional_decimal(value: Any) -> Decimal | None:
    if value in (None, ""):
        return None
    return _decimal(value)


def _text(value: Decimal | None) -> str:
    if value is None:
        return ""
    # Decimal.normalize()/quantize() observe the active context.  Serialization
    # is part of the accounting boundary, so it must preserve the same exact
    # tails as source folding regardless of the caller's process context.
    with localcontext() as context:
        context.prec = 160
        normalized = value.normalize()
        if normalized == normalized.to_integral():
            return str(normalized.quantize(ONE))
        return format(normalized, "f")


def _discard_uncommitted_backup(backup: Mapping[str, Any] | None) -> None:
    """Remove only the coherent backup created by an apply that never committed."""

    path_value = str((backup or {}).get("path") or "")
    if not path_value:
        return
    path = Path(path_value)
    if not path.is_absolute():
        return
    for candidate in (path, Path(str(path) + "-wal"), Path(str(path) + "-shm")):
        candidate.unlink(missing_ok=True)


def _connect(path: Path) -> sqlite3.Connection:
    conn = connect_sqlite(path, timeout_ms=30_000)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _nomenclature_names_from_connection(
    conn: sqlite3.Connection,
) -> dict[int, dict[str, str]]:
    """Resolve UI identities through a query-only connection."""

    if sku_catalog.unified_readers():
        result = {}
        for row in sku_catalog.read_catalog_snapshot(conn).select("full"):
            nm = row.get("nm_id")
            if not nm:
                continue
            if nm in result:
                result[nm] = {"sku": str(nm), "name": "", "barcode": "", "source": "nm_id",
                              "warning": "Неоднозначная номенклатура — требуется проверка"}
            else:
                result[nm] = {"sku": row.get("our_sku") or row.get("vendor_code") or str(nm),
                              "name": row.get("nomenclature_name") or row.get("wb_title") or "",
                              "barcode": row.get("barcode") or "", "source": sku_catalog.ITEMS, "warning": ""}
        return result
    result: dict[int, dict[str, str]] = {}
    current = conn.execute(
        "SELECT bundle_version FROM registry_upload_current_state WHERE slot=1"
    ).fetchone()
    if current is not None:
        for row in conn.execute(
            """SELECT nm_id,display_name FROM registry_upload_config_v2
               WHERE bundle_version=? ORDER BY display_order,nm_id""",
            (str(current["bundle_version"]),),
        ).fetchall():
            nm_id = int(row["nm_id"])
            result[nm_id] = {
                "sku": str(row["display_name"] or nm_id),
                "name": str(row["display_name"] or ""),
                "barcode": "",
                "source": "config_v2",
                "warning": "",
            }
    active_by_nm: defaultdict[int, list[dict[str, Any]]] = defaultdict(list)
    for row in conn.execute(
        """SELECT nm_id,our_sku,vendor_code,nomenclature_name,wb_title,barcode
           FROM sheet_vitrina_v1_nomenclature_items
           WHERE is_active=1 AND nm_id IS NOT NULL AND nm_id>0
           ORDER BY nm_id,item_id"""
    ).fetchall():
        active_by_nm[int(row["nm_id"])].append(dict(row))
    for nm_id, candidates in active_by_nm.items():
        identities = {
            (
                str(item.get("our_sku") or item.get("vendor_code") or "").strip(),
                str(item.get("nomenclature_name") or item.get("wb_title") or "").strip(),
                str(item.get("barcode") or "").strip(),
            )
            for item in candidates
        }
        if len(identities) != 1:
            existing = result.setdefault(
                nm_id,
                {"sku": str(nm_id), "name": "", "barcode": "", "source": "nm_id"},
            )
            existing["warning"] = "Неоднозначная активная номенклатура — требуется проверка"
            continue
        sku, name, barcode = next(iter(identities))
        existing = result.get(nm_id, {})
        result[nm_id] = {
            "sku": sku or str(existing.get("sku") or nm_id),
            "name": name or str(existing.get("name") or ""),
            "barcode": barcode or str(existing.get("barcode") or ""),
            "source": "active_nomenclature_exact_nm_id",
            "warning": "",
        }
    return result


def _connect_readonly(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(
        f"file:{path.resolve()}?mode=ro",
        uri=True,
        timeout=30,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    if int(conn.execute("PRAGMA query_only").fetchone()[0]) != 1:
        conn.close()
        raise WarehouseFunctionalError(
            "warehouse query-only read could not enable SQLite query_only"
        )
    return conn


def _targeted_recalc_request_identity(
    item: Mapping[str, Any],
) -> dict[str, Any]:
    raw_nm_ids = item.get("affected_nm_ids")
    if raw_nm_ids is None:
        raw_nm_ids = _loads(item.get("affected_nm_ids_json"), [])
    identity = {
        "queue_id": str(item.get("queue_id") or "").strip(),
        "stable_source_id": str(
            item.get("stable_source_id") or ""
        ).strip(),
        "source_revision": str(item.get("source_revision") or "").strip(),
        "effective_date": str(item.get("effective_date") or "")[:10],
        "affected_nm_ids": sorted(
            {
                int(value)
                for value in (raw_nm_ids or [])
                if int(value) > 0
            }
        ),
    }
    if (
        not identity["queue_id"]
        or not identity["stable_source_id"]
        or not identity["source_revision"]
        or not identity["effective_date"]
        or not identity["affected_nm_ids"]
    ):
        raise WarehouseFunctionalError(
            "targeted recalculation request identity is incomplete"
        )
    return identity


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _business_date_value(value: Any) -> str:
    normalized = str(value or "").strip()
    if not normalized:
        return ""
    if len(normalized) == 10:
        return normalized
    return business_date_from_timestamp(normalized)
