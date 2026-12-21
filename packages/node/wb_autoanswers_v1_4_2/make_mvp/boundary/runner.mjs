#!/usr/bin/env node
/** Versioned stdin/stdout JSON boundary around the untouched frozen v1.4.2 pipeline. */

import {createHash} from "node:crypto";
import {readFile} from "node:fs/promises";
import path from "node:path";
import {fileURLToPath} from "node:url";

import {OWNER_POLICY_MARKER, OWNER_POLICY_VERSION} from "../scripts/owner_policy.mjs";
import {boundedPayload, validStandardUsage} from "./budget.mjs";
import {calculateJobCost, usageRecord} from "../scripts/cost_accounting.mjs";
import {MemoryStore} from "../scripts/memory_store.mjs";
import {explicitBrokenGlassOnArrival} from "../scripts/receipt_chat_policy.mjs";
import {runDraftGuard} from "../scripts/draft_guard.mjs";
import {
  EVALUATION_SIGNATURE, PRICING, MODEL_ID, REASONING_EFFORT,
  PROMPT_BUNDLE_VERSION
} from "../scripts/constants.mjs";
const BOUNDARY_VERSION = "wb_autoanswers_node_boundary_v1";
const here = path.dirname(fileURLToPath(import.meta.url));
const mvpRoot = path.resolve(here, "..");

function fail(code, message) {
  const error = new Error(message);
  error.code = code;
  throw error;
}

function assertEnvelope(envelope) {
  if (!envelope || typeof envelope !== "object" || Array.isArray(envelope)) fail("INVALID_ENVELOPE", "object required");
  if (envelope.boundary_version !== BOUNDARY_VERSION) fail("BOUNDARY_VERSION_MISMATCH", "unsupported boundary_version");
  if (!envelope.operation || !["verify", "run", "guard_final"].includes(envelope.operation)) fail("INVALID_OPERATION", "operation must be verify, run or guard_final");
  if (envelope.operation === "run") {
    if (!envelope.raw_input || typeof envelope.raw_input !== "object") fail("INVALID_RAW_INPUT", "raw_input object required");
    if (!envelope.processing_key) fail("PROCESSING_KEY_REQUIRED", "processing_key required");
    if (!["fixture", "live"].includes(envelope.execution_mode)) fail("INVALID_EXECUTION_MODE", "execution_mode must be fixture or live");
  }
  if (envelope.operation === "guard_final") {
    const input = envelope.guard_input;
    if (!input || typeof input !== "object" || Array.isArray(input)) fail("INVALID_GUARD_INPUT", "guard_input object required");
    for (const key of ["review_id", "review_version", "route", "reply"]) {
      if (!String(input[key] ?? "").trim()) fail("INVALID_GUARD_INPUT", `${key} required`);
    }
  }
}

const CTA_BY_ROUTE = Object.freeze({
  public_only: "none",
  seller_chat: "seller_chat",
  wb_return: "wb_return",
  wb_support: "wb_support"
});

async function guardFinal(input) {
  const draft = {
    schema_version: "1.0.0",
    review_id: String(input.review_id),
    review_version: String(input.review_version),
    route: String(input.route),
    case_code: input.case_code || null,
    draft_reply: String(input.reply),
    covered_issue_codes: input.primary_issue ? [String(input.primary_issue)] : [],
    covered_positive_codes: input.composed ? (input.positive_signals || []) : [],
    used_fact_ids: [],
    applied_cta: CTA_BY_ROUTE[String(input.route)],
    requested_materials: []
  };
  if (input.composed) {
    // Automatic replies already passed AJV in runJob. The final text may
    // differ: check each variable field against the original schema again.
    // Keep this offline path independent of the paid pipeline's dependencies.
    const {properties} = JSON.parse(await readFile(path.join(mvpRoot, "frozen_bundle/contracts/draft_reply.schema.json"), "utf8"));
    if (!properties.route.enum.includes(draft.route)
        || !properties.applied_cta.enum.includes(draft.applied_cta)
        || (draft.case_code !== null && typeof draft.case_code !== "string")
        || !draft.covered_issue_codes.every(code => properties.covered_issue_codes.items.enum.includes(code))
        || draft.draft_reply.length < properties.draft_reply.minLength
        || draft.draft_reply.length > properties.draft_reply.maxLength) {
      return {passed: false, errors: ["FINAL_DRAFT_INVALID"], reply: draft.draft_reply};
    }
  } else {
    const {assertContract} = await import("../scripts/schema_validation.mjs");
    await assertContract("draft_reply.schema.json", draft);
  }
  const writerRequest = {
    ...(input.composed ? {review_input: {review: {text: String(input.review_text || "")}}} : {}),
    draft_constraints: {positive_signals_to_reflect: draft.covered_positive_codes},
    final_route: String(input.route),
    case_code: input.case_code || null,
    classification: {
      issues: input.primary_issue ? [{code: String(input.primary_issue)}] : []
    }
  };
  const errors = runDraftGuard(draft, writerRequest);
  if (input.composed && draft.route === "seller_chat" && !explicitBrokenGlassOnArrival(String(input.review_text || ""))) {
    errors.push("RECEIPT_DAMAGE_REQUIRED");
  }
  return {passed: errors.length === 0, errors, reply: draft.draft_reply};
}

