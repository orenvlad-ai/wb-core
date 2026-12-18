#!/usr/bin/env python3
"""Small deterministic smoke for the check selector."""

from pathlib import Path
from copy import deepcopy
import subprocess
from tempfile import TemporaryDirectory
from unittest.mock import patch

import select_checks
from select_checks import PlanError, build_plan_from_paths, verify_plan


BASE = "1" * 40
HEAD = "2" * 40

# Independent expected commands: a package path has no automatic apps/ sibling.
# Keep these assertions when splitting/renaming a selected production boundary.
BOUNDARIES = {
    "operator_ff_overhead_smoke": (
        "packages/application/operator_ff_overhead.py",
        "packages/application/operator_ff_overhead_completion_state.py",
        "packages/application/ff_pool_documents.py",
        "packages/application/operator_nomenclature.py",
        "packages/application/registry_upload_db_backed_runtime.py",
        "packages/application/sku_catalog.py",
        "packages/application/wb_finance_weekly.py",
        "packages/application/dependency_proof.py",
        "packages/application/registry_upload_http_entrypoint.py",
    ),
    "cycle_read_sqlite_contention_smoke": (
        "packages/application/sqlite_contention.py",
        "packages/application/warehouse_recovery_policy.py",
        "packages/application/operator_ff_overhead.py",
        "packages/application/fbs_current_snapshot_policy.py",
    ),
    "hosted_runtime_storage_preflight_smoke": ("apps/registry_upload_http_entrypoint_hosted_runtime.py",),
    "sqlite_contention_smoke": ("packages/application/sqlite_contention.py",),
    "sqlite_schema_contention_smoke": ("packages/application/sqlite_contention.py",),
    "fbs_accounting_historical_unavailable_smoke": (
        "packages/application/fbs_accounting_historical_stages.py",
        "packages/application/fbs_accounting_historical_sources.py",
        "packages/application/fbs_accounting_runtime.py",
        "apps/warehouse_functional_runner.py",
    ),
    "warehouse_day_boundary_recovery_smoke": (
        "packages/application/warehouse_functional.py",
        "packages/application/warehouse_recovery_policy.py",
        "apps/warehouse_hourly_rollback_reconciliation.py",
    ),
    "operator_policy_history_smoke": ("packages/application/operator_policy_history.py", "packages/application/owned_history_worker.py", "packages/application/historical_dated_inputs.py"),
    "operator_policy_journal_smoke": ("packages/application/operator_operations.py", "packages/adapters/registry_upload_http_entrypoint.py"),
    "operator_policy_browser_smoke": ("packages/adapters/templates/sheet_vitrina_v1_operator_policy.js", "packages/adapters/templates/sheet_vitrina_v1_settings.html"),
    "operator_business_settings_smoke": ("packages/application/operator_business_settings.py", "packages/application/operator_operations.py", "packages/application/registry_upload_db_backed_runtime.py", "packages/application/registry_upload_http_entrypoint.py", "packages/adapters/registry_upload_http_entrypoint.py", "packages/adapters/templates/sheet_vitrina_v1_web_vitrina.html", "packages/application/sku_inventory_balance.py", "packages/application/sku_management.py"),
    'operator_supplier_journal_http_smoke': ('packages/application/operator_operations.py', 'packages/application/operator_supplier_journal.py', 'packages/adapters/registry_upload_http_entrypoint.py'),
    'operator_supplier_financial_journal_smoke': ('packages/application/operator_supplier_financial.py', 'packages/application/operator_supplier_journal.py', 'packages/application/operator_operations.py'),
    'operator_supplier_history_cycle_smoke': ('packages/application/registry_upload_http_entrypoint.py', 'packages/application/operator_supplier_history.py', 'packages/application/owned_history_worker.py'),
    'operator_supplier_history_ready_codec_smoke': ('packages/application/operator_supplier_history.py', 'packages/application/operator_supplier_history_candidate.py'),
    'historical_dated_inputs_smoke': ('packages/application/historical_dated_inputs.py', 'apps/fixtures/historical_dated_inputs_67138346.json'),
    'operator_supplier_release_scope_smoke': ('packages/adapters/registry_upload_http_entrypoint.py', 'packages/application/operator_operations.py', 'packages/application/operator_supplier_journal.py'),
    'warehouse_ff_cost_fold_smoke': ('packages/application/warehouse_functional.py', 'apps/fixtures/warehouse_ff_fold_a46d0dad.json'),

    "business_data_cycle_dispatch_smoke": (
        "packages/application/business_data_cycle_dispatch.py",
        "packages/application/business_data_schedule_profile.py",
        "packages/application/registry_upload_http_entrypoint.py",
        "packages/adapters/registry_upload_http_entrypoint.py",
        "packages/application/wb_finance_weekly.py",
        "packages/application/wb_fbs_warehouse_registry.py",
        "apps/warehouse_functional_runner.py",
        "apps/wb_finance_daily.py",
        "apps/wb_finance_weekly.py",
        "apps/wb_fbs_warehouse_registry.py",
        "apps/sheet_vitrina_v1_auto_refresh_tick.py",
        "apps/sheet_vitrina_v1_temporal_closure_retry_live.py",
    ),
    "fbs_current_snapshot_policy_smoke": (
        "packages/application/fbs_current_snapshot_policy.py",
        "packages/application/ready_publication.py",
        "packages/application/business_data_schedule_profile.py",
        "packages/application/storage_registry.py",
        "packages/application/official_fbs_stock_read.py",
        "packages/application/fbs_accounting_runtime.py",
        "packages/application/registry_upload_db_backed_runtime.py",
        "packages/application/inventory_planning_read_model.py",
    ),
    "web_vitrina_history_activation_smoke": (
        "artifacts/registry_upload_http_entrypoint/input/web_vitrina_history_runtime.json",
        "artifacts/registry_upload_http_entrypoint/systemd/wb-core-web-vitrina-finished-snapshot.service",
        "artifacts/registry_upload_http_entrypoint/systemd/wb-core-registry-http.service",
        "apps/web_vitrina_history_candidate_build.py",
        "apps/web_vitrina_history_activation_smoke.py",
        "packages/application/sheet_vitrina_v1_live_plan.py",
    ),
    "finance_liquidity_contract_smoke": (
        "packages/contracts/finance_liquidity.py",
        "packages/application/registry_upload_db_backed_runtime.py",
        "packages/adapters/registry_upload_http_entrypoint.py",
    ),
    'warehouse_recovery_retention_smoke': (
        'apps/warehouse_recovery_retention.py',
        'packages/application/warehouse_recovery_policy.py',
        'packages/application/storage_registry.py',
    ),
    'warehouse_recovery_policy_smoke': (
        'apps/warehouse_recovery_retention.py',
        'packages/application/warehouse_recovery_policy.py',
        'packages/application/storage_registry.py',
    ),
    'warehouse_recovery_policy_static_smoke': (
        'apps/warehouse_recovery_retention.py',
        'packages/application/warehouse_recovery_policy.py',
        'packages/application/storage_registry.py',
    ),
    'warehouse_recovery_policy_http_smoke': (
        'apps/warehouse_recovery_retention.py',
        'packages/application/warehouse_recovery_policy.py',
        'packages/application/storage_registry.py',
    ),
    'finance_storage_split_smoke': (
        'packages/application/storage_registry.py',
        'packages/application/finance_storage_backup_rotation.py',
        'packages/application/finance_backup_compression.py',
        'apps/finance_storage_backup_rotation.py',
    ),
    'finance_storage_backup_rotation_smoke': (
        'packages/application/storage_registry.py',
        'packages/application/finance_storage_backup_rotation.py',
        'packages/application/finance_backup_compression.py',
        'apps/finance_storage_backup_rotation.py',
    ),
    'root_storage_policy_smoke': (
        'packages/application/web_source_rollback_registration.py',
        'apps/web_source_rollback_registration.py',
        'packages/application/root_storage_policy.py',
        'apps/root_storage_policy.py',
        'artifacts/registry_upload_http_entrypoint/root_storage_policy_v1.json',
    ),

    "ready_writer_closure_smoke": (
        "packages/application/ready_publication.py",
        "packages/application/registry_upload_db_backed_runtime.py",
        "packages/application/fbs_accounting_runtime.py",
    ),
    "ready_publication_smoke": (
        "packages/application/ready_publication.py",
        "packages/application/registry_upload_db_backed_runtime.py",
        "packages/application/fbs_accounting_runtime.py",
    ),
    "warehouse_ff_acceptance_form_smoke": (
        "packages/application/supplier_shipments.py",
        "packages/application/registry_upload_db_backed_runtime.py",
        "packages/application/registry_upload_http_entrypoint.py",
    ),
    "sheet_vitrina_v1_web_vitrina_historical_completion_smoke": (
        "packages/application/web_vitrina_historical_ready_snapshot_import.py",
        "packages/application/registry_upload_db_backed_runtime.py",
    ),
    "warehouse_current_sync_job_smoke": (
        "apps/warehouse_functional_runner.py",
        "packages/application/warehouse_update_journal.py",
        "packages/application/warehouse_functional_lock.py",
        "packages/application/warehouse_sync_lock.py",
        "packages/application/registry_upload_http_entrypoint.py",
        "packages/adapters/registry_upload_http_entrypoint.py",
        "packages/adapters/templates/sheet_vitrina_v1_web_vitrina.html",
    ),
    "warehouse_functional_smoke": (
        "apps/warehouse_functional_runner.py",
        "packages/application/warehouse_functional.py",
        "packages/application/warehouse_functional_lock.py",
        "packages/application/warehouse_sync_lock.py",
        "packages/application/calculation_parameters.py",
        "packages/application/warehouse_functional_economics_backfill.py",
        "packages/application/warehouse_targeted_replay.py",
        "packages/application/supplier_shipment_factual_correction.py",
    ),
    "sheet_vitrina_v1_ready_snapshot_runtime_smoke": (
        "packages/application/registry_upload_db_backed_runtime.py",
        "packages/application/registry_upload_http_entrypoint.py",
        "packages/adapters/registry_upload_http_entrypoint.py",
        "packages/application/fbs_accounting_runtime.py",
        "packages/application/web_vitrina_historical_ready_snapshot_import.py",
    ),
    "fbs_accounting_apply_smoke": (
        "apps/fbs_accounting_runtime.py",
        "packages/application/fbs_accounting_runtime.py",
        "packages/application/fbs_accounting_apply.py",
        "packages/application/fbs_snapshot_cost.py",
        "packages/application/calculation_parameters.py",
        "packages/application/registry_upload_db_backed_runtime.py",
    ),
    "fbs_snapshot_cost_sources_smoke": (
        "packages/application/fbs_snapshot_cost_sources.py",
        "packages/application/shared_sku_cost_sources.py",
        "packages/application/fbs_inventory_presentation.py",
        "packages/application/fbs_accounting_runtime.py",
        "packages/application/fbs_accounting_apply.py",
    ),
    "web_vitrina_daily_pool_smoke": (
        "packages/application/vitrina_catalog.py",
        "packages/application/vitrina_economics.py",
        "packages/application/daily_trading_pool.py",
        "packages/application/web_vitrina_management_history.py",
        "packages/application/sheet_vitrina_v1_web_vitrina.py",
        "packages/application/registry_upload_db_backed_runtime.py",
        "packages/application/registry_upload_http_entrypoint.py",
        "packages/application/fbs_accounting_runtime.py",
        "apps/web_vitrina_management_history.py",
    ),
    "sheet_vitrina_v1_supplier_shipments_http_smoke": (
        "packages/application/supplier_shipments.py",
        "packages/application/registry_upload_db_backed_runtime.py",
        "packages/application/registry_upload_http_entrypoint.py",
    ),
    "supplier_financial_documents_smoke": (
        "packages/application/supplier_financial_documents.py",
        "packages/application/registry_upload_db_backed_runtime.py",
    ),
    "supplier_invoice_correction_smoke": ("packages/application/supplier_invoice_correction_service.py",),
    "supplier_invoice_revision_smoke": (
        "packages/application/supplier_shipment_invoice_revision.py",
    ),
    "cny_ledger_smoke": (
        "packages/application/cny_ledger.py",
        "packages/application/registry_upload_db_backed_runtime.py",
    ),
    "sheet_vitrina_v1_fulfillment_services_smoke": (
        "packages/application/fulfillment_services.py",
        "packages/application/registry_upload_http_entrypoint.py",
        "packages/adapters/registry_upload_http_entrypoint.py",
    ),
    "ff_inventory_reconciliation_smoke": (
        "packages/application/ff_stock_ledger.py",
        "packages/application/ff_inventory_reconciliation.py",
        "packages/application/ff_overhead_allocation.py",
        "packages/application/ff_document_workflow.py",
        "packages/application/warehouse_business_projection.py",
        "packages/application/registry_upload_db_backed_runtime.py",
    ),
    "ff_pool_dense_fbs_smoke": (
        "packages/application/ff_pool_documents.py",
        "packages/application/ff_pool_dense_fbs.py",
        "packages/application/registry_upload_db_backed_runtime.py",
    ),
    "warehouse_historical_recovery_smoke": (
        "packages/application/warehouse_historical_recovery.py",
        "packages/application/warehouse_fbs_material_rematerialization.py",
    ),
    "finance_daily_historical_recovery_smoke": (
        "packages/application/finance_daily_historical_recovery.py",
        "packages/application/registry_upload_db_backed_runtime.py",
    ),
}

