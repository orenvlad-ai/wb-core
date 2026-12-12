import assert from "node:assert/strict";
import test from "node:test";
import {runJob} from "../scripts/orchestrator.mjs";
import {MemoryStore} from "../scripts/memory_store.mjs";
import {createFixtureRunner, loadScenarios} from "./fixture_runtime.mjs";
import {noframeGapCandidate, noframeSizeComplaint, applyNoframeGapPolicy, useNoframeGapReply, NOFRAME_GAP_POLICY, NOFRAME_GAP_REPLY} from "../scripts/noframe_gap_policy.mjs";

import {buildWriterRequest, readJson} from "../scripts/build_context.mjs";
import {normalizeTelegramInput} from "../scripts/normalizer.mjs";
import {OWNER_POLICY_MARKER, ownerPolicyInstructions} from "../scripts/owner_policy.mjs";

const scenarios = await loadScenarios();
const productContext = await readJson("contracts/product_context.json");
function scenario(text = "Стекло не по размеру, меньше экрана") {
  const s = structuredClone(scenarios.public_only);
  s.raw = {...s.raw, seller_article: "No Frame Clean iPhone 15 / 16", nm_id: null, text};
  s.classification = {...s.classification, primary_issue: "SIZE_FIT", issue_codes: ["SIZE_FIT"]};
  return s;
}
function markedRunner(s, observe = () => {}) {
  const runner = createFixtureRunner(s, observe);
  return async args => {
    const response = await runner(args);
    if (args.role === "classifier") response.output.route_reason = `Предусмотренный отступ [${NOFRAME_GAP_POLICY}]`;
    return response;
  };
}

test("sole gap complaint uses approved public text, one paid classification and stable replay", async () => {
  for (const article of ["No Frame Clean iPhone 15 / 16", "No Frame Matte iPhone 17 Pro", "No Frame Anti-Spy iPhone 14 / 13 / 13Pro"]) {
    for (const text of ["Стекло меньше экрана", "Стекло не по размеру", "Не доходит до краёв экрана, остаются зазоры", "Узкое какое-то", "Отступ 5 мм, слишком большое расстояние до края"]) {
      const s = scenario(text); s.raw.seller_article = article;
      const store = new MemoryStore();
      const result = await runJob(s.raw, {store, roleRunner: markedRunner(s, ({role, payload}) => {
        assert.equal(role, "classifier");
        assert.ok(payload.instructions.includes(NOFRAME_GAP_POLICY));
      })});
      assert.equal(result.result.route, "public_only");
      assert.equal(result.result.final_reply, NOFRAME_GAP_REPLY);
      assert.match(result.result.final_reply, /No Frame \(без рамок\)/);
      assert.equal(result.result.case_code, null);
      assert.equal(result.model_calls_this_run, 1);
      assert.ok(result.estimated_cost_usd > 0);
      assert.equal(result.result.outcome, "ready");
      assert.equal((await store.listCaseCodes()).length, 0);
      const again = await runJob(s.raw, {store, roleRunner: () => { throw new Error("NO_REPEAT_CALL"); }});
      assert.equal(again.idempotent_reuse, true);
      assert.equal(again.result.final_reply, NOFRAME_GAP_REPLY);
    }
  }
});

test("other products and explicit defects cannot receive the gap template even with a mistaken model marker", async () => {
  let input, classification;
  const s = scenario();
  await runJob(s.raw, {roleRunner: async args => {
    const response = await markedRunner(s)(args);
    input = args.request.review_input;
    classification = response.output;
    return response;
  }});
  assert.equal(useNoframeGapReply(input, classification), true);
  for (const article of [null, "Clean iPhone 15", "No Frame Other iPhone 15"]) {
    assert.equal(noframeGapCandidate({...input, product: {...input.product, seller_article: article}}), false);
  }
  for (const field of ["text", "pros", "cons"]) {
    for (const text of ["Пришло не то стекло", "Вырез камеры не совпадает", "Стекло криво наклеилось", "Есть пузыри", "Треснуло и порезало палец", "Не работает сенсор", "Вместо iPhone 15 прислали для iPhone 14"]) {
      const changed = structuredClone(input); changed.review[field] = `${input.review.text}. ${text}`;
      assert.equal(useNoframeGapReply(changed, classification), false, `${field}: ${text}`);
    }
  }
  for (const patch of [{risk_flags: ["safety"]}, {classification_confidence: 0.6},
    {issues: [{code: "SIZE_FIT"}, {code: "ADHESION"}]}, {review_mode: "positive"}]) {
    const nonExact = {...input, review: {...input.review, text: "Остаются зазоры у краёв экрана"}};
    assert.equal(useNoframeGapReply(nonExact, {...classification, ...patch}), false);
  }
  for (const patch of [{status: "unclear"}, {photos: [{}]}, {video: {present: true}}]) {
    assert.equal(useNoframeGapReply({...input, media: {...input.media, ...patch}}, classification), false);
  }
  assert.equal(useNoframeGapReply({...input, review: {...input.review, wb_tags: ["неполный комплект"]}}, classification), false);
});

test("approved short complaint overrides speculative model-check chat without swallowing extra content", async () => {
  const s = scenario("Стекло не по размеру");
  s.classification.route = "seller_chat";
  s.classification.seller_investigation_subject = true;
  s.classification.evidence_potential = true;
  s.classification.required_evidence = ["installed_glass_photo", "package_label_photo"];
  let input, classification;
  const runner = createFixtureRunner(s);
  const result = await runJob(s.raw, {roleRunner: async args => {
    assert.equal(args.role, "classifier");
    const response = await runner(args);
    response.output.classification_confidence = 0.88;
    input = args.request.review_input; classification = response.output;
    return response;
  }});
  assert.equal(result.model_calls_this_run, 1);
  assert.equal(result.result.route, "public_only");
  assert.equal(result.result.final_reply, NOFRAME_GAP_REPLY);
  assert.equal(result.result.case_code, null);
  for (const field of ["text", "pros", "cons"]) {
    const review = {...input.review, [field]: `${input.review[field]} Еще одна проблема`};
    assert.equal(useNoframeGapReply({...input, review}, classification), false);
  }
  assert.equal(useNoframeGapReply(input, {...classification, issues: [{code:"SIZE_FIT"},{code:"WRONG_ITEM"}]}), false);
  assert.equal(useNoframeGapReply(input, {...classification, risk_flags:["wrong_item"]}), false);
});