async function verifyFrozenBundle() {
  const manifest = JSON.parse(await readFile(path.join(mvpRoot, "bundle_manifest.json"), "utf8"));
  if (manifest.bundle_version !== PROMPT_BUNDLE_VERSION || manifest.evaluation_signature !== EVALUATION_SIGNATURE) {
    fail("FROZEN_IDENTITY_MISMATCH", "bundle identity mismatch");
  }
  const mismatches = [];
  for (const [relative, expected] of Object.entries(manifest.artifacts || {})) {
    const body = await readFile(path.join(mvpRoot, "frozen_bundle", relative));
    const actual = `sha256:${createHash("sha256").update(body).digest("hex")}`;
    if (actual !== expected) mismatches.push(relative);
  }
  if (mismatches.length) fail("FROZEN_HASH_MISMATCH", mismatches.join(","));
  return {artifact_count: Object.keys(manifest.artifacts || {}).length,
    execution: {model: MODEL_ID, effort: REASONING_EFFORT, pricing: PRICING.pricing_version, decision: OWNER_POLICY_VERSION}};
}

function outputText(response) {
  if (typeof response.output_text === "string" && response.output_text.trim()) return response.output_text;
  for (const item of response.output || []) {
    for (const content of item?.content || []) {
      if (typeof content?.text === "string" && content.text.trim()) return content.text;
    }
  }
  fail("OPENAI_OUTPUT_MISSING", "Responses API output text missing");
}

function liveRoleRunner(observedTrace, reservation) {
  const deadline = Date.now() + 600000;
  const signal = max => AbortSignal.timeout(Math.max(1, Math.min(max, deadline - Date.now())));
  const apiKey = String(process.env.OPENAI_API_KEY || "").trim();
  if (!apiKey) fail("OPENAI_API_KEY_MISSING", "OPENAI_API_KEY is not configured");
  const baseUrl = String(process.env.OPENAI_RESPONSES_BASE_URL || "https://api.openai.com/v1").replace(/\/+$/u, "");
  if (!Number.isFinite(reservation) || reservation <= 0 || reservation > 2) {
    fail("RESERVATION_REQUIRED", "Valid paid reservation is required");
  }
  return async ({role, payload}) => {
    const started = Date.now();
    const bounded = await boundedPayload(payload, observedTrace, reservation, async () => {
      const {model, instructions, input, text} = payload;
      const count = await fetch(`${baseUrl}/responses/input_tokens`, {
        method: "POST",
        headers: {Authorization: `Bearer ${apiKey}`, "Content-Type": "application/json"},
        body: JSON.stringify({model, instructions, input, text}),
        signal: signal(20000)
      });
      if (!count.ok) fail(`OPENAI_HTTP_${count.status}`, "Unable to count input tokens");
      const data = await count.json();
      if (!Number.isSafeInteger(data.input_tokens) || data.input_tokens <= 0) {
        fail("INPUT_COUNT_INVALID", "Missing input count");
      }
      return data.input_tokens;
    });
    if (Date.now() >= deadline) fail("PIPELINE_DEADLINE", "Pipeline deadline reached");
    const response = await fetch(`${baseUrl}/responses`, {
      method: "POST",
      headers: {Authorization: `Bearer ${apiKey}`, "Content-Type": "application/json"},
      body: JSON.stringify(bounded),
      signal: signal(240000)
    });
    const body = await response.json().catch(() => null);
    if ((response.ok || body?.usage) && !validStandardUsage(body)) {
      fail("OPENAI_RESPONSE_INVALID", "Unverified provider usage or pricing tier");
    }
    if (body?.usage) {
      observedTrace.push(usageRecord({
        role,
        responseId: body.id || null,
        usage: body.usage,
        latencyMs: Date.now() - started
      }));
    }
    if (!response.ok || !body) {
      const providerCode = String(body?.error?.code || "");
      if (providerCode === "insufficient_quota") fail("OPENAI_INSUFFICIENT_QUOTA", "Responses API quota is exhausted");
      fail(`OPENAI_HTTP_${response.status}`, `Responses API HTTP ${response.status}`);
    }
    if (body.status === "incomplete") fail("OPENAI_INCOMPLETE", "Incomplete role output");
    if (body.status !== "completed" || !body.usage) fail("OPENAI_RESPONSE_INVALID", "Missing completed response or usage");
    let parsed;
    try {
      parsed = JSON.parse(outputText(body));
    } catch (error) {
      fail("OPENAI_OUTPUT_NOT_JSON", "Invalid JSON output");
    }
    if (role === "classifier") {
      const reason = typeof parsed?.route_reason === "string"
        ? parsed.route_reason.replaceAll(OWNER_POLICY_MARKER, "").trim() : "";
      if (parsed?.owner_policy_marker !== OWNER_POLICY_MARKER || !reason || /wb-owner-policy-/iu.test(reason)) {
        fail("OWNER_DECISION_MISSING", "Classification missing or conflicting with current decision version");
      }
      // Project only the verified provider value into the legacy internal shape.
      parsed.route_reason = `${reason} ${parsed.owner_policy_marker}`;
      delete parsed.owner_policy_marker;
    }
    return {
      output: parsed,
      usage: body.usage || null,
      response_id: body.id || null,
      latency_ms: Date.now() - started
    };
  };
}

