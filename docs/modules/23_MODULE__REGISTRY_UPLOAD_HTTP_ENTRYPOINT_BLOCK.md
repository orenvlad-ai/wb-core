---
title: "Модуль: registry_upload_http_entrypoint_block"
doc_id: "WB-CORE-MODULE-23-REGISTRY-UPLOAD-HTTP-ENTRYPOINT-BLOCK"
doc_type: "module"
status: "active"
purpose: "Зафиксировать канонический модульный reference по bounded checkpoint блока `registry_upload_http_entrypoint_block`."
scope: "Первый live inbound HTTP entrypoint для V2-реестров, separate `COST_PRICE` upload contour и narrow operator surface для `sheet_vitrina_v1`: canonical bundle request, sibling cost-price request, thin request -> runtime -> response wiring, server-side `activated_at`, separated refresh/load actions, date-aware plan/status read, compact read-only daily/stock/plan-execution report surfaces, repo-owned orchestration-first operator page, sibling phase-4 web-vitrina page composition поверх stable seams и existing read route, read-only `Отзывы` tab/feedbacks route over official WB API, bounded server-side factory-order supply contour, common-shell system actions `Инструкции`/`Настройки` and server-owned section-based runtime users/admin auth model without SPA/build pipeline."
source_basis:
  - "artifacts/registry_upload_http_entrypoint/input/registry_upload_bundle__fixture.json"
  - "artifacts/registry_upload_http_entrypoint/evidence/initial__registry-upload-http-entrypoint__evidence.md"
related_modules:
  - "packages/contracts/cost_price_upload.py"
  - "packages/contracts/factory_order_supply.py"
  - "packages/contracts/cny_ledger.py"
  - "packages/contracts/supplier_shipments.py"
  - "packages/contracts/registry_upload_bundle_v1.py"
  - "packages/contracts/registry_upload_file_backed_service.py"
  - "packages/contracts/registry_upload_db_backed_runtime.py"
  - "packages/contracts/registry_upload_http_entrypoint.py"
  - "packages/contracts/wb_regional_supply_planning.py"
  - "packages/contracts/web_vitrina_contract.py"
  - "packages/contracts/web_vitrina_gravity_table_adapter.py"
  - "packages/application/cost_price_upload.py"
  - "packages/application/factory_order_sales_history.py"
  - "packages/application/factory_order_supply.py"
  - "packages/application/stock_ff_onec_source.py"
  - "packages/application/supplier_invoice_parser.py"
  - "packages/application/supplier_shipments.py"
  - "packages/application/cny_ledger.py"
  - "packages/application/wb_regional_supply_export.py"
  - "packages/application/resources/wb_supply_upload_template.xlsx"
  - "packages/application/wb_regional_supply_planning.py"
  - "packages/application/registry_upload_http_entrypoint.py"
  - "packages/application/registry_upload_db_backed_runtime.py"
  - "packages/application/simple_xlsx.py"
  - "packages/application/sheet_vitrina_v1_load_bridge.py"
  - "packages/application/sheet_vitrina_v1_plan_report.py"
  - "packages/application/sheet_vitrina_v1_feedbacks.py"
  - "packages/application/sheet_vitrina_v1_feedbacks_ai.py"
  - "packages/application/sheet_vitrina_v1_feedbacks_complaints.py"
  - "packages/application/sheet_vitrina_v1_web_vitrina.py"
  - "packages/application/web_vitrina_gravity_table_adapter.py"
  - "packages/application/web_vitrina_page_composition.py"
  - "packages/application/operator_instructions.py"
  - "packages/adapters/registry_upload_http_entrypoint.py"
  - "packages/adapters/wb_feedbacks.py"
  - "packages/adapters/openai_feedbacks_ai.py"
  - "packages/adapters/templates/sheet_vitrina_v1_web_vitrina.html"
  - "packages/adapters/templates/sheet_vitrina_v1_settings.html"
  - "packages/adapters/templates/sheet_vitrina_v1_instructions.html"
  - "packages/adapters/templates/sheet_vitrina_v1_supplier.html"
  - "apps/seller_portal_automation_guard.py"
  - "apps/seller_portal_automation_guard_smoke.py"
related_tables:
  - "CONFIG_V2"
  - "METRICS_V2"
  - "FORMULAS_V2"
  - "sheet_vitrina_v1_users"
  - "sheet_vitrina_v1_source_health_status"
  - "sheet_vitrina_v1_health_observations"
  - "sheet_vitrina_v1_health_transitions"
  - "sheet_vitrina_v1_health_recovery_receipts"
related_endpoints:
  - "POST /v1/registry-upload/bundle"
  - "POST /v1/cost-price/upload"
  - "POST /v1/sheet-vitrina-v1/refresh"
  - "POST /v1/sheet-vitrina-v1/load"
  - "POST /v1/sheet-vitrina-v1/seller-portal-recovery/start"
  - "POST /v1/sheet-vitrina-v1/web-vitrina/seller-portal-recovery/start"
  - "POST /v1/sheet-vitrina-v1/seller-portal-recovery/stop"
  - "GET /v1/sheet-vitrina-v1/seller-portal-session/check"
  - "GET /v1/sheet-vitrina-v1/daily-report"
  - "GET /v1/sheet-vitrina-v1/stock-report"
  - "GET /v1/sheet-vitrina-v1/plan-report"
  - "GET /v1/sheet-vitrina-v1/plan-report/baseline-template.xlsx"
  - "POST /v1/sheet-vitrina-v1/plan-report/baseline-upload"
  - "GET /v1/sheet-vitrina-v1/plan-report/baseline-status"
  - "GET /v1/sheet-vitrina-v1/feedbacks"
  - "POST /v1/sheet-vitrina-v1/feedbacks/export.xlsx"
  - "GET /v1/sheet-vitrina-v1/feedbacks/ai-prompt"
  - "POST /v1/sheet-vitrina-v1/feedbacks/ai-prompt"
  - "POST /v1/sheet-vitrina-v1/feedbacks/ai-analyze"
  - "GET /v1/sheet-vitrina-v1/feedbacks/complaints"
  - "POST /v1/sheet-vitrina-v1/feedbacks/complaints/sync-status"
  - "GET /v1/sheet-vitrina-v1/feedbacks/complaints/sync-status/job?run_id=..."
  - "POST /v1/sheet-vitrina-v1/feedbacks/complaints/submit-selected"
  - "GET /v1/sheet-vitrina-v1/feedbacks/complaints/submit-job?run_id=..."
  - "GET /v1/sheet-vitrina-v1/plan"
  - "GET /v1/sheet-vitrina-v1/status"
  - "GET /v1/sheet-vitrina-v1/job"
  - "GET /v1/sheet-vitrina-v1/seller-portal-recovery/status"
  - "GET /v1/sheet-vitrina-v1/seller-portal-recovery/launcher.zip"
  - "POST /v1/sheet-vitrina-v1/web-vitrina/group-refresh"
  - "GET /v1/sheet-vitrina-v1/web-vitrina/health"
  - "POST /v1/sheet-vitrina-v1/web-vitrina/health/recovery/start"
  - "GET /sheet-vitrina-v1/operator"
  - "GET /sheet-vitrina-v1/vitrina"
  - "GET /sheet-vitrina-v1/instructions"
  - "GET /login"
  - "POST /login"
  - "GET /logout"
  - "POST /logout"
  - "GET /v1/sheet-vitrina-v1/web-vitrina"
  - "GET/POST /v1/sheet-vitrina-v1/web-vitrina/auto-schedules"
  - "POST /v1/sheet-vitrina-v1/web-vitrina/auto-schedules/run-now"
  - "GET /v1/sheet-vitrina-v1/supply/factory-order/status"
  - "GET /v1/sheet-vitrina-v1/supply/factory-order/template/stock-ff.xlsx"
  - "GET /v1/sheet-vitrina-v1/supply/factory-order/stock-ff/onec-check"
  - "GET /v1/sheet-vitrina-v1/supply/factory-order/stock-ff/onec.xlsx"
  - "GET /v1/sheet-vitrina-v1/supply/factory-order/template/inbound-factory.xlsx"
  - "GET /v1/sheet-vitrina-v1/supply/factory-order/template/inbound-ff-to-wb.xlsx"
  - "POST /v1/sheet-vitrina-v1/supply/factory-order/upload/stock-ff"
  - "POST /v1/sheet-vitrina-v1/supply/factory-order/upload/inbound-factory"
  - "POST /v1/sheet-vitrina-v1/supply/factory-order/upload/inbound-ff-to-wb"
  - "POST /v1/sheet-vitrina-v1/supply/factory-order/calculate"
  - "GET /v1/sheet-vitrina-v1/supply/factory-order/recommendation.xlsx"
  - "GET /v1/sheet-vitrina-v1/supply/wb-regional/status"
  - "POST /v1/sheet-vitrina-v1/supply/wb-regional/calculate"
  - "POST /v1/sheet-vitrina-v1/supply/wb-regional/planning-options"
  - "GET /v1/sheet-vitrina-v1/supply/wb-regional/district/{district_key}.xlsx"
  - "GET /v1/sheet-vitrina-v1/supply/wb-regional/recommendations.zip"
  - "GET /v1/sheet-vitrina-v1/supply/calculations"
  - "GET /v1/sheet-vitrina-v1/supply/calculations/{record_id}"
  - "GET /v1/sheet-vitrina-v1/supply/calculations/{record_id}/download"
  - "GET /v1/sheet-vitrina-v1/supply/wb-supplies/overlay-options"
  - "GET /v1/sheet-vitrina-v1/supply/wb-warehouses/exclusion-options"
  - "GET/POST /v1/sheet-vitrina-v1/supply/wb-warehouses/exclusion-settings"
  - "GET/POST /v1/sheet-vitrina-v1/settings/auto-updates"
  - "GET/POST /v1/sheet-vitrina-v1/settings/calculation-parameters"
  - "POST /v1/sheet-vitrina-v1/settings/calculation-parameters/preview"
  - "GET/POST /v1/sheet-vitrina-v1/settings/calculation-parameters-v4"
  - "POST /v1/sheet-vitrina-v1/settings/calculation-parameters-v4/preview"
  - "GET /v1/sheet-vitrina-v1/settings/sources-sessions"
  - "POST /v1/sheet-vitrina-v1/settings/sources-sessions/spp-proxy/check"
  - "GET /v1/sheet-vitrina-v1/auto-updates/status"
  - "POST /v1/sheet-vitrina-v1/warehouses/sync"
  - "GET /v1/sheet-vitrina-v1/warehouses/sync/status"
  - "GET /v1/sheet-vitrina-v1/warehouses/ff/documents"
  - "GET /v1/sheet-vitrina-v1/warehouses/ff/documents/{document_id}"
  - "GET /v1/sheet-vitrina-v1/warehouses/ff/documents/{document_id}/file"
  - "GET /v1/sheet-vitrina-v1/warehouses/ff/inventory/template.xlsx"
  - "POST /v1/sheet-vitrina-v1/warehouses/ff/inventory/preview"
  - "GET /v1/sheet-vitrina-v1/warehouses/ff/inventory/status"
  - "POST /v1/sheet-vitrina-v1/warehouses/ff/inventory/confirm"
  - "POST /v1/sheet-vitrina-v1/warehouses/ff/inventory/rollback"
  - "POST /v1/sheet-vitrina-v1/warehouses/ff/overhead/preview"
  - "GET /v1/sheet-vitrina-v1/warehouses/ff/overhead/status"
  - "POST /v1/sheet-vitrina-v1/warehouses/ff/overhead/confirm"
  - "POST /v1/sheet-vitrina-v1/warehouses/ff/overhead/reversal/preview"
  - "POST /v1/sheet-vitrina-v1/warehouses/ff/overhead/reversal/confirm"
  - "GET /v1/sheet-vitrina-v1/supply/supplier-shipments"
  - "POST /v1/sheet-vitrina-v1/supply/supplier-shipments/parse"
  - "POST /v1/sheet-vitrina-v1/supply/supplier-shipments"
  - "GET /v1/sheet-vitrina-v1/supply/supplier-shipments/{shipment_id}"
  - "PATCH /v1/sheet-vitrina-v1/supply/supplier-shipments/{shipment_id}"
  - "DELETE /v1/sheet-vitrina-v1/supply/supplier-shipments/{shipment_id}"
  - "POST /v1/sheet-vitrina-v1/supply/supplier-shipments/{shipment_id}/rematch"
  - "POST /v1/sheet-vitrina-v1/supply/supplier-shipments/{shipment_id}/price-check"
  - "GET /v1/sheet-vitrina-v1/supply/supplier-shipments/{shipment_id}/invoice"
  - "GET /v1/sheet-vitrina-v1/supply/supplier-shipments/{shipment_id}/contract"
  - "PATCH /v1/sheet-vitrina-v1/supply/supplier-shipments/{shipment_id}/contract"
  - "POST /v1/sheet-vitrina-v1/supply/supplier-shipments/{shipment_id}/contract"
  - "GET /v1/sheet-vitrina-v1/supply/cny-account"
  - "POST /v1/sheet-vitrina-v1/supply/cny-account/documents"
  - "GET /v1/sheet-vitrina-v1/supply/cny-account/conversions"
  - "GET /v1/sheet-vitrina-v1/supply/cny-account/ledger"
  - "POST /v1/sheet-vitrina-v1/supply/cny-account/opening-balance"
  - "POST /v1/sheet-vitrina-v1/supply/cny-account/replay"
  - "DELETE /v1/sheet-vitrina-v1/supply/cny-account/documents/{document_id}"
  - "GET /v1/sheet-vitrina-v1/supply/cny-account/documents/{document_id}/file"
  - "GET /sheet-vitrina-v1/settings"
  - "GET /v1/sheet-vitrina-v1/settings/nomenclature"
  - "POST /v1/sheet-vitrina-v1/settings/nomenclature"
  - "POST /v1/sheet-vitrina-v1/settings/nomenclature/barcode-sync"
  - "PATCH /v1/sheet-vitrina-v1/settings/nomenclature/{item_id}"
  - "POST /v1/sheet-vitrina-v1/settings/nomenclature/{item_id}/barcode-sync"
  - "DELETE /v1/sheet-vitrina-v1/settings/nomenclature/{item_id}"
  - "GET /v1/sheet-vitrina-v1/settings/sku-groups"
  - "POST /v1/sheet-vitrina-v1/settings/sku-groups"
  - "PATCH /v1/sheet-vitrina-v1/settings/sku-groups/{group_key}"
  - "DELETE /v1/sheet-vitrina-v1/settings/sku-groups/{group_key}"
  - "GET /v1/sheet-vitrina-v1/settings/documents"
  - "POST /v1/sheet-vitrina-v1/settings/documents"
  - "PATCH /v1/sheet-vitrina-v1/settings/documents/{document_id}"
  - "DELETE /v1/sheet-vitrina-v1/settings/documents/{document_id}"
  - "GET /v1/sheet-vitrina-v1/settings/documents/{document_id}/file"
  - "PATCH /v1/sheet-vitrina-v1/settings/documents/{invoice_document_id}/contract"
  - "DELETE /v1/sheet-vitrina-v1/settings/documents/{invoice_document_id}/contract"
  - "GET /v1/sheet-vitrina-v1/settings/users"
  - "POST /v1/sheet-vitrina-v1/settings/users"
  - "PATCH /v1/sheet-vitrina-v1/settings/users/{user_id}"
  - "DELETE /v1/sheet-vitrina-v1/settings/users/{user_id}"
  - "GET /sheet-vitrina-v1/supplier"
related_runners:
  - "apps/seller_portal_relogin_session.py"
  - "apps/seller_portal_relogin_session_smoke.py"
  - "apps/registry_upload_http_entrypoint_live.py"
  - "apps/registry_upload_http_entrypoint_hosted_runtime.py"
  - "apps/registry_upload_http_entrypoint_smoke.py"
  - "apps/registry_upload_http_entrypoint_auth_smoke.py"
  - "apps/registry_upload_http_entrypoint_supplier_auth_smoke.py"
  - "apps/registry_upload_http_entrypoint_hosted_runtime_smoke.py"
  - "apps/registry_upload_http_entrypoint_public_routes_smoke.py"
  - "apps/sheet_vitrina_v1_seller_portal_recovery_http_smoke.py"
  - "apps/sheet_vitrina_v1_settings_sources_sessions_smoke.py"
  - "apps/sheet_vitrina_v1_settings_sources_sessions_browser_smoke.py"
  - "apps/sheet_vitrina_v1_seller_session_group_refresh_preflight_smoke.py"
  - "apps/sheet_vitrina_v1_operator_ui_persistence_smoke.py"
  - "apps/factory_order_sales_history_smoke.py"
  - "apps/factory_order_sales_history_reconcile.py"
  - "apps/factory_order_supply_smoke.py"
  - "apps/wb_supply_overlay_smoke.py"
  - "apps/sheet_vitrina_v1_factory_order_http_smoke.py"
  - "apps/wb_regional_supply_smoke.py"
  - "apps/wb_regional_supply_export_smoke.py"
  - "apps/wb_regional_supply_planning_smoke.py"
  - "apps/sheet_vitrina_v1_wb_regional_supply_http_smoke.py"
  - "apps/wb_regional_demand_diagnostics.py"
  - "apps/supplier_invoice_parser_smoke.py"
  - "apps/sheet_vitrina_v1_supplier_shipments_http_smoke.py"
  - "apps/sheet_vitrina_v1_trade_documents_smoke.py"
  - "apps/sheet_vitrina_v1_supplier_shipments_browser_smoke.py"
  - "apps/cny_ledger_smoke.py"
  - "apps/cny_ledger_browser_smoke.py"
  - "apps/sheet_vitrina_v1_daily_report_smoke.py"
  - "apps/sheet_vitrina_v1_daily_report_http_smoke.py"
  - "apps/sheet_vitrina_v1_plan_report_smoke.py"
  - "apps/sheet_vitrina_v1_plan_report_http_smoke.py"
  - "apps/sheet_vitrina_v1_reports_ui_smoke.py"
  - "apps/sheet_vitrina_v1_operator_load_smoke.py"
  - "apps/sheet_vitrina_v1_web_vitrina_contract_smoke.py"
  - "apps/sheet_vitrina_v1_web_vitrina_http_smoke.py"
  - "apps/sheet_vitrina_v1_web_vitrina_page_composition_smoke.py"
  - "apps/sheet_vitrina_v1_web_vitrina_browser_smoke.py"
  - "apps/sheet_vitrina_v1_web_vitrina_auto_schedules_smoke.py"
  - "apps/sheet_vitrina_v1_web_vitrina_reason_sanitization_smoke.py"
  - "apps/sheet_vitrina_v1_promo_current_live_invariant_smoke.py"
  - "apps/sheet_vitrina_v1_feedbacks_http_smoke.py"
  - "apps/sheet_vitrina_v1_feedbacks_ai_smoke.py"
  - "apps/sheet_vitrina_v1_feedbacks_browser_smoke.py"
  - "apps/sheet_vitrina_v1_web_vitrina_gravity_table_adapter_smoke.py"
  - "apps/sheet_vitrina_v1_web_vitrina_gravity_table_adapter_integration_smoke.py"
  - "apps/cost_price_upload_http_entrypoint_smoke.py"
  - "apps/sheet_vitrina_v1_cost_price_read_side_smoke.py"
  - "apps/sheet_vitrina_v1_business_time_smoke.py"
  - "apps/registry_upload_db_backed_runtime_smoke.py"
related_docs:
  - "docs/architecture/10_hosted_runtime_deploy_contract.md"
  - "docs/modules/22_MODULE__REGISTRY_UPLOAD_DB_BACKED_RUNTIME_BLOCK.md"
  - "docs/modules/34_MODULE__SUPPLIER_SHIPMENTS_BLOCK.md"
source_of_truth_level: "module_canonical"
update_note: "Обновлён под simple role-aware WebCore auth, supplier `Реестр заказов`, settings/nomenclature API/UI and settings trade document registry. `Поставки -> От поставщика` exposes protected supplier invoice parse/create/list/detail/patch/delete/rematch/manual-price-check/invoice-download routes plus shipment-linked contract link/upload/download routes; optional supplier-only login role can read/create/edit shipment data and download shipment-linked documents, but cannot mutate order status, rematch, price-check, delete, access settings document CRUD or fetch arbitrary document ids. `Настройки` uses inner tabs `Номенклатура`, `Группы SKU`, `Договоры` and `Инвойсы`; nomenclature has read-only WB Content card sync, hidden SKU visibility and server-owned SKU group aliases, while contract and invoice rows are separate UI subsections over the same operator-only document API. Document upload/patch persists canonical default supplier when manual/parser supplier is absent. Contract upload attempts bounded number/date parsing with text-layer extraction and first-page OCR fallback when runtime tools exist, returns parsed metadata/warnings/diagnostics, and settings invoice upload never creates supplier shipments."
current_update_note: "`Настройки` встроены в общий WebCore shell как right-side action рядом с `Выйти`, а не как main tab; внутри есть группы `Справочники` (`Номенклатура`, `Договоры`, `Инвойсы`) и `Пользователи` только для `settings + manage_users`. Runtime users live in SQLite `sheet_vitrina_v1_users` with server-owned `allowed_sections`; env operator is bootstrap admin, env supplier stays backward-compatible supplier-only, and `supply_operator` maps to `Поставки`. `Поставки -> Счёт CNY` exposes protected server-side CNY account status/upload/list/replay/delete routes plus public-route allowlist entries under `/v1/sheet-vitrina-v1/supply/cny-account...`; the conversion table deletes eligible canonical documents only through the existing account DELETE route, confirms ledger-wide recalculation, reloads the server read model after success and keeps source-owned supplier financial documents on their source route. Supplier-order financial-document upload also supports VTB bank statement fee preview/confirm through protected operator routes."
---