# Direct writers retain explicit checks even when a renamed old file disappears.
DIRECT_WRITERS = (
    "canonical_cost_engine_vitrina_publication",
    "sheet_vitrina_v1_proxy_v4_initialize",
    "sheet_vitrina_v1_proxy_v4_reconcile",
    "sheet_vitrina_v1_proxy_v4_transit_repair",
    "sheet_vitrina_v1_historical_cost_carry_forward",
    "web_vitrina_management_history",
    "promo_archive_publication",
    "promo_metric_eligibility_recompute",
    "spp_metric_recompute",
    "sheet_vitrina_v1_proxy_margin_3_historical_backfill",
    "supplier_shipment_publication_chain",
)


def boundary_checks():
    root = select_checks.ROOT
    for path in BOUNDARIES['web_vitrina_history_activation_smoke'][:3]:
        plan = build_plan_from_paths(pull_request=20, base=BASE, head=HEAD,
            paths=[path], file_exists=lambda _, p: (root / p).is_file())
        assert plan['commands'] == [['python3', 'apps/web_vitrina_dated_source_quality_smoke.py'],
                                    ['python3', 'apps/sheet_vitrina_v1_weighted_seller_price_smoke.py'],
                                    ['python3', 'apps/web_vitrina_history_activation_smoke.py'],
                                    ['python3', 'apps/metric_day_completeness_smoke.py'],
                                    ['python3', 'apps/metric_day_inputs_smoke.py'],
                                    ['python3', 'apps/metric_day_transfer_smoke.py']], plan
        assert plan['pip'] == ['openpyxl==3.1.5'], plan
    # Every newly pinned policy formula input must select the existing guard.
    pinned_policy = ("packages/application/historical_dated_inputs.py",
        "packages/application/operator_policy_history.py",
        "packages/application/vitrina_incident_rematerialization.py",
        "packages/application/wb_incident_policy.py")
    for path in pinned_policy:
        plan = build_plan_from_paths(pull_request=20, base=BASE, head=HEAD,
            paths=[path], file_exists=lambda _, p: (root / p).is_file())
        verify_plan(plan)
        assert "web_vitrina_history_activation" in plan["groups"], (path, plan)
        assert ["python3", "apps/web_vitrina_history_activation_smoke.py"] in plan["commands"], (path, plan)
        assert "openpyxl==3.1.5" in plan["pip"], (path, plan)
    expected = {}
    for smoke, paths in BOUNDARIES.items():
        for path in paths:
            expected.setdefault(path, set()).add(("python3", f"apps/{smoke}.py"))
    for name in DIRECT_WRITERS:
        smoke = "sheet_vitrina_v1_proxy_v4_initialize" if name == "sheet_vitrina_v1_proxy_v4_reconcile" else name
        expected.setdefault(f"apps/{name}.py", set()).add(("python3", f"apps/{smoke}_smoke.py"))
    for path in ("apps/wb_autoanswers_activation.py", "apps/wb_autoanswers_activation_test.py"):
        plan = build_plan_from_paths(pull_request=21, base=BASE, head=HEAD,
            paths=[path], file_exists=lambda _, p: (root / p).is_file())
        assert ["python3", "-m", "unittest", "apps.wb_autoanswers_activation_test"] in plan["commands"]
    for path, required in expected.items():
        assert (root / path).is_file(), path
        for command in required:
            assert (root / command[1]).is_file(), command
        plan = build_plan_from_paths(pull_request=20, base=BASE, head=HEAD,
            paths=[path], file_exists=lambda _, p: (root / p).is_file())
        verify_plan(plan)
        assert required <= {tuple(c) for c in plan["commands"]}, (path, required, plan)
        if path in BOUNDARIES["operator_ff_overhead_smoke"]:
            assert plan["commands"].count(["python3", "apps/operator_ff_overhead_smoke.py"]) == 1
            assert {"openpyxl==3.1.5", "pypdf==6.4.1", "reportlab==4.4.5"} <= set(plan["pip"]), path
        # A rename must use the old path from the diff even after it is absent
        # from candidate HEAD. Do not mistake this for coverage of later edits
        # to an arbitrary new name: that PR must update its map or sibling.
        renamed = str(Path(path).with_name("renamed_" + Path(path).name))
        renamed_smoke = renamed[:-3] + "_smoke.py"
        rename = build_plan_from_paths(pull_request=21, base=BASE, head=HEAD,
            paths=[path, renamed], file_exists=lambda _, p: p in {renamed, renamed_smoke} or (p != path and (root / p).is_file()))
        commands = {tuple(c) for c in rename["commands"]}
        assert required <= commands, (path, rename)
        assert path not in rename["commands"][0][3:], "deleted old path was compiled"

    for paths in (["docs/example.md"], ["packages/application/wb_autoanswers_runtime.py"],
                  ["docs/example.md", "packages/application/wb_autoanswers_runtime.py"]):
        plan = build_plan_from_paths(pull_request=22, base=BASE, head=HEAD,
            paths=paths, file_exists=lambda *_: True)
        commands = {tuple(c) for c in plan["commands"]}
        assert not commands.intersection(set().union(*expected.values())), plan
        if "packages/application/wb_autoanswers_runtime.py" in paths:
            assert plan["groups"] == ["autoanswers", "operator_autoanswers_settings"], plan
            assert ("python3", "apps/operator_autoanswers_settings_smoke.py") in commands, plan
            assert plan["pip"] == ["apsw==3.53.4.0", "openpyxl==3.1.5", "playwright==1.58.0"], plan
        else:
            assert len(plan["groups"]) <= 1, plan

    helper = build_plan_from_paths(pull_request=23, base=BASE, head=HEAD,
        paths=["ci/fixture_process.py"], file_exists=lambda _, p: (root / p).is_file())
    assert helper["release_kind"] == "repo_only"
    assert ["python3", "apps/warehouse_process_fixture_smoke.py"] in helper["commands"]
    process = build_plan_from_paths(pull_request=25, base=BASE, head=HEAD,
        paths=["ci/checks.json"], file_exists=lambda _, p: (root / p).is_file())
    assert process["groups"] == ["process"]
    assert process["pip"] == ["openpyxl==3.1.5"], process
    new_helper = "packages/application/example_publication_helper.py"
    sibling = new_helper[:-3] + "_smoke.py"
    plan = build_plan_from_paths(pull_request=24, base=BASE, head=HEAD,
        paths=[new_helper], file_exists=lambda _, p: p in {new_helper, sibling})
    assert plan["commands"] == [["python3", "-m", "py_compile", new_helper], ["python3", sibling]]
    print(f"boundary selection: {len(expected)} production paths and renames; unrelated/helper routes OK")


