"""Smoke-check repo-owned public route allowlist rendering for hosted runtime."""

from __future__ import annotations

import json
import os
import shutil
import socket
import time
from contextlib import contextmanager
from http.client import HTTPConnection
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import apps.registry_upload_http_entrypoint_hosted_runtime as hosted_runtime  # noqa: E402
from packages.adapters.registry_upload_http_entrypoint import (  # noqa: E402
    DEFAULT_MANAGEMENT_TAX_PATH,
    DEFAULT_POLICY_OPERATIONS_PATH,
    DEFAULT_PROXY_V4_PARAMETERS_PATH,
    DEFAULT_PROXY_V4_PARAMETERS_PREVIEW_PATH,
    DEFAULT_VITRINA_DAY_INDICATOR_PATH,
    WEB_AUTH_SECTION_SETTINGS,
    WEB_AUTH_SECTION_VITRINA,
    _required_section_for_path,
)


SCRIPT = ROOT / "apps" / "registry_upload_http_entrypoint_hosted_runtime.py"
MANIFEST = ROOT / "artifacts" / "registry_upload_http_entrypoint" / "nginx" / "public_route_allowlist.json"
EU_TARGET = (
    ROOT
    / "artifacts"
    / "registry_upload_http_entrypoint"
    / "input"
    / "hosted_runtime_target__europe_api.json"
)