# 1. Идентификатор и статус

- `module_id`: `registry_upload_http_entrypoint_block`
- `family`: `registry`
- `status_transfer`: live HTTP entrypoint перенесён в `wb-core`
- `status_verification`: integration smoke подтверждён
- `status_checkpoint`: рабочий checkpoint подтверждён
- `status_main`: модуль смёржен в `main`

# 2. Upstream/source basis и semantics

- Upstream/source basis фиксируется как связка:
  - `registry_upload_bundle_v1_block`
  - `registry_upload_file_backed_service_block`
  - `registry_upload_db_backed_runtime_block`
- Семантика блока: принять bundle по HTTP, делегировать ingest/refresh/status-read в существующий DB-backed runtime и отдать наружу канонические JSON/results плюс один narrow operator HTML page на том же server contour.

# 3. Target contract и смысл результата

- Канонический input:
  - `POST /v1/registry-upload/bundle`
  - request body = `bundle_version + uploaded_at + config_v2 + metrics_v2 + formulas_v2`
- Канонический sibling input:
  - `POST /v1/cost-price/upload`
  - request body = `dataset_version + uploaded_at + cost_price_rows`
  - `cost_price_rows[]` = `group + cost_price_rub + effective_from`
- Канонический output:
  - JSON `RegistryUploadResult`
  - `status`
  - `bundle_version`
  - `accepted_counts`
  - `validation_errors`
  - `activated_at`
- HTTP boundary не должен навязывать fixed row-count presets для `config_v2 / metrics_v2 / formulas_v2`.
- `accepted_counts` обязаны отражать фактические длины списков из request body после successful ingest.
- Hosted/public publication boundary теперь repo-owned:
  - canonical allowlist живёт в `artifacts/registry_upload_http_entrypoint/nginx/public_route_allowlist.json`;
  - central source/session status, anonymous SPP Proxy check and exact
    supply-cost capability check are explicit protected allowlist entries;
    application routes without these nginx entries are deployment drift and
    cannot be accepted by the public-route smoke;
  - `apps/registry_upload_http_entrypoint_hosted_runtime.py deploy` применяет его к configured nginx server config as one managed block `WB-CORE MANAGED PUBLIC ROUTES`;
  - active EU target is explicitly marked `target_role=primary_live`, `target_lifecycle=current_live`, `mutation_policy=routine_writes_allowed`, sets `public_base_url=https://api.selleros.pro`, and publishes `nginx_public_routes.server_names=["89.191.226.88","api.selleros.pro"]`; target identity for deploy safety is `wb-core-eu-root` / `89.191.226.88` plus target/runtime/service metadata;
  - current-live publication is a hard invariant: `deploy`, `deploy-and-verify` and `apply-nginx-routes` fail locally before SSH/rsync/nginx/systemd mutation if the EU target no longer publishes `https://api.selleros.pro`, both required server names, and managed `443 ssl` TLS with the LetsEncrypt `api.selleros.pro` paths;
  - selleros rollback target is explicitly marked `target_role=rollback_only`, `target_lifecycle=deprecated_live_target`, `mutation_policy=do_not_deploy_without_emergency_rollback_override`; real deploy/apply-nginx/restart/update writes fail fast before SSH/rsync/nginx/systemd unless `WB_CORE_ALLOW_ROLLBACK_TARGET_WRITE=I_UNDERSTAND_SELLEROS_IS_ROLLBACK_ONLY` is intentionally set;
  - current active EU target sets `nginx_public_routes.tls` for the same server block, using the repo-owned certificate path references for `api.selleros.pro`; deploy output must never print private key contents; losing `api.selleros.pro` or `listen 443 ssl` is production outage drift, not acceptable nginx drift;
  - перед изменением server config создаётся timestamped backup, затем выполняется `nginx -t`, и nginx reload происходит только после successful validation;
  - repeated deploy replaces the same managed route/TLS blocks and matching legacy/manual locations instead of duplicating route locations;
  - new public routes in this contour must be added to the manifest and covered by `apps/registry_upload_http_entrypoint_public_routes_smoke.py`, not manually edited on the live host.
- COST_PRICE contour не подмешивается в main compact registry bundle и хранится в runtime как отдельный authoritative dataset/current-state seam.
- Existing `POST /v1/cost-price/upload` остаётся единственным write path для себестоимостей, а existing `POST /v1/sheet-vitrina-v1/refresh` / `GET /v1/sheet-vitrina-v1/plan` / `GET /v1/sheet-vitrina-v1/status` используют этот current state только server-side:
  - match по `group`;
  - choose latest `effective_from <= slot_date`;
  - surface coverage/diagnostics в `STATUS.cost_price[*]` без отдельного public read route для dataset rows.
- Для `POST /v1/cost-price/upload` server-side validator обязан:
  - требовать `group`, `cost_price_rub`, `effective_from` на каждой row;
  - canonicalize `effective_from` к `YYYY-MM-DD`, если sheet/client прислал `DD.MM.YYYY` или ISO datetime;
  - отвергать duplicate `(group, effective_from)` внутри одного dataset вместо неявного last-row-wins.
- HTTP семантика bounded шага:
  - `200` для `accepted`
  - `409` для duplicate `bundle_version`
  - `422` для contract-level rejection после parse
- Для COST_PRICE действует тот же bounded status mapping:
  - `200` для `accepted`
  - `409` для duplicate `dataset_version`
  - `422` для contract-level rejection после parse/validation