def grouped_feedback_command_checks():
    # A combined Feedback/settings diff uses the map from BEFORE both leaves.
    # These non-sibling checks must already be bound in that trusted base.
    required = (
        ("python3", "apps/sheet_vitrina_v1_feedbacks_complaints_smoke.py"),
        ("python3", "-m", "apps.wb_autoanswers_publication_test"),
    )
    mapping, _ = select_checks.load_map()
    before = deepcopy(mapping)
    before["groups"]["autoanswers"]["commands"] = [
        command for command in before["groups"]["autoanswers"]["commands"]
        if tuple(command) not in required
    ]
    before_sha = select_checks.digest(select_checks.canonical_bytes(before))
    exists = lambda _, path: (select_checks.ROOT / path).is_file()

    def plans(paths):
        current = build_plan_from_paths(pull_request=137, base=BASE,
            head=HEAD, paths=paths, file_exists=exists)
        with patch.object(select_checks, "load_map", return_value=(before, before_sha)):
            original = build_plan_from_paths(pull_request=137, base=BASE,
                head=HEAD, paths=paths, file_exists=exists)
        verify_plan(current)
        verify_plan(original)
        # Preserve every old argv and every compile operand, not just counts.
        noncompile = lambda plan: {tuple(c) for c in plan["commands"]
                                  if c[:3] != ["python3", "-m", "py_compile"]}
        compile_commands = lambda plan: [c for c in plan["commands"]
                                        if c[:3] == ["python3", "-m", "py_compile"]]
        assert noncompile(original) <= noncompile(current), (paths, current)
        assert noncompile(current) - noncompile(original) <= set(required), current
        assert compile_commands(current) == compile_commands(original), (paths, current)
        for key in ("groups", "pip", "changed_paths", "release_kind"):
            assert current[key] == original[key], (paths, key, current)
        return current, original

    for paths in (
        ["packages/application/wb_autoanswers_runtime.py"],
        ["packages/application/wb_autoanswers_runtime.py",
         "packages/application/sheet_vitrina_v1_feedbacks_complaints.py",
         "packages/adapters/registry_upload_http_entrypoint.py",
         "apps/sheet_vitrina_v1_feedbacks_complaints_smoke.py"],
    ):
        current, _ = plans(paths)
        assert "autoanswers" in current["groups"], current
        for command in required:
            assert current["commands"].count(list(command)) == 1, current

    for paths in (
        ["packages/application/cny_ledger.py", "packages/application/supplier_shipments.py",
         "packages/application/ff_pool_foundation.py"],
        ["packages/application/historical_dated_inputs.py"],
        ["packages/adapters/search_cluster_cleaner_http.py",
         "packages/adapters/finance_liquidity_http.py",
         "packages/application/sku_inventory_balance.py", "packages/application/wb_spp_tester.py"],
        ["ci/checks.json", "ci/select_checks_smoke.py"],
    ):
        current, original = plans(paths)
        assert "autoanswers" not in current["groups"], current
        assert current["commands"] == original["commands"], (paths, current)
    print("grouped feedback: retained exact checks/compile operands; unrelated plans unchanged")


def rename_diff_check():
    # Exercise the actual Git name-status parser in a disposable repository.
    with TemporaryDirectory(prefix="selector-rename-") as raw:
        root = Path(raw)
        def git(*args):
            return subprocess.check_output(["git", "-c", "user.name=Fixture", "-c",
                "user.email=fixture@example.invalid", *args], cwd=root, text=True).strip()
        git("init", "-q")
        (root / "apps").mkdir()
        original = "apps/fbs_accounting_runtime.py"
        renamed = "apps/accounting_renamed.py"
        (root / original).write_text("# fixture rename only\n", encoding="utf-8")
        git("add", original)
        git("commit", "-qm", "fixture before")
        base = git("rev-parse", "HEAD")
        git("mv", original, renamed)
        git("commit", "-qm", "fixture after")
        head = git("rev-parse", "HEAD")
        with patch.object(select_checks, "ROOT", root):
            paths = select_checks.changed_paths(base, head)
        assert paths == sorted([original, renamed]), paths


def cleaner_command_checks():
    script='apps/search_cluster_cleaner_browser_smoke.py'
    exists=lambda _,path:(select_checks.ROOT/path).is_file()
    for path in (script,'packages/adapters/search_cluster_cleaner_wb.py','packages/adapters/templates/sheet_vitrina_v1_keyword_cleaner.js',
                 'apps/search_cluster_cleaner_self_service_worker.py','apps/search_cluster_cleaner_idle_smoke.py'):
        plan=build_plan_from_paths(pull_request=72,base=BASE,head=HEAD,paths=[path],file_exists=exists)
        verify_plan(plan)
        browser=[c for c in plan['commands'] if len(c)>1 and c[1]==script]
        assert browser==[['python3',script,'--output','/tmp/wbc-cleaner-browser-ci']],plan
        assert 'playwright==1.58.0' in plan['pip']
        assert 'openpyxl==3.1.5' in plan['pip']
        assert plan['commands'].count(['python3','apps/search_cluster_cleaner_idle_smoke.py'])==1,plan
        assert not any(len(c)>1 and c[1].endswith('_browser_smoke.py') and c[1]!=script for c in plan['commands']),plan


def yesterday_refetch_group_checks():
    scripts = (
        "apps/sheet_vitrina_v1_temporal_closure_retry_smoke.py",
        "apps/sheet_vitrina_yesterday_refetch_smoke.py",
    )
    plan = build_plan_from_paths(
        pull_request=73, base=BASE, head=HEAD, paths=[scripts[1]],
        file_exists=lambda _, path: path in scripts,
    )
    verify_plan(plan)
    assert plan["groups"] == ["sheet_vitrina_cycle"], plan
    assert all(["python3", script] in plan["commands"] for script in scripts), plan



def payment_pdf_dependency_checks():
    exists = lambda _, path: (select_checks.ROOT / path).is_file()
    scripts = (
        "apps/russian_payment_orders_smoke.py",
        "apps/ff_pool_surfaces_smoke.py",
        "apps/operator_ff_overhead_smoke.py",
    )
    required = {"openpyxl==3.1.5", "pypdf==6.4.1", "reportlab==4.4.5"}
    for script in scripts:
        for path in (script, script.replace("_smoke.py", ".py")):
            plan = build_plan_from_paths(pull_request=39, base=BASE, head=HEAD,
                paths=[path], file_exists=lambda revision, candidate: candidate == path or exists(revision, candidate))
            verify_plan(plan)
            assert ["python3", script] in plan["commands"], plan
            assert required <= set(plan["pip"]), plan
    combined = build_plan_from_paths(pull_request=39, base=BASE, head=HEAD,
        paths=[*scripts, "apps/operator_acceptance_browser_smoke.py"], file_exists=exists)
    verify_plan(combined)
    assert all(combined["pip"].count(package) == 1 for package in required), combined
    install = ["python3", "-m", "playwright", "install", "--with-deps", "chromium"]
    browser = ["python3", "apps/operator_acceptance_browser_smoke.py"]
    isolated = build_plan_from_paths(pull_request=39, base=BASE, head=HEAD,
        paths=[browser[1]], file_exists=exists)
    assert isolated["commands"].index(install) < isolated["commands"].index(browser), isolated
    assert "playwright==1.58.0" in isolated["pip"], isolated


def operator_warehouse_dependency_checks():
    for script in ('apps/operator_warehouse_documents_smoke.py','apps/operator_inventory_documents_smoke.py'):
        _operator_warehouse_dependency_check(script)

def _operator_warehouse_dependency_check(script):
    exists=lambda revision,path: path==script or (select_checks.ROOT/path).is_file()
    for path in (script,script.replace('_smoke.py','.py')):
        plan=build_plan_from_paths(pull_request=137,base=BASE,head=HEAD,paths=[path],file_exists=lambda revision,candidate:candidate==path or exists(revision,candidate))
        verify_plan(plan)
        assert ['python3',script] in plan['commands'],plan
        assert 'openpyxl==3.1.5' in plan['pip'],plan


def operator_fulfillment_dependency_checks():
    script='apps/operator_fulfillment_services_browser_smoke.py'
    commands={('python3','apps/operator_fulfillment_services'+suffix+'_smoke.py') for suffix in ('','_native','_integration','_browser')}
    for path in ('packages/application/operator_fulfillment_services.py',
                 'packages/application/operator_fulfillment_services_proof.py',
                 'packages/application/operator_operations.py',
                 'apps/warehouse_functional_runner.py',script):
        plan=build_plan_from_paths(pull_request=137,base=BASE,head=HEAD,paths=[path],file_exists=lambda revision,candidate:(select_checks.ROOT/candidate).is_file())
        verify_plan(plan)
        assert commands <= {tuple(command) for command in plan['commands']},plan
        assert {'openpyxl==3.1.5','pypdf==6.4.1','reportlab==4.4.5','playwright==1.58.0'} <= set(plan['pip']),plan


def stock_monitor_dependency_checks():
    browser = "apps/stock_monitor_browser_smoke.py"
    backend = ["apps/stock_monitor_smoke.py", "apps/stock_monitor_jobs_smoke.py",
               "apps/stock_monitor_market_smoke.py", "apps/stock_monitor_http_smoke.py"]
    install = ["python3", "-m", "playwright", "install", "--with-deps", "chromium"]
    # The market smoke arrives in the dependent feature PR. Model that one
    # future file, while checking the existing independent entrypoints normally.
    exists = lambda _, path: path == "apps/stock_monitor_market_smoke.py" or (select_checks.ROOT / path).is_file()
    for script in backend:
        plan = build_plan_from_paths(pull_request=147, base=BASE, head=HEAD,
            paths=[script], file_exists=exists)
        verify_plan(plan)
        assert plan["pip"] == ["openpyxl==3.1.5"], plan
        assert install not in plan["commands"], plan
        assert plan["commands"][-1] == ["python3", script], plan
        assert plan["groups"] == [], plan
    for paths in ([browser], [browser, *backend]):
        plan = build_plan_from_paths(pull_request=147, base=BASE, head=HEAD,
            paths=paths, file_exists=exists)
        verify_plan(plan)
        assert set(plan["pip"]) == {"openpyxl==3.1.5", "playwright==1.58.0"}, plan
        assert plan["commands"].count(install) == 1, plan
        assert plan["commands"].index(install) < plan["commands"].index(["python3", browser]), plan
        selected = [command[1] for command in plan["commands"]
                    if command[:1] == ["python3"] and len(command) == 2]
        assert sorted(selected) == sorted(paths), plan
    print("stock monitor dependencies: browser install precedes checks; backend stays narrow")


