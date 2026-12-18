import test from "node:test";
import assert from "node:assert/strict";
import {spawn} from "node:child_process";
import {createServer} from "node:http";
import {once} from "node:events";
import {fileURLToPath} from "node:url";
import {buildClassifierRequest, readJson} from "../scripts/build_context.mjs";
import {normalizeTelegramInput} from "../scripts/normalizer.mjs";
import {buildResponsesPayload} from "../scripts/payload_builder.mjs";
import {runJob} from "../scripts/orchestrator.mjs";
import {boundedPayload, validStandardUsage} from "../boundary/budget.mjs";
import {OWNER_POLICY_MARKER} from "../scripts/owner_policy.mjs";
import {createFixtureRunner, loadScenarios} from "./fixture_runtime.mjs";

const usage = {input_tokens: 1000, input_tokens_details: {cached_tokens: 600, cache_write_tokens: 100},
  output_tokens: 200, output_tokens_details: {reasoning_tokens: 50}, total_tokens: 1200};
const response = {usage, status: "completed", service_tier: "default"};

test("server roles pin Astra high, current policy, standard tier, no storage", async () => {
  const fixture = (await loadScenarios()).public_only;
  for (const role of ["classifier", "writer", "validator", "rewrite"]) {
    const input = normalizeTelegramInput(fixture.raw, await readJson("contracts/product_context.json"));
    const request = role === "classifier" ? await buildClassifierRequest(input) : {review_input: input};
    const body = await buildResponsesPayload(role, request, "scope");
    assert.equal(body.model, "gpt-6.3-astra");
    assert.equal(body.reasoning.effort, "high");
    assert.equal(body.service_tier, "default");
    assert.equal(body.store, false);
    assert.ok(body.instructions.includes(OWNER_POLICY_MARKER));
    assert.ok(body.max_output_tokens >= 6144);
    assert.equal(body.text.format.strict, true);
    const schema = body.text.format.schema;
    assert.equal(schema.required.includes("owner_policy_marker"), role === "classifier");
    assert.deepEqual(schema.properties.owner_policy_marker,
      role === "classifier" ? {type: "string", enum: [OWNER_POLICY_MARKER]} : undefined);
  }
});

test("corrupt usage cannot silently become a free role", () => {
  for (const invalid of [{}, {...usage, output_tokens: undefined}, {...usage, total_tokens: 40},
    {...usage, input_tokens_details: {cached_tokens: 901, cache_write_tokens: 100}}]) {
    assert.equal(validStandardUsage({...response, usage: invalid}), false);
  }
  assert.equal(validStandardUsage({...response, service_tier: "priority"}), false);
  assert.equal(validStandardUsage(response), true);
});

test("bound next role using actual spend, image count, and short-context ceiling", async () => {
  const payload = {max_output_tokens: 6144, input: [{content: [{type: "input_image"}]}]};
  const prior = [{usage, usage_reported: true, role: "classifier"}];
  const result = await boundedPayload(payload, prior, 0.20, async () => 10000);
  assert.ok(result.max_output_tokens >= 1024 && result.max_output_tokens < 2000);
  await assert.rejects(boundedPayload(payload, prior, 0.15, async () => 10000), /exceeds/);
  await assert.rejects(boundedPayload(payload, [], 2, async () => 272001), /exceeds/);
});