test("wrong-model No Frame complaint keeps existing return route, and old line has no new instructions", async () => {
  const s = structuredClone(scenarios.wb_return);
  s.raw.seller_article = "No Frame Clean iPhone 15 / 16";
  const result = await runJob(s.raw, {roleRunner: createFixtureRunner(s)});
  assert.equal(result.result.route, "wb_return");
  assert.notEqual(result.result.final_reply, NOFRAME_GAP_REPLY);
  const old = structuredClone(scenarios.public_only);
  await runJob(old.raw, {roleRunner: createFixtureRunner(old, ({payload}) => {
    assert.ok(!payload.instructions.includes(NOFRAME_GAP_POLICY));
  })});
});

test("approved real reviews explain cases without invented coverage expectations", async () => {
  const examples = [
    ["Стекло не по размеру, по краям с каждой стороны остается большой зазор, куда будет забиваться пыль. Разочарование от стекла. Устанавливали на телефон iPhone 17pro", "negative", true],
    ["Не доходит до краев экрана, а так нормальное стекло", "mixed", false],
    ["Стекло меньше экрана", "negative", false],
    ["Хорошее стекло, но не доходит до края экрана", "mixed", false]
  ];
  for (const [text, mode, empathy] of examples) {
    const s = scenario(text); s.classification.review_mode = mode;
    s.drafts = [NOFRAME_GAP_REPLY];
    const result = await runJob(s.raw, {roleRunner: markedRunner(s)});
    assert.equal(result.model_calls_this_run, mode === "mixed" ? 3 : 1);
    assert.equal(result.result.route, "public_only");
    assert.match(result.result.final_reply, /совместимости с чехлами/);
    assert.match(result.result.final_reply, /бортика/);
    assert.match(result.result.final_reply, /No Frame \(без рамок\)/);
    assert.doesNotMatch(result.result.final_reply, /ожидали|покрытием до самых кра/);
    assert.equal(result.result.final_reply.includes("могло вас расстроить"), empathy);
  }
});


test("undersize evidence is required and oversized or shifted geometry never gets gap guidance", async () => {
  for (const text of [
    "Размер больше экрана, стекло выступает за корпус со всех сторон",
    "Стекло не по размеру: оно больше экрана",
    "Слишком большое стекло, заходит за края корпуса",
    "Размер не подходит к телефону",
    "Стекло не покрывает края, но вырез камеры смещён",
    "Маленькое стекло, вырез не совпадает с камерой",
    "Стекло меньше экрана, установилось с перекосом",
    "Чехол поддевает края и стекло отходит"
  ]) {
    const s = scenario(text);
    s.classification.route = "wb_return";
    const input = normalizeTelegramInput(s.raw, productContext);
    const c = (await createFixtureRunner(s)({role: "classifier", request: {review_input: input}, payload: {}})).output;
    c.route_reason = `Самостоятельная проблема геометрии или результата ${OWNER_POLICY_MARKER}`;
    assert.equal(noframeSizeComplaint(input, c), false, text);
    assert.equal(useNoframeGapReply(input, c), false, text);
    assert.equal(applyNoframeGapPolicy(c, input), c, text);
    const writer = await buildWriterRequest(input, c);
    assert.equal(writer.request.final_route, "wb_return", text);
    assert.ok(!writer.request.product_facts.some(fact => fact.id === "OWNER_NOFRAME_CASE_GAP"), text);
    assert.ok(!writer.request.draft_constraints.must_include.some(item => item.includes("бортика чехла")), text);
  }
});

test("colloquial small glass and approved bare size complaint remain public", async () => {
  for (const text of ["Кошмар оно мелкое", "Не по размеру", "С каждой стороны зазор, стекло совсем маленькое"]) {
    const s = scenario(text);
    s.classification.route = "wb_return";
    const result = await runJob(s.raw, {roleRunner: markedRunner(s)});
    assert.equal(result.result.route, "public_only", text);
    assert.equal(result.model_calls_this_run, 1, text);
    assert.equal(result.result.final_reply, NOFRAME_GAP_REPLY, text);
  }
});

test("oversized complaint retains return and traverses writer plus validator", async () => {
  const s = scenario("Размер больше экрана, стекло выступает за корпус со всех сторон");
  s.classification.route = "wb_return";
  s.classification.route_reason = `Описан слишком большой размер ${OWNER_POLICY_MARKER}`;
  s.drafts = ["Здравствуйте. Жаль, что размер стекла не подошёл. Вы можете оформить возврат через Wildberries."];
  const result = await runJob(s.raw, {roleRunner: createFixtureRunner(s)});
  assert.equal(result.result.route, "wb_return");
  assert.equal(result.model_calls_this_run, 3);
  assert.equal(result.result.final_reply, s.drafts[0]);
  assert.doesNotMatch(result.result.final_reply, /отступ|бортик/u);
  for (const role of ["classifier", "writer", "validator", "rewrite"]) {
    assert.match(ownerPolicyInstructions(role), /Слишком большое стекло/u);
    assert.match(ownerPolicyInstructions(role), /смещённом или несовпадающем вырезе/u);
  }
});