def command_dependency_checks():
    journal = "apps/procedure_journal_smoke.py"
    for source in (journal, "packages/procedure_journal_writer.py"):
        plan = build_plan_from_paths(pull_request=30, base=BASE, head=HEAD,
            paths=[source], file_exists=lambda _, path: (select_checks.ROOT / path).is_file())
        verify_plan(plan)
        assert plan["commands"].count(["python3", journal]) == 1, plan
        assert set(plan["pip"]) == {"openpyxl==3.1.5", "playwright==1.58.0"}, plan
        assert not any(cmd[:3] == ["python3", "-m", "playwright"] for cmd in plan["commands"]), plan

    # Independent entrypoint expectations: browser dependencies follow commands,
    # not a filename heuristic or an unrelated changed-path group.
    future_script = "apps/finance_liquidity_browser_smoke.py"
    scripts = (
        "apps/registry_upload_http_entrypoint_users_admin_smoke.py",
        "apps/sheet_vitrina_v1_stock_report_table_browser_smoke.py",
        "apps/sheet_vitrina_v1_web_vitrina_browser_smoke.py",
        "apps/sheet_vitrina_v1_settings_sources_sessions_browser_smoke.py",
        "apps/sheet_vitrina_v1_web_vitrina_current_tail_browser_smoke.py",
        "apps/sheet_vitrina_v1_web_vitrina_user_config_browser_smoke.py",
        "apps/sku_inventory_balance_browser_smoke.py",
        "apps/fbo_notifications_ui_http_smoke.py",
        "apps/fbo_notifications_domain_integration_smoke.py",
    )
    install = ["python3", "-m", "playwright", "install", "--with-deps", "chromium"]

    def check(plan, selected):
        verify_plan(plan)
        assert plan["commands"].count(install) == 1, plan
        assert plan["pip"].count("playwright==1.58.0") == 1, plan
        assert "openpyxl==3.1.5" in plan["pip"], plan
        for script in selected:
            command = ["python3", script]
            assert plan["commands"].count(command) == 1, plan
            assert plan["commands"].index(install) < plan["commands"].index(command), plan

    for script in scripts:
        assert (select_checks.ROOT / script).is_file(), script
        direct = build_plan_from_paths(pull_request=30, base=BASE, head=HEAD,
            paths=[script], file_exists=lambda _, p: (select_checks.ROOT / p).is_file())
        check(direct, [script])
        sibling_source = script.removesuffix("_smoke.py") + ".py"
        sibling = build_plan_from_paths(pull_request=31, base=BASE, head=HEAD,
            paths=[sibling_source], file_exists=lambda _, p: p in {sibling_source, script})
        check(sibling, [script])

    # Card-rating history launches Chromium even though its name is not a
    # browser suffix. Both direct selection and the narrow API group need it.
    history_script = "apps/sheet_vitrina_v1_card_rating_history_smoke.py"
    for path in (history_script, "packages/adapters/card_rating.py"):
        rating = build_plan_from_paths(pull_request=36, base=BASE, head=HEAD,
            paths=[path], file_exists=lambda _, p: (select_checks.ROOT / p).is_file())
        check(rating, [history_script])
        selected = {tuple(command) for command in rating["commands"]
                    if len(command) > 1 and command[1].endswith("_smoke.py")}
        assert selected == {
            ("python3", "apps/rating_star_history_projection_smoke.py"),
            ("python3", "apps/rating_star_history_apply_smoke.py"),
            ("python3", "apps/sheet_vitrina_v1_card_rating_smoke.py"),
            ("python3", history_script),
        }, rating
        assert rating["groups"] == ["card_rating"], rating
    print("card-rating history dependencies: direct/group install before browser, narrow checks OK")

    # The dependency prerequisite precedes this future candidate file, so model
    # only that absent script while retaining existence checks above.
    direct = build_plan_from_paths(pull_request=30, base=BASE, head=HEAD,
        paths=[future_script], file_exists=lambda _, p: p == future_script or (select_checks.ROOT / p).is_file())
    check(direct, [future_script])
    future_source = future_script.removesuffix("_smoke.py") + ".py"
    sibling = build_plan_from_paths(pull_request=31, base=BASE, head=HEAD,
        paths=[future_source], file_exists=lambda _, p: p in {future_source, future_script})
    check(sibling, [future_script])

    # The shared receipt component also launches Chromium without the browser
    # suffix. Its dependency must be trusted before the new smoke is added.
    component_script = "apps/operator_acceptance_component_smoke.py"
    component_source = component_script.removesuffix("_smoke.py") + ".py"
    for path in (component_script, component_source):
        component = build_plan_from_paths(pull_request=40, base=BASE, head=HEAD,
            paths=[path], file_exists=lambda _, p: p in {component_script, component_source})
        check(component, [component_script])
        assert component["groups"] == [], component

    # Only the browser checks selected by the warehouse group need Chromium.
    http = build_plan_from_paths(pull_request=35, base=BASE, head=HEAD,
        paths=["apps/warehouse_recovery_policy_http_smoke.py"], file_exists=lambda _, p: (select_checks.ROOT / p).is_file())
    assert "playwright==1.58.0" in http["pip"] and install not in http["commands"], http
    warehouse = ("apps/warehouse_render_speed_smoke.py", "apps/warehouse_update_lazy_recovery_browser_smoke.py")
    for path in (*warehouse, "packages/application/warehouse_recovery_policy.py"):
        plan = build_plan_from_paths(pull_request=35, base=BASE, head=HEAD,
            paths=[path], file_exists=lambda _, p: (select_checks.ROOT / p).is_file())
        check(plan, warehouse if path not in warehouse else [path])

    combined = build_plan_from_paths(pull_request=32, base=BASE, head=HEAD,
        paths=[future_script, *scripts, "packages/adapters/templates/sheet_vitrina_v1_web_vitrina.html"],
        file_exists=lambda _, p: p == future_script or (select_checks.ROOT / p).is_file())
    check(combined, [future_script, *scripts])
    assert combined["commands"][0][:3] == ["python3", "-m", "py_compile"]

    # A group can select a browser command even when no browser file changed.
    mapping, mapping_sha = select_checks.load_map()
    mapping["groups"]["fixture_browser_boundary"] = {
        "patterns": ["packages/application/fixture_boundary.py"],
        "commands": [["python3", future_script]],
    }
    with patch.object(select_checks, "load_map", return_value=(mapping, mapping_sha)):
        grouped = build_plan_from_paths(pull_request=33, base=BASE, head=HEAD,
            paths=["packages/application/fixture_boundary.py"], file_exists=lambda *_: True)
    check(grouped, [future_script])

    auth_consumers = (
        "apps/finance_liquidity_auth_smoke.py",
        "apps/finance_liquidity_http_smoke.py",
        "apps/finance_liquidity_browser_smoke.py",
        "apps/finance_liquidity_integration_smoke.py",
    )
    for script in auth_consumers[:2]:
        direct = build_plan_from_paths(
            pull_request=37,
            base=BASE,
            head=HEAD,
            paths=[script],
            file_exists=lambda _, candidate: (select_checks.ROOT / candidate).is_file(),
        )
        verify_plan(direct)
        assert direct["groups"] == ["finance_liquidity"], direct
        assert direct["pip"] == [
            "apsw==3.53.4.0",
            "openpyxl==3.1.5",
            "playwright==1.58.0",
        ], direct
        assert direct["commands"].count(["python3", script]) == 1, direct

    finance_only = build_plan_from_paths(
        pull_request=38,
        base=BASE,
        head=HEAD,
        paths=list(auth_consumers),
        file_exists=lambda _, candidate: (select_checks.ROOT / candidate).is_file(),
    )
    verify_plan(finance_only)
    assert finance_only["groups"] == ["finance_liquidity"], finance_only
    assert finance_only["pip"].count("apsw==3.53.4.0") == 1, finance_only
    for script in auth_consumers:
        assert finance_only["commands"].count(["python3", script]) == 1, finance_only

    unrelated_browser = build_plan_from_paths(
        pull_request=39,
        base=BASE,
        head=HEAD,
        paths=[scripts[0]],
        file_exists=lambda _, candidate: (select_checks.ROOT / candidate).is_file(),
    )
    verify_plan(unrelated_browser)
    assert "playwright==1.58.0" in unrelated_browser["pip"], unrelated_browser
    assert "apsw==3.53.4.0" not in unrelated_browser["pip"], unrelated_browser

    for paths, file_exists in (
        (["apps/sheet_vitrina_v1_reports_ready_snapshot_browser_smoke.py"], lambda *_: True),
        (["ci/checks.json", "ci/select_checks.py", "ci/select_checks_smoke.py"], lambda *_: True),
        ([scripts[1]], lambda *_: False),
    ):
        non_browser = build_plan_from_paths(pull_request=34, base=BASE, head=HEAD,
            paths=paths, file_exists=file_exists)
        verify_plan(non_browser)
        assert install not in non_browser["commands"], non_browser
        assert "playwright==1.58.0" not in non_browser["pip"], non_browser
    # The native Balance source now selects its combined native/HTTP/Chromium
    # recovery boundary; direct selection must install the same pinned browser.
    for paths in (["packages/application/sku_inventory_balance.py"],
                  ["apps/operator_balance_job_recovery_smoke.py"]):
        balance = build_plan_from_paths(pull_request=34, base=BASE, head=HEAD,
            paths=paths, file_exists=lambda *_: True)
        verify_plan(balance)
        assert ["python3", "apps/operator_balance_job_recovery_smoke.py"] in balance["commands"], balance
        assert install in balance["commands"], balance
        assert {"apsw==3.53.4.0", "openpyxl==3.1.5", "playwright==1.58.0"} <= set(balance["pip"]), balance
    # These operator leaves arrive after this trusted prerequisite. Direct new
    # smoke selection must install its own imports, even without a broad group.
    next_backend = ['apps/operator_supplier_release_scope_smoke.py', 'apps/operator_nomenclature_smoke.py', 'apps/operator_nomenclature_journal_smoke.py', 'apps/operator_compat_uploads_smoke.py', 'apps/operator_supplier_shipments_smoke.py', 'apps/operator_supplier_shipments_http_smoke.py', 'apps/operator_supplier_factual_dates_smoke.py', 'apps/fbs_accounting_historical_revision_smoke.py', 'apps/fbs_accounting_historical_revision_writer_smoke.py', 'apps/fbs_accounting_historical_cohort_smoke.py', 'apps/fbs_accounting_historical_stages_smoke.py', 'apps/fbs_accounting_historical_publication_smoke.py', 'apps/fbs_accounting_historical_history_smoke.py', 'apps/business_data_formula_resume_smoke.py', 'apps/operator_supplier_processing_smoke.py', 'apps/operator_supplier_processing_cohort_smoke.py', 'apps/operator_supplier_journal_http_smoke.py', 'apps/operator_policy_smoke.py', 'apps/operator_policy_http_smoke.py', 'apps/operator_policy_history_smoke.py', 'apps/operator_external_operations_smoke.py', 'apps/operator_policy_journal_smoke.py', 'apps/operator_supplier_financial_journal_smoke.py', 'apps/operator_supplier_financial_http_smoke.py', 'apps/operator_supplier_financial_native_smoke.py', 'apps/operator_supplier_financial_processing_smoke.py', 'apps/operator_cny_documents_smoke.py', 'apps/operator_cny_documents_processing_smoke.py', 'apps/operator_cny_documents_http_smoke.py', 'apps/operator_cny_journal_smoke.py']
    next_browsers = ['apps/operator_nomenclature_browser_smoke.py', 'apps/operator_supplier_shipments_browser_smoke.py', 'apps/operator_supplier_factual_dates_browser_smoke.py', 'apps/operator_policy_browser_smoke.py', 'apps/operator_external_operations_browser_smoke.py', 'apps/operator_external_forms_browser_smoke.py', 'apps/operator_supplier_financial_browser_smoke.py', 'apps/operator_cny_documents_browser_smoke.py']
    next_backend += ['apps/operator_facility_mappings_smoke.py', 'apps/operator_facility_mappings_http_smoke.py', 'apps/operator_supplier_contracts_smoke.py', 'apps/operator_supplier_contracts_http_smoke.py', 'apps/operator_trade_documents_smoke.py', 'apps/operator_trade_documents_http_smoke.py', 'apps/operator_trade_journal_smoke.py']
    next_browsers += ['apps/operator_json_business_settings_smoke.py', 'apps/operator_facility_mappings_browser_smoke.py', 'apps/operator_autoanswers_settings_smoke.py', 'apps/operator_supplier_contracts_browser_smoke.py', 'apps/operator_trade_documents_browser_smoke.py', 'apps/operator_feedback_forms_browser_smoke.py', 'apps/operator_business_settings_smoke.py', 'apps/operator_cleaner_operations_smoke.py']
    next_backend += ['apps/operator_settings_facilities_smoke.py', 'apps/operator_settings_facilities_http_smoke.py']
    next_browsers += ['apps/operator_settings_facilities_browser_smoke.py']
    next_backend += ['apps/operator_facility_journal_cycle_smoke.py', 'apps/operator_manual_ff_stock_smoke.py', 'apps/operator_manual_ff_stock_http_smoke.py']
    next_browsers += ['apps/operator_feedback_schedules_smoke.py', 'apps/operator_balance_job_recovery_smoke.py', 'apps/operator_spp_job_recovery_smoke.py', 'apps/operator_manual_ff_stock_browser_smoke.py']
    complaints_browser = build_plan_from_paths(pull_request=41, base=BASE, head=HEAD, paths=['apps/operator_complaint_runs_browser_smoke.py'], file_exists=lambda _, p: p == 'apps/operator_complaint_runs_browser_smoke.py')
    verify_plan(complaints_browser)
    assert 'playwright==1.58.0' in complaints_browser['pip'], complaints_browser
    assert 'openpyxl==3.1.5' in complaints_browser['pip'], complaints_browser
    for script in ('apps/operator_complaint_runs_http_smoke.py', 'apps/historical_dated_inputs_smoke.py', 'apps/operator_supplier_release_scope_smoke.py'):
        scoped = build_plan_from_paths(pull_request=41, base=BASE, head=HEAD, paths=[script], file_exists=lambda _, p: p == script)
        verify_plan(scoped)
        required = {'openpyxl==3.1.5'} if script == 'apps/operator_complaint_runs_http_smoke.py' else {'openpyxl==3.1.5', 'pypdf==6.4.1'}
        assert required <= set(scoped['pip']), scoped
    for script in ('apps/operator_complaint_runs_smoke.py', 'apps/operator_complaint_runs_http_smoke.py', 'apps/historical_dated_inputs_smoke.py'):
        minimal = build_plan_from_paths(pull_request=41, base=BASE, head=HEAD, paths=[script], file_exists=lambda _, p: p == script)
        verify_plan(minimal)
        assert minimal['commands'].count(['python3', script]) == 1, minimal
    for script in ('apps/fbs_historical_fbo_action_smoke.py','apps/fbs_historical_fbo_publication_smoke.py',
                   'apps/fbs_historical_fbo_ready_smoke.py','apps/sheet_vitrina_v1_fulfillment_services_smoke.py'):
        fbo_documents=build_plan_from_paths(pull_request=1544,base=BASE,head=HEAD,
            paths=[script],file_exists=lambda _,p:p==script)
        verify_plan(fbo_documents)
        assert {'openpyxl==3.1.5','pypdf==6.4.1','reportlab==4.4.5'} <= set(fbo_documents['pip']),fbo_documents
        assert fbo_documents['commands'].count(['python3',script])==1,fbo_documents
        assert 'playwright==1.58.0' not in fbo_documents['pip'],fbo_documents
    supplier_cycle = build_plan_from_paths(pull_request=41, base=BASE, head=HEAD, paths=['apps/operator_supplier_history_cycle_smoke.py'], file_exists=lambda _, p: p == 'apps/operator_supplier_history_cycle_smoke.py')
    verify_plan(supplier_cycle)
    assert {'openpyxl==3.1.5', 'pypdf==6.4.1'} <= set(supplier_cycle['pip']), supplier_cycle
    assert ['python3', 'apps/operator_supplier_history_cycle_smoke.py'] in supplier_cycle['commands'], supplier_cycle
    for script in next_backend + next_browsers:
        narrow = build_plan_from_paths(pull_request=41, base=BASE, head=HEAD,
            paths=[script], file_exists=lambda _, p: p == script)
        verify_plan(narrow)
        assert narrow['commands'].count(['python3', script]) == 1, narrow
        assert 'openpyxl==3.1.5' in narrow['pip'], narrow
        if script in {'apps/operator_feedback_schedules_smoke.py', 'apps/operator_autoanswers_settings_smoke.py', 'apps/operator_json_business_settings_smoke.py', 'apps/operator_spp_job_recovery_smoke.py', 'apps/operator_balance_job_recovery_smoke.py'}:
            assert 'apsw==3.53.4.0' in narrow['pip'], narrow
        if script in next_browsers:
            check(narrow, [script])
        else:
            assert install not in narrow['commands'], narrow
            assert 'playwright==1.58.0' not in narrow['pip'], narrow
    print('next operator leaves: narrow backend/browser prerequisite selection OK')

    for history_script in ('apps/operator_supplier_history_sources_smoke.py', 'apps/operator_supplier_history_smoke.py', 'apps/operator_supplier_history_ready_codec_smoke.py'):
        history = build_plan_from_paths(pull_request=43, base=BASE, head=HEAD,
            paths=[history_script], file_exists=lambda _, p: p == history_script)
        verify_plan(history)
        assert history['pip'] == ['openpyxl==3.1.5', 'pypdf==6.4.1'], history
        assert install not in history['commands'], history
        assert history['commands'].count(['python3', history_script]) == 1, history

    cash_script = 'apps/operator_cash_operations_smoke.py'
    cash = build_plan_from_paths(pull_request=42, base=BASE, head=HEAD,
        paths=[cash_script], file_exists=lambda _, p: p == cash_script)
    check(cash, [cash_script])
    assert 'apsw==3.53.4.0' in cash['pip'], cash

    print("command dependencies: direct/sibling/group/mixed browser routes and backend isolation OK")


