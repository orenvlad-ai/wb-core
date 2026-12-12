import assert from "node:assert/strict";
import test from "node:test";
import {createHash} from "node:crypto";
import {applyRouteGuards, assertGuardInvariants} from "../scripts/route_guard.mjs";
import {chatDecision, OWNER_POLICY_MARKER, ownerPolicyInstructions} from "../scripts/owner_policy.mjs";
import {buildWriterRequest, readJson} from "../scripts/build_context.mjs";
import {normalizeTelegramInput} from "../scripts/normalizer.mjs";
import {runDraftGuard} from "../scripts/draft_guard.mjs";
import {selectApprovedFallback} from "../scripts/fallback.mjs";
import {runJob} from "../scripts/orchestrator.mjs";
import {MemoryStore} from "../scripts/memory_store.mjs";
import {createFixtureRunner, loadScenarios} from "./fixture_runtime.mjs";
const scenarios = await loadScenarios();
const productContext = await readJson("contracts/product_context.json");
const evidence = text => [{source_type: "review_text", source_ref: "review.text", excerpt: text, observed_fact: text}];
function classification(code, text, route = "public_only", patch = {}) {
  return {review_mode: "negative", publication_action: "reply", primary_issue: code,
    primary_issue_subtype: null, issues: [{code, confidence: 0.95, evidence: evidence(text)}],
    route, route_reason: `Фактическое основание: ${text} ${OWNER_POLICY_MARKER}`,
    positive_signals: [], primary_positive_signal: null, risk_flags: [], media_status: "none",
    text_image_consistency: "not_applicable", classification_confidence: 0.95,
    required_evidence: [], seller_investigation_subject: route === "seller_chat",
    evidence_potential: route === "seller_chat", ...patch};
}
function guarded(c) {
  const out = applyRouteGuards(c).classification;
  assert.deepEqual(assertGuardInvariants(out), []);
  return out;
}
test("new semantic decisions are not reclassified by the old phrase dictionary", () => {
  const cases = [
    ["SPONTANEOUS_BREAKAGE", "Треснуло спустя 3 дня пользования", "public_only"],
    ["SPONTANEOUS_BREAKAGE", "Прослужило неделю и треснуло", "public_only"],
    ["SPONTANEOUS_BREAKAGE", "Достал телефон из кармана, на стекле трещина", "public_only"],
    ["SPONTANEOUS_BREAKAGE", "Наклеила, ходила с ним три дня, потом треснуло", "public_only"],
    ["SPONTANEOUS_BREAKAGE", "Треснувшее на пол экрана пришло", "wb_return"],
    ["SPONTANEOUS_BREAKAGE", "Стекло пришло лопнутое", "wb_return"],
    ["MISSING_PARTS", "Пустая коробка пришла", "wb_return"],
    ["PRIVACY", "От антишпиона одно название", "public_only"],
    ["PRIVACY", "С первого использования экран полностью виден сбоку, затемнения вообще нет", "wb_return"],
    ["INSTALL_MECHANISM", "Механизм не работает, но вручную всё наклеил успешно, результатом доволен", "public_only"],
    ["INSTALL_MECHANISM", "Механизм отказал, наклеить стекло не получилось", "wb_return"],
    ["ADHESION", "Пузыри не удалось убрать, стекло в итоге выкинули", "wb_return"],
    ["SPONTANEOUS_BREAKAGE", "Носил месяц, треснуло, выкинул стекло", "public_only"],
    ["ADHESION", "Сначала не клеилось, потом прижал, теперь держится, всё хорошо", "public_only"],
    ["DEFECT_OUT_OF_BOX", "Было разбито. Возврат уже завершён, деньги получил, вопросов нет", "public_only"]
  ];
  for (const [code, text, route] of cases) assert.equal(guarded(classification(code, text, route)).route, route, text);
});
test("independent device and injury risk wins even over a post-use public decision", () => {
  for (const code of ["DEVICE_DAMAGE_CLAIM", "INJURY_CLAIM"]) {
    const c = classification("SPONTANEOUS_BREAKAGE", "Через неделю разбилось, пострадал экран", "public_only");
    c.issues.push({code, evidence: evidence("Пострадал экран телефона или человек")});
    assert.equal(guarded(c).route, "wb_return");
  }
  for (const flag of ["device_damage", "injury"])
    assert.equal(guarded(classification("SPONTANEOUS_BREAKAGE", "Треснуло", "public_only", {risk_flags: [flag]})).route, "wb_return");
  assert.equal(guarded(classification("WB_REFUND_STATUS", "Заявка подана, денег пока нет", "wb_return")).route, "wb_support");
  const conflict = classification("DEVICE_DAMAGE_CLAIM", "Экран разбит", "wb_return");
  conflict.issues.push({code: "WB_REFUND_STATUS", evidence: evidence("Деньги не пришли")});
  assert.throws(() => applyRouteGuards(conflict), /OWNER_POLICY_CONFLICT/);
});
test("chat needs a missing fact and two different possible actions", () => {
  const base = classification("MISSING_PARTS", "Неполный комплект", "seller_chat");
  assert.ok(assertGuardInvariants(base).includes("OWNER_CHAT_DECISION_REQUIRED"));
  const decision = {missing_fact: "Какого предмета не хватило?", outcomes: [
    {answer: "Отсутствовало само стекло", route: "wb_return"},
    {answer: "Отсутствовала салфетка, стекло есть", route: "public_only"}]};
  const valid = {...base, route_reason: `${base.route_reason} <chat_decision>${JSON.stringify(decision)}</chat_decision>`};
  assert.deepEqual(chatDecision(valid), decision);
  assert.equal(guarded(valid).route, "seller_chat");
  decision.outcomes[1].route = "wb_return";
  assert.ok(assertGuardInvariants({...valid, route_reason: `${base.route_reason} <chat_decision>${JSON.stringify(decision)}</chat_decision>`}).includes("OWNER_CHAT_DECISION_REQUIRED"));
  assert.ok(assertGuardInvariants({...valid, seller_investigation_subject: false}).some(error => error.startsWith("G002")));
});
test("positive action and conflicting media fail closed before generation", () => {
  assert.ok(assertGuardInvariants(classification("INSTALL_MECHANISM", "В итоге доволен", "wb_return", {review_mode: "positive"})).includes("OWNER_POSITIVE_ACTION_CONFLICT"));
  assert.ok(assertGuardInvariants(classification("SPONTANEOUS_BREAKAGE", "Треснуло", "public_only", {text_image_consistency: "conflicting"})).includes("OWNER_MEDIA_FACTS_CONFLICT"));
});
test("writer keeps selected action, required praise, and contextual No Frame fact", async () => {
  const text = "Хорошее стекло, но не покрывает края. Сенсор после очистки всё равно не работает";
  const input = normalizeTelegramInput({...scenarios.public_only.raw, text, seller_article: "No Frame Clean iPhone 15 / 16", nm_id: null}, productContext);
  const c = classification("TOUCH_SENSITIVITY", text, "wb_return", {review_mode: "mixed",
    positive_signals: [{code: "POS_QUALITY", confidence: 0.95, evidence: evidence("Хорошее стекло")}], primary_positive_signal: "POS_QUALITY"});
  c.issues.push({code: "SIZE_FIT", confidence: 0.95, evidence: evidence("не покрывает края")});
  const built = await buildWriterRequest(input, c);
  assert.equal(built.request.final_route, "wb_return");
  assert.deepEqual(built.request.draft_constraints.positive_signals_to_reflect, ["POS_QUALITY"]);
  assert.ok(built.request.product_facts.some(fact => fact.id === "OWNER_NOFRAME_CASE_GAP"));
  assert.ok(built.request.draft_constraints.must_include.some(text => text.includes("бортика чехла")));
  const oldLine = await buildWriterRequest({...input, product: {...input.product, seller_article: "Clean iPhone 15"}}, c);
  assert.ok(!oldLine.request.product_facts.some(fact => fact.id === "OWNER_NOFRAME_CASE_GAP"));
});
test("mixed No Frame never loses specific praise in the shortcut", async () => {
  const s = structuredClone(scenarios.public_only);
  s.raw = {...s.raw, text: "Стекло отличное, покупаю повторно, но оставляет большой зазор по краям", seller_article: "No Frame Clean iPhone 15 / 16", nm_id: null};
  s.classification = {...s.classification, review_mode: "mixed", route: "seller_chat", primary_issue: "SIZE_FIT", issue_codes: ["SIZE_FIT"]};
  s.drafts = ["Здравствуйте. Спасибо за высокую оценку стекла и повторный выбор. В No Frame предусмотрен небольшой отступ для бортика чехла, чтобы чехол не поддевал край стекла."];
  const baseRunner = createFixtureRunner(s);
  const store = new MemoryStore();
  const result = await runJob(s.raw, {store, roleRunner: async args => {
    const response = await baseRunner(args);
    if (args.role === "classifier") {
      response.output.positive_signals = ["POS_QUALITY", "POS_REPEAT_PURCHASE"].map(code => ({code, confidence: 0.95, evidence: evidence(s.raw.text)}));
      response.output.primary_positive_signal = "POS_QUALITY";
    } else if (args.role === "writer") {
      assert.equal(args.request.final_route, "public_only");
      response.output.covered_positive_codes = ["POS_QUALITY", "POS_REPEAT_PURCHASE"];
    } else if (args.role === "validator") assert.equal(args.request.draft.draft_reply, s.drafts[0]);
    return response;
  }});
  assert.equal(result.model_calls_this_run, 3);
  assert.equal(result.result.route, "public_only");
  assert.equal(result.result.final_reply, s.drafts[0]);
  assert.deepEqual(result.result.positive_signals, ["POS_QUALITY", "POS_REPEAT_PURCHASE"]);
  assert.equal((result.result.final_reply.match(/Спасибо/gu) || []).length, 1);
  assert.equal((await store.listCaseCodes()).length, 0);
  const audit = await store.getAudit(result.idempotency_key);
  assert.ok(JSON.stringify(audit).includes(createHash("sha256").update(s.drafts[0]).digest("hex")));
});
test("missing praise is rejected instead of appending another thank-you", () => {
  const request = {final_route: "public_only", case_code: null, draft_constraints: {positive_signals_to_reflect: ["POS_QUALITY"]}};
  const draft = {route: "public_only", case_code: null, applied_cta: "none", requested_materials: [], draft_reply: "Здравствуйте. В No Frame предусмотрен отступ для чехла.", covered_positive_codes: []};
  assert.ok(runDraftGuard(draft, request).includes("POSITIVE_COVERAGE_MISSING"));
  assert.ok(runDraftGuard({...draft, covered_positive_codes: ["POS_QUALITY", "POS_QUALITY"]}, request).includes("POSITIVE_COVERAGE_DUPLICATE"));
  const c = classification("SIZE_FIT", "Хорошее стекло, но маленькое", "public_only", {review_mode: "mixed", positive_signals: [{code: "POS_QUALITY"}, {code: "POS_REPEAT_PURCHASE"}]});
  const library = {approval_status: "approved", fallbacks: [{id: "partial", owner_approval_status: "approved_owner_decision", route: "public_only", review_mode: "mixed", issue_codes: ["SIZE_FIT"], positive_signal_codes: ["POS_QUALITY"], reply: "Здравствуйте. Спасибо за оценку качества."}]};
  assert.throws(() => selectApprovedFallback(library, c, "public_only", null), /NO_APPROVED_FALLBACK/);
});
test("all role instructions contain stage, resolution, bounded chat and final-prose rules", () => {
  for (const role of ["classifier", "writer", "validator", "rewrite"]) {
    const instructions = ownerPolicyInstructions(role);
    assert.ok(instructions.includes(OWNER_POLICY_MARKER));
    for (const fragment of ["пользования", "отсутствия затемнения", "вручную", "выброшено", "No Frame", "Статус", "причин вообще"]) assert.ok(instructions.includes(fragment), `${role}: ${fragment}`);
  }
  assert.ok(ownerPolicyInstructions("classifier").includes("<chat_decision>"));
  assert.ok(ownerPolicyInstructions("validator").includes("точный окончательный текст"));
});