def main() -> None:
    manifest = hosted_runtime.load_public_route_manifest(MANIFEST)
    routes = hosted_runtime._validated_public_routes(manifest)
    route_paths = {route["path"] for route in routes}
    required_paths = {
        "/sheet-vitrina-v1/vitrina",
        "/sheet-vitrina-v1/operator",
        "/v1/registry-upload/bundle",
        "/v1/cost-price/upload",
        "/v1/sheet-vitrina-v1/status",
        "/v1/sheet-vitrina-v1/maintenance/write-barrier",
        "/v1/sheet-vitrina-v1/job",
        "/v1/sheet-vitrina-v1/web-vitrina",
        "/v1/sheet-vitrina-v1/web-vitrina/performance",
        "/v1/sheet-vitrina-v1/web-vitrina/group-refresh",
        "/v1/sheet-vitrina-v1/web-vitrina/business-projection/status",
        "/v1/sheet-vitrina-v1/web-vitrina/user-config",
        "/v1/sheet-vitrina-v1/web-vitrina/seller-portal-recovery/start",
        "/v1/sheet-vitrina-v1/refresh",
        "/v1/sheet-vitrina-v1/daily-report",
        "/v1/sheet-vitrina-v1/stock-report",
        "/v1/sheet-vitrina-v1/plan-report",
        "/v1/sheet-vitrina-v1/plan-report/baseline-template.xlsx",
        "/v1/sheet-vitrina-v1/plan-report/baseline-upload",
        "/v1/sheet-vitrina-v1/plan-report/baseline-status",
        "/v1/sheet-vitrina-v1/seller-portal-session/check",
        "/v1/sheet-vitrina-v1/seller-portal-recovery/status",
        "/v1/sheet-vitrina-v1/seller-portal-recovery/start",
        "/v1/sheet-vitrina-v1/seller-portal-recovery/stop",
        "/v1/sheet-vitrina-v1/seller-portal-recovery/launcher.zip",
        "/v1/sheet-vitrina-v1/feedbacks",
        "/v1/sheet-vitrina-v1/feedbacks/export.xlsx",
        "/v1/sheet-vitrina-v1/feedbacks/ai-prompt",
        "/v1/sheet-vitrina-v1/feedbacks/ai-analyze",
        "/v1/sheet-vitrina-v1/feedbacks/complaints",
        "/v1/sheet-vitrina-v1/feedbacks/complaints/sync-status",
        "/v1/sheet-vitrina-v1/feedbacks/complaints/sync-status/job",
        "/v1/sheet-vitrina-v1/feedbacks/complaints/submit-selected",
        "/v1/sheet-vitrina-v1/feedbacks/complaints/submit-job",
        "/v1/sheet-vitrina-v1/prices/",
        "/v1/sheet-vitrina-v1/prices/spp-test/buyer-session/check",
        "/v1/sheet-vitrina-v1/prices/spp-test/buyer-session/recovery/status",
        "/v1/sheet-vitrina-v1/prices/spp-test/buyer-session/recovery/start",
        "/v1/sheet-vitrina-v1/prices/spp-test/buyer-session/recovery/stop",
        "/v1/sheet-vitrina-v1/prices/spp-test/buyer-session/recovery/launcher.zip",
        "/v1/sheet-vitrina-v1/supply/factory-order/",
        "/v1/sheet-vitrina-v1/supply/fbs-fulfillment-order/",
        "/v1/sheet-vitrina-v1/supply/wb-regional/",
        "/v1/sheet-vitrina-v1/supply/wb-supplies",
        "/v1/sheet-vitrina-v1/supply/wb-supplies/overlay-options",
        "/v1/sheet-vitrina-v1/supply/wb-supplies/sync",
        "/v1/sheet-vitrina-v1/supply/wb-supplies/backfill",
        "/v1/sheet-vitrina-v1/supply/wb-supplies/sync-status",
        "/v1/sheet-vitrina-v1/supply/wb-supplies/transit-cost/check",
        "/v1/sheet-vitrina-v1/supply/wb-supplies/",
        "/v1/sheet-vitrina-v1/supply/fulfillment-services/template.xlsx",
        "/v1/sheet-vitrina-v1/supply/fulfillment-services/uploads",
        "/v1/sheet-vitrina-v1/supply/fulfillment-services/uploads/",
        "/v1/sheet-vitrina-v1/supply/supplier-shipments",
        "/v1/sheet-vitrina-v1/supply/supplier-shipments/",
        "/v1/sheet-vitrina-v1/supply/cny-account",
        "/v1/sheet-vitrina-v1/supply/cny-account/documents",
        "/v1/sheet-vitrina-v1/supply/cny-account/conversions",
        "/v1/sheet-vitrina-v1/supply/cny-account/ledger",
        "/v1/sheet-vitrina-v1/supply/cny-account/opening-balance",
        "/v1/sheet-vitrina-v1/supply/cny-account/replay",
        "/v1/sheet-vitrina-v1/supply/cny-account/documents/",
        "/v1/sheet-vitrina-v1/settings/nomenclature",
        "/v1/sheet-vitrina-v1/settings/nomenclature/barcode-sync",
        "/v1/sheet-vitrina-v1/settings/nomenclature/",
        "/v1/sheet-vitrina-v1/settings/sku-groups",
        "/v1/sheet-vitrina-v1/settings/sku-groups/",
        "/v1/sheet-vitrina-v1/settings/documents",
        "/v1/sheet-vitrina-v1/settings/documents/",
        "/v1/sheet-vitrina-v1/settings/users",
        "/v1/sheet-vitrina-v1/settings/users/",
        "/v1/sheet-vitrina-v1/settings/sources-sessions",
        "/v1/sheet-vitrina-v1/settings/calculation-parameters-v4",
        "/v1/sheet-vitrina-v1/settings/calculation-parameters-v4/preview",
        "/sheet-vitrina-v1/supplier",
        "/sheet-vitrina-v1/settings",
        "/sheet-vitrina-v1/instructions",
        "/login",
        "/logout",
        "/.well-known/oauth-protected-resource",
        "/.well-known/oauth-authorization-server",
        "/.well-known/openid-configuration",
        "/oauth/authorize",
        "/oauth/token",
        "/mcp",
    }
    missing = sorted(required_paths - route_paths)
    if missing:
        raise AssertionError(f"public route allowlist missing required paths: {missing}")
    journal_route = next((route for route in routes if route["path"] == "/sheet-vitrina-v1/operations"), None)
    if not journal_route or journal_route["match"] != "exact" or journal_route["methods"] != ["GET"]:
        raise AssertionError("Operator receipts must link to a published GET-only journal page")
    for path, match in (("/v1/sheet-vitrina-v1/operations", "exact"), ("/v1/sheet-vitrina-v1/operations/", "prefix")):
        route = next((route for route in routes if route["path"] == path), None)
        if not route or route["match"] != match or route["methods"] != ["GET"]:
            raise AssertionError(f"Operator journal read route must be GET-only: {path}")
    # The most specific nginx route must allow exact-ID recovery reads.
    # Existing POST permissions stay confined to the two legacy upload paths.
    def route_for(path):
        exact = [route for route in routes if route["match"] == "exact" and route["path"] == path]
        prefixes = [route for route in routes if route["match"] == "prefix" and path.startswith(route["path"])]
        return exact[0] if exact else max(prefixes, key=lambda route: len(route["path"]), default=None)
    for path in ("/v1/sheet-vitrina-v1/settings/nomenclature/operations/receipt-id",):
        route = route_for(path)
        if not route or route["methods"] != ["GET"]:
            raise AssertionError(f"Native operation recovery must publish GET only: {path}")
    for path in ("/v1/registry-upload/bundle", "/v1/cost-price/upload"):
        route = route_for(path)
        if not route or route["match"] != "exact" or set(route["methods"]) != {"GET", "POST"}:
            raise AssertionError(f"Compatibility upload must expose its native version readback: {path}")
    proxy_v4_route = next(
        route
        for route in routes
        if route["path"] == "/v1/sheet-vitrina-v1/settings/calculation-parameters-v4"
    )
    if set(proxy_v4_route.get("methods") or []) != {"GET", "POST"}:
        raise AssertionError(f"Proxy V4 parameters route must publish GET/POST, got {proxy_v4_route}")
    proxy_v4_preview_route = next(
        route
        for route in routes
        if route["path"] == "/v1/sheet-vitrina-v1/settings/calculation-parameters-v4/preview"
    )
    if set(proxy_v4_preview_route.get("methods") or []) != {"POST"}:
        raise AssertionError(f"Proxy V4 preview route must publish POST only, got {proxy_v4_preview_route}")
    for path in (DEFAULT_PROXY_V4_PARAMETERS_PATH, DEFAULT_PROXY_V4_PARAMETERS_PREVIEW_PATH):
        if _required_section_for_path(path) != WEB_AUTH_SECTION_SETTINGS:
            raise AssertionError(f"Proxy V4 route must require settings section access: {path}")
    fulfillment_upload_prefix = next(
        route
        for route in routes
        if route["path"] == "/v1/sheet-vitrina-v1/supply/fulfillment-services/uploads/"
    )
    if {"GET", "DELETE"} - set(fulfillment_upload_prefix.get("methods") or []):
        raise AssertionError(f"Fulfillment upload item prefix must publish GET/DELETE, got {fulfillment_upload_prefix}")

    rendered = hosted_runtime.render_nginx_public_route_block(
        manifest,
        proxy_pass_url="http://127.0.0.1:8765",
    )
    day_path = "/v1/sheet-vitrina-v1/web-vitrina/day-indicator"
    day_route = route_for(day_path)
    if (day_path != DEFAULT_VITRINA_DAY_INDICATOR_PATH or not day_route
            or day_route["match"] != "exact" or day_route["methods"] != ["GET"]
            or day_route.get("proxy_pass_url")):
        raise AssertionError("Day indicator must publish only the exact GET on the authenticated listener")
    if any(route_for(day_path + suffix) for suffix in ("/", "/extra", "-extra")):
        raise AssertionError("Day indicator must not publish adjacent paths")
    if _required_section_for_path(day_path) != WEB_AUTH_SECTION_VITRINA:
        raise AssertionError("Day indicator must retain Vitrina permissions")
    _check_day_indicator_read(manifest, day_path)
    tax_receipts = DEFAULT_POLICY_OPERATIONS_PATH + "management_tax/"
    for path, match, methods in (
        (DEFAULT_MANAGEMENT_TAX_PATH, "exact", {"GET", "POST"}),
        (tax_receipts, "prefix", {"GET"}),
    ):
        request = path if match == "exact" else path + "oppolicy_" + "a" * 32
        route = route_for(request)
        if not route or route["path"] != path or route["match"] != match or set(route["methods"]) != methods:
            raise AssertionError(f"Missing or incorrect management tax route for {request}")
        if _required_section_for_path(request) != WEB_AUTH_SECTION_SETTINGS:
            raise AssertionError(f"Management tax requires settings access for {request}")
        location = ("location = " if match == "exact" else "location ^~ ") + path + " {"
        if rendered.count(location) != 1:
            raise AssertionError(f"Management tax location missing or duplicated for {path}")
    # Monitoring must reach the authenticated application through the public
    # listener. Exact routes must not expose arbitrary monitor descendants.
    for path, method in (
        ("/v1/sheet-vitrina-v1/stock-monitor", "GET"),
        ("/v1/sheet-vitrina-v1/stock-monitor/refresh", "POST"),
    ):
        matching = [route for route in routes if route["path"] == path]
        if len(matching) != 1 or matching[0]["match"] != "exact" or matching[0]["methods"] != [method]:
            raise AssertionError(f"monitor route must be exact and declare only {method}: {path}")
        if rendered.count(f"location = {path} {{") != 1:
            raise AssertionError(f"monitor public location missing or duplicated: {path}")
        location = _exact_location_block(rendered, path)
        expected_port = 8780 if method == "GET" else 8765
        if f"proxy_pass http://127.0.0.1:{expected_port};" not in location:
            raise AssertionError(f"monitor route must use its designated authenticated listener: {path}")
        if "proxy_set_header X-Forwarded-Proto $scheme;" not in location:
            raise AssertionError(f"monitor route must retain public origin for application CSRF checks: {path}")
    if any(route["match"] == "prefix" and route["path"].startswith("/v1/sheet-vitrina-v1/stock-monitor") for route in routes):
        raise AssertionError("monitor public routes must not introduce a wildcard prefix")
    cleaner_base='/v1/sheet-vitrina-v1/ads/keyword-cleaner'
    for path,match in ((cleaner_base,'exact'),(cleaner_base+'/','prefix')):
        route=next((item for item in routes if item['path']==path),None)
        if not route or route.get('match')!=match or route.get('proxy_pass_url')!='http://127.0.0.1:8776' or set(route.get('methods') or [])!={'GET','POST'}:
            raise AssertionError(f'cleaner route must use its independent listener: {path}')
        nginx_location=('location = ' if match=='exact' else 'location ^~ ')+path+' {'
        if rendered.count(nginx_location)!=1:
            raise AssertionError(f'cleaner location missing or duplicated: {path}')
    web_vitrina_route = next(
        route for route in routes if route["path"] == "/v1/sheet-vitrina-v1/web-vitrina"
    )
    if web_vitrina_route.get("response_compression") != {
        "kind": "gzip_json_v1",
        "level": 1,
        "min_length": 1024,
        "content_types": ["application/json"],
        "vary": True,
    }:
        raise AssertionError(
            f"Web Vitrina route must own the typed bounded gzip contract, got {web_vitrina_route}"
        )
    performance_route = next(
        route
        for route in routes
        if route["path"] == "/v1/sheet-vitrina-v1/web-vitrina/performance"
    )
    if performance_route.get("methods") != ["POST"] or performance_route.get("response_compression"):
        raise AssertionError(
            f"Web Vitrina RUM route must publish POST without response gzip, got {performance_route}"
        )
    invalid_compression_manifest = json.loads(json.dumps(manifest))
    invalid_health_route = next(
        route
        for route in invalid_compression_manifest["routes"]
        if route["path"] == "/v1/sheet-vitrina-v1/web-vitrina/health"
    )
    invalid_health_route["response_compression"] = dict(
        web_vitrina_route["response_compression"]
    )
    try:
        hosted_runtime._validated_public_routes(invalid_compression_manifest)
    except ValueError as exc:
        if "allowed only on the exact Web Vitrina GET route" not in str(exc):
            raise AssertionError(f"typed gzip validator returned the wrong failure: {exc}") from exc
    else:
        raise AssertionError("typed gzip validator accepted compression on the health route")
    vitrina_location = _exact_location_block(
        rendered,
        "/v1/sheet-vitrina-v1/web-vitrina",
    )
    if vitrina_location.count("if ($request_method != GET) { return 405; }") != 1:
        raise AssertionError(
            "compressed Web Vitrina location must fail closed for non-GET methods"
        )
    for directive in (
        "gzip on;",
        "gzip_comp_level 1;",
        "gzip_min_length 1024;",
        "gzip_types application/json;",
        "gzip_vary on;",
    ):
        if vitrina_location.count(directive) != 1:
            raise AssertionError(
                f"exact Web Vitrina location must contain {directive!r} once, got {vitrina_location}"
            )
        if rendered.count(directive) != 1:
            raise AssertionError(f"{directive!r} must remain scoped to one exact location")
    for path in (
        "/v1/sheet-vitrina-v1/web-vitrina/health",
        "/v1/sheet-vitrina-v1/web-vitrina/health/recovery/start",
        "/v1/sheet-vitrina-v1/web-vitrina/performance",
    ):
        if "gzip" in _exact_location_block(rendered, path):
            raise AssertionError(f"non-page-composition location must not inherit gzip: {path}")
    if rendered.count("location = /v1/sheet-vitrina-v1/feedbacks {") != 1:
        raise AssertionError("rendered nginx block must include feedbacks exactly once")
    if rendered.count("location = /v1/sheet-vitrina-v1/maintenance/write-barrier {") != 1:
        raise AssertionError("rendered nginx block must include the maintenance barrier status exactly once")
    if rendered.count("location = /v1/sheet-vitrina-v1/feedbacks/export.xlsx {") != 1:
        raise AssertionError("rendered nginx block must include feedbacks export exactly once")
    if rendered.count("location = /v1/sheet-vitrina-v1/feedbacks/ai-prompt {") != 1:
        raise AssertionError("rendered nginx block must include feedbacks AI prompt exactly once")
    if rendered.count("location = /v1/sheet-vitrina-v1/feedbacks/ai-analyze {") != 1:
        raise AssertionError("rendered nginx block must include feedbacks AI analyze exactly once")
    if rendered.count("location = /v1/sheet-vitrina-v1/feedbacks/complaints {") != 1:
        raise AssertionError("rendered nginx block must include feedbacks complaints exactly once")
    if rendered.count("location = /v1/sheet-vitrina-v1/feedbacks/complaints/sync-status {") != 1:
        raise AssertionError("rendered nginx block must include feedbacks complaints sync exactly once")
    if rendered.count("location = /v1/sheet-vitrina-v1/feedbacks/complaints/sync-status/job {") != 1:
        raise AssertionError("rendered nginx block must include feedbacks complaints sync job exactly once")
    if rendered.count("location = /v1/sheet-vitrina-v1/feedbacks/complaints/submit-selected {") != 1:
        raise AssertionError("rendered nginx block must include feedbacks complaints submit-selected exactly once")
    if rendered.count("location = /v1/sheet-vitrina-v1/feedbacks/complaints/submit-job {") != 1:
        raise AssertionError("rendered nginx block must include feedbacks complaints submit job exactly once")
    for buyer_path in (
        "/v1/sheet-vitrina-v1/prices/spp-test/buyer-session/check",
        "/v1/sheet-vitrina-v1/prices/spp-test/buyer-session/recovery/status",
        "/v1/sheet-vitrina-v1/prices/spp-test/buyer-session/recovery/start",
        "/v1/sheet-vitrina-v1/prices/spp-test/buyer-session/recovery/stop",
        "/v1/sheet-vitrina-v1/prices/spp-test/buyer-session/recovery/launcher.zip",
    ):
        if rendered.count(f"location = {buyer_path} {{") != 1:
            raise AssertionError(f"rendered nginx block must include buyer-session route exactly once: {buyer_path}")
    if rendered.count("location = /login {") != 1 or rendered.count("location = /logout {") != 1:
        raise AssertionError("rendered nginx block must include WebCore auth routes exactly once")
    if "location = /login {\n        proxy_pass http://127.0.0.1:8777;\n        proxy_set_header Host $host;\n        proxy_set_header X-Real-IP $remote_addr;\n        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;\n        proxy_set_header X-Forwarded-Proto $scheme;" not in rendered:
        raise AssertionError("exact WebCore login must use the private fast lane with original forwarding headers")
    if "location = /logout {\n        proxy_pass http://127.0.0.1:8765;" not in rendered:
        raise AssertionError("unrelated WebCore routes must remain on the serial listener")
    if rendered.count("location = /.well-known/oauth-protected-resource {") != 1:
        raise AssertionError("rendered nginx block must include MCP protected-resource metadata exactly once")
    if rendered.count("location = /.well-known/oauth-authorization-server {") != 1:
        raise AssertionError("rendered nginx block must include MCP authorization-server metadata exactly once")
    if rendered.count("location = /.well-known/openid-configuration {") != 1:
        raise AssertionError("rendered nginx block must include MCP OpenID metadata exactly once")
    if rendered.count("location = /oauth/authorize {") != 1:
        raise AssertionError("rendered nginx block must include MCP OAuth authorize endpoint exactly once")
    if rendered.count("location = /oauth/token {") != 1:
        raise AssertionError("rendered nginx block must include MCP OAuth token endpoint exactly once")
    if rendered.count("location = /mcp {") != 1:
        raise AssertionError("rendered nginx block must include MCP endpoint exactly once")
    if "location = /mcp {\n        proxy_pass http://127.0.0.1:8766;" not in rendered:
        raise AssertionError("rendered MCP route must proxy to the private MCP loopback upstream")
    if "location = /.well-known/oauth-protected-resource {\n        proxy_pass http://127.0.0.1:8766;" not in rendered:
        raise AssertionError("rendered MCP metadata route must proxy to the private MCP loopback upstream")
    for oauth_path in (
        "/.well-known/oauth-authorization-server",
        "/.well-known/openid-configuration",
        "/oauth/authorize",
        "/oauth/token",
    ):
        if f"location = {oauth_path} {{\n        proxy_pass http://127.0.0.1:8766;" not in rendered:
            raise AssertionError(f"rendered {oauth_path} route must proxy to the private MCP loopback upstream")
    if "proxy_set_header X-Forwarded-Proto $scheme;" not in rendered:
        raise AssertionError("rendered nginx block must forward the original public scheme")
    if rendered.count("location ^~ /v1/sheet-vitrina-v1/supply/factory-order/ {") != 1:
        raise AssertionError("rendered nginx block must include factory-order prefix exactly once")
    if rendered.count("location ^~ /v1/sheet-vitrina-v1/supply/fbs-fulfillment-order/ {") != 1:
        raise AssertionError("rendered nginx block must include FBS fulfillment-order prefix exactly once")
    if rendered.count("location = /v1/sheet-vitrina-v1/supply/wb-supplies {") != 1:
        raise AssertionError("rendered nginx block must include WB supplies list exactly once")
    if rendered.count("location = /v1/sheet-vitrina-v1/supply/wb-supplies/overlay-options {") != 1:
        raise AssertionError("rendered nginx block must include WB supplies overlay options exactly once")
    if rendered.count("location = /v1/sheet-vitrina-v1/supply/wb-supplies/sync {") != 1:
        raise AssertionError("rendered nginx block must include WB supplies sync exactly once")
    if rendered.count("location = /v1/sheet-vitrina-v1/supply/wb-supplies/backfill {") != 1:
        raise AssertionError("rendered nginx block must include WB supplies backfill exactly once")
    if rendered.count("location = /v1/sheet-vitrina-v1/supply/wb-supplies/sync-status {") != 1:
        raise AssertionError("rendered nginx block must include WB supplies sync status exactly once")
    if rendered.count("location = /v1/sheet-vitrina-v1/supply/wb-supplies/transit-cost/check {") != 1:
        raise AssertionError("rendered nginx block must include route-specific transit-cost check exactly once")
    if rendered.count("location ^~ /v1/sheet-vitrina-v1/supply/wb-supplies/ {") != 1:
        raise AssertionError("rendered nginx block must include WB supplies detail prefix exactly once")
    if rendered.count("location = /v1/sheet-vitrina-v1/supply/fulfillment-services/template.xlsx {") != 1:
        raise AssertionError("rendered nginx block must include Fulfillment template exactly once")
    if rendered.count("location = /v1/sheet-vitrina-v1/supply/fulfillment-services/uploads {") != 1:
        raise AssertionError("rendered nginx block must include Fulfillment uploads exactly once")
    if rendered.count("location ^~ /v1/sheet-vitrina-v1/supply/fulfillment-services/uploads/ {") != 1:
        raise AssertionError("rendered nginx block must include Fulfillment upload detail/PDF prefix exactly once")
    if rendered.count("location = /v1/sheet-vitrina-v1/supply/supplier-shipments {") != 1:
        raise AssertionError("rendered nginx block must include supplier shipment list exactly once")
    if rendered.count("location ^~ /v1/sheet-vitrina-v1/supply/supplier-shipments/ {") != 1:
        raise AssertionError("rendered nginx block must include supplier shipment prefix exactly once")
    if rendered.count("location = /v1/sheet-vitrina-v1/supply/cny-account {") != 1:
        raise AssertionError("rendered nginx block must include CNY account status exactly once")
    if rendered.count("location = /v1/sheet-vitrina-v1/supply/cny-account/documents {") != 1:
        raise AssertionError("rendered nginx block must include CNY account document upload exactly once")
    if rendered.count("location = /v1/sheet-vitrina-v1/supply/cny-account/conversions {") != 1:
        raise AssertionError("rendered nginx block must include CNY account conversions exactly once")
    if rendered.count("location = /v1/sheet-vitrina-v1/supply/cny-account/ledger {") != 1:
        raise AssertionError("rendered nginx block must include CNY account ledger exactly once")
    if rendered.count("location = /v1/sheet-vitrina-v1/supply/cny-account/opening-balance {") != 1:
        raise AssertionError("rendered nginx block must include CNY account opening balance exactly once")
    if rendered.count("location = /v1/sheet-vitrina-v1/supply/cny-account/replay {") != 1:
        raise AssertionError("rendered nginx block must include CNY account replay exactly once")
    if rendered.count("location ^~ /v1/sheet-vitrina-v1/supply/cny-account/documents/ {") != 1:
        raise AssertionError("rendered nginx block must include CNY account document file prefix exactly once")
    if rendered.count("location = /v1/sheet-vitrina-v1/settings/nomenclature {") != 1:
        raise AssertionError("rendered nginx block must include nomenclature API exactly once")
    if rendered.count("location = /v1/sheet-vitrina-v1/settings/nomenclature/barcode-sync {") != 1:
        raise AssertionError("rendered nginx block must include nomenclature WB sync exactly once")
    if rendered.count("location ^~ /v1/sheet-vitrina-v1/settings/nomenclature/ {") != 1:
        raise AssertionError("rendered nginx block must include nomenclature item API exactly once")
    if rendered.count("location = /v1/sheet-vitrina-v1/settings/sku-groups {") != 1:
        raise AssertionError("rendered nginx block must include SKU groups API exactly once")
    if rendered.count("location ^~ /v1/sheet-vitrina-v1/settings/sku-groups/ {") != 1:
        raise AssertionError("rendered nginx block must include SKU group item API exactly once")
    if rendered.count("location = /v1/sheet-vitrina-v1/settings/documents {") != 1:
        raise AssertionError("rendered nginx block must include trade documents API exactly once")
    if rendered.count("location ^~ /v1/sheet-vitrina-v1/settings/documents/ {") != 1:
        raise AssertionError("rendered nginx block must include trade document item API exactly once")
    if rendered.count("location = /v1/sheet-vitrina-v1/settings/users {") != 1:
        raise AssertionError("rendered nginx block must include settings users API exactly once")
    if rendered.count("location = /v1/sheet-vitrina-v1/settings/sources-sessions {") != 1:
        raise AssertionError("rendered nginx block must include sources/sessions status exactly once")
    if "/spp-proxy/check" in rendered:
        raise AssertionError("retired public buyer check must not be reachable")
    if rendered.count("location = /v1/sheet-vitrina-v1/settings/calculation-parameters-v4 {") != 1:
        raise AssertionError("rendered nginx block must include Proxy V4 parameters exactly once")
    if rendered.count("location = /v1/sheet-vitrina-v1/settings/calculation-parameters-v4/preview {") != 1:
        raise AssertionError("rendered nginx block must include Proxy V4 parameters preview exactly once")
    if rendered.count("location ^~ /v1/sheet-vitrina-v1/settings/users/ {") != 1:
        raise AssertionError("rendered nginx block must include settings user item API exactly once")
    if rendered.count("location = /sheet-vitrina-v1/settings {") != 1:
        raise AssertionError("rendered nginx block must include settings page exactly once")
    if rendered.count("location = /sheet-vitrina-v1/instructions {") != 1:
        raise AssertionError("rendered nginx block must include instructions page exactly once")
    if "client_max_body_size 32m;" not in rendered:
        raise AssertionError("rendered nginx block must raise body limit for supplier invoice uploads")
    if rendered.count("location = /v1/sheet-vitrina-v1/web-vitrina/seller-portal-recovery/start {") != 1:
        raise AssertionError("rendered nginx block must include web-vitrina seller recovery start exactly once")
    if rendered.count("location = /v1/sheet-vitrina-v1/web-vitrina/user-config {") != 1:
        raise AssertionError("rendered nginx block must include web-vitrina user config exactly once")
    if rendered.count(
        "location = /v1/sheet-vitrina-v1/web-vitrina/business-projection/status {"
    ) != 1:
        raise AssertionError(
            "rendered nginx block must include business projection status exactly once"
        )
    if rendered.count("location = /v1/sheet-vitrina-v1/seller-portal-recovery/status {") != 1:
        raise AssertionError("rendered nginx block must include seller recovery status exactly once")
    if rendered.count("location = /v1/sheet-vitrina-v1/seller-portal-recovery/launcher.zip {") != 1:
        raise AssertionError("rendered nginx block must include seller recovery launcher exactly once")

    sample_nginx = """server {
    server_name api.selleros.pro;

    location /v1/sheet-vitrina-v1/status {
        proxy_pass http://127.0.0.1:8765;
    }

    location = /v1/sheet-vitrina-v1/feedbacks {
        proxy_pass http://127.0.0.1:8765;
    }

    location / {
        proxy_pass http://127.0.0.1:8000;
    }
}
"""
    first_apply = hosted_runtime.apply_managed_nginx_public_routes_to_text(
        sample_nginx,
        managed_block=rendered,
        routes=routes,
        server_name="api.selleros.pro",
    )
    second_apply = hosted_runtime.apply_managed_nginx_public_routes_to_text(
        first_apply,
        managed_block=rendered,
        routes=routes,
        server_name="api.selleros.pro",
    )
    if first_apply != second_apply:
        raise AssertionError("nginx route allowlist application must be idempotent")
    if first_apply.count("location = /v1/sheet-vitrina-v1/feedbacks {") != 1:
        raise AssertionError("managed nginx output must not duplicate feedbacks location")
    if "location / {" not in first_apply:
        raise AssertionError("managed nginx output must preserve unrelated fallback location")

    pre_cutover_nginx = """server {
    listen 80;
    server_name 89.191.226.88;
}
"""
    pre_cutover_apply = hosted_runtime.apply_managed_nginx_public_routes_to_text(
        pre_cutover_nginx,
        managed_block=rendered,
        routes=routes,
        server_names=("89.191.226.88", "api.selleros.pro"),
    )
    if "server_name 89.191.226.88 api.selleros.pro;" not in pre_cutover_apply:
        raise AssertionError("managed nginx output must publish explicit pre-cutover and future production host names")
    if pre_cutover_apply.count("server_name ") != 1:
        raise AssertionError("managed nginx output must rewrite the target server_name line without duplicating it")

    tls_config = hosted_runtime.NginxTlsConfig(
        listen=("443 ssl",),
        certificate_path="/etc/letsencrypt/live/api.selleros.pro/fullchain.pem",
        certificate_key_path="/etc/letsencrypt/live/api.selleros.pro/privkey.pem",
    )
    tls_rendered = hosted_runtime.render_nginx_tls_block(tls_config)
    pre_cutover_https_apply = hosted_runtime.apply_managed_nginx_public_routes_to_text(
        pre_cutover_nginx,
        managed_block=rendered,
        tls_block=tls_rendered,
        routes=routes,
        server_names=("89.191.226.88", "api.selleros.pro"),
    )
    second_https_apply = hosted_runtime.apply_managed_nginx_public_routes_to_text(
        pre_cutover_https_apply,
        managed_block=rendered,
        tls_block=tls_rendered,
        routes=routes,
        server_names=("89.191.226.88", "api.selleros.pro"),
    )
    if pre_cutover_https_apply != second_https_apply:
        raise AssertionError("managed nginx TLS + route application must be idempotent")
    if pre_cutover_https_apply.count("# BEGIN WB-CORE MANAGED TLS") != 1:
        raise AssertionError("managed nginx output must include one TLS block")
    if "listen 443 ssl;" not in pre_cutover_https_apply:
        raise AssertionError("managed nginx output must listen on 443 ssl")
    if "ssl_certificate /etc/letsencrypt/live/api.selleros.pro/fullchain.pem;" not in pre_cutover_https_apply:
        raise AssertionError("managed nginx output must include configured certificate path")
    if "ssl_certificate_key /etc/letsencrypt/live/api.selleros.pro/privkey.pem;" not in pre_cutover_https_apply:
        raise AssertionError("managed nginx output must include configured certificate key path")

    with TemporaryDirectory(prefix="hosted-public-routes-smoke-") as tmp:
        target_file = Path(tmp) / "target.json"
        target_file.write_text(
            json.dumps(
                {
                    "target_status": "active",
                    "target_id": "public_routes_smoke",
                    "public_base_url": "http://89.191.226.88",
                    "loopback_base_url": "http://127.0.0.1:8765",
                    "ssh_destination": "wb-core-eu-root",
                    "target_dir": "/opt/wb-core-runtime/app",
                    "service_name": "wb-core-registry-http.service",
                    "restart_command": "systemctl restart wb-core-registry-http.service",
                    "status_command": "systemctl status --no-pager --full wb-core-registry-http.service",
                    "environment_file": "/opt/wb-ai/.env",
                    "systemd_unit_directory": "/etc/systemd/system",
                    "systemd_units_source_dir": "artifacts/registry_upload_http_entrypoint/systemd",
                    "nginx_public_routes": {
                        "server_config_path": "/etc/nginx/sites-enabled/wb-ai",
                        "backup_dir": "/etc/nginx/sites-enabled",
                        "test_command": "nginx -t",
                        "reload_command": "systemctl reload nginx",
                        "manifest_path": "artifacts/registry_upload_http_entrypoint/nginx/public_route_allowlist.json",
                        "server_names": ["127.0.0.1", "89.191.226.88"],
                        "tls": {
                            "listen": ["443 ssl"],
                            "certificate_path": "/etc/letsencrypt/live/api.selleros.pro/fullchain.pem",
                            "certificate_key_path": "/etc/letsencrypt/live/api.selleros.pro/privkey.pem",
                        },
                    },
                    "managed_systemd_units": [],
                    "runtime_env": {
                        "REGISTRY_UPLOAD_HTTP_HOST": "127.0.0.1",
                        "REGISTRY_UPLOAD_HTTP_PORT": "8765",
                        "REGISTRY_UPLOAD_RUNTIME_DIR": "/opt/wb-core-runtime/state",
                    },
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        print_plan = _run_json([sys.executable, str(SCRIPT), "--target-file", str(target_file), "print-plan"])
        plan_routes = print_plan["deploy_plan"]["nginx_public_routes"]["routes"]
        if "/v1/sheet-vitrina-v1/feedbacks" not in {route["path"] for route in plan_routes}:
            raise AssertionError("print-plan must expose feedbacks in nginx public routes")
        if "/v1/sheet-vitrina-v1/feedbacks/export.xlsx" not in {route["path"] for route in plan_routes}:
            raise AssertionError("print-plan must expose feedbacks export in nginx public routes")
        for product_capital_path in (
            "/v1/sheet-vitrina-v1/product-capital/status",
            "/v1/sheet-vitrina-v1/product-capital/recalculate",
        ):
            if product_capital_path not in {route["path"] for route in plan_routes}:
                raise AssertionError(
                    f"print-plan must expose protected product-capital route {product_capital_path}"
                )
        plan_routes_by_path = {route["path"]: route for route in plan_routes}
        if plan_routes_by_path["/mcp"].get("proxy_pass_url") != "http://127.0.0.1:8766":
            raise AssertionError("print-plan must expose MCP route-specific loopback upstream")
        if (
            plan_routes_by_path["/.well-known/oauth-protected-resource"].get("proxy_pass_url")
            != "http://127.0.0.1:8766"
        ):
            raise AssertionError("print-plan must expose MCP metadata route-specific loopback upstream")
        for oauth_path in (
            "/.well-known/oauth-authorization-server",
            "/.well-known/openid-configuration",
            "/oauth/authorize",
            "/oauth/token",
        ):
            if plan_routes_by_path[oauth_path].get("proxy_pass_url") != "http://127.0.0.1:8766":
                raise AssertionError(f"print-plan must expose {oauth_path} route-specific loopback upstream")
        plan_server_names = print_plan["deploy_plan"]["nginx_public_routes"]["server_names"]
        if plan_server_names != ["127.0.0.1", "89.191.226.88"]:
            raise AssertionError(f"print-plan must expose configured nginx server_names, got {plan_server_names}")
        plan_tls = print_plan["deploy_plan"]["nginx_public_routes"]["tls"]
        if not plan_tls["configured"] or plan_tls["listen"] != ["443 ssl"]:
            raise AssertionError(f"print-plan must expose configured nginx TLS, got {plan_tls}")
        dry_run = _run_json(
            [
                sys.executable,
                str(SCRIPT),
                "--target-file",
                str(target_file),
                "deploy",
                "--dry-run",
                "--allow-dirty",
            ]
        )
        command_text = " ".join(dry_run["commands"]["nginx_public_routes_update"])
        if "apply-nginx-routes" not in command_text:
            raise AssertionError("deploy dry-run must include nginx route update command")

    eu_target = hosted_runtime.load_hosted_runtime_target(EU_TARGET)
    if eu_target.public_base_url != "https://api.selleros.pro":
        raise AssertionError(f"EU target must probe the current HTTPS domain, got {eu_target.public_base_url}")
    if eu_target.nginx_public_routes is None:
        raise AssertionError("EU target must publish managed nginx public routes")
    if ROOT / eu_target.nginx_public_routes.manifest_path != MANIFEST:
        raise AssertionError("EU deploy must publish the tested route allowlist")
    eu_server_names = list(hosted_runtime._nginx_server_names_for_target(eu_target))
    if eu_server_names != ["89.191.226.88", "api.selleros.pro"]:
        raise AssertionError(f"EU target must publish IP and current domain server_names, got {eu_server_names}")
    eu_tls = eu_target.nginx_public_routes.tls
    if eu_tls is None or eu_tls.listen != ("443 ssl",):
        raise AssertionError(f"EU target must publish managed TLS on 443 ssl, got {eu_tls}")
    if eu_tls.certificate_path != "/etc/letsencrypt/live/api.selleros.pro/fullchain.pem":
        raise AssertionError("EU target must reference the api.selleros.pro certificate chain path")
    if eu_tls.certificate_key_path != "/etc/letsencrypt/live/api.selleros.pro/privkey.pem":
        raise AssertionError("EU target must reference the api.selleros.pro private key path without reading it")
    eu_print_plan = _run_json(
        [
            sys.executable,
            str(SCRIPT),
            "--target-file",
            str(EU_TARGET),
            "print-plan",
        ]
    )
    if eu_print_plan["deploy_plan"]["public_base_url"] != "https://api.selleros.pro":
        raise AssertionError("EU print-plan must expose current HTTPS production URL")
    if eu_print_plan["deploy_plan"]["target_role"] != "primary_live":
        raise AssertionError("EU print-plan must expose primary_live target_role")
    if eu_print_plan["deploy_plan"]["target_lifecycle"] != "current_live":
        raise AssertionError("EU print-plan must expose current_live lifecycle")
    eu_managed_units = {
        item["name"]
        for item in eu_print_plan["deploy_plan"]["managed_systemd_units"]
        if isinstance(item, dict)
    }
    removed_spp_units = {
        "wb-core-spp-tester-schedule-tick.service",
        "wb-core-spp-tester-schedule-tick.timer",
    }
    if removed_spp_units & eu_managed_units:
        raise AssertionError(f"EU target still deploys removed SPP scheduler units: {removed_spp_units & eu_managed_units}")
    finance_backup_timer = next(
        (
            item
            for item in eu_print_plan["deploy_plan"]["managed_systemd_units"]
            if isinstance(item, dict)
            and item.get("name") == "wb-core-finance-backup-rotation.timer"
        ),
        None,
    )
    if finance_backup_timer is None:
        raise AssertionError("EU target missing repo-owned Finance backup timer")
    if finance_backup_timer.get("enable") is not True:
        raise AssertionError("Finance backup timer must remain enabled")
    if finance_backup_timer.get("restart") is not True:
        raise AssertionError(
            "Finance backup timer must start on deploy after first-policy activation"
        )
    eu_plan_routes = eu_print_plan["deploy_plan"]["nginx_public_routes"]
    if eu_plan_routes["server_names"] != ["89.191.226.88", "api.selleros.pro"]:
        raise AssertionError("EU print-plan must expose current domain and IP server_names")
    if eu_plan_routes["tls"]["configured"] is not True:
        raise AssertionError("EU print-plan must expose configured managed TLS")
    if eu_print_plan["deploy_plan"]["target_action_blockers"]:
        raise AssertionError(
            f"EU print-plan must have no target action blockers, got {eu_print_plan['deploy_plan']['target_action_blockers']}"
        )

    with TemporaryDirectory(prefix="hosted-current-live-invariant-smoke-") as tmp:
        invariant_dir = Path(tmp)
        missing_domain = _write_current_live_fixture(
            invariant_dir / "missing_domain.json",
            server_names=["89.191.226.88"],
        )
        missing_tls = _write_current_live_fixture(
            invariant_dir / "missing_tls.json",
            tls=None,
        )
        ip_http_only = _write_current_live_fixture(
            invariant_dir / "ip_http_only.json",
            public_base_url="http://89.191.226.88",
        )
        _assert_current_live_invariant_failure(
            [
                sys.executable,
                str(SCRIPT),
                "--target-file",
                str(missing_domain),
                "deploy",
                "--allow-dirty",
            ],
            required_fragments=[
                "current live EU target must publish `https://api.selleros.pro`",
                "required server_names: `89.191.226.88`, `api.selleros.pro`",
                "nginx_public_routes.server_names",
            ],
        )
        _assert_current_live_invariant_failure(
            [
                sys.executable,
                str(SCRIPT),
                "--target-file",
                str(missing_tls),
                "apply-nginx-routes",
            ],
            required_fragments=[
                "required TLS: `listen 443 ssl` with LetsEncrypt paths",
                "nginx_public_routes.tls=<missing>",
            ],
        )
        _assert_current_live_invariant_failure(
            [
                sys.executable,
                str(SCRIPT),
                "--target-file",
                str(ip_http_only),
                "deploy-and-verify",
                "--allow-dirty",
                "--skip-refresh",
            ],
            required_fragments=[
                "current live EU target must publish `https://api.selleros.pro`",
                "public_base_url=http://89.191.226.88",
            ],
        )

    print(f"public_route_manifest: ok -> {len(routes)} routes")
    print("public_route_render: ok -> feedbacks and supply prefixes included")
    print("public_route_apply_idempotent: ok")
    print("public_route_server_names: ok -> explicit active IP host names rendered")
    print("public_route_tls: ok -> explicit managed 443 ssl block rendered")
    print("public_route_deploy_dry_run: ok")
    print("public_route_eu_target_https_domain: ok -> api.selleros.pro + TLS configured")
    print("current_live_publication_invariant: ok -> bad current-live targets fail before mutation")


@contextmanager
def _day_listener(location: str, upstream: str):
    """Also exercise the rendered location over the wire where nginx is installed."""
    from apps.sheet_vitrina_v1_web_vitrina_browser_smoke import _reserve_free_port

    nginx = shutil.which("nginx")
    if not nginx:
        print("day_indicator: nginx unavailable, checking rendered routing and app permissions separately")
        yield upstream
        return
    with TemporaryDirectory(prefix="day-nginx-") as tmp:
        port = _reserve_free_port()
        (Path(tmp) / "logs").mkdir()
        (Path(tmp) / "nginx.conf").write_text(
            f"""daemon off; master_process off; pid nginx.pid; error_log stderr;
events {{}}
http {{
    access_log off;
    client_body_temp_path body; proxy_temp_path proxy;
    fastcgi_temp_path fastcgi; uwsgi_temp_path uwsgi; scgi_temp_path scgi;
    server {{
        listen 127.0.0.1:{port};
        location / {{ return 404; }}
{location}
    }}
}}
""", encoding="utf-8",
        )
        process = subprocess.Popen([nginx, "-p", tmp + "/", "-c", "nginx.conf", "-e", "stderr"])
        try:
            deadline = time.monotonic() + 5
            while True:
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=1):
                        break
                except OSError:
                    if process.poll() is not None or time.monotonic() >= deadline:
                        raise
                    time.sleep(0.05)
            yield f"http://127.0.0.1:{port}"
        finally:
            process.terminate()
            process.wait(timeout=5)


def _check_day_indicator_read(manifest: dict, path: str) -> None:
    from apps.sheet_vitrina_v1_auto_refresh_tick import _build_web_auth_cookie
    from apps.sheet_vitrina_v1_web_vitrina_browser_smoke import LocalWebVitrinaFixtureServer
    from apps.vitrina_day_indicator_smoke import at
    from packages.application.vitrina_day_indicator import observe

    server = LocalWebVitrinaFixtureServer(with_ready_snapshot=False)
    auth = {"WB_CORE_WEB_AUTH_REQUIRED": "1", "WB_CORE_WEB_AUTH_USERNAME": "fixture",
            "WB_CORE_WEB_AUTH_PASSWORD_HASH": "configured", "WB_CORE_WEB_AUTH_SESSION_SECRET": "offline"}
    with server as upstream, patch.dict(os.environ, auth):
        block = hosted_runtime.render_nginx_public_route_block(manifest, proxy_pass_url=upstream)
        location = _exact_location_block(block, path)
        if (block.count(f"location = {path} {{") != 1 or f"proxy_pass {upstream};" not in location
                or "if ($request_method != GET) { return 405; }" not in location):
            raise AssertionError("Day indicator must reject non-GET methods before proxying")
        expected = observe(server.runtime_dir, at("08:00", 17))
        cookies = {}
        for section in ("vitrina", "settings"):
            server.entrypoint.runtime.save_sheet_vitrina_user(dict(
                user_id=section, username=section, display_name=section, role="operator", is_active=True,
                allowed_sections=[section], password_hash="unused", created_at="2026-01-01T00:00:00Z",
                updated_at="2026-01-01T00:00:00Z"))
            cookies[section] = _build_web_auth_cookie({**auth, "WB_CORE_WEB_AUTH_USERNAME": section})

        with _day_listener(location, upstream) as public:
            def check(status, section=None, *, method="GET", suffix=""):
                client = HTTPConnection(public.removeprefix("http://"), timeout=5)
                try:
                    client.request(method, path + suffix, headers={"Cookie": cookies[section]} if section else {})
                    response = client.getresponse()
                    body = response.read()
                    if response.status != status:
                        raise AssertionError(f"{method} {path + suffix} expected {status}, got {response.status}")
                    if status != 200 and (b'"main"' in body or b'"finance"' in body):
                        raise AssertionError("Day indicator leaked to a denied request")
                    if status == 200 and (json.loads(body) != expected or
                                          response.getheader("Cache-Control") != "private, no-store"):
                        raise AssertionError("Day indicator must return both private projections without caching")
                finally:
                    client.close()

            check(401)
            check(403, "settings")
            check(200, "vitrina")
            if public != upstream:
                check(405, "vitrina", method="POST")
                check(405, "vitrina", method="HEAD")
                check(404, "vitrina", suffix="/extra")
                print("day_indicator: nginx -> authenticated Vitrina GET, 401/403/405/404 verified")


def _run_json(command: list[str]) -> dict[str, object]:
    result = subprocess.run(command, cwd=ROOT, check=False, capture_output=True, text=True)
    if result.returncode != 0:
        raise AssertionError(
            "command failed: "
            + " ".join(command)
            + f"\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
    payload = json.loads(result.stdout)
    if not isinstance(payload, dict):
        raise AssertionError("runner must emit a JSON object")
    return payload


def _exact_location_block(rendered: str, path: str) -> str:
    marker = f"    location = {path} {{\n"
    start = rendered.find(marker)
    if start < 0:
        raise AssertionError(f"rendered nginx block is missing exact location {path}")
    end = rendered.find("    }\n", start)
    if end < 0:
        raise AssertionError(f"rendered nginx block has unterminated exact location {path}")
    return rendered[start : end + len("    }\n")]


def _write_current_live_fixture(
    path: Path,
    *,
    public_base_url: str = "https://api.selleros.pro",
    server_names: list[str] | None = None,
    tls: dict[str, object] | None | bool = True,
) -> Path:
    nginx_public_routes: dict[str, object] = {
        "server_config_path": "/tmp/wb-core-current-live-invariant-smoke-nginx.conf",
        "backup_dir": "/tmp",
        "test_command": "nginx -t",
        "reload_command": "systemctl reload nginx",
        "manifest_path": "artifacts/registry_upload_http_entrypoint/nginx/public_route_allowlist.json",
        "server_names": server_names or ["89.191.226.88", "api.selleros.pro"],
    }
    if tls is True:
        nginx_public_routes["tls"] = {
            "listen": ["443 ssl"],
            "certificate_path": "/etc/letsencrypt/live/api.selleros.pro/fullchain.pem",
            "certificate_key_path": "/etc/letsencrypt/live/api.selleros.pro/privkey.pem",
        }
    elif isinstance(tls, dict):
        nginx_public_routes["tls"] = tls

    path.write_text(
        json.dumps(
            {
                "target_status": "active",
                "target_role": "primary_live",
                "target_lifecycle": "current_live",
                "mutation_policy": "routine_writes_allowed",
                "host_ip": "89.191.226.88",
                "public_domain": "api.selleros.pro",
                "target_id": "wb_core_eu_hosted_runtime_active",
                "public_base_url": public_base_url,
                "loopback_base_url": "http://127.0.0.1:8765",
                "ssh_destination": "wb-core-eu-root",
                "target_dir": "/opt/wb-core-runtime/app",
                "service_name": "wb-core-registry-http.service",
                "restart_command": "systemctl restart wb-core-registry-http.service",
                "status_command": "systemctl status --no-pager --full wb-core-registry-http.service",
                "environment_file": "/opt/wb-ai/.env",
                "systemd_unit_directory": "/etc/systemd/system",
                "systemd_units_source_dir": "artifacts/registry_upload_http_entrypoint/systemd",
                "nginx_public_routes": nginx_public_routes,
                "managed_systemd_units": [],
                "runtime_env": {
                    "REGISTRY_UPLOAD_HTTP_HOST": "127.0.0.1",
                    "REGISTRY_UPLOAD_HTTP_PORT": "8765",
                    "REGISTRY_UPLOAD_RUNTIME_DIR": "/opt/wb-core-runtime/state",
                },
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return path


def _assert_current_live_invariant_failure(command: list[str], *, required_fragments: list[str]) -> None:
    result = subprocess.run(command, cwd=ROOT, check=False, capture_output=True, text=True)
    if result.returncode == 0:
        raise AssertionError(f"command unexpectedly succeeded: {' '.join(command)}")
    output = result.stdout + result.stderr
    for fragment in required_fragments:
        if fragment not in output:
            raise AssertionError(
                f"current-live invariant failure missing {fragment!r}; output was:\n{output}"
            )


if __name__ == "__main__":
    main()