def fbs_overhead_presentation_dependency_checks():
    script = "apps/fbs_overhead_presentation_smoke.py"
    owner = "packages/application/fbs_overhead_presentation.py"
    sibling = script.removesuffix("_smoke.py") + ".py"
    for path in (script, owner, sibling):
        plan = build_plan_from_paths(pull_request=1568, base=BASE, head=HEAD,
            paths=[path], file_exists=lambda _, p: p in {script, owner, sibling})
        verify_plan(plan)
        expected = ["openpyxl==3.1.5"]
        if path == owner:
            expected.extend(["pypdf==6.4.1", "reportlab==4.4.5"])
            assert plan["commands"].count(["python3", "apps/ff_pool_overhead_apply_smoke.py"]) == 1, plan
        assert plan["pip"] == expected, plan
        assert plan["commands"].count(["python3", script]) == 1, plan

    # This PR is selected by its trusted base map. The CI contract delta
    # itself selects the already trusted process group's openpyxl prerequisite.
    trusted, mapping_sha = select_checks.load_map()
    trusted = deepcopy(trusted)
    del trusted["command_dependencies"]["fbs_overhead_presentation_imports"]
    del trusted["groups"]["fbs_overhead_presentation"]
    del trusted["groups"]["ff_pool_overhead_apply"]
    with patch.object(select_checks, "load_map", return_value=(trusted, mapping_sha)):
        plan = build_plan_from_paths(pull_request=1568, base=BASE, head=HEAD,
            paths=[owner, script, "ci/checks.json", "ci/select_checks_smoke.py"],
            file_exists=lambda _, p: (select_checks.ROOT / p).is_file())
    verify_plan(plan)
    assert plan["pip"] == ["openpyxl==3.1.5"], plan
    assert "process" in plan["groups"], plan
    assert plan["commands"].count(["python3", script]) == 1, plan
    print("FBS overhead presentation: direct/owner/sibling and trusted-base transition prerequisites OK")