- Public/operator WebCore surface is guarded by app-level session auth when runtime env provides `WB_CORE_WEB_AUTH_USERNAME`, `WB_CORE_WEB_AUTH_PASSWORD_HASH` and `WB_CORE_WEB_AUTH_SESSION_SECRET` (or `WB_CORE_WEB_AUTH_REQUIRED=1`). The env operator principal is the bootstrap/fallback `admin`, so it must keep access even when runtime users are empty or broken. `GET /login` renders the login form, `POST /login` verifies the PBKDF2-HMAC password hash for either the bootstrap/env principals or active runtime users and sets an httpOnly SameSite=Lax session cookie, and `GET/POST /logout` clears it. HTML routes redirect unauthenticated users to login; JSON/API routes return 401 JSON. Health/infrastructure probes may stay public when explicitly required, but operator/product routes under `/sheet-vitrina-v1` and `/v1/...` are protected in production.
- Runtime users are server-owned in SQLite table `sheet_vitrina_v1_users`; passwords are stored only as PBKDF2 hashes and are never returned by API/UI. Legacy technical roles `admin`, `operator`, `supply_operator` and `supplier` remain for compatibility, but operator-shell authorization is section-based through server-owned `allowed_sections` (`vitrina`, `supply`, `reports`, `feedbacks`, `research`, `settings`) plus internal `manage_users`. Legacy role defaults are mapped on create/migration: `admin` = all sections + `manage_users`, `operator` = all sections without `manage_users`, `supply_operator` = `supply`, `supplier` = supplier-only without shell sections. Disabled/archived runtime users do not authenticate, and active sessions for them fail subsequent protected requests after the runtime row is deactivated.
- Optional env supplier credentials use the same session-secret/hash style through `WB_CORE_SUPPLIER_AUTH_USERNAME`, `WB_CORE_SUPPLIER_AUTH_PASSWORD_HASH` and `WB_CORE_SUPPLIER_AUTH_DISPLAY_NAME`. Supplier role can access only `/sheet-vitrina-v1/supplier`, supplier shipment parse/list/create/detail/patch APIs, invoice downloads, shipment-linked contract downloads, login/logout and needed static/browser assets; supplier create/detail/list/patch expose legacy planned `shipment_date`, optional fact dates `actual_shipment_date` and `actual_ff_acceptance_date`, nullable manual `approx_yuan_rate`, and advisory derived fields `approx_invoice_cost_rub` / `approx_landed_cost_per_unit_rub`. Supplier cannot access `/sheet-vitrina-v1/vitrina`, `/sheet-vitrina-v1/operator`, `/sheet-vitrina-v1/settings`, nomenclature APIs, settings document CRUD/file routes, users API, supplier delete/rematch/manual price-check/order-status/contract-link mutations or unrelated operator APIs. Operator/admin roles can use the supplier module inside `Поставки`; manual price recheck and contract link/upload UI are exposed only in that operator embedded frame, not on standalone `/sheet-vitrina-v1/supplier`.
- `Настройки` is a right-side common-shell action next to `Выйти`, not part of the main tab strip and not a separate-looking site. It activates the same internal `settings` panel inside the shared shell; `GET /sheet-vitrina-v1/settings` remains backward-compatible and renders the same shell with active `settings` state, while the embedded settings body is also available through `?embedded=1`. The settings content has five top groups: `Справочники`, `Расчётные параметры`, `Автообновления`, `Источники и сессии`, and `Пользователи`. `Источники и сессии` is the only login/recovery UI: separate Seller Portal and WB Buyer cards share one visual recovery state machine without sharing adapters/storage, while `WB Card / SPP Proxy` is explicitly anonymous and exposes availability/freshness only. The first read uses cached server status; a stale status is refreshed after the 180-second TTL, identical checks are browser-single-flight, and short polling exists only during an active recovery. Seller green requires canonical cabinet plus exact transit route/collector/coverage truth; Buyer green requires the exact authenticated-price capability; generic auth alone is insufficient. `Расчётные параметры` keeps its versioned effective-date/revision/preview/diff/save contract and does not repeat the same internal heading. `Автообновления` is a server-owned projection over owner policy plus feature lifecycles. GET returns `process_key`, owner/location/capability, desired source/value, actual/lifecycle state, run/success/next/error, runtime schedule, drift, master suspension and component states. Web-vitrina refresh, closure retry, warehouse/cost and Finance are Settings-managed. Autoanswers, auto-complaints and SPP test are monitoring-only: their cards have no individual mutation control, and backend `set_process` rejects them. The Web-vitrina card owns the existing runtime-JSON schedule editor and run-now route; no schedule data is copied or reset. The global switch is a cross-system pause that preserves every feature-owned intent and resumes it through its canonical lifecycle. A POST is confirmed only after persisted revision/readback proof and an immediate second GET; lifecycle startup may be explicitly pending, while no-op, backend failure, concurrent hold or mismatch stays an error after factual reload. Browser automation and acceptance address controls inside the embedded frame rather than treating them as top-level shell DOM. `Справочники` contains `Номенклатура`, `Группы SKU`, `Договоры` and `Инвойсы`; `Номенклатура` includes server-owned WB barcode/vendorCode/title/subject/updatedAt fields, separate hidden visibility outside operational `is_active`, visible/hidden/all selector, column selector, per-row barcode sync and bounded batch read-only WB Content SKU sync with matching priority `nm_id -> barcode -> vendorCode`. Hidden rows stay eligible for sync matching and are not automatically restored by WB evidence. `Группы SKU` stores the single server-owned key/label/aliases registry used dynamically by the nomenclature selector/export/import and by supplier-invoice group projection/UI; there is no second JavaScript enum or supplier-local group list. Defaults seed Clean/Anti-spy/Matte/No Frame groups plus `extra`/`other`; a legacy key absent from the registry remains visible as its stable key with controlled diagnostics instead of an invented label. `Договоры` renders only contract documents and supports inline edit for `number`, `document_date` and `supplier_name` when the current user has `settings`. `Инвойсы` renders only invoice documents, shows the `Сумма invoice` column from document `amount_total`/`currency`, and supports link/change/unlink for invoice->contract. Neither document table needs a type column. Tab/group/column state may be stored in browser-local UI preference only; the server-owned runtime remains the source of truth for nomenclature, SKU groups, documents, owner policy and users.
- Settings document routes require the `settings` section: `GET/POST/PATCH/DELETE /v1/sheet-vitrina-v1/settings/documents...` and generic `.../{document_id}/file` never authorize supplier, supply-only or settings-less users by document id alone. Users routes `GET/POST/PATCH/DELETE /v1/sheet-vitrina-v1/settings/users...` require `settings + manage_users`, return `available_sections`, return/accept `allowed_sections`, return controlled JSON errors, reject duplicate usernames against runtime/env principals, reject reserved service/debug/test identities (`codex_*`, `smoke_*`, `test_*`) through the ordinary user-facing create route, validate section ids and password presence/length on create/change, and block deleting/disabling/demoting the last active `settings + manage_users` account when no bootstrap admin fallback exists. The default users list is user-facing only: server-side classification hides Codex/smoke/test service rows from `users[]`, reports `hidden_service_users_count`, and only an admin diagnostic `include_service=1` may return those rows separately as `service_users[]`. The `Пользователи -> Доступы` UI is a compact dropdown/popover picker over server-owned `allowed_sections` plus `manage_users`; its collapsed summary is presentation only and browser local state is not access truth. Env bootstrap/supplier principals are listed as read-only env rows with an explicit reason and compact access summary; their secrets are not mutated from the web UI. Supplier/factory document file access is scoped through `GET /v1/sheet-vitrina-v1/supply/supplier-shipments/{shipment_id}/invoice|contract`, where the document must be linked to an accessible shipment.
- Contract document upload accepts the same supported file set as the document registry. It attempts to parse `number` from the first non-empty line and `document_date` from the bounded header fragment; if the first line is only a generic contract heading, the nearest top lines are searched for `Contract No`, `Contract Number`, `No.`, `№`, `合同编号` or `合同号`. OCR artifacts from bilingual scanned headings are bounded-normalized, so repeated number candidates in lines like `KOHTPAKT Nb ... CONTRACT J ...` are reduced to the actual number instead of the whole heading. Manual form values remain authoritative, and responses expose `parsed_number`, `parsed_document_date`, `parser_warnings` and `parser_errors`.
- XLSX and text-layer PDF are parsed without external services. Image-only PDF/JPG/PNG uses runtime OCR only when tools are present: `poppler-utils` for first-page PDF rendering and Tesseract with the available subset of `eng+chi_sim+rus`. The OCR path is first-page bounded, tries `psm` values `6`, `11`, `4`, `3`, includes low-DPI/page-size tolerant rendering plus grayscale/top-crop/higher-DPI fallbacks, and stops once both number and date are found. Safe diagnostics are stored in parsed metadata without exposing full OCR text.
- New document rows use canonical supplier fallback `HanShang Technology` when neither manual input nor parser metadata supplies a supplier. The same behavior is available for existing rows through `apps/sheet_vitrina_v1_trade_documents_backfill.py --runtime-dir <runtime_dir> --apply`, which fills empty supplier names and reparses empty contract number/date fields idempotently without overwriting non-empty values.
- Для `sheet_vitrina_v1` тот же entrypoint обслуживает narrow operator surface в двух блоках:
  - `POST /v1/sheet-vitrina-v1/refresh` = existing heavy server-side action
  - `POST /v1/sheet-vitrina-v1/load` = thin operator action, который пишет уже готовый snapshot в live sheet через existing bound Apps Script bridge, но operator-facing result отдельно distinguishes technical bridge completion from confirmed sheet update
  - `GET /v1/sheet-vitrina-v1/daily-report` = cheap read-only JSON summary для compact блока `Ежедневные отчёты`
  - `GET /v1/sheet-vitrina-v1/stock-report` = cheap read-only JSON summary для compact блока `Отчёт по остаткам`
  - `GET /v1/sheet-vitrina-v1/plan-report` = cheap read-only JSON summary для compact блока `Выполнение плана`
  - `GET /v1/sheet-vitrina-v1/plan-report/baseline-template.xlsx` = compact XLSX template for manual monthly baseline rows (`Месяц`, `Выкуп, руб. / fin_buyout_rub`, `Рекламные расходы, руб. / ads_sum`)
  - `POST /v1/sheet-vitrina-v1/plan-report/baseline-upload` = controlled operator XLSX upload for `manual_monthly_plan_report_baseline`; validates month format, numeric non-negative facts and empty-file/duplicate-month errors, then idempotently stores monthly aggregates in runtime SQLite
  - `GET /v1/sheet-vitrina-v1/plan-report/baseline-status` = cheap JSON status for loaded monthly baseline rows and totals
  - В «Покупателях» раздел «Отзывы и ответы» обслуживает локальную базу и публикацию ответов. «Жалобы на отзывы» объединяют журнал, расписание, ручной разбор и правила. Доля одобрений рассчитана только по одобренным и отклонённым записям журнала. Исключение из рейтинга не подтверждает удаление отзыва.
  - Классификатор жалоб использует GPT-6.3 Astra с уровнем medium. Новые правила применяются при чтении только к неизменённой майской настройке по дате, модели и SHA-256. Переопределения сохраняются. Откат к прежнему коду читает исходную запись. У автоответов отдельные модели и правила.
  - В версии wb-complaints-v4 первый проход ИИ выделяет основания с дословной цитатой. Для явно названной другой модели телефона, другого вида стекла или пустой упаковки допустима независимая проверка по тексту и карточке. Для этого WB должен подтвердить участие отзыва в рейтинге, а модель должна дать «да» или «проверить» с уверенностью не ниже средней. Сомнение, отрицание или несоответствие заголовка условиям исключают упрощённую проверку. Слабый эффект антишпиона сам по себе основанием не является.
  - В остальных случаях второй проход ИИ независимо проверяет отзыв. Нужны одно основание, одна категория, вложенные дословные цитаты и уверенность не ниже средней. Для обычного нарушения требуется хотя бы одно «да». Первыми идут явные нарушения с итоговым «да» и высокой уверенностью. Расширенная группа занимает до двух свободных мест в общем лимите из пяти. Повторное чтение за день отзыва проверяет обе группы ответов, версию политики, содержимое и основание. Временные ошибки чтения WB допускают две повторные попытки с паузами в две и пять секунд. Автоматического повтора клика нет.
  - В кабинете проверяется видимая строка, затем применяется поиск по артикулу и проверяется каждый экран при прокрутке. Поиск служит для навигации. Если в строке нет ID, нужен ответ списка WB с точным ID, совпадающими минутой и артикулом, полным текстом и без расхождения оценки. Неоднозначная строка или недоступное действие блокирует переход к жалобе. Если до открытия кабинета один отзыв пропал или изменился, остальные проверяются по отдельности, а запуск сохраняет ошибку.
  - В отчёте запуска есть число проверенных отзывов, предварительных и подтверждённых кандидатов, причины отсева и до 100 решений с идентификаторами без текста покупателя. В журнале подачи сохраняются группа, основание, способ проверки, модель, версия правил и хеш промпта. В «Результатах отбора» видны разбивки автоподач текущей версии по группе, основанию, категории WB и способу проверки. Знаменатель доли одобрений включает только решения WB. Группы имеют разный состав, сравнение описательное.
  - Плановый отбор не обрабатывает прежние версии, уже исключённые оценки и записи без свободного текста. В файле feedbacks_complaints_negatives.json до 48 часов используются только хеши отрицательных решений для совпадающих данных, модели и промпта. Потеря файла приводит к повторному анализу. Пропуск строк из-за сбоя загрузки, навигации или проверки версии не продвигает отметку успешного запуска.
  - Если есть ожидающие решения, очередной плановый запуск в изолированном режиме ставит в очередь отдельную проверку статусов. Данные текста и артикул не разрешают повторную отправку. Для подтверждения нужна однозначная строка с идентификатором отзыва и подтверждённый кабинет. Отсутствие совпадения отражается в unverified_targets. Ожидание повторной проверки растёт от 30 секунд до 30 минут.
  - Актуальные правила доступны в [инструкции по отзывам WB](https://seller.wildberries.ru/instructions/ru/ru/material/customer-reviews) и [описании расчёта рейтинга](https://seller.wildberries.ru/instructions/ru/ru/material/product-rating).
  - `GET /v1/sheet-vitrina-v1/feedbacks` = read-only JSON contract for unified tab `Отзывы`; it calls official WB API `GET /api/v1/feedbacks` through canonical `WB_API_TOKEN`, passes `dateFrom/dateTo` as Unix timestamps, uses `order=dateDesc`, bounded `take/skip` pagination and the required `isAnswered` parameter (`all` reads `false` and `true` streams, then merges/sorts). The route accepts a bounded feedback window up to 62 days, chunks the requested date range by bounded daily windows, fetches all pages per stream up to an explicit high safety cap, deduplicates by feedback id, then applies final strict server-side filters for `date_from/date_to`, `stars` and `is_answered` before sorting by feedback date desc. Normalized rows include `review_tags`, `pros_tags`, `cons_tags`, `tag_source` and `tag_source_fields`; official WB `bables`/similar fields become `review_tags` with `tag_source=official_wb_api` without changing `text/pros/cons`. Response `meta` exposes requested filters, chunk/page counts, raw/deduped/final row counts, tag counters/source/status, truncation state/reason/cap and earliest/latest final feedback dates; if any cap is reached, truncation is explicit rather than silently returning a 500/1400-row subset. The route surfaces friendly 401/403/429/5xx errors and never writes runtime DB, ready snapshots, Google Sheets/GAS or browser-local truth.
  - `POST /v1/sheet-vitrina-v1/feedbacks/export.xlsx` = XLSX export for rows already loaded/filtered in the `Отзывы` browser table. The request body carries the current visible rows, including `review_tags` and transient AI columns if already present; the route returns a standard workbook named `wb_feedbacks_YYYY-MM-DD_YYYY-MM-DD.xlsx` with Russian headers including `Теги отзыва` and does not re-fetch WB API, persist AI truth, write runtime DB or call Google Sheets/GAS.
  - `GET /v1/sheet-vitrina-v1/feedbacks/ai-prompt` / `POST /v1/sheet-vitrina-v1/feedbacks/ai-prompt` = server-side operational prompt config for the same `Отзывы` tab. Prompt storage is an atomic JSON file inside runtime dir, validates non-empty prompt with bounded length plus a model that is selectable for the current OpenAI key. The response returns `available_models`, `preferred_models`, `unavailable_models`, `model_source` and discovery diagnostics from OpenAI `GET /v1/models`; if model discovery is unavailable, the route falls back to the safe `gpt-5-mini` / `gpt-5` allowlist with an explicit diagnostic. It is not accepted truth, ЕБД persistence, ready snapshot truth or browser-local source of truth.
  - `POST /v1/sheet-vitrina-v1/feedbacks/ai-analyze` = bounded AI analysis over rows already loaded by the operator. The browser turns the current visible/filtered table into a bounded queue, sends exactly one trimmed feedback row per request including bounded/deduped `review_tags` and `tag_source`, updates the matching row after each response and keeps per-row failures retryable. The server route uses the saved prompt/model config, enforces a hard cap of 3 rows per request plus batch/text/rate limits, treats non-empty `review_tags` as review content, rejects AI reasons that claim text/description is absent while tags exist, returns structured per-`feedback_id` transient labels (`Да / Проверить / Нет`, category, reason, confidence) and model metadata, and does not submit complaints, call Seller Portal, train on manual confirmation, write runtime DB or Google Sheets/GAS.
  - `GET /v1/sheet-vitrina-v1/feedbacks/complaints` = read-only JSON contract for the operational complaint journal inside runtime state. It returns complaint rows/statuses for the `Жалобы на отзывы → Журнал` table and is not accepted truth/ЕБД/Google Sheets/GAS.
  - Seller Portal browser automation is single-flight across the hosted runtime. Shared guard `apps/seller_portal_automation_guard.py` owns `/opt/wb-core-runtime/state/seller_portal_automation.lock.json`, canonical EU bot session path `/opt/wb-web-bot/storage_state.json` (or explicit `SELLER_PORTAL_STORAGE_STATE_PATH`) and sanitized busy metadata. Status sync, selected-submit, CLI submit/batch, auto-complaints tick/run-now, scout/probe/dry-run/confirmation/detail/relogin and future parser/export jobs must acquire the same lock before Playwright; active locks return `seller_portal_automation_busy` instead of spawning parallel automation. EU live jobs must not implicitly fall back to local Mac storage state paths. Stale cleanup requires process/heartbeat evidence, and reports must never include cookies, tokens, headers, storage-state contents or secrets.
  - `POST /v1/sheet-vitrina-v1/feedbacks/complaints/sync-status` = async read-only Seller Portal `Мои жалобы` status sync job launcher. The public call does not hold the HTTP stream for browser automation; it quickly returns `sheet_vitrina_v1_feedbacks_complaints_status_sync_job` with `run_id`, `status`, `already_running`, `poll_url` and `complaints_url`. Runtime job state is operational JSON under the runtime dir, not accepted truth/ЕБД, and only one active sync job is allowed at a time; duplicate launches return the existing active `run_id`, while a different Seller Portal automation lock holder returns a controlled busy job payload. The default bounded scan may continue past a generic Search Analytics session-probe miss only when storage-state supplier cookies match the canonical cabinet, but then performs route-specific checks for `seller_portal_base`, `complaints_pending`, `complaints_answered` and supplier context, warming up Seller Portal base/app UI before status URLs. It requests up to 500 rows per status tab and walks WB pagination/scroll to cover complaint lists sorted by original review date, but reconciles only local complaint records currently marked `Ждёт ответа`; final/error rows are skipped unless an explicit diagnostic `record_statuses` scope is supplied.
  - `GET /v1/sheet-vitrina-v1/feedbacks/complaints/sync-status/job?run_id=...` = cheap job read surface for that status sync. It returns queued/running/success/error state, created/started/finished times, safe report paths and summary counters (`record_status_scope`, `records_scanned`, skipped final/error counts, `pending_rows_read`, `answered_rows_read`, direct/strong matches, weak rejected, statuses updated), never cookies/headers/storage_state. Finished jobs point to reports under `feedbacks_complaints_status_sync/<run_id>/`; report JSON includes bounded collection stop reasons, pages visited and oldest scanned review dates.
  - `POST /v1/sheet-vitrina-v1/feedbacks/complaints/submit-selected` = auth-protected operator launcher for selected feedback complaint submits. It accepts `feedback_ids`, current filter context and `max_submit`, rejects more than 20 ids and `max_submit>5`, returns quickly with `sheet_vitrina_v1_feedbacks_complaints_submit_job`, allows only one active submit job, preflights the shared Seller Portal automation lock, skips existing journal records/denylist entries and delegates real browser work to the existing guarded Seller Portal submit runner rather than a weaker HTTP-only submit path. If status sync/parser/probe/relogin/batch work already owns the lock, the route returns controlled busy metadata for the UI. Candidate-level not-actionable rows are reported as one controlled skip and the job continues to the next selected row until candidate exhaustion or the explicit submit cap.
  - `GET /v1/sheet-vitrina-v1/feedbacks/complaints/submit-job?run_id=...` = cheap job read surface for submit-selected. It returns queued/running/success/error state, selected/tested/submitted/skipped/error counters, bounded safe events, submitted ids, skipped reasons, per-row attempts for UI overlay and report paths without headers/cookies/tokens/storage_state.
  - `GET/POST /v1/sheet-vitrina-v1/feedbacks/automation/schedules` = auth-protected `Жалобы на отзывы → Автоподача` runtime schedule surface. Rows are operational JSON under the runtime dir, not code-hardcoded business times: `enabled`, stable `id`, local `HH:mm`, explicit timezone (`Asia/Yekaterinburg` / `Екатеринбург` by default), first-lookback/overlap hours, hard cap, last run/success/due/next timestamps and last stats. Save returns the canonical persisted schedule rows; the browser must replace its local draft rows with that response before launching `run-now`. Valid non-conflicting client ids are preserved, invalid times/timezones and duplicate ids are rejected, and lifecycle fields (`created_at`, `enabled_since_at`, `last_run_at`, `last_success_at`, `last_due_at`, `last_status`, `last_run_id`, `last_stats`) are server-owned: browser payload cannot create a stale success checkpoint or shorten a first-run window.
  - `POST /v1/sheet-vitrina-v1/feedbacks/automation/run-now`, `GET /v1/sheet-vitrina-v1/feedbacks/automation/runs` and `GET /v1/sheet-vitrina-v1/feedbacks/automation/run?run_id=...` = guarded manual auto-complaint run launcher plus sanitized run reports. `run-now` accepts only persisted canonical `schedule_id`; unsaved/dirty UI rows must be saved first, and an unknown id returns controlled `schedule_not_found` (`404`, `status/reason=schedule_not_found`) rather than a generic 500. A successful launcher response includes observable `run_id/status/summary`, refreshed schedules and recent runs; schedule rows update `last_run_at`, `last_status`, `last_run_id` and `last_stats` when a run is queued/running/finished, while `Посмотреть лог` loads the sanitized detail route or shows an explicit still-running / empty-log state. Runs compute first-run 24h windows (`window_base_from = window_to - first_lookback_hours`, no overlap fetch) or recurring `last_success_at..window_to` windows with 24h overlap fetch, load only WB feedbacks rated 1–2★, shortlist yes/review rows, then independently verify the original buyer text. The guarded runner accepts verified yes and review results under the active policy with exact evidence and unchanged content. `feedback_id` is the primary idempotency key, but existing journal presence alone is not terminal: confirmed submit/status-sync evidence becomes `already_journaled_confirmed`, prior confirmed auto attempts become `already_confirmed_in_prior_run`, old WB duplicate evidence becomes `already_confirmed_in_wb`, journal-only/unconfirmed entries become explicit `journal_unconfirmed_requires_probe`/`skipped_existing_unconfirmed` and do not advance the success checkpoint, and `error` journal records may retry with `retry_errors` through the same guarded selected-submit lane. Run detail exposes split counters for loaded/1–2★/AI, eligible, attempted, confirmed, already confirmed, exact skip buckets, blockers and errors instead of hiding them behind `existing_journal_feedback_id`; hard cap defaults to the existing submit cap `5`, status sync runs after controlled submissions and no cookies/tokens/storage-state contents are logged. `last_success_at` advances only for controlled success/no-op statuses (`completed`, `hard_cap_reached`, `no_new_feedbacks`, `no_low_rating_feedbacks`, `no_ai_candidates`) and does not advance for busy/session/parser/fetch/status-sync/submit/runtime errors or unconfirmed-journal probe blockers.
  - `POST /v1/sheet-vitrina-v1/feedbacks/automation/tick` and CLI `apps/sheet_vitrina_v1_feedbacks_auto_complaints_tick.py` = idempotent due-check trigger. The tick contains no business schedule times; it reads enabled runtime schedules, starts at most one due run, never bypasses the shared Seller Portal lock/session/storage-state policy, and returns controlled statuses such as `seller_portal_automation_busy`, `seller_portal_session_invalid`, `no_new_feedbacks`, `no_ai_candidates`, `hard_cap_reached`, `submit_unconfirmed` or `status_sync_failed`.
  - The background status-sync job runs only `apps/seller_portal_feedbacks_complaints_status_sync.py`: it may run the bounded browser scanner over both `Мои жалобы` tabs with warm-up plus direct status URL navigation, pagination/scroll, and route-specific blockers such as `session_invalid_for_route: complaints_answered`; it treats wrong-cabinet evidence as a blocker even if a generic probe miss is allowed through to direct complaints-route validation to update only the runtime complaint journal statuses (`Ждёт ответа`, `Удовлетворена`, `Отклонена`, `Ошибка`) after direct-id or strict strong-composite matches, reports direct/strong/weak counters, must reject weak matches, and must not submit complaints. By default it targets only local `waiting_response` records, skips final/error statuses and exposes those skip counts in the job summary; `record_statuses=all` is diagnostic-only. Real complaint submission remains guarded-runner-only via `apps/seller_portal_feedbacks_complaint_submit.py`: CLI mode requires explicit submit flag, while protected `submit-selected` delegates selected rows into the same runner path. The runner keeps hard max-submit cap `5` for small controlled batches, hard denylist for the historical uncertain `GPe9vrq0kctlSfobrgq2` plus the previous successful empty-description investigation id `fdQpHhNXTosEkArTHAZF`, exact-match requirement, API/UI tag diagnostics, deterministic `reason_contradicts_review_tags` safety block and evidence-based post-click classification. The runner checks fresh AI `yes` candidates first and then `review` candidates through the shared actionability resolver; operator-selected AI `no` rows may proceed only when the AI reason/category are complaint-ready and factual, while explicit `Жалобу не подавать...` text remains a hard skip and is never submitted as WB description. The shared resolver treats `Есть ответ` and `Ждут ответа` as first-class tabs, starts `is_answered=all` candidates in the API/cursor-indicated tab, applies date/star diagnostics, safe WB article/nmId search and bounded virtualized scrolling, detects disabled/already-complained complaint actions, then skips non-actionable exact-cursor rows once and continues through eligible candidates until the explicit cap or candidate exhaustion. It continues after confirmed success but stops immediately on validation/network/unconfirmed submit results or uncertain modal/page state. Preliminary unfiltered non-exact matching never authorizes submit; it may only defer the candidate to the shared date/star/status filter-aware actionable-row resolver, and final submit stays blocked unless that resolver proves an exact actionable Seller Portal DOM row. The submit runner records sanitized network/toast/validation/modal/row evidence, blocks final submit if the scoped `Опишите ситуацию` field value is not preserved after blur, records sanitized request-payload description presence when the browser exposes it, and treats click-only outcomes as `Ошибка`; one-off post-submit uncertainty confirmation is CLI-only via `apps/seller_portal_feedbacks_complaint_confirmation.py` and deeper read-only detail/network inspection is CLI-only via `apps/seller_portal_feedbacks_complaints_detail_probe.py`.
  - `apps/seller_portal_feedbacks_complaint_batch.py` is a CLI-only production batch coordinator over that same guarded submit runner. It walks date ranges day-by-day, includes only AI `yes/review` candidates, preserves existing-journal skips, keeps `max_submit<=5` per run and reports submitted/not-submitted grouped reasons; it does not add a public WB submit route. Not-submitted reports use an explicit taxonomy (`already_in_journal`, `already_complained_in_wb`, exact-match unsafe, tab/filter/scroll materialization issues, true DOM unavailability, disabled/missing action, `submit_unconfirmed`, `description_not_persisted`, session/systemic and `other_with_explicit_detail`) so operator batch closure is not hidden behind coarse `other`.
  - `GET /v1/sheet-vitrina-v1/plan` = existing cheap date-aware ready-snapshot read
  - `GET /v1/sheet-vitrina-v1/status` = cheap metadata read для последнего persisted refresh result, where root `status` is active-vitrina semantic snapshot outcome rather than mere ready-snapshot existence. `technical_status` сохраняет transport/read completion; archive-inclusive semantic fields and source rows remain separately available as `technical_semantic_*`, `technical_source_outcome_counts` and `technical_source_outcomes`, while public `source_outcome_counts` and `source_outcomes` are filtered in lockstep.
  - `GET /v1/sheet-vitrina-v1/job` = cheap poll/read surface для live operator log и async action state
- `POST /v1/sheet-vitrina-v1/refresh` additionally persists compact observability diagnostics in the ready snapshot metadata under `metadata.refresh_diagnostics` and exposes the same block in the freshly completed refresh/job result when available:
  - refresh-level fields include `job_id`, `execution_mode`, `as_of_date`, `bundle_version`, `started_at`, `finished_at`, `duration_ms`, `semantic_status`, `technical_status`, `phase_summary` and `source_summary`
  - `phase_summary` covers the existing server flow without changing source orchestration: effective-date resolution, registry-state read, plan build, current web-source sync, live-source load, DATA/STATUS materialization, ready snapshot save, operator-state save and job finalization
  - `source_slots` records per-source/per-slot timing, status, semantic status, origin classification, row counters and known lightweight source counters; adapter-internal retry/sleep/batch/page/poll counters may remain `null` until the relevant adapters expose them
  - for `promo_by_price` source slots, `source_slots[].promo_diagnostics` may additionally include promo-specific internal phase timings, counters, observation-only fingerprints, current-attempt acceptance/fallback reason fields and a dry-run-only skip marker; this nested block is diagnostics-only and must not be used as browser/localStorage truth or as a skip/reuse gate
  - diagnostics are observability metadata only: they must not change source fetch policy, accepted/fallback truth, temporal slot semantics, retry behavior, Google Sheets/GAS archive boundary or browser/localStorage truth
- `GET /sheet-vitrina-v1/operator` = compatibility entry to the same unified shell as `/sheet-vitrina-v1/vitrina`; active top-level tabs include `Витрина` / `Расчёт поставок` / `Отчёты` / `Отзывы` / `Исследования`, while former standalone `Обновление данных` is not a separate top-level tab
  - route intentionally остаётся orchestration-first control surface и не получает новый heavy web-vitrina block внутрь existing HTML shell
  - Seller Portal recovery remains a bounded backend seam, but its login/recovery controls are rendered only in `Настройки → Источники и сессии`; operator data/action pages expose monitoring and exact collector/source checks only:
    - `GET /v1/sheet-vitrina-v1/seller-portal-session/check` читает current seller storage state, запускает current session probe, проверяет canonical supplier/org и возвращает truthful short result (`session_valid_canonical / session_valid_wrong_org / session_invalid / session_missing / session_probe_error`) без запуска Xvfb/noVNC
    - `POST /v1/sheet-vitrina-v1/seller-portal-recovery/start` стартует repo-owned recovery lifecycle поверх existing `apps/seller_portal_relogin_session.py`
    - `POST /v1/sheet-vitrina-v1/web-vitrina/seller-portal-recovery/start` остаётся same recovery start seam для unified web-vitrina shell and async job-backed action; successful async job completion means "recovery run accepted/started", not "launcher is ready", and the UI must continue through the status route before enabling download
    - `GET /v1/sheet-vitrina-v1/seller-portal-recovery/status` отдаёт cheap truthful per-run status surface; root `status` теперь = state конкретного recovery run (`idle / starting / awaiting_login / saving_session / validating_session / checking_canonical_supplier / triggering_refresh / completed / not_needed / stopped / timeout / error`), а session health остаётся отдельным `session_status`. The status payload includes `run_id`, `run_status`, `running`, `launcher_ready`, `can_download_launcher`, `can_open_login_window`, `launcher_url`/`launcher_download_path`, `reason`, `summary`, `storage_state_path` and `final_marker`. Default status reads may probe the current session; `probe=0` is the cheap run-state read for UI refreshes that must not synchronously probe Seller Portal.
    - if the EU host lacks `/opt/wb-web-bot/venv/bin/python`, session probe is surfaced as `session_probe_error` in this 200-shape status payload instead of public 500
    - hosted deploy now owns the dependency contour for that path: it verifies/installs `python3-pip`, `python3-venv`, `xvfb`, `x11vnc`, `novnc`, `websockify`, `openbox`, creates/repairs `/opt/wb-web-bot/venv`, installs `playwright==1.58.0` and `psycopg2-binary==2.9.11` into that venv and ensures Playwright Chromium can launch before runtime restart
    - `POST /v1/sheet-vitrina-v1/seller-portal-recovery/stop` cleanup-ит только temporary noVNC/Xvfb contour и возвращает page в нейтральный idle summary; сохранённый `storage_state.json` и steady seller session не удаляются
    - `GET /v1/sheet-vitrina-v1/seller-portal-recovery/launcher.zip` отдаёт reusable macOS `.command` launcher только пока текущий run находится в `awaiting_login` and `can_download_launcher=true`; до этого или после final outcome route возвращает truthful `409` JSON, not public `500`, with machine-readable `launcher_status` (`no_active_run / run_starting / launcher_artifact_missing / run_replaced / run_final / launcher_not_ready`)
    - сам launcher привязывается к текущему `run_id`, поднимает SSH tunnel к localhost-only noVNC, ждёт local HTTP-ready, открывает browser по explicit `path=websockify&reconnect=1` URL, poll-ит `status?run_id=...` и в конце всегда печатает явный completion marker before exit
    - the centralized source card shows `Текущий запуск / Статус запуска / Финал запуска / Статус сессии / Старт / Завершение`, so one recovery-run final is never confused with a generic session outcome
    - host-side VNC path is additionally hardened with `x11vnc -noxdamage`, because the real operator source-of-truth path is the SSH-tunneled noVNC canvas rather than a host-side screenshot
  - operator-facing recovery success не materialize-ится только из `session ok`: same lifecycle additionally confirms the canonical supplier/org and only after that keeps the saved session as a truthful success
  - after a successful recovery save, the post-login refresh trigger calls the protected WebCore refresh route with an in-memory app-session cookie derived from the hosted env file; cookies, password hash and session secret are never printed. The recovery refresh poll accepts the entrypoint job terminal statuses `success/error` as well as legacy `completed/failed`, so an auth boundary or job-status mismatch cannot leave a valid Seller session reported as `refresh_failed` without a precise `HTTP <code>`/job reason.
  - chosen page route for web-vitrina = `GET /sheet-vitrina-v1/vitrina`
  - route chosen as sibling to `/sheet-vitrina-v1/operator`, not as `/sheet-vitrina-v1/operator/vitrina`, because future web-vitrina is a separate working surface and must not быть вложенной под orchestration-first operator shell
  - sibling read route = `GET /v1/sheet-vitrina-v1/web-vitrina`
  - read route remains server-owned and read-only:
    - default path builds `web_vitrina_contract` v1 only from existing ready snapshot + current registry truth, stays truthful `422` on missing ready snapshot and must not trigger refresh/upstream fetch
    - optional `as_of_date=<YYYY-MM-DD>` keeps bounded one-day historical read on the same route
    - optional `date_from=<YYYY-MM-DD>&date_to=<YYYY-MM-DD>` now materializes a bounded server-side period window on the same route; browser does not aggregate multi-day truth itself. Backend-owned current-week dates can be visible with blank cells when a ready snapshot is not materialized yet, and that condition is surfaced as warning rather than hiding the date. Period reads may use older persisted ready snapshots across registry bundle/schema versions by stable row key, so adding a new metric row does not blank historical values for existing metrics; new rows remain blank on old snapshots that did not contain them.
    - optional `surface=page_composition` on the same route builds bounded server-driven page payload over `contract -> view_model -> gravity_table_adapter` for the live sibling page, defers heavy table rows unless `include_table_data=1` is explicit, and still must not trigger refresh/upstream fetch
  - `web_vitrina_contract` v1 is library-agnostic and currently materializes only:
    - `meta` = `snapshot_id`, `bundle_version`, `as_of_date`, `business_timezone`, `date_columns`, `temporal_slots`, `generated_at`, `refreshed_at`, `row_count`
    - `status_summary` = compact refresh/source freshness summary without raw `STATUS` dump
    - `schema` = canonical row/column/filter/sort capabilities on domain level
    - `rows` = normalized `TOTAL / GROUP / SKU` vitrina rows with `values_by_date`
    - `capabilities` = read-only/sort/filter/export flags without grid-library fields
  - current scope for this sibling contour:
    - in scope = route fixation, stable read contract v1, library-agnostic `view_model`, concrete Gravity adapter, real page composition, minimal inline client island and targeted docs/smokes
    - out of scope = export implementation, real bundled Gravity package/runtime, Google Sheets cutover, broad feature parity with all current reports/supply blocks
  - current layering note remains explicit:
    - `web_vitrina_contract` = current server-owned route contract
    - `view_model` = current phase-2 repo-owned presentation-domain mapper over that contract, still library-agnostic
    - `web_vitrina_gravity_table_adapter` = current phase-3 concrete grid-adapter layer over `view_model`, still repo-side and still outside canonical route contract
    - `web_vitrina_page_composition` = current phase-4 server-driven page layer and thin HTML/client-shell boundary for `/sheet-vitrina-v1/vitrina`
  - current bounded live UX on `/sheet-vitrina-v1/vitrina` now includes:
    - default/no-query week mode `D-6..D`, ending on backend-owned `today_current_date` in `Asia/Yekaterinburg`
    - one-day historical mode via existing `as_of_date`
    - period mode via existing route `date_from/date_to`
    - repo-owned inline calendar/preset panel with buttons `Сбросить` / `Сохранить`
    - operator-style layout: compact top panel and summary/status strip, main vitrina table first, then filters/settings, historical controls and bottom `Действия и состояния`; Web-vitrina schedule controls are absent from this page and live only in Settings
    - main table display headers are Russian and include `Обновлено`; this field is a per-row last successful update timestamp in the vitrina snapshot metadata, not the business data date
    - server-driven activity surface renders `Загрузка данных` as a grouped compact table over the same truthful source outcomes: groups `WB API`, `Seller Portal / бот`, `WB public card / бот`, `Прочие источники`, each with one compact date control, a route-specific `Проверить` and optional safe `Повторить сбор` action plus group-level last update timestamp; rows keep server/business today/yesterday status columns, reason columns, Russian metric labels and secondary technical endpoint text. The group map covers every visible main-table metric exactly once; residual calculated/formula metrics, including proxy profit and proxy margin, belong to `Прочие источники`.
    - `POST /v1/sheet-vitrina-v1/web-vitrina/group-refresh` is the date-scoped web-vitrina group action seam; payload includes `{async: true, source_group_id, as_of_date}`. The client surfaces launch/loading/error state per group and writes a visible launch-failure line when the POST returns non-2xx before job creation; once the route reaches the app, it starts a job/log-backed partial refresh/load for one source group and one selected date, and must not clear, overwrite or timestamp unrelated groups or unrelated date cells. Group/global job results expose `updated_cells` metadata for transient UI highlighting: `updated` cells are green, `latest_confirmed`/fallback cells are yellow, and the styling is browser-session-only.
    - `GET /v1/sheet-vitrina-v1/web-vitrina/health` returns the latest durable operator projection used unchanged by page composition: independent `Вчера`/`Сегодня`/`BOT` states, morning-pair evidence, safe source-group details, next 06:30/07:30 actions and the exact recovery preview. Before the first same-day candidate+confirmation pair every indicator is neutral; the browser performs no health arithmetic. `Сегодня` remains neutral until the server-owned 10:00 expectation boundary.
    - `POST /v1/sheet-vitrina-v1/web-vitrina/health/recovery/start` accepts only the exact current observation, plan/action fingerprints, target date and source group. It reuses the existing single-flight `refresh_group` writer and job status; the durable action-fingerprint receipt makes a repeated submit return the same job. Stale/changed plan, active writer, unsupported hook, mismatched receipt identity or lost transient status fails closed with `409`. Terminal technical success persists and rereads a new semantic health observation; it never forces green.
    - Health recovery does not expose a second scheduler or generic login control. `hook=none`, including historical `spp`/`spp_proxy`, is preview-only with a precise current-observation message. Seller login/relogin remains exclusively in `Настройки → Источники и сессии`.
    - Historical product-capital publication keeps that same partial-update contract: `webcore_product_capital` alone may use an existing prior-bundle ready snapshot as the merge base when current bundle has no row for the selected date. The result is saved into current bundle with only WebCore metric/status cells updated; all unrelated groups remain preserved. Other source groups still reject such a date until a current-bundle snapshot exists.
    - for `source_group_id=seller_portal_bot`, the same group-refresh job runs a seller-session preflight before plan build/source fetch. Invalid/missing/wrong-supplier/probe-error session returns a structured action-required job result (`source_group_id`, source group label, `failed_stage=session_preflight`, `session_status`, reason and operator next step) and does not start the heavy bot fetch. Valid canonical session continues into normal source fetch and the final result records the preflight status/path without exposing storage contents.
    - successful group-refresh writes through the shared server-side accepted/runtime contour (`ЕБД` / `единая база данных`) and selected ready snapshot, not through Google Sheets/GAS, browser UI state or localStorage; web-vitrina and reports must consume that same server-side truth layer.
    - `Seller Portal / бот` in `Действия и состояния` is monitoring-only: it exposes the group-local `Проверить` action and source/job/data truth, but no generic session check, relogin, launcher or recovery control. The ambiguous top Seller-session badge is absent. Login/recovery is available only through `Настройки → Источники и сессии`. `Лог` renders below the loading table and keeps the existing job/log download contour; the former `Обновление данных` activity block is not an active page-composition surface
    - raw STATUS/job note, JSON fragments, traceback text, request ids and similar technical payload stay in existing log/download contour and must not leak into the main summary/status reason
    - the former bulky `Свежесть данных` and `Строки` cards are merged away from the top summary; automatic freshness is surfaced by the Vitrina card in `Настройки → Автообновления`, while the top strip keeps browser reread timestamp, semantic status and selected period. Refresh/manual/auto job semantics are reduced over active metric sources before persistence, so an archived-only 1C failure remains in `technical_semantic_*` / `technical_source_*` audit fields but cannot mark the active job failed or suppress `last_successful_auto_update_at`
    - `export_layer`
  - `GET /v1/sheet-vitrina-v1/supply/factory-order/status` = cheap JSON status surface для bounded factory-order flow
  - `GET /v1/sheet-vitrina-v1/supply/factory-order/template/*.xlsx` = operator template downloads с русскими headers
  - `GET /v1/sheet-vitrina-v1/supply/factory-order/stock-ff/onec-check` = read-only 1C FF_STOCK coverage/summary check for shared `Остатки ФФ`
  - `GET /v1/sheet-vitrina-v1/supply/ff-stocks` = protected server-owned `Остатки ФФ` ledger status with current balance registry and operation journal
  - `GET /v1/sheet-vitrina-v1/supply/ff-stocks/export.xlsx` = current `Остатки ФФ` balance export in the same stable manual document shape
  - `POST /v1/sheet-vitrina-v1/supply/ff-stocks/preview` = manual receipt/writeoff Excel parse preview without applying balance movements
  - `POST /v1/sheet-vitrina-v1/supply/ff-stocks/confirm` = explicit confirm of a clean preview into a durable ledger operation/document
  - `GET /v1/sheet-vitrina-v1/supply/ff-stocks/operations/{operation_id}/file` = download original Excel file for a manual ФФ stock operation
  - `GET /v1/sheet-vitrina-v1/warehouses/ff/inventory/template.xlsx?business_date=YYYY-MM-DD` = complete active-nomenclature FF count template; missing/ambiguous stable identity fails closed
  - `POST /v1/sheet-vitrina-v1/warehouses/ff/inventory/preview` + `GET .../inventory/status` = fast durable XLSX acceptance followed by asynchronous exact planning and reload-safe readback; structured validation `code/details` remains canonical while grouped Russian diagnostics keep blocker confirmation disabled
  - `POST /v1/sheet-vitrina-v1/warehouses/ff/inventory/confirm|rollback` = explicit exact-fingerprint append-only inventory apply and exact-cost compensating rollback; primary confirm atomically commits document plus targeted queue and returns before functional/economics replay
  - `POST /v1/sheet-vitrina-v1/warehouses/ff/overhead/preview` + `GET .../overhead/status` = durable exact-input allocation job/readback; `confirm` commits the quantity-neutral document and queue without synchronous replay, while `/reversal/preview|confirm` keeps immutable storno
  - `GET /v1/sheet-vitrina-v1/warehouses/ff/documents` = lazy unified business projection with whole-selection `effect`, `reason`, date, bounded search, pagination and `include_technical`; document detail/source-file routes load lines/XLSX only on demand
  - `GET /v1/sheet-vitrina-v1/supply/factory-order/stock-ff/onec.xlsx` = проверочный XLSX из 1C FF_STOCK with the same headers as the manual `stock_ff` template
  - `POST /v1/sheet-vitrina-v1/supply/factory-order/upload/*` = server-side XLSX parse/validation/upload
  - `GET /v1/sheet-vitrina-v1/supply/factory-order/uploaded/*` = download exactly the current uploaded operator workbook for the selected dataset
  - `DELETE /v1/sheet-vitrina-v1/supply/factory-order/upload/*` = delete the current uploaded dataset/file for the selected dataset
  - `POST /v1/sheet-vitrina-v1/supply/factory-order/calculate` = server-side factory-order calculation
  - `GET /v1/sheet-vitrina-v1/supply/factory-order/recommendation.xlsx` = operator-facing recommendation download
  - `GET /v1/sheet-vitrina-v1/supply/wb-regional/status` = cheap JSON status surface для bounded WB regional supply flow
  - `POST /v1/sheet-vitrina-v1/supply/wb-regional/calculate` = server-side district allocation calculation
  - `POST /v1/sheet-vitrina-v1/supply/wb-regional/planning-options` = protected read-only storage picker for one planning zone. It resolves all allocated `nmId -> barcode`, calls official WB `POST /api/v1/acceptance/options` with exact quantities, then requires the same exact `warehouseID` with `canBox=true` for every barcode, active catalog evidence and internal storage eligibility. Central warehouse identity is exact-ID registry-owned; СЦ/СГТ/specialised/inactive/partial/blocked/unclassified options are exclusion diagnostics only. Box coefficient rows use `boxTypeID=1/2`; available days require `allowUnload=true` and coefficient `0/1`, are unique and chronological. Response fields and reason codes are backend-ready; no WB supply/slot is created or drafted.
  - `GET /v1/sheet-vitrina-v1/supply/wb-regional/district/{district_key}.xlsx` = отдельный operator-facing XLSX download по федеральному округу
  - `GET /v1/sheet-vitrina-v1/supply/wb-regional/recommendations.zip` = ZIP download всех included district XLSX recommendations из последнего расчёта
  - `GET /v1/sheet-vitrina-v1/supply/calculations` = read-only unified registry list for factory-order and WB regional calculations; supports exact `calculation_type`, inclusive `date_from/date_to`, stable `calculated_at desc, record_id desc` ordering, offset pagination, default `limit=25` and hard maximum `100`
  - `GET /v1/sheet-vitrina-v1/supply/calculations/{record_id}` = immutable calculation detail with exact saved settings, selected WB supply ids, incident/source evidence, warnings, summary and full result payload; legacy regional metadata-only rows truthfully return `is_reproducible=false` and no invented payload
  - `GET /v1/sheet-vitrina-v1/supply/calculations/{record_id}/download` = historical XLSX/ZIP bytes stored with that complete registry record; it never rebuilds from the mutable latest slot or current sources
  - `GET /v1/sheet-vitrina-v1/supply/wb-supplies/overlay-options` = read-only selector options for calculation-only WB supplies overlay; it reads server cache, validates eligible status/date/composition/active SKU evidence and performs no WB mutation
  - `GET /v1/sheet-vitrina-v1/supply/cny-account` = protected CNY account status/read model with balance, RUB value, average account rate, replay status, conversions and ledger operation drilldown
  - `POST /v1/sheet-vitrina-v1/supply/cny-account/documents` = idempotent PDF upload for canonical CNY currency documents from the CNY account context; upload stores one runtime document, parses VTB-like conversion purchase PDFs, confirms deterministic ledger readback and then enqueues one coalesced derived replay
  - `GET /v1/sheet-vitrina-v1/supply/cny-account/conversions` and `GET /v1/sheet-vitrina-v1/supply/cny-account/ledger` = compact read APIs for conversion table and ledger operation table
  - `POST /v1/sheet-vitrina-v1/supply/cny-account/opening-balance` = server-side opening CNY balance/RUB value input when historical conversion history is incomplete
  - `POST /v1/sheet-vitrina-v1/supply/cny-account/replay` = explicit deterministic replay/backfill action; automatic replay still runs after CNY document mutations
  - `DELETE /v1/sheet-vitrina-v1/supply/cny-account/documents/{document_id}` = delete one canonical CNY document and replay ledger; source-owned supplier financial documents must be deleted through their source route
  - operator `Конвертации RUB → CNY` renders the direct delete action only for documents accepted by that account route; it requires an explicit document-named replay warning, blocks repeat clicks while DELETE is in flight, preserves the current row on backend error, and reloads the complete CNY account read model after `deleted=true`. Linked source-owned rows expose a disabled `Через карточку заказа` state instead of bypassing ownership guards
  - `GET /v1/sheet-vitrina-v1/supply/cny-account/documents/{document_id}/file` = runtime file download for a canonical CNY document
  - `POST /v1/sheet-vitrina-v1/supply/supplier-shipments/{shipment_id}/financial-documents` also detects CNY conversion purchase and supplier CNY payment PDFs, stores them once in the CNY account ledger with `source_order_id`, and triggers order CNY calculation replay instead of duplicating them as separate financial-document truth
  - `POST /v1/sheet-vitrina-v1/supply/supplier-shipments/{shipment_id}/financial-documents` also detects VTB bank statements for commissions, stores a parent `bank_fee_statement` financial document scoped to the order and returns preview without creating expense lines
  - `POST /v1/sheet-vitrina-v1/supply/supplier-shipments/{shipment_id}/financial-documents/{document_id}/confirm-import` confirms importable statement fee rows idempotently; CNY-account fee rows create linked canonical `bank_fee` ledger documents, RUB-account fee rows remain direct order expense lines
  - `POST /v1/sheet-vitrina-v1/supply/supplier-shipments/{shipment_id}/financial-documents` accepts `packing_list` uploads as `.xls`/`.xlsx`, stores the workbook as a supplier financial document, parses carton/quantity/weight/volume summary fields and returns them in the order document summary/checklist
- Для compact daily-report compare basis current live rule остаётся fully server-side:
  - `current_business_date` = now in `Asia/Yekaterinburg`
  - `newer_closed_day` читается как `yesterday_closed` из latest persisted ready snapshot `<= default_business_as_of_date(now)`
  - `older_closed_day` читается как `yesterday_closed` из second latest persisted ready snapshot `<= default_business_as_of_date(now)`
  - route не требует отдельный ready snapshot на текущую business date и не использует `today_current` как comparison baseline
  - Внутри existing `POST /v1/sheet-vitrina-v1/refresh` live contour теперь допускает bounded server-local sync для `seller_funnel_snapshot` и `web_source_snapshot`:
  - сначала refresh проверяет, materialized ли exact-date `today_current` snapshot в local `wb-ai` read-side;
  - перед запуском `/opt/wb-web-bot` runners contour делает explicit seller-portal session probe against current `storage_state.json`; если сохранённая browser session уже редиректит на `seller-auth`/даёт auth `401`, refresh падает быстро и truthfully с `seller_portal_session_invalid`, а не маскируется generic `Template request ... was not captured`;
  - bounded recovery path для такого auth barrier теперь permanent operator-facing, но source-of-truth у него всё равно один: existing `apps/seller_portal_relogin_session.py` на текущем EU hosted runtime поднимает localhost-only `Xvfb + x11vnc + websockify/noVNC`, materialize-ит headed Chromium как реальное видимое окно, только потом переводит lifecycle в `awaiting_login`, ждёт owner login, подтверждает canonical supplier/org, при необходимости safe-switch'ит supplier внутри сохранённого browser state, только после этого сохраняет обновлённый `/opt/wb-web-bot/storage_state.json`, loopback-trigger'ит refresh через защищённый WebCore route с app-session cookie из runtime env и затем cleanup-ит temporary contour;
  - если exact-date snapshot отсутствует, refresh может вызвать server-local owner path `/opt/wb-web-bot` (`bot.runner_day`, `bot.runner_sales_funnel_day`) и затем `/opt/wb-ai/run_web_source_handoff.py`;
  - после handoff read-side adapter должен читать `seller_funnel_snapshot` / `web_source_snapshot` из localhost-only owner API `http://127.0.0.1:8000`; `SHEET_VITRINA_WEBSOURCE_CURRENT_SYNC_API_BASE_URL`, `SHEET_VITRINA_WEB_SOURCE_SNAPSHOT_BASE_URL` и `SHEET_VITRINA_SELLER_FUNNEL_SNAPSHOT_BASE_URL` являются explicit override knobs, а не production default;
  - EU deploy owns deterministic dependency checks for this steady owner runtime: `postgresql`/`postgresql-client`, `/opt/wb-ai/venv` with pinned FastAPI/uvicorn/psycopg2/requests packages, repo-owned `wb-ai-api.service` binding only `127.0.0.1:8000`, and import checks for `/opt/wb-web-bot/bot` plus `/opt/wb-ai/run_web_source_handoff.py`; DB credentials and browser state remain host runtime files and are not printed.
  - для `seller_funnel_snapshot` и `web_source_snapshot` refresh additionally rejects zero-filled exact-date current-day snapshots: такой payload не считается готовым `today_current` state и bounded-trigger'ит retry вместо залипания ложных нулей;
  - после этого refresh повторно валидирует exact-date local API availability и только потом читает live sources;
  - contour не открывает новый public producer route, не backfill-ит yesterday в today и остаётся bounded orchestration boundary поверх existing owner path.
- Для strict closed-day acceptance тех же bot/web-source families existing refresh contour теперь различает три уровня truth:
  - dated Seller Portal replay теперь принадлежит `packages/adapters/seller_portal_web_source_collector.py` и `apps/seller_portal_web_source_collect.py` в `wb-core`; Release Runner устанавливает их вместе с приложением. `/opt/wb-web-bot` предоставляет существующую сессию, зависимости и конфигурацию исходной БД; `/opt/wb-ai` сохраняет существующий handoff/API. Production-копии старых `bot.fetch_*` больше не являются кодом сборщиков, запускаемых витриной.
  - replay использует реально захваченное имя `seller-lk` либо `wb-seller-lk`, подтверждает единственный канонический кабинет и точный период; отсутствие/конфликт идентичности останавливает сбор. Воронка читает все страницы с проверкой групповых сумм, поиск сверяет число товаров с `commonInfo.totalProducts`.
  - ошибка сбора не принимает старый API payload. Для дат с 11.09.2026 accepted/cache closed truth требует `source_fetched_at` после конца делового дня; новое время приёмки не заменяет исходное. История до этой границы остаётся прежней. Последний полезный текущий срез остаётся `incomplete/latest_confirmed`, задолженность сохраняется в существующей ограниченной очереди повторов. Текущий срез старше часа требует нового сбора; нулевой текущий payload остаётся непригодным для принятия.
  - Freshness привязана к serving generation: exact raw→handoff состав, значения, report JSON и clocks должны совпасть; затем API payload сверяется с хешами строк этой же версии. Свежий raw после неуспешного handoff не делает старый API успешным.
  - адресное восстановление этих двух источников выполняется `web_source_publication_v1` через общий Production Apply launcher: отдельные source/publication операции, frozen dated responses, точные before/candidate fingerprints, один submit и readback. Publication меняет только показы, открытия, CTR, поисковые заказы и среднюю позицию, их source status/provenance и accepted slots; остальные ready cells/metadata защищены structural digest. До записи сохраняются exact before images исходных и handoff-таблиц и конкретных ready/slot/closure строк. Source phase использует одну проверенную connection identity для before/write/readback/rollback; raw и handoff фиксируются двумя короткими транзакциями с журналом точного after-state, сохранённым до каждого commit. Readback сравнивает все поля исходных/handoff строк; rollback допускает только exact before/own-after mixture под locks и не затирает сторонний drift. Publication CAS включает полные slot/closure записи, в том числе captured_at и состояния попыток; сначала отменяется publication, затем source.
  - при разных исторических составах SKU publication принимает `expected_nm_ids_by_as_of_date`: точное соответствие всех затронутых outer ready dates их отсортированным уникальным положительным nm_id. `nm_ids` обязан равняться объединению этих составов; каждый план проверяется и пересчитывается по своему составу, accepted funnel payload сохраняет покрытие объединения. Без mapping сохраняется прежнее требование одного состава для всех планов. Отсутствующие в источнике SKU остаются пустыми с partial coverage, без zero fill. Сохранение source proof при следующем обновлении использует только операнды состава конкретного плана; прежние поисковые proofs только для показов/CTR не расширяются на заказы/позицию. Apply и rollback получают same-process heavy admission (включая maintenance lease) до warehouse/browser locks; занятость и сервисный режим запрещают запись.
  - поисковый режим `bounded_nm_scope_v1` имеет отдельную полноту `scoped_complete`: доказано покрытие явного списка запрошенных nm_id, а не полнота каталога аккаунта. Publication независимо восстанавливает items/certificate из raw report и полного непересекающегося разбиения batches, проверяет метрики и покрытие `nm_ids`; source phase дополнительно запрещает замену, если существующие dated raw/handoff строки содержат SKU вне этого списка. Receipt и cell provenance сохраняют точный `search_scope`, включая reported/observed count и отсутствующие SKU. Неизвестный смысл WB `totalProducts` не переименовывается в доказанную account-wide полноту; legacy strict path остаётся отдельным.
  - если исторический ready-план уже опубликован с более узким составом SKU, `history_roster` связывает его расширение с проверенными датированными membership/labels текущей HistoryStore edition. Отдельный `web_source_history_repair_v1` переносит только семь исходных метрик и их TOTAL/GROUP в copy-on-write объекты истории; каталоги, native proofs и байты остальных ячеек сохраняются. Датированный `source_repair` не означает полный нативный пересчёт. Операции и приёмка описаны в [runbook восстановления](../runbooks/web_source_history_repair.md).
  - `provisional_current_snapshot` для открытого `today_current`;
  - `closed_day_candidate_snapshot` для явной попытки закрытия уже завершённого дня;
  - `accepted_closed_day_snapshot` как единственный допустимый truth для `yesterday_closed`.
  - если valid closed-day truth ещё не принят, но для той же даты уже есть `accepted_current_snapshot`, visible `yesterday_closed` может использовать его только как `latest_confirmed`/yellow fallback with `resolution_rule=accepted_current_from_prior_closed_day_latest_confirmed`; это не создаёт `accepted_closed_day_snapshot` и не закрывает persisted retry/owner-runner blocker.
- Final source matrix теперь materialized server-side как четыре группы:
  - A. bot/web-source historical / closed-day-capable = `seller_funnel_snapshot`, `web_source_snapshot`
  - B. WB API historical/date-period capable = `sales_funnel_history`, `sf_period`, `stocks`, `ads_compact`, `fin_report_daily`
  - C. current-snapshot accepted rollover = `prices_snapshot`, `ads_bids`, `spp`, `spp_proxy`
  - D. other/non-WB/manual/browser-collector = `cost_price`, `promo_by_price`
- Temporal status policy now stays source-aware inside those groups instead of treating every family as "оба слота обязательны":
  - `dual_day_capable` = `seller_funnel_snapshot`, `sales_funnel_history`, `web_source_snapshot`, `sf_period`, `ads_compact`, `cost_price`, `promo_by_price`
  - `dual_day_intraday_tolerant` = `spp`, `fin_report_daily`
  - `yesterday_closed_only` = `stocks`
  - `accepted_current_rollover` = `prices_snapshot`, `ads_bids`, `spp`, `spp_proxy`
- Group A + B используют one-way accepted closed-day contract для `yesterday_closed`:
  - closed slot сначала читает уже сохранённый accepted snapshot/runtime cache;
  - если valid exact-date truth ещё не принят, auto/retry contour создаёт или продолжает persisted retry state `closure_pending / closure_retrying / closure_rate_limited / closure_exhausted`;
  - invalid / missing / incomplete candidate не принимается как final closed truth;
  - already accepted closed snapshot не может быть затёрт later invalid attempt.
  - Для Group A календарное вчера (по Asia/Yekaterinburg) повторно собирается на каждом refresh: первый ответ после полуночи не фиксирует окончательные показы/открытия/CTR. Новый exact-date payload принимается только при валидной serving provenance, не меньшем охвате ранее принятых SKU и не более старом source clock. При отказе сохраняются прежние значения и долг повторной попытки. Более старые accepted даты и складские снимки этим правилом не пересобираются.
  - full refresh и group refresh must not overwrite previously confirmed visible metric cells with blanks when a selected source/date status is `error/missing/not_found/blocked/not_available`; they keep prior cells and still update STATUS/job truth with the exact upstream or runtime blocker.
- Source-aware slot reduction now follows the policy tag rather than a coarse worst-slot rule:
  - `seller_funnel_snapshot` и `web_source_snapshot` остаются полноценными two-slot sources; problematic `today_current` keeps source/card/aggregate yellow or red.
  - `stocks` still reads authoritative exact-date historical CSV/runtime truth for `yesterday_closed`, but `today_current` is now a truthful non-required `not_available` slot and must not degrade source status or aggregate semantic status.
  - `fin_report_daily` keeps `today_current` requestable, but intraday current-day non-yield (`empty`, `zero-like`, `invalid_exact_snapshot`, `no-result`, bounded `429/timeout`, preserved/runtime-cache current fallback) is non-blocking when `yesterday_closed` is confirmed success.
- Group C использует отдельный non-destructive same-day accepted contract:
  - upstream truth снимается только как current snapshot, но accepted snapshot закрытого business day D обязан materialize-иться как `yesterday_closed=D` на D+1 через persisted accepted-current seam;
  - contour не делает destructive historical refetch для D и не заменяет already accepted snapshot blank/error только потому, что upstream historical path unsupported;
  - `today_current` может long-retry-иться только в пределах текущего business day / current capture window;
  - later invalid/blank/zero candidate сохраняет и prior-day accepted truth, и earlier accepted current snapshot того же дня;
  - `spp` uses Seller Portal `discountOnSite` as this current-visible source; legacy WB Statistics sales-average SPP remains an explicit fallback mode and is not accepted as fresh current-visible truth.
  - `spp_proxy` uses anonymous public WB card buyer price plus existing `prices_snapshot.price_seller_discounted`; missing public price, zero seller price or buyer price above seller price stays blank with diagnostics instead of fake zero.
  - только новый valid current snapshot может заменить уже accepted same-day snapshot.
- `promo_by_price` в current checkpoint больше не остаётся blocked gap:
  - `today_current` trigger-ит bounded repo-owned promo collector run поверх existing seller session reuse contour;
  - success surface-ит numeric promo rows через existing runtime/read-side path;
  - `yesterday_closed` читается только из accepted/runtime-cached promo truth и не recompute-ится live из текущего seller portal state;
  - invalid later promo attempt не может destructively overwrite accepted current/closed truth.
- Source-aware invalid signatures для accepted-state policy:
  - `seller_funnel_snapshot`: zero-filled payload plus freshness gate `source_fetched_at >= next business day start in Asia/Yekaterinburg`; for `sheet_vitrina_v1` materialization the source payload is first narrowed to enabled/relevant SKU rows, so NULL/invalid values in non-relevant rows are logged as `ignored_non_relevant_invalid_rows` and do not poison the whole accepted snapshot;
  - `web_source_snapshot`: zero-filled payload plus freshness gate `search_analytics_raw.fetched_at >= next business day start in Asia/Yekaterinburg`;
  - `prices_snapshot` и `ads_bids` не попадают под destructive historical closed-day refetch: `yesterday_closed` читается из accepted current snapshot предыдущего business day, а invalid later candidate не должен перетирать accepted yesterday/current truth;
  - `stocks` now stays on the same exact-date Seller Analytics CSV/runtime path, but only `yesterday_closed` is required for semantic green; `today_current` stays truthful `not_available`/blank instead of invented same-day stocks.
- Repo-owned bounded retry cycle теперь materialize-ится отдельным runner’ом:
  - `apps/sheet_vitrina_v1_temporal_closure_retry_live.py`
  - runner вызывает existing runtime path `run_sheet_temporal_closure_retry_cycle(...)`, выбирает due `yesterday_closed` historical/date-period pairs plus due same-day current-only captures и безопасно reuses existing refresh/load contour вместо нового parallel app.
- Operator page не invent-ит новый heavy route: UI запускает existing heavy `POST /v1/sheet-vitrina-v1/refresh` отдельно от narrow `POST /v1/sheet-vitrina-v1/load`, а live progress читает только через cheap poll surface `GET /v1/sheet-vitrina-v1/job`.
- Truth taxonomy на этом HTTP boundary теперь intentionally split:
  - `technical_status` = completed/failed orchestration step;
  - `semantic_status` = `success / warning / error` for what really refreshed/updated;
  - `warning` covers empty/zero/unchanged/stale/not_refreshed/preserved/cache-derived/retrying/not_verified outcomes and must not be collapsed into ordinary green success;
  - final reporting truth lives in persisted ready-snapshot semantic summary plus persisted manual/auto/load result state, not only in transient in-memory jobs.
- Browser-side operator navigation/report state remains page-owned and non-persistent on the server:
  - top-level tab, `Отчёты` / `Расчёт поставок` subsection and stock-report SKU selection are stored only in namespaced `localStorage`;
  - broken, outdated or foreign storage payload must fall back to the same default UI state without breaking the page;
  - restored stock-report selection is revalidated against current active `config_v2`, so removed `nmId` values are silently dropped and new active SKU default to selected only when no valid stored subset remains.
- Во второй tab `Расчёт поставок` current bounded scope materialize-ит два sibling block внутри одного narrow operator page:
  - Для обоих расчётов действует единый выбор остатков ФФ. Ручной Excel хранится в общем наборе данных. `ff_stock_ledger` читает текущие остатки из складского учёта.
  - same shared block now exposes `Учесть WB-поставки`: only statuses `3/4/6` are returned as selector candidates, statuses `1/2/5` and `Допринято` are excluded from UI options. On the first successful option load of a fresh page the UI visibly checks every backend option where `eligible_for_overlay=true` and `disabled=false`; it does not reproduce eligibility rules in JavaScript. After that initialization, manual checks/unchecks survive option refresh, background rerender and switching between the two calculation forms, except that options which disappear or become invalid are dropped. A new page load creates a new selection session and applies the then-current eligible default. Exact selected ids are sent as `selected_wb_supply_ids` to both calculate routes; backend revalidates them from server WB supplies cache and returns `wb_supply_overlay` diagnostics in the calculate result;
  - рядом расположен общий selector `Не учитывать при расчёте`, backed by a fresh complete official WB stock snapshot. Unlike page navigation, its selected IDs are canonical server-owned user config `wb_warehouse_exclusions`; existing local-only IDs migrate once when that record is absent, after which localStorage is only cache. The same record is read by factory order, WB regional planning, warehouse picker and `Управление SKU`. Stable identity is numeric `warehouseID`, including `0 / Остальные`; duplicate names stay separate. Options sort by `total_contour desc`, then Russian name and ID; selected temporarily missing rows remain at the bottom with warning. Backend exclusions run before picker probes/ranking/download and before SKU total/regional forecast openings. IDs are never dropped merely because a warehouse became zero or temporarily disappeared. `warehouseID=0` remains available as the explained `Остальные — служебная группа WB` reconciliation bucket but is always forbidden as a destination. The server revalidates IDs/snapshot on every calculation and persists snapshot fingerprint plus actual/excluded/effective per-`nmID` reconciliation. Historical `exclude_elektrostal_stock=true` is read-only compatibility for ID `120762`; new payloads never emit the boolean;
  - WB supplies overlay is calculation-only: it never replaces manual `stock_ff`, never writes ready/web-vitrina metrics, never mutates WB API and never becomes ЕБД truth;
  - common ФФ overlay: for manual Excel, when selected WB supplies exist, `effective_stock_ff = max(base_stock_ff - selected_wb_supply_qty, 0)` and `over_reserved_qty = max(selected_wb_supply_qty - base_stock_ff, 0)`; for `ff_stock_ledger`, selected WB supplies do not reduce `stock_ff` again because the ledger balance is already current after movements, including WB auto writeoffs;
  - block `Заказ на фабрике` сохраняет existing behavior, но vocabulary/settings now include explicit `cycle_order_days` (`Цикл заказов`) as an additive day tail in `target_qty`;
  - sibling selector/button label для второго блока сокращён до `Поставка на Wildberries`, while the block itself still publishes district-level outputs;
  - block `Поставка на Wildberries` uses the shared `stock_ff` source and a separate `v2_planning_zones` settings/result contract: `central_north`, `central_east`, `central_south`, `northwest`, `volga`, `ural`, `south_caucasus`, `far_siberia`. Legacy scalar lead time still expands across all current zones; a v1 saved result is preserved as migration evidence and requires recalculation instead of an invented Central split;
  - selected WB supplies reduce the bounded FF pool and add in-transit quantity only to their planned/target destination planning zone. Central requires exact registry warehouseID mapping; actual/transit warehouses never decide the zone, and unknown Central destinations fail closed with diagnostics;
  - WB regional district demand primary methodology no longer uses current stock share. Total SKU demand remains authoritative `orderCount`, while district proportions are restored by a bounded quality ladder over runtime `temporal_source_snapshots[source_key=stocks]`: `full_clean_days -> partial_district_observations -> sku_group_prior -> global_prior -> seed_floor`;
  - для WB regional `sales_avg_period_days` означает requested quality count. Backend still prefers full clean days inside `max_lookup_days = min(365, max(120, N * 8))`, but if there are not enough full clean days it does not fall straight to seed/current stock. It collects valid `SKU + district + day` cells independently, so a dirty district/day does not discard another district's clean observation on the same date;
  - full clean day requires paired `D-1`/`D` stock snapshots, full SKU/district coverage across selected districts, numeric non-negative stocks, no selected-district restock/upward correction, no selected-district out-of-stock risk on positive SKU order signal, positive selected-district depletion signal and an `orderCount` sample above the same low-signal tolerance idea as factory demand (`median_positive_orderCount * 0.45`, floor `1`);
  - partial district-day observation is valid when previous/current district stock is numeric, non-negative, both strictly positive, no upward correction exists, and `ratio_observation = clamp((previous-current)/orderCount, 0, 1)` can be computed. `previous > 0 && current == 0` is stockout risk, `current > previous` is restock/upward correction, `0 -> 0` is `no_signal`, and `0 -> positive` is restock/start-stock no-signal. These invalid cells do not invalidate other districts' cells for the same SKU/day;
  - partial own scores are robust median ratios per district with explicit observation/positive/zero/no-signal/stockout/restock counts. If own confidence is high (`observation_count / requested >= 0.75`) it is used directly; low/medium own signal is blended with the best available prior rather than replaced by a seed box;
  - SKU group prior is deterministic and conservative: config/display metadata builds `product_type + model` when available, then `product_type`; peers exclude the current SKU and must have usable full/partial demand-based shares. If group prior is unavailable, global prior uses other active SKU with usable demand-based shares. Current-stock-share fallback is not a normal path for the current active SKU set;
  - operator chooses planning zones participating in share validation/normalization. Default is all eight repo-owned zones; `ЦФО Запад` does not exist. Excluded zones remain in selector/options but are hidden from result/downloads, receive zero share/demand and return controlled `422` on direct XLSX download;
  - for the full-clean level, per-day district shares are `district_depletion / total_depletion` across selected districts and average shares are normalized across selected districts. For partial/prior levels, final scores are normalized across selected districts after own/prior selection or blending. A selected district with clean zero depletion remains present with `0` own score; the Far/Siberia merged district is never removed from the system;
  - field `Доставка, дней` in the WB regional UI means regional lag until goods are available on WB: physical delivery plus acceptance, sorting/breakdown and appearance on sale. Calculation uses `settings.lead_time_to_region_days_by_district[district_key]` in `projected_stock_on_eta = max(current_stock + selected_wb_supply_qty - district_daily_demand * district_lead_time_days, 0)`;
  - result and row diagnostics expose `regional_share_method_counts`, `share_source_counts`, `fallback_sku_count`, `primary_sku_count`, low-confidence and partial/group/global/seed SKU-district counts, per-SKU `district_share_sources`, observation counts, `group_prior_key`, peer counts, final shares, confidence, seed reasons, result-level `lead_time_to_region_days_by_district`, and row-level `lead_time_to_region_days`, `share_source`, `share_confidence`, `demand_recommendation_qty`, `seed_qty`, `allocation_reason`;
  - each positive planning-zone row opens the latest calculation in one separate full-width picker below the parameters/result grid and scrolls to it. The request sends exact `calculation_id` and selected zone; stale IDs retry once after status refresh. Missing barcodes stop before WB. The manager table shows only eligible storage warehouses for that zone with role, exact ID, complete coverage, box support, first available/free and several normalized dates, tariffs, direct-destination status and explicit blockers; excluded raw evidence stays in bounded diagnostics. Table overflow is local on desktop/mobile. The action is read-only and does not persist, reallocate, create or book a WB supply.
  - limited `stock_ff` box allocation now chooses the next demand-based box by `marginal_saved_units = min(order_batch_qty, remaining_raw_shortage_units_for_district)` before coverage-days, district-demand and stable-order tie-breaks. Full demand recommendation, truthful deficit and box multiple semantics stay unchanged;
  - exploratory seed allocation is separate from demand allocation and is last-resort only: a selected SKU/district may receive one `order_batch_qty` box only when own observations, SKU group prior and global prior cannot recover a usable share, current district stock is zero/no usable stock (`current_stock < order_batch_qty`), total SKU demand is positive and remaining `stock_ff` allows. The seed consumes `stock_ff`, is exposed as `seed_qty`/`demand_qty` diagnostics, can be unfulfilled when ФФ stock is insufficient, and is explicitly labeled as a test shipment for future signal, not proven demand;
  - regional block не materialize-ит upload contract `Товары в пути от ФФ на Wildberries`: этот input остаётся вне текущего bounded scope;
  - factory-order treats selected WB supplies as automatic overlay over existing `Товары в пути ФФ -> Wildberries`: selected quantities add to `inbound_ff_to_wb` only when their selected operational date is inside the existing inbound window; for manual Excel they also reduce free `stock_ff`, while for `ff_stock_ledger` they do not reduce ledger `stock_ff` a second time; out-of-window events are diagnosed and do not add current-window coverage;
  - settings fields остаются server-owned и валидируются на backend;
  - operator-facing vocabulary uses `Период усреднения продаж`, lead times, safety, `Кратность штук в коробке`, `Цикл`; supply selector labels are `ЦФО Север`, `ЦФО Восток`, `ЦФО Юг`, `СЗФО`, `ПФО`, `УФО`, `ЮФО/СКФО`, `ДВФО/СФО`;
  - current operator defaults on page load:
    - factory = `30 / 30 / 15 / 15 / 15 / 14 / 250 / 14` for `prod / factory->ff / ff->wb / safety_mp / safety_ff / cycle_order / batch / sales_avg`
    - regional = `14 / 7 / 15 / 15 / 250` for `sales_avg / cycle_supply / lead_time_to_region / safety / batch`
  - `Остатки → Склады и себестоимость` has six read-only warehouse detail tabs plus `Обновление и пересчёт`. Detail pages contain no manual sync/rebuild action. The new tab starts the canonical current-source pipeline as an observable background job, returns `run_id`, polls `/warehouses/sync/status`, persists status across browser reloads in the live server process and renders last attempt/success, changed warehouses/SKU, new functional version/business date and a short Russian log. Page open is read-only; concurrent starts return `Уже выполняется другой пересчёт`; historical emergency rebuild remains outside this endpoint;
  - `Склад FF` is the bounded exception for explicit business-document authoring, not for page-open mutation: it exposes complete inventory template/upload preview/confirm and overhead preview/confirm through one durable five-stage server-owned state machine. Upload/preview is accepted quickly with a caller-known request id; status polling and page load recover exact preview/document/replay after disconnect or reload. Yellow means accepted/processing/ready, green `Принято и проведено` requires durable document readback, final green `Распределено и пересчитано` requires economics completion, and replay failure is a separate localized red state that never invites a duplicate confirm. Its existing lazy `Реестр документов` is the only FF business registry; success links/filter-highlights the exact row, filters and pagination are server-side, technical cutover/sync/repair/archive rows are hidden by default, and the legacy `Поставки → ФФ → Операции остатков ФФ` journal remains compatible without becoming a second source of truth;
  - authoritative `orderCount` history для расчёта живёт только server-side в `temporal_source_snapshots[source_key=sales_funnel_history]`;
  - UI больше не hard-cap'ит `sales_avg_period_days`; operator может ввести любой положительный период. Для factory-order этот период теперь означает число валидных торговых дней, которые нужно собрать для availability-adjusted demand estimate, а не простое деление последних N календарных дней;
  - factory-order demand estimation now uses deterministic sales-history heuristic over authoritative `orderCount`: `sales_lookup_days = min(120, max(period, period * 4))`, positive samples define `baseline_daily_sales = median(positive orderCount)`, and a day is valid when `orderCount >= max(1, baseline * 0.45)`;
  - backend scans the lookup window from newest to oldest and averages the latest `sales_avg_period_days` valid days. Low/zero out-of-stock-tail days below threshold are excluded, so a recent stockout tail no longer silently depresses `daily_demand_total` when enough older valid trading days exist;
  - if exact coverage starts later than the requested lookup window, factory-order clamps to current authoritative coverage instead of inventing fake zeroes. Missing exact-date snapshots inside the effective covered window remain a truthful sales-history blocker; this is not an upstream backfill task beyond existing recent-fill behavior;
  - if valid days are fewer than `sales_avg_period_days`, calculation still succeeds using available valid days and row-level `demand_warning`/diagnostics. If no positive samples exist in the lookup window, demand is `0` with an explicit diagnostic; this heuristic is not historical stock-on-hand truth and not ЕБД availability proof;
  - factory-order result rows expose adjusted-demand diagnostics: `demand_estimation_mode=availability_adjusted`, `sales_avg_period_days`, `sales_lookup_days`, `sales_calendar_day_count`, `valid_sales_day_count`, `excluded_low_sales_day_count`, `baseline_daily_sales`, `valid_day_threshold`, `raw_recent_daily_demand`, earliest/latest used sales dates and row-level warning/notes;
  - live `DATA_VITRINA` может использоваться лишь как one-time migration input для bounded historical reconcile/replacement window `2026-03-01..2026-04-18`; после этого sheet не становится новым permanent source of truth;
  - existing `POST /v1/sheet-vitrina-v1/refresh` current flow продолжает materialize-ить future exact-date `sales_funnel_history` snapshots в тот же runtime seam, поэтому historical bootstrap не должен повторяться вручную для следующих дней;
  - все operator XLSX templates используют русские headers, а backend держит stable mapping `operator label -> internal field id`;
  - XLSX generation hardening обязана отдавать файлы, которые нормально открываются стандартными XLSX readers/Excel без recovery prompt;
  - `Остатки ФФ` в manual mode требуют ровно одну строку на активный SKU и truthfully reject duplicate `nmId`;
  - Для нового расчёта доступны `manual_excel` и `ff_stock_ledger`. В сохранённом отчёте допустим прежний источник `onec_ff_stock`. При такой настройке новый расчёт требует явного выбора источника.
  - Для `ff_stock_ledger` файл остатков не нужен. Допустимы нулевые и отрицательные остатки. При отрицательных остатках выводится предупреждение. Проверка и XLSX по 1С читают только архивный план без обращения к 1С.
  - `GET .../stock-ff/onec-check` returns `status`, `source`, `snapshot_date`, active/covered/positive/zero/missing SKU counts, `total_stock_ff`, warnings/errors and sample rows. `GET .../stock-ff/onec.xlsx` emits the same `nmId / Комментарий SKU / Остаток ФФ / Дата остатка / Комментарий` shape as the manual template for operator verification;
  - `Товары в пути от фабрики` и `Товары в пути от ФФ на Wildberries` трактуют одну строку как один отдельный inbound event;
  - duplicate `nmId` в inbound templates допустимы и expected, если это разные ожидаемые поставки;
  - inbound datasets optional: если `Товары в пути от фабрики` и/или `Товары в пути от ФФ на Wildberries` не загружены либо удалены, расчёт не блокируется, а соответствующие coverage terms truthfully считаются как `0`;
  - inbound rows with `Количество в пути = 0` больше не считаются validation error: backend принимает такой XLSX, отбрасывает zero-rows при normalization/runtime payload и не включает их в inbound coverage;
  - если после фильтрации zero-rows inbound dataset становится пустым, upload всё равно считается accepted, dataset state остаётся uploaded с truthful `row_count = 0`, а соответствующий coverage term в расчёте остаётся `0`;
  - upload UX simplified: после выбора XLSX upload starts immediately, separate `Загрузить ...` buttons are removed, а текущий uploaded file по-прежнему surface-ится как download link + subtle delete icon;
  - status surface для каждого upload block показывает current uploaded filename, download link и delete action, если файл действительно хранится в current server-owned state;
  - upper `sheet_vitrina_v1` label в operator panels is a truthful clickable link to the current bound live spreadsheet target resolved from the current Apps Script bridge config;
  - factory-order separates `logistics_days = prod_lead_time_days + lead_time_factory_to_ff_days + lead_time_ff_to_wb_days` from `target_window_days = logistics_days + safety_days_mp + safety_days_ff + cycle_order_days`;
  - inbound coverage uses the full target window, not only the bare logistics horizon: for each inbound row backend computes `effective_arrival_date` and includes the row only when `report_date <= effective_arrival_date <= report_date + target_window_days`;
  - for `Товары в пути от ФФ на Wildberries`, `effective_arrival_date = planned_arrival_date`; for `Товары в пути от фабрики`, `effective_arrival_date = planned_arrival_date + lead_time_ff_to_wb_days`, so old inbound rows before `report_date` no longer reduce the recommended factory order;
  - `Товары в пути от фабрики` now has mutually exclusive source selection in the factory-order block: `manual_excel` (default/backward-compatible current XLSX upload) or `supplier_registry` (read-only source over saved supplier shipments);
  - when `manual_excel` is selected, current uploaded `Товары в пути от фабрики` rows are used with the corrected `report_date..target_window` inbound window; when `supplier_registry` is selected, manual Excel factory-inbound rows stay stored/downloadable but are not used for that calculation;
  - supplier registry source converts saved supplier orders into factory inbound rows only from `production` / `in_transit` shipments whose product lines are resolved to `nmId` by exact barcode (`matched_by_barcode`; legacy `matched` / `matched_by_compatibility` remain readable), have positive quantity and belong to a saved shipment with valid planned `shipment_date`; legacy shipments without `order_status` fall back to `production`, while `accepted_ff` shipments are excluded with diagnostics/warning to avoid double-counting accepted ФФ stock;
  - current bounded acceptance rule for supplier registry source is still `planned_arrival_date = shipment_date + 30 days` (`SUPPLIER_REGISTRY_FACTORY_TO_FF_ACCEPTANCE_DAYS = 30`). `actual_shipment_date` and `actual_ff_acceptance_date` are shipment-registry facts and do not replace factory-order inbound semantics without a separate product decision. This is a backend constant for now and must later move to explicit settings before being treated as operator-configurable;
  - factory-order status/calculate responses expose selected `factory_inbound_source`, selected `stock_ff_source`, manual stock ФФ dataset state, manual inbound dataset state, supplier registry shipment summary/diagnostics/warnings, `target_window_days`, `inbound_window_end` and effective `inbound_factory_to_ff` rows that actually entered the calculation;
  - operator UI can refresh the supplier registry inbound summary with `Обновить` in the `Товары в пути из реестра поставщика` block; it re-reads the factory-order status endpoint and updates supplier rows/totals/warnings/excluded `accepted_ff` counters without a full page reload. Embedded supplier-registry status PATCH also signals the parent operator page to refresh this summary;
  - if `supplier_registry` is selected but usable matched supplier rows inside the calculation window are zero, calculation still succeeds with `inbound_factory_to_ff = 0` and a truthful warning/empty state;
  - итоговые summary/result values (`Общее количество`, `Расчётный вес`, `Расчётный объём`, recommendation XLSX) остаются server-driven и не вычисляются в browser или sheet.
- Для regional supply block result contract теперь также server-driven:
  - top summary surface = `Статус`, `Дата отчёта`, `Цикл поставок, дней`, `Активных SKU`, `Общее количество`, `Расчётный вес`, `Расчётный объём`;
  - visible result/diagnostics copy is human-readable Russian: normal ladder recovery is `Расчёт выполнен по расширенной методологии`, not a false warning; technical labels such as `partial_district_observations`, `district_zero_zero_no_signal` and `district_restock_or_upward_correction` are translated in visible diagnostics to `частичные наблюдения по округам`, `нулевой остаток без сигнала продаж`, `пополнение или скачок остатка вверх` and similar labels. Real warning tone is reserved for fallback > 0, unfulfilled seed, invalid selection, missing result/download and equivalent controlled problems;
  - expandable diagnostics keeps share source counts, low-confidence directions, full-clean day range, max lookup depth, top excluded-day reasons, no-signal counts by district, fallback/seed details and bounded long `nmId` lists. It uses `направлений SKU-округ` wording and explains that one direction is one SKU in one selected federal district;
  - compact district table is placed directly near the result summary and shows only included districts: `Федеральный округ / Рекомендовано / к поставке / Дефицит / Скачать XLSX`; excluded districts are shown only in diagnostics text and not as hidden/zero download rows;
  - server хранит и публикует отдельный operator XLSX на каждый included округ and one atomic ZIP archive for all included recommendations. ZIP filename is `Рекомендации_поставок_<date>_<time>_<calculation_id>.zip`; recommendation order follows the result/UI order, and each recommendation has one safe unique prefix derived from ordinal, `calculation_id` and destination label;
  - inside ZIP every recommendation is a separate folder with exactly `<prefix>__01_РЕКОМЕНДАЦИЯ.xlsx` and `<prefix>__02_ЗАГРУЗКА_WB.xlsx`. The operator workbook keeps district identification and `nmId / SKU / Количество к поставке` but no longer exports the `Дефицит` column; internal deficit calculation and the UI summary remain unchanged;
  - the WB upload workbook is populated only from the checked-in byte-identical canonical resource `packages/application/resources/wb_supply_upload_template.xlsx` (source SHA-256 `db02c1d7f01759b24fca1b513d32600a61da2473db871b64d427d1cdbf21df79`). Its factual current structure is one `Sheet1` with text headers `Баркод / Количество` and no OOXML structured-table part; generator preserves that topology and expands a structured table/filter range if a later canonical template contains one;
  - WB rows resolve exact ASCII-digit barcode text only through active server-owned nomenclature by `nmId`, preserve leading zeros, exclude zero rows, reject negative/fractional quantities, missing/invalid/ambiguous barcode evidence and multiple active nomenclature matches, merge duplicate barcodes in first-appearance order and reconcile the exact quantity total with the operator recommendation. Any recommendation error cancels the whole in-memory export before a response body is written and reports destination, recommendation id and problematic SKU;
  - each successful factory-order and WB regional calculation first builds its exact historical XLSX/ZIP and then atomically updates the existing latest-result compatibility slot plus `sheet_vitrina_v1_supply_calculation_registry`. Export-build or transaction failure leaves both latest and history unchanged; a successful calculation never creates a complete record without its historical bytes. A registry record keeps exact settings, `selected_wb_supply_ids`, incident-policy revision/status/digest, bounded source/dataset states and fingerprints, fingerprints of the actual sales samples/regional demand estimates used by the calculation, warnings, summary, complete result payload and the exact historical XLSX/ZIP bytes. This evidence is sufficient to reopen the shown result and download it without reading current mutable sources; credentials, sessions, source secrets and unbounded raw WB responses are not stored.
  - complete registry rows are immutable and globally bounded to the newest `200`; the record referenced by each latest-result slot is retained even when its calculation timestamp is backdated. Per-record fail-closed storage limits are `32 MiB` canonical payload, `8 MiB` metadata/evidence and `64 MiB` export. `calculation_id` is the immutable identity: an exact repeat with equal canonical payload, evidence, timestamp and export digest is idempotent, while any divergent collision fails closed before latest-result update.
  - existing `sheet_vitrina_v1_wb_regional_supply_calculation_audit` remains as the bounded metadata-only compatibility audit. Schema initialization exposes its old rows in the unified registry as `legacy_metadata`, without copying or inventing selected supply ids, barcodes, row payloads or exports. They are clearly marked incomplete and never used as calculation/planning truth.
  - `Поставки -> Расчёты -> Реестр расчётов` is a read-only third subsection for both types. It shows type, calculation time, report date, server summary, key settings, selected supply count/quantity, incident revision/status, warnings and completeness; filters by type/date; paginates in the same stable order; opens exact detail; and offers download only when the stored historical export exists. The same supply authorization protects list, detail and download; no delete/mutation UI is present.
  - direct district XLSX and the ZIP operator member contain district identification plus compact rows `nmId / SKU / Количество к поставке`; quantity comes from factual allocation after the `stock_ff` limit. Districts outside the latest methodology selection stay excluded.
- Current repo state не имел другого authoritative source для legacy parity term `FO_INBOUND_FF_TO_WB`, поэтому entrypoint получил narrow explicit upload contract `Товары в пути от ФФ на Wildberries`; silent drop этого члена формулы считается некорректным.
- Operator page keeps narrow Russian chrome for operator-visible labels: compact manual block `Ручная загрузка данных` with active action `Загрузить данные`; former Google Sheets send/load action `Отправить данные` is archived/disabled and is not a runtime/update/write/load/verify target. The page keeps two persisted manual-success timestamp fields `Последняя удачная загрузка` / `Последняя удачная отправка` plus short persisted semantic summaries for the latest manual refresh/archived-load state and a separate `Лог` block. The Web-vitrina auto block is absent here and owned by Settings; page reload must not present persisted refresh metadata as standalone proof of a Google Sheets write.
- Operator page добавляет отдельный top-level tab `Отчёты` с одним sibling selector по образцу supply tab:
  - `Ежедневные отчёты`
  - `Отчёт по остаткам`
  - `Выполнение плана`
  - по умолчанию открыт `Ежедневные отчёты`, одновременно показывается только один report body, browser persistence хранит только выбранный tab/subsection и SKU-фильтр отчёта по остаткам;
- `Ежедневные отчёты`:
  - block сравнивает только два последних closed business day в `Asia/Yekaterinburg`;
  - current rule = `current business date -> compare yesterday_closed` from the two latest persisted ready snapshots `<= default_business_as_of_date(now)`;
  - block не использует `today_current` как baseline и не trigger-ит новых upstream fetch;
  - source seam = только persisted ready snapshots плюс current registry config/metrics labels;
  - current checkpoint surface:
    - `Общая динамика Total Order Sum`
    - `Топ-5` выросших/снизившихся total-level metrics по `% change`
    - `Топ-10 SKU` по росту/падению `orderSum`
    - full valid list common negative/positive factors по deterministic frequency heuristic;
  - ranked metric pool intentionally остаётся узким и canonical:
    - `total_view_count`
    - `total_views_current`
    - `avg_ctr_current`
    - `avg_addToCartConversion`
    - `avg_cartToOrderConversion`
    - `avg_spp`
    - `avg_ads_bid_search`
    - `total_ads_views`
    - `total_ads_sum`
    - `avg_localizationPercent`;
  - seller-funnel `ctr` и `open_card_count` не попадают в daily-report current pool, чтобы не дублировать верх воронки и не оставлять двусмысленный второй CTR рядом с `CTR в поиске`;
  - SKU lists truthfully surface only `display_name + nmId`, because this is the stable operator-facing identity in current repo-owned truth;
  - explanatory factor ranking uses only deterministic sign-safe signals:
    - views/search views/search CTR/conversions up-or-down
    - `ads_sum` up/down
    - `price_seller_discounted` up/down
    - `Нет остатков`
    - district low-stock warnings `< 20` excluding `stock_ru_far_siberia`;
  - factor rows render compact type-aware summaries server-side:
    - continuous/ratio-friendly factors = `matched_sku_count` плюс `медиана ±X.X%`
    - price factor = `matched_sku_count` плюс `медиана ±N ₽ (±X.X%)`, если `%` существует для текущего factor set
    - stock/distribution flags = `matched_sku_count` плюс truthful stock-context aggregate (`медиана остатка N шт.`)
    - UI shows only the factor label plus a restrained direction arrow and does not spell `вверх/вниз` textually
  - daily-report JSON now additionally carries `metric_ranking_diagnostics`:
    - `raw_candidate_count`
    - `present_after_none_filter_count`
    - `negative_count`
    - `positive_count`
    - `flat_or_unknown_count`
    - `excluded_from_declines[]` with per-metric `metric_key`, `label`, `reason`, `newer_value`, `older_value`
  - repo-owned diagnostic smoke for the short decline-list case now keeps:
    - `raw_candidate_count=10`
    - `present_after_none_filter_count=9`
    - `negative_count=3`
    - `positive_count=6`
    - excluded metric = `avg_ads_bid_search` with `reason=missing_both_closed_day_values`
    - this remains a truthful data-shape result, not a hardcoded top-cap bug
  - `SPP`, `ads_bid_search` и `localizationPercent` не входят в ranked explanation factors, because current repo norm does not fix one unambiguous good/bad sign for them.
- `Отчёт по остаткам`:
  - route = `GET /v1/sheet-vitrina-v1/stock-report`
  - default source seam = latest persisted ready snapshot `<= default_business_as_of_date(now)` -> sheet `DATA_VITRINA` -> slot `yesterday_closed`
  - default report date = latest persisted closed business day not newer than the requested default in `Asia/Yekaterinburg`
  - optional manual override keeps strict exact-read via query `?as_of_date=YYYY-MM-DD`: missing exact ready snapshot remains a truthful unavailable result, without fallback, upstream fetch or browser-side date math
  - operator block adds a compact SKU selector plus `Рассчитать`; selector source = full active SKU catalog from current authoritative registry state `config_v2`, not the breached-row subset from `stock-report`
  - selector labels stay operator-readable and truthful: `display_name · nmId <id>`
  - first page load defaults to all active SKU selected; no persistent server-side preference is stored for this filter state
  - operator page persists current top-level tab, sibling subsection tabs and stock-report SKU selector state in namespaced browser storage only; server-side profile/preferences state is still out of scope
  - persisted state restore stays defensive:
    - broken/unknown storage payload falls back to the existing default tab/section/filter state
    - obsolete `nmId` values are silently dropped against the current active SKU catalog before restore
  - `Рассчитать` applies only the current selected SKU subset to the already loaded read-only report rows; deselected SKU are excluded from the final rendered result set before the table is shown
  - if the selected subset has no rows, operator page must show an honest empty result instead of stale rows; zero selected SKU is rejected client-side with `Выберите хотя бы один SKU`
  - threshold `<50` is disclosed only as historical/diagnostic alert context; it no longer filters rows
  - default row order follows active `config_v2` display order; table sorting is browser-local over raw numeric/string fields
  - visible stock-report column order after `Акция` is `на произв.`, `в пути Китай`, `ост. ФФ`, `поставки ВБ`, `ост. ВБ`
  - `на произв.` reads the existing supplier shipment registry (`sheet_vitrina_v1_supplier_shipments` + product lines) by active SKU `internal_nm_id` and sums positive `matched_by_barcode` product-line `qty` only for order status `production` (`На производстве`); legacy `matched` / `matched_by_compatibility` rows remain readable, and rows without `order_status` are normalized by the current runtime model to `production`
  - `в пути Китай` uses the same supplier shipment registry source and sums the same matched product-line `qty` only for order status `in_transit` (`В пути`); `accepted_ff` and every other status do not enter these cycle columns
  - table renders a top `Итого` row before SKU rows; browser sorting reorders only detail SKU rows while `Итого` stays first. Quantitative stock/supply columns and supported district stock columns are summed, `avg_sales_per_day` is summed as total daily demand, and days-left columns are calculated from aggregate stock / aggregate demand or district burn instead of averaging row-level days.
  - `поставки ВБ` reads the existing WB supplies runtime cache (`sheet_vitrina_v1_wb_supplies`), aggregates cached goods composition `nmId -> quantity` by active SKU, excludes only status ids `1/2/5` (`Не запланировано` / `Запланировано` / `Принято`) and counts every other status id/label when goods quantity is positive; it does not fetch upstream and does not create a second WB supplies source
  - `ост. ФФ` reads current balances from server-owned `ff_stock_ledger` / `ФФ -> Остатки ФФ`; missing balance is numeric `0`, negative balance remains numeric and visible
  - `ост. ВБ` is the renamed display of the existing `stock_total` WB stock value from persisted ready snapshot; the API also exposes alias `stock_wb` while keeping `stock_total` for compatibility
  - supported district labels stay compact and truthful to current merged buckets:
    - `stock_ru_central` -> `Центральный ФО`
    - `stock_ru_northwest` -> `Северо-Западный ФО`
    - `stock_ru_volga` -> `Приволжский ФО`
    - `stock_ru_ural` -> `Уральский ФО`
    - `stock_ru_south_caucasus` -> `Юг и СКФО`
  - merged bucket `stock_ru_far_siberia` / `ДВ и Сибирь` deliberately excluded from stock-report filter and display, because current truth does not split Far East from Siberia
- `Выполнение плана`:
  - route = `GET /v1/sheet-vitrina-v1/plan-report`
  - route is read-only and does not trigger refresh/upstream fetch/backfill;
  - primary required query params: `period`, `h1_buyout_plan_rub`, `h2_buyout_plan_rub`, `plan_drr_pct`; optional `as_of_date` is interpreted as the last included closed day; default/no-override resolves to the previous closed business day in `Asia/Yekaterinburg`; optional `annual_plan_evenly_distributed=true|false` switches buyout plan calculation between default H1/H2 daily load and an even annual H1+H2 daily load; optional contract-start mode uses `use_contract_start_date=true` plus `contract_start_date=YYYY-MM-DD`; legacy complete `q1_buyout_plan_rub`..`q4_buyout_plan_rub` may be accepted transitionally by summing Q1+Q2 into H1 and Q3+Q4 into H2;
  - supported `period` values: `yesterday`, `last_7_days`, `last_30_days`, `current_month`, `current_quarter`, `current_year`, `first_quarter`, `second_quarter`, `third_quarter`, `fourth_quarter`, `first_half`, `second_half`;
  - ordinary operator UI exposes `period`, `H1`, `H2`, `DRR`, optional checkbox `Равномерный годовой план` and `Рассчитать`; it does not expose the legacy contract-start checkbox or editable contract date;
  - operator UI defaults, when `plan_report_inputs` is missing or invalid in namespaced `localStorage`, are WB/VB canonical: `H1=155379879`, `H2=294620121`, `plan_drr_pct=6`, `use_contract_start_date=true`, `contract_start_date=2026-02-01`, `annual_plan_evenly_distributed=false`; the default period follows the current WB/VB target half-year (`first_half` through 2026-06-30, then `second_half`); `H2=294620121` is the annual remainder to `450000000`, while Q3+Q4 source figures total `294620120`, so the 1 rub rounding discrepancy is deliberately visible;
  - current business day is excluded from default fact and coverage semantics; rolling/to-date periods keep to-date plan semantics, while fixed target periods use a full target-period plan for main completion;
  - response always returns selected period plus `month_to_date`, `quarter_to_date`, `year_to_date` blocks when current active SKU truth is available, and also returns `contract_period_projection` for the independent contract-end pace forecast;
  - each block has its own `available / partial / unavailable` status, coverage details, reason, source-of-truth/source-mix and metric values when the block is available or partial;
  - missing YTD/January/February coverage must not hide an available selected period; top-level status may aggregate block state but must not make the response all-or-nothing;
  - daily facts are summed from persisted accepted closed-day temporal snapshots: `fin_report_daily.fin_buyout_rub` and `ads_compact.ads_sum`;
  - buyout and ads daily coverage are tracked independently: if one source has a day and the other source is missing, the available metric may still contribute its own fact, while the block remains `partial` and `missing_dates_by_source`/`source_breakdown` expose the mismatch;
  - optional source mix for aggregate blocks may include `manual_monthly_plan_report_baseline` from server-side runtime SQLite for full months wholly inside the period; if a baseline month has incomplete daily precision, the monthly aggregate covers that month and overlapping daily rows are excluded from the block to prevent double-count;
  - daily accepted snapshots have precedence only when the whole month is covered by daily facts; then the monthly baseline is not added;
  - baseline is not a general historical backfill, is not Google Sheets/GAS, does not replace accepted snapshots, and is used only by this plan-report route;
  - operator baseline routes are `GET /v1/sheet-vitrina-v1/plan-report/baseline-template.xlsx`, `POST /v1/sheet-vitrina-v1/plan-report/baseline-upload`, `GET /v1/sheet-vitrina-v1/plan-report/baseline-status`;
  - baseline XLSX uses Russian headers with backend mapping: `Месяц`, `Выкуп, руб. / fin_buyout_rub`, `Рекламные расходы, руб. / ads_sum`;
  - default buyout plan is calendar-day based and coverage-independent: each date uses that date's H1/H2 plan divided by the number of days in the half-year, so periods crossing 30 Jun / 1 Jul use different daily plans;
  - fixed target periods (`first_quarter`, `second_quarter`, `third_quarter`, `fourth_quarter`, `first_half`, `second_half`, and selected `current_year`) expose separate target and fact windows: `target_date_from`/`target_date_to`/`target_day_count` define the full plan target, while `fact_date_from`/`fact_date_to`/`fact_day_count` define the closed fact coverage window; main `plan` / `target_period_plan` uses the full target window, and `to_date_plan` remains diagnostic;
  - `annual_plan_evenly_distributed=true` uses `h1_buyout_plan_rub + h2_buyout_plan_rub` as the annual plan, distributed evenly by calendar day across the year or contract-start calculation window; ordinary UI exposes this as an optional strategic pace view and keeps it unchecked by default because formal WB/VB execution uses H1/H2 denominator mode;
  - when contract-start mode is enabled, every selected/MTD/QTD/YTD fact window and fixed target window is trimmed with `effective_start = max(original_period_start, contract_start_date)` before facts, plan, DRR, ads-plan and coverage are calculated; ordinary UI always sends `use_contract_start_date=true&contract_start_date=2026-02-01`; the default H1/H2 denominator remains the full calendar half-year denominator, while annual-even mode uses the remaining annual calculation window from contract start through year end;
  - if contract-start trimming leaves no closed dates in a block, the block returns local `status=unavailable` / `period_state=not_started` with no fake fact or plan; `original_date_from`/`original_date_to` and `contract_start_*` fields disclose the trim;
  - `completion_pct = fact / plan * 100` is the UI execution percentage for `buyout_rub` and `ads_sum_rub`; `delta_pct = (fact - plan) / plan * 100` remains only legacy/diagnostic;
  - DRR fact = `ads_sum / fin_buyout_rub * 100` and is diagnostic; ads plan follows WB/VB execution semantics `max(buyout_plan, buyout_fact) * plan_drr_pct / 100`, with `ads_plan_base_rub`, `ads_plan_base_mode` and `ads_plan_base_label` disclosing plan-turnover vs fact-turnover-overperformance base;
  - `ads_sum_rub` is an execution metric: `ok/выполнен` when `fact_ads >= ads_plan`, `alert/ниже плана` when `fact_ads < ads_plan`, and ads above 100% must not be shown as cost-overrun;
  - incomplete coverage is surfaced locally as `status=partial` with missing/covered dates instead of silent zero facts; no usable daily facts or applicable full-month baseline for a block yields block-level `status=unavailable`;
  - `contract_period_projection` is independent from selected period: it uses elapsed contract facts for `2026-02-01..min(as_of_date, 2026-12-31)`, total contract days `2026-02-01..2026-12-31`, `projected_buyout_rub = fact_buyout_elapsed / elapsed_days * total_contract_days`, `projected_ads_sum_rub = fact_ads_elapsed / elapsed_days * total_contract_days`, annual buyout plan `H1+H2`, annual ads plan `(H1+H2) * plan_drr_pct / 100`, percent-of-plan fields and projected DRR; future contract days are not missing coverage;
  - operator UI uses Russian period labels, renders the separate projection card first followed by selected/MTD/QTD/YTD cards, metric columns `Показатель / Факт / План / Выполнение / Отклонение / Отклонение %`, keeps status/coverage as text rather than a table column, and moves long per-metric diagnostics such as ads-plan-base explanations behind compact `?` tooltips instead of inline metric subtitles;
  - H1/H2/DRR/period and the optional annual-even checkbox may persist in namespaced `localStorage` as UI convenience; old persisted contract-start fields are ignored by ordinary UI, and browser state is not server-side profile state or a fact/source-of-truth layer.
- Bounded historical fact reconciliation for this contour is repo-owned, explicit and non-recurring:
  - `apps/sheet_vitrina_v1_ready_fact_reconcile.py dry-run|apply` compares server-side `DATA_VITRINA` ready snapshots against accepted temporal source slots for `fin_buyout_rub` and `ads_sum`;
  - apply mode inserts only missing accepted source slots, writes `source_kind=web_vitrina_ready_snapshot_to_temporal_accepted_fact_reconcile_v1` metadata/checksum, records closure success metadata, and refuses to overwrite existing accepted snapshots with diffs;
  - blank ready values are not converted to zeros and do not create fake daily snapshots;
  - the unified server-side truth layer for reports remains `temporal_source_slot_snapshots[accepted_closed_day_snapshot]`, with `sheet_vitrina_v1_ready_snapshots` allowed only as bounded reconciliation input when it is already server-side and audited.
- Operator page keeps one compact server-driven manual block `Ручная загрузка данных`:
  - active action `Загрузить данные`
  - former Google Sheets action `Отправить данные` is archived/disabled
  - `Последняя удачная загрузка`
  - `Последняя удачная отправка`
  - fields are filled only from persisted `manual_context`
  - `Последняя удачная загрузка` = only the last successful manual `refresh`
  - `Последняя удачная отправка` = historical/manual load field; current Google Sheets load is archived and must not be used as completion proof
  - auto-update success must not overwrite these fields
  - failed manual attempts must not erase the previously known successful manual time
  - reload/page-open state for this block stays truthful to persisted manual-success facts; technical prepared-snapshot details stay only in the job/log surface
- `Настройки → Автообновления` keeps the sole compact server-driven Vitrina schedule card; the Vitrina/operator page contains no duplicate block, schedule request, listener or hidden control:
  - The top readback uses explicit operator states `Работает штатно`, `Запускается`, `Приостановлено пользователем`, `Приостановлено общей паузой`, `Есть расхождение`, `Ошибка процесса`, `Нет свежего подтверждения` and `Состояние неизвестно`; a yellow state always includes its concrete reason.
  - Every process card separates desired from actual and shows last successful cycle, scheduler freshness, pause/stop reason, last error and readback source. Raw timer/service details, fingerprints and technical IDs stay in the closed technical disclosure.
  - Autoanswers remains monitoring-only here and continues to be owned by `Отзывы → Отзывы`. Its card additionally shows mode, readonly/worker desired and actual, lifecycle, policy revision/transition run and read-only budget evidence. A conservative uncertainty hold is explicitly described as a possible-cost upper bound, not confirmed spend; rendering this status never changes feature policy, caps, holds or starts provider/WB calls.
  - `GET/POST /v1/sheet-vitrina-v1/web-vitrina/auto-schedules` is the managed schedule surface for web-vitrina refresh cadence. `schedule_policy` and rows are runtime JSON under the server runtime dir, not browser-local state and not deploy-hardcoded business times. Old JSON without `schedule_policy` read-migrates as `manual`.
  - Schedule runtime JSON writes are process-safe between the HTTP runtime and the systemd tick CLI: writers take the schedule file lock and use per-write temp files before atomic replace, so scheduled row lifecycle updates cannot collide with HTTP job status patches.
  - Policy mode `manual` preserves current behavior: rows expose stable `id`, `enabled`, editable local `HH:mm`, timezone, trigger/action, `next_run_at`, `last_run_at`, `last_success_at`, `last_status`, `last_error_summary` and run-now capability; save may edit business fields, including arbitrary local times outside the interval window, but cannot overwrite server-owned lifecycle fields.
  - Policy mode `interval` accepts only `interval_hours` 3/4/6, defaults to 4, fixes `window_start_hhmm=10:00`, `window_end_hhmm=22:00`, `timezone=Asia/Yekaterinburg`, returns slot metadata and materializes read-only effective schedule rows from policy. Unsupported intervals, intervals below 3h, duplicate enabled manual times and more than 6 runs/day are rejected. Interval materialization preserves server-owned lifecycle fields by canonical schedule id and by matching interval slot (`timezone + HH:mm`) so cadence/id migration does not reset row status to permanent `pending`. The Settings UI maps this contract through one selector (`Ручные настройки`, `Каждые 3 часа`, `Каждые 4 часа`, `Каждые 6 часов`) and treats the save response as canonical state.
  - `POST /v1/sheet-vitrina-v1/web-vitrina/auto-schedules/run-now` launches the existing async full-refresh job with auto-schedule trigger metadata. It does not call the archived Google Sheets load path.
  - The systemd unit `wb-core-sheet-vitrina-refresh.timer` is now a non-persistent due-check ticker (`*-*-* *:00,10,20,30,40,50:00`) that runs `apps/sheet_vitrina_v1_auto_refresh_tick.py --env-file /opt/wb-ai/.env --runtime-dir /opt/wb-core-runtime/state`; business times and catch-up are evaluated from the same production runtime schedule file as the HTTP service, and the tick uses WebCore session auth before calling the protected refresh API. If several due slots accumulated, the runner starts only the latest due slot and marks older ones missed; if a prior auto-refresh job is still running, a scheduled slot is skipped with an explicit reason instead of starting a parallel refresh.
  - Manual operator refresh and automatic refresh share canonical full-refresh semantics; only trigger metadata differs. Technical job success is separated from semantic warning/error, and stale/missing/preserved closed-day data must not render as false green success.
- Operator log surface обязан показывать построчный start / key steps / finish / error для обеих operator actions:
  - `refresh` = build/persist ready snapshot only
  - `load` = write already prepared snapshot only
- Один и тот же `GET /v1/sheet-vitrina-v1/job` route остаётся canonical operator job surface, но теперь поддерживает два bounded режима:
  - default JSON poll = current async state + detailed per-run log lines
  - `format=text&download=1` = plain-text export именно текущего requested `job_id` без отдельного historical dump route
- Live log lines должны быть machine-useful и server-driven:
  - route/cycle identity (`refresh` vs `load`)
  - source/module/adapter/endpoint step markers
  - source result semantics (`success`, `incomplete`, `missing`, `blocked`, `error`, `not_available`) с requested/covered/missing counts и raw note/detail
  - metric-batch summaries с явным разделением `non_zero` / `zero` / `blank` и truthful blocked cases
  - bridge/write result lines for load (`bridge_start`, per-sheet write/state summary, final result)
- Raw log entries, raw backend errors и canonical technical identifiers/values на operator page не локализуются и не переписываются.
- Для current checkpoint `plan/status` обязаны surface-ить temporal metadata, достаточную для thin operators:
  - `date_columns`
  - `temporal_slots`
  - `source_temporal_policies`
- Для operator-facing time/scheduler chrome existing `status/refresh` surface теперь дополнительно обязаны отдавать `server_context`:
  - `business_timezone`
  - `business_now`
  - `default_as_of_date`
  - `today_current_date`
  - `daily_refresh_business_time`
  - `daily_refresh_systemd_time`
  - `daily_refresh_systemd_oncalendar`
  - `daily_auto_action`
  - `daily_auto_description`
  - `daily_auto_trigger_name`
  - `daily_auto_trigger_description`
  - `retry_runner_description`
  - `last_auto_run_status`
  - `last_auto_run_status_label`
  - `last_auto_run_status_reason`
  - `last_auto_run_technical_status_label`
  - `last_auto_run_time`
  - `last_auto_run_finished_at`
  - `last_successful_auto_update_at`
  - `last_auto_run_error`
  - `last_auto_run_result`
- Если ready snapshot ещё не materialized, `GET /v1/sheet-vitrina-v1/status` сохраняет truthful `422`, но error payload всё равно обязан нести `server_context`, чтобы operator page могла показать актуальные server/timezone/scheduler facts уже на empty state.
- `manual_context` теперь хранит не только timestamps, но и latest persisted semantic summaries `last_manual_refresh_result / last_manual_load_result`, so previous warning/error truth survives page reload and process restart.
- Это нужно, чтобы public/runtime/operator contour не маскировал `today_current` values под surrogate `as_of_date`.
- Canonical business timezone для server-side default-date semantics = `Asia/Yekaterinburg`:
  - default `as_of_date` = previous business day in `Asia/Yekaterinburg`;
  - `today_current` = factual current business day in `Asia/Yekaterinburg`;
  - operator/status surface не должен зависеть от host-local timezone и не должен отставать на UTC boundary `19:00–23:59`.

## 3.1 Допущение bounded шага

- Для первого live inbound boundary используется стандартный `http.server`.
- Это не является решением, что production target обязан жить на этом же framework-path.
- Simple WebCore auth is now part of the entrypoint contract for production public/operator surfaces; task-level execution handoff for any public route change still requires live publish verification.

## 3.2 Completion semantics для public route changes

- Repo router code и local smoke дают только `repo-complete`, но не закрывают execution handoff для public/live task.
- Если задача добавляет или меняет public route этого entrypoint, completion считается достигнутым только после live publish verification:
  - нужный runtime/process реально обновлён;
  - expected route существует в live app;
  - expected route опубликован снаружи через nginx/proxy или equivalent contour;
  - public probe подтверждает expected response shape.
- Для этого блока есть два отдельных operational failure mode, которые нельзя путать с отсутствием repo code:
  - stale runtime deploy: live process обслуживает старую версию entrypoint;
  - incomplete nginx publish: live app route уже есть, но public contour не публикует его наружу.
- Поэтому для нового public route недостаточно проверить только file-level router code в repo: нужен explicit probe live/public route existence.

## 3.3 Hosted deploy contract для live closure

- Hosted runtime contract теперь materialized в repo:
  - `apps/registry_upload_http_entrypoint_hosted_runtime.py`
  - `artifacts/registry_upload_http_entrypoint/input/hosted_runtime_target__example.json`
  - `artifacts/registry_upload_http_entrypoint/input/hosted_runtime_target__europe_api.json`
  - `artifacts/registry_upload_http_entrypoint/input/hosted_runtime_target__selleros_api.json`
  - `artifacts/registry_upload_http_entrypoint/systemd/wb-core-registry-http.service`
  - `artifacts/registry_upload_http_entrypoint/systemd/wb-core-sheet-vitrina-refresh.service`
  - `artifacts/registry_upload_http_entrypoint/systemd/wb-core-sheet-vitrina-refresh.timer`
  - `artifacts/registry_upload_http_entrypoint/systemd/wb-core-sheet-vitrina-canary-restore.service`
  - `artifacts/registry_upload_http_entrypoint/systemd/wb-core-sheet-vitrina-canary-restore.timer`
  - `artifacts/registry_upload_http_entrypoint/systemd/wb-core-sheet-vitrina-closure-retry.service`
  - `artifacts/registry_upload_http_entrypoint/systemd/wb-core-sheet-vitrina-closure-retry.timer`
  - `artifacts/registry_upload_http_entrypoint/systemd/wb-core-feedbacks-auto-complaints-tick.service`
  - `artifacts/registry_upload_http_entrypoint/systemd/wb-core-feedbacks-auto-complaints-tick.timer`
  - `docs/architecture/10_hosted_runtime_deploy_contract.md`
- Этот contract фиксирует:
  - canonical active public base URL `https://api.selleros.pro`;
  - canonical loopback base URL `http://127.0.0.1:8765`;
  - canonical route paths через existing entrypoint env names;
  - checked-in active EU target values `target_status=active`, `target_role=primary_live`, `target_lifecycle=current_live`, `mutation_policy=routine_writes_allowed`, `ssh_destination=wb-core-eu-root`, `target_dir=/opt/wb-core-runtime/app`, `service_name=wb-core-registry-http.service`, `restart_command=systemctl restart wb-core-registry-http.service`, `status_command=systemctl status --no-pager --full wb-core-registry-http.service`, `environment_file=/opt/wb-ai/.env`, `REGISTRY_UPLOAD_RUNTIME_DIR=/opt/wb-core-runtime/state`;
  - checked-in archived selleros target values only as rollback/read-only migration evidence: `target_status=archived`, `target_role=rollback_only`, `target_lifecycle=deprecated_live_target`, `mutation_policy=do_not_deploy_without_emergency_rollback_override`, `ssh_destination=selleros-root`, old VPS identity `178.72.152.177`; runner mutation paths fail fast for this target unless the explicit emergency rollback override is set;
  - repo-owned systemd unit artifacts for the daily refresh timer, closure-retry timer and feedback auto-complaints due-check timer;
  - one repo-owned sequence `deploy -> install units -> daemon-reload -> restart runtime -> loopback-probe -> public-probe`, where public verify targets the HTTPS production domain rather than IP-only HTTP.
- Secrets по-прежнему не invent-ятся и не хранятся в repo; если deploy rights недоступны, live task обязана завершаться точным blocker-ом, а не vague ссылкой на “external operational knowledge”.

# 4. Артефакты и wiring по модулю

- input artifact:
  - `artifacts/registry_upload_http_entrypoint/input/registry_upload_bundle__fixture.json`
- target artifacts:
  - `artifacts/registry_upload_http_entrypoint/target/http_result__accepted__fixture.json`
  - `artifacts/registry_upload_http_entrypoint/target/http_result__duplicate_bundle_version__fixture.json`
  - `artifacts/registry_upload_http_entrypoint/target/current_state__fixture.json`
- hosted target artifacts:
  - `artifacts/registry_upload_http_entrypoint/input/hosted_runtime_target__example.json`
  - `artifacts/registry_upload_http_entrypoint/input/hosted_runtime_target__europe_api.json`
  - `artifacts/registry_upload_http_entrypoint/input/hosted_runtime_target__selleros_api.json`
- hosted systemd artifacts:
  - `artifacts/registry_upload_http_entrypoint/systemd/wb-core-registry-http.service`
  - `artifacts/registry_upload_http_entrypoint/systemd/wb-core-sheet-vitrina-refresh.service`
  - `artifacts/registry_upload_http_entrypoint/systemd/wb-core-sheet-vitrina-refresh.timer`
  - `artifacts/registry_upload_http_entrypoint/systemd/wb-core-sheet-vitrina-canary-restore.service`
  - `artifacts/registry_upload_http_entrypoint/systemd/wb-core-sheet-vitrina-canary-restore.timer`
  - `artifacts/registry_upload_http_entrypoint/systemd/wb-core-sheet-vitrina-closure-retry.service`
  - `artifacts/registry_upload_http_entrypoint/systemd/wb-core-sheet-vitrina-closure-retry.timer`
- parity:
  - `artifacts/registry_upload_http_entrypoint/parity/request-vs-runtime__comparison.md`
- evidence:
  - `artifacts/registry_upload_http_entrypoint/evidence/initial__registry-upload-http-entrypoint__evidence.md`

# 5. Кодовые части

- contracts:
  - `packages/contracts/registry_upload_http_entrypoint.py`
- application:
  - `packages/application/registry_upload_http_entrypoint.py`
  - `packages/business_time.py`
  - `packages/application/factory_order_sales_history.py`
  - `packages/application/factory_order_supply.py`
  - `packages/application/stock_ff_onec_source.py`
- reused runtime:
  - `packages/application/registry_upload_db_backed_runtime.py`
- adapter:
  - `packages/adapters/registry_upload_http_entrypoint.py`
- live runner:
  - `apps/registry_upload_http_entrypoint_live.py`
- hosted deploy runner:
  - `apps/registry_upload_http_entrypoint_hosted_runtime.py`
- smoke:
  - `apps/registry_upload_http_entrypoint_smoke.py`
  - `apps/registry_upload_http_entrypoint_hosted_runtime_smoke.py`
  - `apps/factory_order_sales_history_smoke.py`
  - `apps/factory_order_sales_history_reconcile.py`
  - `apps/sheet_vitrina_v1_business_time_smoke.py`
  - `apps/sheet_vitrina_v1_web_source_current_sync_smoke.py`
  - `apps/web_source_current_sync_zero_snapshot_smoke.py`
  - `apps/web_source_current_sync_closed_day_freshness_smoke.py`
  - `apps/supply_calculation_registry_smoke.py`
  - `apps/sheet_vitrina_v1_factory_order_http_smoke.py`
  - `apps/sheet_vitrina_v1_wb_regional_supply_http_smoke.py`
  - `apps/sheet_vitrina_v1_operator_ui_persistence_smoke.py`
  - `apps/sheet_vitrina_v1_temporal_closure_retry_smoke.py`
  - `apps/sheet_vitrina_v1_web_source_temporal_refresh_smoke.py`
  - `apps/seller_portal_relogin_session_smoke.py`
  - `apps/sheet_vitrina_v1_seller_session_group_refresh_preflight_smoke.py`

# 6. Какой smoke подтверждён

- Подтверждён локальный integration smoke через `apps/registry_upload_http_entrypoint_smoke.py`.
- Подтверждён targeted boundary/default-date smoke через `apps/sheet_vitrina_v1_business_time_smoke.py`.
- Подтверждён targeted current-day web-source sync smoke через `apps/sheet_vitrina_v1_web_source_current_sync_smoke.py`.
- Подтверждён targeted zero-filled seller-funnel retry smoke через `apps/web_source_current_sync_zero_snapshot_smoke.py`.
- Подтверждён targeted closed-day source freshness smoke через `apps/web_source_current_sync_closed_day_freshness_smoke.py`.
- Подтверждён targeted truthful temporal closure retry smoke через `apps/sheet_vitrina_v1_temporal_closure_retry_smoke.py`.
- Подтверждён integration smoke для strict web-source temporal refresh через `apps/sheet_vitrina_v1_web_source_temporal_refresh_smoke.py`.
- Подтверждён seller recovery post-login refresh auth/status smoke через `apps/seller_portal_relogin_session_smoke.py`.
- Подтверждён seller-session group-refresh preflight smoke через `apps/sheet_vitrina_v1_seller_session_group_refresh_preflight_smoke.py`.
- Подтверждён live/public promo current invariant smoke через `apps/sheet_vitrina_v1_promo_current_live_invariant_smoke.py`; hosted/public checklist requires it after changes to promo materialization/artifact validation/collector diagnostics, refresh orchestration, promo source-status reduction or web-vitrina read paths that can affect current promo metric row visibility.
- Smoke проверяет:
  - что HTTP entrypoint реально поднимается и принимает `POST`;
  - что request body попадает в существующий DB-backed runtime, а не в дублирующую ingest-логику;
  - что accepted response возвращается в канонической форме;
  - что current server-side truth обновляется через runtime DB;
  - что operator page `GET /sheet-vitrina-v1/operator` отдается тем же contour и публикует правильные refresh/load/status/job paths;
  - что sibling page `GET /sheet-vitrina-v1/vitrina` отдается тем же contour, но остаётся отдельным thin shell и публикует canonical read route `GET /v1/sheet-vitrina-v1/web-vitrina`;
  - что `GET /v1/sheet-vitrina-v1/web-vitrina` возвращает stable `web_vitrina_contract` v1 с `meta / status_summary / schema / rows / capabilities` и honors optional `as_of_date`;
  - что public `status` / `web-vitrina` / `plan` expose healthy `promo_by_price[today_current]`, coherent coverage counters, no fatal expected ended/no-download artifacts and non-blank current promo rows when promo correctness is in scope;
  - что operator page рендерит compact `Ручная загрузка данных`, не содержит дублирующий `Автообновления`, а Settings-карточка Витрины показывает truthful runtime schedule/status;
  - что `GET /v1/sheet-vitrina-v1/status` до refresh честно возвращает `ready snapshot missing`;
  - что `GET /v1/sheet-vitrina-v1/status` до refresh всё равно несёт `server_context` с `Asia/Yekaterinburg` и current scheduler trigger metadata;
  - что async operator `refresh` / `load` live-log surface отдаёт построчные шаги и не смешивает `refresh` с `load`;
  - что duplicate `bundle_version` возвращает rejected result и HTTP `409`;
  - что accepted HTTP response сохраняет фактические request counts;
  - что synthetic oversized bundle проходит тот же HTTP boundary без hardcoded row-count caps.
  - что empty/default refresh request считает `as_of_date` и `today_current` по `Asia/Yekaterinburg`, а не по UTC.

# 7. Что уже доказано по модулю

- upload line больше не заканчивается на локальном runtime: в repo появился первый внешний вызываемый boundary.
- Separate COST_PRICE contour переиспользует тот же app/service boundary и runtime DB, но остаётся отдельным dataset seam без смешивания с `config_v2 / metrics_v2 / formulas_v2`.
- New read-side integration не открывает новый public route: authoritative `COST_PRICE` current state читается внутри existing refresh/read contour и materialize-ит operator-facing metrics/diagnostics в already existing `DATA_VITRINA` / `STATUS`.
- Repo-owned operator page для explicit refresh теперь живёт на том же thin HTTP entrypoint и убирает ручной `curl` из нормального operator path.
- Existing operator page/status surface теперь server-driven показывает текущую EKT business-time truth и current timer trigger metadata без отдельного meta route и без hardcoded UI copy.
- Live service остаётся тонкой loopback HTTP boundary (`wb-core-registry-http.service` -> `127.0.0.1:8765`) и не переносит heavy truth в Apps Script.
- Existing live daily refresh scheduler materialize-ится как repo-owned systemd due-check timer `wb-core-sheet-vitrina-refresh.timer`: timer cadence is every 10 minutes, service runs `apps/sheet_vitrina_v1_auto_refresh_tick.py`, and the runner reads runtime JSON schedules before starting due full-refresh jobs.
  - default runtime business schedules are `11:00` and `20:00 Asia/Yekaterinburg`; add/edit/delete/disable stays on `GET/POST /v1/sheet-vitrina-v1/web-vitrina/auto-schedules` and is exposed only by `Настройки → Автообновления`;
  - the runner calls the same protected refresh API with a WebCore session cookie and `auto_refresh=true`, so app-level auth must not break unattended refresh;
  - server contour materialize-ит ready snapshot тем же heavy refresh path;
  - former `auto_load=true` / load bridge / live Google Sheets write step is archived and rejected;
  - runtime/status surface не должна маскировать refresh-only или semantic warning/error под sheet-complete/green success.
- Corrective one-slot control canary is armed only after exact-SHA deploy with an immutable runtime manifest. Its polling honors typed SQLite contention and bounded transient HTTP/transport retry contracts; a terminal contention error may advance only to the next bounded attempt through the backend single-flight barrier. The owning refresh tick remains active while a manifest-selected allowlist of idle repo-owned SQLite-writing timers is stopped without disabling or killing services. Exact before-state is restored in `finally` and by the independent canary-restore watchdog after crash/restart or hard expiry; a terminal artifact additionally verifies ready-snapshot, exact-date payload fingerprint and restore readback before reporting acceptance.
- Existing live contour также допускает отдельный bounded retry timer `wb-core-sheet-vitrina-closure-retry.timer`, который вызывает repo-owned runner `apps/sheet_vitrina_v1_temporal_closure_retry_live.py`:
  - oneshot ограничен `TimeoutStartSec=1800`; Finance migration может
    остановить только доказанно stale exact generation через отдельный
    lease/fingerprint/audit-bound recovery, не меняющий timer/owner intent;
  - timer не делает tight loop и может запускаться чаще, чем real retry cadence, потому что due/backoff decision already lives in persisted runtime state;
  - retry runner дожимает due `yesterday_closed` для всей historical/date-period matrix и same-day `today_current` only for current-snapshot-only group;
  - manual operator refresh в этот persisted runner path не попадает и не должен создавать due states.
- Feedback auto-complaints scheduler materialize-ится как separate systemd timer `wb-core-feedbacks-auto-complaints-tick.timer`, который каждые 10 минут запускает repo-owned CLI `apps/sheet_vitrina_v1_feedbacks_auto_complaints_tick.py`; timer only invokes due-check and never hardcodes business run times. Business schedules live in runtime JSON and remain editable from `Жалобы на отзывы → Автоподача`.
- Если bot/web-source family не успела materialize-ить current-day snapshot по daily cron/handoff policy, same refresh route теперь может bounded-trigger'ить server-local same-day capture + handoff и закрыть `today_current` без возврата heavy producer logic в Apps Script; later invalid attempt при уже accepted current snapshot не имеет права затереть принятый same-day truth.
- HTTP boundary выровнен с current upload semantics: валидируется содержимое registry rows, а не их заранее зашитое количество.
- Live closure для этого блока теперь тоже имеет repo-owned contract: Codex больше не должна угадывать target route/service steps руками, а должна идти через canonical hosted runner.

# 8. Что пока не является частью финальной production-сборки

- Apps Script upload button redesign;
- Google Sheets UI redesign;
- operator workflow в таблице;
- actual deploy rights и внешняя доступность entrypoint;
- final auth/hardening;
- generic scheduler framework beyond current one timer / one route wiring;
- большой background-jobs subsystem;
- production Postgres redesign и внешняя инфраструктура.

# 18. Own Product Capital runtime boundary

HTTP entrypoint exposes protected `GET /v1/sheet-vitrina-v1/product-capital/status` and `POST /v1/sheet-vitrina-v1/product-capital/recalculate`. The same hosted refresh boundary rebuilds the independent WebCore daily materialization after upstream refresh and publishes it through the existing ready-snapshot/web-vitrina read contract.

Payment upload remains parse-preview-first: missing non-date financial fields reject before durable save; a missing date returns a mandatory manual-date request with server provenance. Browser code may collect that date, but never owns payment facts, stage state, confirmation or yellow presentation metadata. The endpoint performs no 1C writes and does not expose a production backfill apply route.

# 19. SKU management HTTP/auth boundary

The unified shell exposes `Управление SKU` only to principals whose server-owned `allowed_sections` includes `sku_management` (bootstrap admin retains full access). Protected routes are `GET /v1/sheet-vitrina-v1/sku-management`, `GET|POST .../settings`, `POST .../price/preview|commit`, `POST .../bid/preview|commit` and `GET .../history`. The nginx manifest publishes the exact base GET plus the narrow `/v1/sheet-vitrina-v1/sku-management/` GET/POST prefix; application session/section authorization remains authoritative. No route proxies a browser directly to WB.

# 20. Supplier confirmation HTTP boundary

Protected supplier mutations expose explicit preview/confirm pairs for factual dates, staged financial/CNY upload and document exclusion. Direct factual-date PATCH and direct financial-document DELETE return conflict without a matching confirmation token. Confirmation records live in SQLite with target revision, source SHA, payload, expiry, consumed timestamp and result; completion is single-use and repeat calls return the stored result idempotently.

Upload confirmation returns an exact `outcome`, `document_id`, `supplier_order_id` and `readback_confirmed`. A batch request validates every token, expiry and initial target revision before committing the listed previews; repeat batch confirmation returns the stored per-token outcomes without new rows. CNY global SHA conflict never changes binding without `allow_relink`; relink/restore validates the same token and current global CNY revision. The document-list route excludes archived financial/CNY rows from active checklist/summary and returns them only in `archived_documents`.

# 21. SQLite contention HTTP boundary

Every protected GET/POST request establishes a sanitized SQLite operation context. A final `SQLITE_BUSY`/`SQLITE_LOCKED` exhaustion is normalized centrally, including exceptions wrapped by route-specific services: HTTP status is `503`, `Retry-After: 2`, and the JSON contract is `wb_core_sqlite_contention_v1` with a Russian user message and `retryable=true`. Raw SQL, database filenames and internal exception text never cross the HTTP boundary.

The `503` response means that the current transaction was rolled back and the same idempotent/revision-bound action may be retried; it is not a successful pending business mutation. Factory/WB calculation persistence, supplier preview/confirm, settings and document writes use the same contract. Durable supplier preview storage is physically independent of the main runtime DB, so parsing/staging can finish while a main writer is busy; only exact confirm needs the bounded main-DB commit.

Bank-fee confirm atomically commits its parent, selected expenses, semantic assignments and CNY bank-fee documents. If only the post-commit ledger/warehouse projection is busy, the route returns `202` contract `sheet_vitrina_v1_supplier_bank_fee_confirm_pending_v1`, `operation_applied=true`, `readback_confirmed=true` and a Russian safe-resume message. The UI displays that pending state; repeating the same exact SHA/revision/operation selection resumes derived replay and remains a business no-op.

The same truthful boundary applies to CNY account upload, opening balance, explicit replay, archive and supplier-owned CNY restore/relink/status contours. After canonical document/ledger readback, a derived pending/error outcome returns `202 sheet_vitrina_v1_cny_write_pending_v1` with `operation_applied=true`, `readback_confirmed=true`, `pending_phase=derived_replay`, a truthful `retryable` boolean and a durable stable source/revision identity; an exact shipment/SKU data-quality blocker uses `retryable=false` instead of suggesting a blind retry. `200` means full success or a proven terminal no-op. An unconfirmed primary outcome remains an error and is not relabelled pending. The browser clears and rereads after `200/202`; for a lost upload response it compares the exact local SHA with the CNY read model and its ledger operation before choosing saved-warning versus genuine red failure.

# 22. Warehouse recovery status boundary

Protected `GET /v1/sheet-vitrina-v1/warehouses/recovery` is the operator
readback for `warehouse_recovery_policy_v1`. It exposes only server-owned
registry metadata: tier/scope, planned/actual/read bytes, lifecycle/heartbeat,
next action, capacity reservations/watermarks, writer/timer state,
orphan/quarantine evidence, artifacts and rollback expiry. The warehouse update
tab renders the same payload and keeps failures visible. A terminal
`superseded` Stage 7C row exposes the exact immutable replacement operation,
proof fingerprint, authorization reference and preserved-artifact marker; it is
not counted as an active failure. The original failure remains visible. Orphan readback
separates active policy-era findings from the visible read-only pre-policy
backup baseline fixed by the first durable recovery operation; a new or
subsequently touched unregistered recovery-family file remains actionable.
No browser control can select a tier, migration identifier, cleanup target or
rollback action.

Warehouse last-error presentation recognizes the exact unresolved protected T2
Recovery Policy blocker before generic timeout/storage tokens. Therefore a
diagnostic suffix such as `sqlite_busy_timeout_ms=120000` cannot relabel the
actual blocker as an upstream timeout. The UI says that publication stopped on
protected recovery evidence and keeps the last successful projection until a
canonical publication succeeds; it never claims that the source failed to
answer.

## Warehouse business projection status

Authenticated GET
`/v1/sheet-vitrina-v1/web-vitrina/business-projection/status` is the narrow
repo-owned, publicly published GET route for visible-tab revision checks. The
hosted deploy contract probes its exact bounded JSON shape, so an nginx
allowlist omission fails deployment instead of silently disabling automatic
table rereads. It is the read seam for the current warehouse/product-capital
projection revision, durable outbox state and latest bounded failure. It does
not start a full Vitrina refresh or an external producer fetch. Source mutation
handlers keep their existing business response and may additionally return the
terminal `business_projection` result; supplier factual-date Apply still owns
its durable background job and exact terminal readback.

## FF facility/pool surface boundary

Migration 135 publishes the protected
`/v1/sheet-vitrina-v1/warehouses/ff/facility-pools` family through the already
managed `/warehouses/` nginx prefix. GET exposes capability, paginated
facility/pool and document read models, lazy evidence/status and bounded XLSX
templates. GET always uses SQLite mode-ro/query-only and does not initialize or
resume the Stage 2 service. ETag/304 is supported for JSON reads.

Only principals with the server-owned `supply` section may read the family;
supplier-only principals receive 403. POST additionally requires the business
write barrier, exact `X-WB-FF-Pool-CSRF: 1` marker and same-origin fetch
evidence. Multipart Content-Length is rejected before buffering above the
Stage 2 request limit, then the canonical XLSX envelope/file/OOXML checks run.
The writer feature epoch remains the authoritative business gate, so default
deployment returns the explicit read-only state and creates no business data.

## Подтверждение явных compatibility-загрузок

Явные POST `/v1/registry-upload/bundle` и `/v1/cost-price/upload` возвращают
добавочное `acceptance` после атомарного сохранения native версии и квитанции.
Результат подтверждает источник; `calculation_completed=false` и
`consumer_status=not_tracked` не утверждают, что версия использована расчётом.
Native current pointer, проверка входа и отказ повторной версии сохраняются.

После потери ответа клиент читает тот же endpoint методом GET с единственным
`bundle_version` либо `dataset_version`. Новую версию для повтора не создают.
GET работает read-only, без bootstrap и обработки. `compatibility_upload_not_tracked`
не доказывает отсутствие старой native загрузки: прежние записи автоматически
не получают квитанции. Внутренние сборы также не становятся действиями оператора.

Общий журнал использует domains `registry_bundle_upload` и `cost_price_upload`.
Их разрешение повторяет существующую границу compatibility API: full operator
role, а не отдельный section grant. Поставщику эти операции не доступны.
Проекция показывает версию и число строк, не содержимое исходного набора и цены.
Проверка: `apps/operator_compat_uploads_smoke.py` (только временные данные).