async function simulated(inject) {
  const fixture = (await loadScenarios()).public_only;
  fixture.classification.route_reason = OWNER_POLICY_MARKER + " Повторной попытки ещё не было.";
  const outputs = [], requests = [];
  const run = createFixtureRunner(fixture);
  await runJob(fixture.raw, {roleRunner: async arg => {
    const event = await run(arg);
    outputs.push(event.output);
    return event;
  }});
  const server = createServer(async (req, res) => {
    let text = "";
    for await (const chunk of req) text += chunk;
    const index = requests.push(JSON.parse(text)) - 1;
    const output = index === 0 ? {...outputs[index],
      route_reason: "Повторной попытки ещё не было.", owner_policy_marker: OWNER_POLICY_MARKER} : outputs[index];
    const event = inject(index, {...response, output_text: JSON.stringify(output)});
    res.setHeader("Content-Type", "application/json");
    res.end(JSON.stringify(event));
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  try {
    const child = spawn(process.execPath, [fileURLToPath(new URL("../boundary/runner.mjs", import.meta.url))],
      {env: {OPENAI_API_KEY: "local-fixture", OPENAI_RESPONSES_BASE_URL: `http://127.0.0.1:${server.address().port}`}});
    const done = once(child, "close");
    child.stdin.end(JSON.stringify({boundary_version: "wb_autoanswers_node_boundary_v1", operation: "run",
      raw_input: fixture.raw, processing_key: "scope|1|1.4.2", reservation_usd: 2, execution_mode: "live"}));
    let text = "";
    for await (const chunk of child.stdout) text += chunk;
    await done;
    return {...JSON.parse(text), requests};
  } finally { server.close(); }
}

test("live boundary sends the selected model and charges only actual standard usage", async () => {
  const result = await simulated((_, event) => event);
  assert.equal(result.ok, true, JSON.stringify(result.error));
  assert.equal(result.data.pipeline.result.versions.model, "gpt-6.3-astra");
  assert.equal(result.requests.length, 3);
  assert.ok(result.data.pipeline.result.route_reason.includes(OWNER_POLICY_MARKER));
  assert.ok(!Object.hasOwn(result.data.pipeline.result, "owner_policy_marker"));
  assert.equal(result.data.pipeline.estimated_cost_usd, 0.03492);
});

test("an echoed current marker is normalized only with a separate verified field", async () => {
  const result = await simulated((index, event) => index ? event : {...event,
    output_text: JSON.stringify({...JSON.parse(event.output_text), route_reason: "Похвала " + OWNER_POLICY_MARKER})});
  assert.equal(result.ok, true);
  assert.equal(result.data.pipeline.result.route_reason, "Похвала " + OWNER_POLICY_MARKER);
});

test("free text cannot replace or conflict with the required classifier version", async () => {
  for (const patch of [
    {owner_policy_marker: undefined, route_reason: "Объяснение " + OWNER_POLICY_MARKER},
    {owner_policy_marker: "[wb-owner-policy-2026-12-12-v1]"},
    {owner_policy_marker: "[wb-owner-policy-2026-12-14-v2]"},
    {route_reason: "Объяснение [wb-owner-policy-2026-12-12-v1]"},
    {route_reason: OWNER_POLICY_MARKER}, {route_reason: "   "}, {route_reason: null}
  ]) {
    const result = await simulated((_, event) => ({...event,
      output_text: JSON.stringify({...JSON.parse(event.output_text), ...patch})}));
    assert.equal(result.ok, false);
    assert.equal(result.error.code, "OWNER_DECISION_MISSING");
    assert.equal(result.error.partial_cost_usd, 0.01164);
    assert.equal(result.requests.length, 1);
  }
});

test("unknown usage after a paid role and truncated output keep partial spend", async () => {
  for (const [change, code, spend] of [
    [{usage: {}}, "OPENAI_RESPONSE_INVALID", 0.01164],
    [{status:"incomplete"}, "OPENAI_INCOMPLETE", 0.02328]
  ]) {
    const result = await simulated((i, item) => i === 1 ? {...item, ...change} : item);
    assert.equal(result.requests.length, 2);
    assert.equal(result.error.code, code);
    assert.equal(result.error.partial_cost_usd, spend);
  }
});

test("unreasoned classifier chat is corrected before writer; malformed writer still fails", async () => {
  const result = await simulated((_, item) => ({...item, output_text: JSON.stringify({
    ...JSON.parse(item.output_text), route: "seller_chat", seller_investigation_subject: true, evidence_potential: true
  })}));
  assert.equal(result.error.code, "OWNER_PIPELINE_INVALID");
  assert.equal(result.error.owner_failure.stage, "writer");
  assert.equal(result.error.owner_failure.cause, "JSON_SCHEMA_INVALID");
  assert.deepEqual(Object.keys(result.error.owner_failure).sort(), ["cause", "checks", "decision", "stage"]);
  assert.equal(result.error.partial_cost_usd, 0.02328);
  assert.equal(result.requests.length, 2);
});

test("three failed checks preserve codes, never the draft or validator's prose", async () => {
  const fixture = (await loadScenarios()).fallback_after_two;
  fixture.drafts = Array(3).fill(fixture.drafts[0]);
  fixture.validator_statuses = Array(3).fill("rewrite");
  const roles = [];
  const runner = createFixtureRunner(fixture, ({role}) => roles.push(role));
  await assert.rejects(runJob(fixture.raw, {roleRunner: runner}), error => {
    assert.equal(error.ownerFailure.stage, "fallback_selection");
    assert.equal(error.ownerFailure.cause, "NO_APPROVED_FALLBACK");
    assert.equal(error.ownerFailure.checks.length, 3);
    for (const check of error.ownerFailure.checks) {
      assert.equal(check.status, "rewrite");
      assert.deepEqual(check.violations, ["OTHER"]);
      assert.deepEqual(Object.keys(check).sort(), ["guards", "status", "violations"]);
    }
    assert.doesNotMatch(JSON.stringify(error.ownerFailure), /Fixture requests|Исправить нарушение/);
    return true;
  });
  assert.deepEqual(roles, ["classifier","writer","validator","rewrite","validator","rewrite","validator"]);
});