def fbs_repair_dependency_checks():
    script = "apps/fbs_temporary_allocation_repair_smoke.py"
    sibling_source = script.removesuffix("_smoke.py") + ".py"
    # Dependency closure must follow both direct and automatic sibling checks.
    for path in (script, sibling_source):
        plan = build_plan_from_paths(pull_request=1547, base=BASE, head=HEAD,
            paths=[path], file_exists=lambda _, p: p in {script, sibling_source})
        verify_plan(plan)
        assert plan["pip"] == ["openpyxl==3.1.5"], plan
        assert plan["commands"] == [
            ["python3", "-m", "py_compile", path], ["python3", script]], plan
    actual = build_plan_from_paths(pull_request=1547, base=BASE, head=HEAD,
        paths=["packages/application/fbs_temporary_allocation_repair.py", script],
        file_exists=lambda _, p: (select_checks.ROOT / p).is_file())
    verify_plan(actual)
    assert actual["pip"] == ["openpyxl==3.1.5"], actual
    assert actual["commands"].count(["python3", script]) == 1, actual
    print("FBS repair dependencies: direct/sibling/actual diff keep exact openpyxl prerequisite OK")


def fbs_forward_recovery_dependency_checks():
    script = "apps/ff_pool_fbs_forward_recovery_smoke.py"
    for path in ("packages/application/ff_pool_fbs_forward_recovery.py",
                 "apps/ff_pool_fbs_forward_recovery.py", script):
        plan = build_plan_from_paths(pull_request=1633, base=BASE, head=HEAD,
            paths=[path], file_exists=lambda _, p: (select_checks.ROOT / p).is_file())
        verify_plan(plan)
        assert plan["commands"].count(["python3", script]) == 1, plan
        assert plan["pip"] == ["openpyxl==3.1.5"], plan


def ads_dependency_checks():
    scripts = ["apps/ads_partial_adapter_smoke.py", "apps/ads_partial_publication_smoke.py"]
    for paths, expected in (
        ([scripts[0]], [scripts[0]]),
        ([scripts[1]], [scripts[1]]),
        (["apps/ads_partial_publication.py"], [scripts[1]]),
        (["apps/ads_partial_publication.py", scripts[0]], scripts),
    ):
        plan = build_plan_from_paths(pull_request=36, base=BASE, head=HEAD,
            paths=paths, file_exists=lambda _, p: (select_checks.ROOT / p).is_file())
        verify_plan(plan)
        assert plan["pip"] == ["openpyxl==3.1.5"], plan
        for script in expected:
            assert plan["commands"].count(["python3", script]) == 1, plan
        assert plan["commands"][0][:3] == ["python3", "-m", "py_compile"], plan
        assert len(plan["commands"]) == 1 + len(expected), plan
    print("Ads dependencies: direct/sibling/mixed smokes keep exact openpyxl prerequisite OK")


def buyout_percent_dependency_checks():
    smoke = "apps/sheet_vitrina_v1_buyout_percent_smoke.py"
    source = "packages/application/sheet_vitrina_v1_buyout_percent.py"
    for path in (smoke, source):
        plan = build_plan_from_paths(
            pull_request=40,
            base=BASE,
            head=HEAD,
            paths=[path],
            file_exists=lambda _, candidate: (select_checks.ROOT / candidate).is_file(),
        )
        verify_plan(plan)
        expected_groups = ["buyout_percent"]
        if path == source:
            expected_groups.extend(["day_closure_integration", "day_metric_sources", "web_vitrina_history_activation"])
            for script in ("day_bundle_cycle", "day_sources", "day_source_reader", "day_publication_inputs"):
                assert plan["commands"].count(["python3", f"apps/{script}_smoke.py"]) == 1, plan
        assert plan["groups"] == expected_groups, plan
        assert plan["pip"] == ["openpyxl==3.1.5"], plan
        assert plan["commands"].count(["python3", smoke]) == 1, plan
        assert plan["commands"][0][:3] == ["python3", "-m", "py_compile"], plan
    print("Buyout dependencies: direct smoke and production source select exact openpyxl prerequisite OK")


def exists(_head: str, path: str) -> bool:
    return path in {
        "docs/example.md",
        "packages/application/finance_value.py",
        "packages/application/finance_value_smoke.py",
        "packages/application/web_vitrina_value.py",
        "packages/application/warehouse_value.py",
        "apps/example.py",
        "apps/example_smoke.py",
        "unknown.bin",
    }


def deploy_barrier_checks() -> None:
    owner = "packages/application/business_data_deploy_protection.py"
    barrier = "apps/hosted_runtime_deploy_barrier_smoke.py"
    protection = "apps/hosted_runtime_deploy_barrier_protection_smoke.py"
    transfer = "apps/wb_buyer_held_transfer_smoke.py"
    formula = "packages/application/business_data_formula_resume.py"
    profile = "packages/application/business_data_schedule_profile.py"
    # The barrier already runs the protection suite. A mixed production diff
    # must not add a second invocation of those same tests.
    wrapper = (select_checks.ROOT / barrier).read_text(encoding="utf-8")
    assert "from apps.hosted_runtime_deploy_barrier_protection_smoke import main as protection_smoke" in wrapper
    assert "    protection_smoke()" in wrapper
    for paths in ([barrier], [protection], [owner], [owner, "apps/hosted_runtime_deploy_barrier.py"],
                  [owner, profile], [owner, formula], [formula], [owner, protection]):
        plan = build_plan_from_paths(
            pull_request=1, base=BASE, head=HEAD, paths=paths,
            file_exists=lambda _, path: (select_checks.ROOT / path).is_file(),
        )
        verify_plan(plan)
        assert "openpyxl==3.1.5" in plan["pip"], (paths, plan)
        assert plan["commands"].count(["python3", barrier]) == 1, (paths, plan)
        # Explicitly changed smoke scripts still receive their direct invocation.
        assert plan["commands"].count(["python3", protection]) == int(protection in paths), (paths, plan)
        assert plan["commands"].count(["python3", transfer]) == int(owner in paths), (paths, plan)
        if owner in paths:
            assert "playwright==1.58.0" in plan["pip"], (paths, plan)
        if paths == [barrier] or paths == [protection]:
            assert plan["pip"] == ["openpyxl==3.1.5"], (paths, plan)


def root_ignore_checks() -> None:
    def select(paths):
        return build_plan_from_paths(pull_request=1, base=BASE, head=HEAD,
                                     paths=paths, file_exists=lambda _, path: path in paths)

    ignore = select([".gitignore"])
    verify_plan(ignore)
    assert ignore["release_kind"] == "repo_only" and not ignore["commands"]
    module = "apps/example.py"
    before = select([module])
    mixed = select([".gitignore", module])
    assert mixed["release_kind"] == "live_runtime" and mixed["commands"] == before["commands"]
    for other in (".gitignore.local", "apps/.gitignore", ".env", "apps/.env", "apps/no_extension"):
        try:
            select([other])
        except PlanError:
            continue
        raise AssertionError(other)


def documentation_only_checks() -> None:
    boundaries = {
        "docs/runbooks/sheet_vitrina_v1_closed_backlog.md": "packages/application/sheet_vitrina_v1_closed_backlog.py",
        "docs/modules/60_MODULE__FINANCE_LIQUIDITY.md": "packages/contracts/finance_liquidity.py",
        "docs/runbooks/finance_liquidity_cash_dormant_release.md": "packages/contracts/finance_liquidity.py",
        "docs/runbooks/heavy_derived_intents.md": "packages/application/supplier_preparation_intents.py",
        "docs/runbooks/owned_history_worker.md": "packages/application/owned_history_worker.py",
        "docs/runbooks/business_data_formula_resume.md": "packages/application/business_data_formula_resume.py",
        "docs/runbooks/business_data_cycle_deploy_protection.md": "packages/application/business_data_formula_resume.py",
    }

    def select(paths):
        plan = build_plan_from_paths(pull_request=161, base=BASE, head=HEAD,
            paths=paths, file_exists=lambda _, path: (select_checks.ROOT / path).is_file())
        verify_plan(plan)
        return plan

    for docs in [[path] for path in boundaries] + [list(boundaries)]:
        plan = select(docs)
        assert plan["release_kind"] == "repo_only", plan
        assert plan["groups"] == plan["commands"] == plan["pip"] == [], plan
    for doc, source in boundaries.items():
        code = select([source])
        mixed = select([doc, source])
        assert code["commands"], (source, code)
        for field in ("release_kind", "groups", "commands", "pip"):
            assert mixed[field] == code[field], (doc, source, field, code, mixed)
    print("Documentation: 7 guides select no runtime checks; mixed source coverage unchanged")