async function fixtureRoleRunner(scenarioId) {
  if (process.env.WB_AUTOANSWERS_TEST_MODE !== "1") fail("FIXTURE_MODE_BLOCKED", "fixture mode is test-only");
  const {createFixtureRunner, loadScenarios} = await import("../tests/fixture_runtime.mjs");
  const scenarios = await loadScenarios();
  const scenario = scenarios[String(scenarioId || "")];
  if (!scenario) fail("FIXTURE_NOT_FOUND", "unknown fixture scenario");
  return createFixtureRunner(scenario);
}

async function execute(envelope) {
  assertEnvelope(envelope);
  const verified = await verifyFrozenBundle();
  if (envelope.operation === "verify") return {verified};
  if (envelope.operation === "guard_final") return {verified, guard: await guardFinal(envelope.guard_input)};
  const {runJob} = await import("../scripts/orchestrator.mjs");
  const store = new MemoryStore();
  const observedTrace = [];
  const roleRunner = envelope.execution_mode === "fixture"
    ? await fixtureRoleRunner(envelope.fixture_scenario)
    : liveRoleRunner(observedTrace, envelope.reservation_usd);
  let result;
  try {
    result = await runJob(envelope.raw_input, {store, roleRunner});
  } catch (error) {
    // Semantic refusals must not enter legacy generic technical recovery.
    if (envelope.execution_mode === "live" && !error.code && error.message !== "fetch failed") {
      error.code = "OWNER_PIPELINE_INVALID";
    }
    if (observedTrace.length) {
      const partial = calculateJobCost(observedTrace, PRICING);
      error.partialUsage = partial.usage;
      error.partialCostUsd = partial.estimated_cost_usd;
      error.partialRoleCalls = observedTrace.length;
    }
    throw error;
  }
  return {
    processing_key: envelope.processing_key,
    pipeline: result,
    audit: await store.getAudit(result.idempotency_key),
    verified
  };
}

async function main() {
  try {
    const chunks = [];
    for await (const chunk of process.stdin) chunks.push(chunk);
    const envelope = JSON.parse(Buffer.concat(chunks).toString("utf8"));
    const data = await execute(envelope);
    process.stdout.write(JSON.stringify({
      boundary_version: BOUNDARY_VERSION,
      bundle_version: PROMPT_BUNDLE_VERSION,
      evaluation_signature: EVALUATION_SIGNATURE,
      ok: true,
      data
    }));
  } catch (error) {
    process.stdout.write(JSON.stringify({
      boundary_version: BOUNDARY_VERSION,
      bundle_version: PROMPT_BUNDLE_VERSION,
      evaluation_signature: EVALUATION_SIGNATURE,
      ok: false,
      error: {
        code: error.code || "NODE_BOUNDARY_ERROR",
        message: String(error.message || error),
        owner_failure: error.code?.startsWith?.("OWNER_") && error.ownerFailure
          ? {...error.ownerFailure, decision: OWNER_POLICY_VERSION} : null,
        partial_usage: error.partialUsage || null,
        partial_cost_usd: Number(error.partialCostUsd || 0),
        partial_role_calls: Number(error.partialRoleCalls || 0)
      }
    }));
    process.exitCode = 1;
  }
}

await main();