def finance_liquidity_checks() -> None:
    own_smokes = [
        ["python3", "apps/finance_liquidity_contract_smoke.py"],
        ["python3", "apps/finance_liquidity_auth_smoke.py"],
        ["python3", "apps/finance_liquidity_cash_smoke.py"],
        ["python3", "apps/finance_liquidity_test_retirement_smoke.py"],
        ["python3", "apps/finance_liquidity_http_smoke.py"],
        ["python3", "apps/finance_liquidity_browser_smoke.py"],
        ["python3", "apps/finance_liquidity_integration_smoke.py"],
    ]
    legacy_smoke = ["python3", "apps/wb_finance_weekly_smoke.py"]
    isolated_paths = (
        "apps/finance_liquidity_contract_smoke.py",
        "apps/finance_liquidity_auth_smoke.py",
        "apps/finance_liquidity_cash_smoke.py",
        "apps/finance_liquidity_test_retirement_smoke.py",
        "apps/finance_liquidity_http_smoke.py",
        "apps/finance_liquidity_browser_smoke.py",
        "apps/finance_liquidity_integration_smoke.py",
        "packages/contracts/finance_liquidity.py",
        "packages/domain/finance_liquidity/money.py",
        "packages/application/finance_liquidity.py",
        "packages/adapters/finance_liquidity.py",
        "artifacts/finance_liquidity_cash/dormant/systemd/wb-core-finance-liquidity.service",
        "artifacts/finance_liquidity_cash/dormant/nginx/finance-liquidity.routes.candidate.md",
    )
    for path in isolated_paths:
        plan = build_plan_from_paths(
            pull_request=2, base=BASE, head=HEAD, paths=[path],
            file_exists=lambda _, candidate: candidate == path,
        )
        verify_plan(plan)
        assert plan["groups"] == ["finance_liquidity"], (path, plan)
        assert plan["release_kind"] == "live_runtime"
        assert plan["pip"] == [
            "apsw==3.53.4.0",
            "openpyxl==3.1.5",
            "playwright==1.58.0",
        ], (path, plan)
        smokes = [command for command in plan["commands"] if command[1] != "-m"]
        assert sorted(smokes) == sorted(own_smokes), (path, plan)

    liquidity_path = "packages/domain/finance_liquidity/money.py"
    legacy_path = "packages/application/finance_value.py"
    for legacy_exists in (True, False):
        # Both an ordinary mixed diff and a rename from the legacy namespace
        # must retain WB coverage; exclusions apply per path, not per plan.
        plan = build_plan_from_paths(
            pull_request=2, base=BASE, head=HEAD,
            paths=[legacy_path, liquidity_path],
            file_exists=lambda _, path: path == liquidity_path or (
                legacy_exists and path == legacy_path
            ),
        )
        verify_plan(plan)
        assert plan["groups"] == ["finance", "finance_liquidity"], plan
        for smoke in own_smokes:
            assert plan["commands"].count(smoke) == 1, plan
        assert plan["commands"].count(legacy_smoke) == 1, plan


def bounded_environment_checks() -> None:
    path = select_checks.FINANCE_PILOT_ENV_PATH
    active = next(
        payload
        for payload in select_checks.FINANCE_PILOT_ENV_PAYLOADS
        if b"FINANCE_LIQUIDITY_ENABLED=1\n" in payload
    )
    revoked = next(
        payload
        for payload in select_checks.FINANCE_PILOT_ENV_PAYLOADS
        if b"FINANCE_LIQUIDITY_ENABLED=0\n" in payload
    )
    for payload in (active, revoked):
        plan = build_plan_from_paths(
            pull_request=12,
            base=BASE,
            head=HEAD,
            paths=[path],
            file_exists=lambda _, candidate: candidate == path,
            bounded_file_reader=lambda _, candidate: (
                "100644",
                payload if candidate == path else b"",
            ),
        )
        verify_plan(plan)
        assert plan["changed_paths"] == [path], plan
        assert plan["groups"] == ["finance_liquidity"], plan
        assert plan["release_kind"] == "live_runtime", plan

    rejected = (
        active + b"WB_CORE_WEB_AUTH_SESSION_SECRET=secret\n",
        active + b"UNKNOWN=value\n",
        active.replace(b"FINANCE_LIQUIDITY_ENABLED=1\n", b"FINANCE_LIQUIDITY_ENABLED=1\nFINANCE_LIQUIDITY_ENABLED=1\n"),
        active.replace(b"FINANCE_LIQUIDITY_WRITE_ENABLED=1", b"FINANCE_LIQUIDITY_WRITE_ENABLED=0"),
        active.replace(b"https://api.selleros.pro", b"https://example.invalid"),
        active.replace(b"https://api.selleros.pro", b"${PUBLIC_ORIGIN}"),
        active.replace(b"finance-liquidity-pilot-access.json", b"other.json"),
        active.replace(b"finance-liquidity-pilot-access.json", b"finance-liquidity-pilot-access.json\nMULTILINE=value"),
        active + b"X" * 4096,
        b"\xff\xfe",
    )
    for payload in rejected:
        try:
            build_plan_from_paths(
                pull_request=12,
                base=BASE,
                head=HEAD,
                paths=[path],
                file_exists=lambda _, candidate: candidate == path,
                bounded_file_reader=lambda *_: ("100644", payload),
            )
        except PlanError:
            pass
        else:
            raise AssertionError(f"unsafe pilot environment accepted: {payload!r}")

    for candidate in ("artifacts/example.env", "artifacts/finance_liquidity_cash/pilot/other.env"):
        try:
            build_plan_from_paths(
                pull_request=12,
                base=BASE,
                head=HEAD,
                paths=[candidate],
                file_exists=lambda _, path: path == candidate,
                bounded_file_reader=lambda *_: ("100644", active),
            )
        except PlanError:
            pass
        else:
            raise AssertionError(f"unclassified environment path accepted: {candidate}")

    try:
        build_plan_from_paths(
            pull_request=12,
            base=BASE,
            head=HEAD,
            paths=[path],
            file_exists=lambda _, candidate: candidate == path,
        )
    except PlanError as exc:
        assert "file reader" in str(exc), exc
    else:
        raise AssertionError("pilot environment accepted without trusted reader")

    for mode in ("100755", "120000", "160000"):
        try:
            build_plan_from_paths(
                pull_request=12,
                base=BASE,
                head=HEAD,
                paths=[path],
                file_exists=lambda _, candidate: candidate == path,
                bounded_file_reader=lambda *_: (mode, active),
            )
        except PlanError as exc:
            assert "mode" in str(exc), exc
        else:
            raise AssertionError(f"unsafe pilot environment mode accepted: {mode}")

    deleted = build_plan_from_paths(
        pull_request=12,
        base=BASE,
        head=HEAD,
        paths=[path],
        file_exists=lambda *_: False,
        bounded_file_reader=lambda *_: (_ for _ in ()).throw(
            AssertionError("deleted file was read")
        ),
    )
    verify_plan(deleted)
    assert deleted["changed_paths"] == [path], deleted
    assert deleted["groups"] == ["finance_liquidity"], deleted
    assert deleted["release_kind"] == "live_runtime", deleted

    renamed_into_contract = build_plan_from_paths(
        pull_request=12,
        base=BASE,
        head=HEAD,
        paths=["artifacts/legacy-pilot.env", path],
        file_exists=lambda _, candidate: candidate == path,
        bounded_file_reader=lambda _, candidate: (
            "100644",
            active if candidate == path else b"",
        ),
    )
    verify_plan(renamed_into_contract)
    assert renamed_into_contract["changed_paths"] == sorted(
        ["artifacts/legacy-pilot.env", path]
    ), renamed_into_contract

    for failure in (OSError("read failed"), subprocess.CalledProcessError(1, ["git", "show"])):
        def fail_reader(*_: object, error: Exception = failure) -> tuple[str, bytes]:
            raise error

        try:
            build_plan_from_paths(
                pull_request=12,
                base=BASE,
                head=HEAD,
                paths=[path],
                file_exists=lambda _, candidate: candidate == path,
                bounded_file_reader=fail_reader,
            )
        except PlanError as exc:
            assert "cannot read" in str(exc), exc
        else:
            raise AssertionError("bounded reader failure did not fail closed")


def autoanswers_mjs_checks() -> None:
    for relative in ("frozen_bundle/tools/route_guard.mjs", "tests/review_alignment.test.mjs"):
        plan = build_plan_from_paths(
            pull_request=115, base=BASE, head=HEAD,
            paths=[f"packages/node/wb_autoanswers_v1_4_2/make_mvp/{relative}"],
            file_exists=lambda *_: True,
        )
        verify_plan(plan)
        assert "autoanswers" in plan["groups"], plan
        assert ["python3", "apps/wb_autoanswers_store_rollback_smoke.py"] in plan["commands"], plan
        assert plan["release_kind"] == "live_runtime", plan
    for path in (
        "packages/node/other/tool.mjs",
        "packages/node/wb_autoanswers_v1_4_2/tool.mjs",
        "packages/node/wb_autoanswers_v1_4_2/make_mvp_other/tool.mjs",
        "packages/node/wb_autoanswers_v1_4_2/make_mvp/../tool.mjs",
        "packages/node/wb_autoanswers_v1_4_2/make_mvp/tool.bin",
    ):
        try:
            build_plan_from_paths(
                pull_request=115, base=BASE, head=HEAD, paths=[path],
                file_exists=lambda *_: True,
            )
        except PlanError:
            pass
        else:
            raise AssertionError(f"unclassified path accepted: {path}")


def ordering_and_notifications_checks() -> None:
    # Ordering must not drop commands or put a browser before its installer.
    mapping = {"schema": "wb-core.check-map/v1", "groups": {"sample": {
        "patterns": ["apps/*.py"], "pip": [], "commands": [
            ["python3", "slow.py"], ["python3", "apps/changed_smoke.py"],
            ["python3", "apps/production_apply_launcher_smoke.py"]]}},
        "command_dependencies": {"browser": {"scripts": ["apps/changed_smoke.py"],
            "commands": [["python3", "-m", "playwright", "install", "chromium"]], "pip": []}}}
    with patch.object(select_checks, "load_map", return_value=(mapping, "fixture")):
        plan = build_plan_from_paths(pull_request=1, base=BASE, head=HEAD,
            paths=["apps/changed_smoke.py"], file_exists=lambda sha, path: True)
    assert plan["commands"] == [
        ["python3", "-m", "py_compile", "apps/changed_smoke.py"],
        ["python3", "apps/production_apply_launcher_smoke.py"],
        ["python3", "-m", "playwright", "install", "chromium"],
        ["python3", "apps/changed_smoke.py"], ["python3", "slow.py"]]
    for name in ("sheet_vitrina_v1_fbo_notifications.js", "sheet_vitrina_v1_fbo_notification_target.js"):
        plan = build_plan_from_paths(pull_request=1, base=BASE, head=HEAD,
            paths=["packages/adapters/templates/" + name], file_exists=lambda sha, path: True)
        assert plan["groups"] == ["fbo_notifications_ui"], plan["groups"]
        assert plan["release_kind"] == "live_runtime"
        assert ["python3", "apps/fbo_notifications_ui_http_smoke.py"] in plan["commands"]
        assert ["python3", "apps/fbo_notifications_domain_integration_smoke.py"] in plan["commands"]
        assert "playwright==1.58.0" in plan["pip"]
    for name in ("sheet_vitrina_v1_operator.html", "sheet_vitrina_v1_web_vitrina.html"):
        plan = build_plan_from_paths(pull_request=1, base=BASE, head=HEAD,
            paths=["packages/adapters/templates/" + name], file_exists=lambda sha, path: True)
        assert "fbo_notifications_ui" in plan["groups"] and len(plan["groups"]) > 1


def main() -> None:
    ordering_and_notifications_checks()
    documentation_only_checks()
    deploy_barrier_checks()
    root_ignore_checks()
    autoanswers_mjs_checks()
    cleaner_command_checks()
    yesterday_refetch_group_checks()
    # The hosted system Python may install into user-site, which -I correctly
    # excludes. Dependency install, trusted harness and nested Python must share
    # the same ephemeral venv; the existing launcher smoke exercises -I for real.
    workflow = (select_checks.ROOT / ".github/workflows/pr-gate.yml").read_text()
    assert 'check_venv="$RUNNER_TEMP/wb-core-checks-venv"' in workflow
    assert 'python3 -m venv "$check_venv"' in workflow
    assert '"$check_venv/bin/python" -m pip install --disable-pip-version-check $packages' in workflow
    assert 'echo "$check_venv/bin" >> "$GITHUB_PATH"' in workflow
    assert workflow.index('>> "$GITHUB_PATH"') < workflow.index('python3 trusted-base/ci/run_checks.py')
    boundary_checks()
    grouped_feedback_command_checks()
    rename_diff_check()
    operator_warehouse_dependency_checks()
    operator_fulfillment_dependency_checks()
    command_dependency_checks()
    stock_monitor_dependency_checks()
    payment_pdf_dependency_checks()
    fbs_overhead_presentation_dependency_checks()
    fbs_repair_dependency_checks()
    fbs_forward_recovery_dependency_checks()
    ads_dependency_checks()
    buyout_percent_dependency_checks()
    finance_liquidity_checks()
    bounded_environment_checks()
    docs = build_plan_from_paths(
        pull_request=1, base=BASE, head=HEAD, paths=["docs/example.md"], file_exists=exists
    )
    verify_plan(docs)
    assert docs["release_kind"] == "repo_only"
    assert docs["commands"] == []

    timer = build_plan_from_paths(
        pull_request=10, base=BASE, head=HEAD,
        paths=["artifacts/registry_upload_http_entrypoint/systemd/wb-core-fbs-shadow-collector.timer"],
        file_exists=lambda *_: True,
    )
    verify_plan(timer)
    assert timer["release_kind"] == "live_runtime"

    finance = build_plan_from_paths(
        pull_request=2,
        base=BASE,
        head=HEAD,
        paths=["packages/application/finance_value.py"],
        file_exists=exists,
    )
    verify_plan(finance)
    assert finance["release_kind"] == "live_runtime"
    assert "finance" in finance["groups"]
    assert ["python3", "apps/wb_finance_weekly_smoke.py"] in finance["commands"]
    assert ["python3", "packages/application/finance_value_smoke.py"] in finance["commands"]

    web_vitrina = build_plan_from_paths(
        pull_request=3,
        base=BASE,
        head=HEAD,
        paths=["packages/application/web_vitrina_value.py"],
        file_exists=exists,
    )
    verify_plan(web_vitrina)
    assert "web_vitrina" in web_vitrina["groups"]
    assert "openpyxl==3.1.5" in web_vitrina["pip"]

    buyer_ready = "apps/sheet_vitrina_v1_authenticated_buyer_ready_smoke.py"
    buyer_plan = build_plan_from_paths(
        pull_request=3, base=BASE, head=HEAD,
        paths=["packages/application/wb_buyer_authenticated_observations.py"],
        file_exists=exists,
    )
    verify_plan(buyer_plan)
    assert "wb_buyer_authenticated_observations" in buyer_plan["groups"]
    assert ["python3", buyer_ready] in buyer_plan["commands"]

    warehouse = build_plan_from_paths(
        pull_request=4,
        base=BASE,
        head=HEAD,
        paths=["packages/application/warehouse_value.py"],
        file_exists=exists,
    )
    verify_plan(warehouse)
    assert "warehouse" in warehouse["groups"]
    assert "openpyxl==3.1.5" in warehouse["pip"]

    promo = build_plan_from_paths(
        pull_request=9, base=BASE, head=HEAD,
        paths=["packages/application/promo_live_source.py"], file_exists=lambda *_: True,
    )
    verify_plan(promo)
    assert "openpyxl==3.1.5" in promo["pip"]
    assert ["python3", "apps/promo_xlsx_collector_contract_smoke.py"] in promo["commands"]
    assert ["python3", "apps/sheet_vitrina_v1_promo_live_source_smoke.py"] in promo["commands"]

    browser = build_plan_from_paths(
        pull_request=7, base=BASE, head=HEAD,
        paths=["packages/adapters/templates/sheet_vitrina_v1_web_vitrina.html"],
        file_exists=lambda *_: True,
    )
    verify_plan(browser)
    install = ["python3", "-m", "playwright", "install", "--with-deps", "chromium"]
    smoke = ["python3", "apps/sku_inventory_balance_browser_smoke.py"]
    assert browser["commands"].index(install) < browser["commands"].index(smoke)
    assert "playwright==1.58.0" in browser["pip"]
    assert "openpyxl==3.1.5" in browser["pip"]
    buyer_support = build_plan_from_paths(
        pull_request=115, base=BASE, head=HEAD,
        paths=["packages/adapters/templates/wb_buyer_support.js"],
        file_exists=lambda *_: True,
    )
    verify_plan(buyer_support)
    assert "wb_buyer_support" in buyer_support["groups"]
    for name in ("wb_buyer_support_smoke", "wb_buyer_support_pilot_smoke",
                 "wb_buyer_support_pilot_http_smoke", "wb_buyer_support_pilot_browser_smoke"):
        assert ["python3", "apps/" + name + ".py"] in buyer_support["commands"]
    assert buyer_support["commands"].index(install) < buyer_support["commands"].index(
        ["python3", "apps/wb_buyer_support_pilot_browser_smoke.py"])
    assert "playwright==1.58.0" in buyer_support["pip"]

    backend = build_plan_from_paths(
        pull_request=8, base=BASE, head=HEAD,
        paths=["packages/application/sku_inventory_balance.py", "packages/application/change_registry_writer.py"],
        file_exists=lambda *_: True,
    )
    verify_plan(backend)
    assert "inventory_balance" in backend["groups"]
    assert "change_registry_writer" in backend["groups"]
    assert "openpyxl==3.1.5" in backend["pip"]
    assert "operator_business_settings" in backend["groups"]
    settings_command=["python3", "apps/operator_business_settings_smoke.py"]
    assert settings_command in backend["commands"]
    assert backend["commands"].index(install) < backend["commands"].index(settings_command)
    assert backend["commands"].index(install) < backend["commands"].index(
        ["python3", "apps/operator_balance_job_recovery_smoke.py"])
    # A narrow FBO plan must bring its invoice PDF dependency itself, without
    # relying on an unrelated broad group happening to select ReportLab.
    for changed in ("packages/application/fbo_forward_costs.py",
                    "packages/application/fbo_forward_cost_consumers.py",
                    "apps/fbo_forward_costs_smoke.py"):
        fbo_costs = build_plan_from_paths(
            pull_request=1607, base=BASE, head=HEAD,
            paths=[changed], file_exists=lambda *_: True,
        )
        verify_plan(fbo_costs)
        assert ["python3", "apps/fbo_forward_costs_smoke.py"] in fbo_costs["commands"]
        assert {"openpyxl==3.1.5", "pypdf==6.4.1", "reportlab==4.4.5"} <= set(fbo_costs["pip"]), fbo_costs
    assert "playwright==1.58.0" not in finance["pip"]
    proof_scripts = ["apps/fulfillment_payment_proof" + suffix + "_smoke.py"
                     for suffix in ("", "_http", "_browser")]
    for changed in ["packages/application/fulfillment_payment_proof.py", *proof_scripts]:
        proof_plan = build_plan_from_paths(
            pull_request=1610, base=BASE, head=HEAD,
            paths=[changed], file_exists=lambda *_: True,
        )
        verify_plan(proof_plan)
        assert {"openpyxl==3.1.5", "pypdf==6.4.1", "reportlab==4.4.5", "playwright==1.58.0"} <= set(proof_plan["pip"])
        for script in proof_scripts:
            assert proof_plan["commands"].count(["python3", script]) == 1
        assert proof_plan["commands"].index(install) < proof_plan["commands"].index(["python3", proof_scripts[-1]])
    assert install not in docs["commands"]

    try:
        build_plan_from_paths(
            pull_request=5, base=BASE, head=HEAD, paths=["unknown.bin"], file_exists=exists
        )
    except PlanError:
        pass
    else:
        raise AssertionError("unknown path was accepted")

    deleted_history = build_plan_from_paths(
        pull_request=6,
        base=BASE,
        head=HEAD,
        paths=["migration/old-note.md"],
        file_exists=exists,
    )
    verify_plan(deleted_history)
    assert deleted_history["release_kind"] == "repo_only"
    print("select_checks_smoke: ok")


if __name__ == "__main__":
    main()
