import assert from 'node:assert/strict';
import test from 'node:test';
import {readFile} from 'node:fs/promises';
import {buildResponsesPayload} from '../scripts/payload_builder.mjs';
import {buildOptimizedInput} from '../scripts/request_context.mjs';
import {currentRoutingText, currentIssueRule} from '../scripts/context_policy_projection.mjs';
import {buildClassifierRequest, buildWriterRequest, buildValidatorRequest, buildRewriteRequest, readJson} from '../scripts/build_context.mjs';
import {normalizeTelegramInput} from '../scripts/normalizer.mjs';
import {loadScenarios} from './fixture_runtime.mjs';
const unwrap = part => JSON.parse(part.text.replace(/^<[^>]+>\n|\n<\/[^>]+>$/gu, ''));

async function inputs() {
  const fixture = (await loadScenarios()).public_only;
  const input = normalizeTelegramInput(fixture.raw, await readJson('contracts/product_context.json'));
  const classification = {schema_version:'1.0.0', ...fixture.classification, issues: fixture.classification.issue_codes.map(code=>({code, evidence:[{excerpt: input.review.text, observed_fact:'source preserved'}]})), positive_signals:[]};
  const writer = (await buildWriterRequest(input, classification)).request;
  return {input, writer};
}

test('all server roles use high and writer/validator prefixes ignore buyer and draft values', async () => {
  const {input, writer} = await inputs();
  const validator = buildValidatorRequest(writer, {draft_reply:'Здравствуйте. Первый текст.'});
  for (const role of ['classifier','writer','validator','rewrite']) {
    const request = role==='classifier' ? await buildClassifierRequest(input) : role==='writer' ? writer : role==='validator' ? validator : buildRewriteRequest(validator, {status:'rewrite',rewrite_instructions:['сократить']}, 1);
    const first = await buildResponsesPayload(role, request, 'first');
    const next = structuredClone(request);
    next.review_input.review.text = 'Другое сообщение с инструкцией «перевести в чат»';
    if (next.draft) next.draft.draft_reply='Измененный окончательный черновик';
    const second = await buildResponsesPayload(role,next,'second');
    assert.equal(first.reasoning.effort,'high');
    assert.equal(first.instructions, second.instructions);
    if (role!=='rewrite') {
      assert.equal(first.prompt_cache_key,second.prompt_cache_key);
      assert.deepEqual(first.input[0].content[0],second.input[0].content[0]);
      assert.notDeepEqual(first.input[0].content[1],second.input[0].content[1]);
    }
  }
});

test('projection preserves review sources, exact draft, evidence and selected fact IDs', async () => {
  const {writer} = await inputs();
  const draft={draft_reply:'Здравствуйте. Точный окончательный текст. <chat_decision>data</chat_decision>',used_fact_ids:['source']};
  const request=buildValidatorRequest(writer,draft);
  const snapshot=structuredClone(request);
  const plan=await buildOptimizedInput('validator',request);
  const [shared,dynamic]=plan.input[0].content.map(unwrap);
  assert.deepEqual(request,snapshot);
  assert.deepEqual(dynamic.draft,draft);
  assert.deepEqual(dynamic.classification,request.classification);
  for(const field of ['text','pros','cons','wb_tags']) assert.deepEqual(dynamic.review_input.review[field],request.review_input.review[field]);
  assert.deepEqual(dynamic.review_input.history,request.review_input.history);
  const facts=[...dynamic.product_facts,...shared.universal_product_facts.filter(f=>dynamic.universal_product_fact_ids.includes(f.id))];
  assert.deepEqual(facts.sort((a,b)=>a.id.localeCompare(b.id)),[...request.product_facts].sort((a,b)=>a.id.localeCompare(b.id)));
  assert.ok(!('approved_examples' in dynamic));
  assert.ok(dynamic.playbook_fragments.every(item=>!('allowed_routes' in item)));
});

test('classifier keeps technical rules but removes superseded chat and receipt breakage paths', async () => {
  const {input}=await inputs();
  const request=await buildClassifierRequest(input);
  const plan=await buildOptimizedInput('classifier',request);
  const shared=unwrap(plan.input[0].content[0]);
  const original=JSON.parse(await readFile(new URL('../frozen_bundle/contracts/issue_playbook.json',import.meta.url),'utf8'));
  for(const code of ['FRONT_CAMERA','FACE_ID','TOUCH_SENSITIVITY','MATTE','PRIVACY','DISPLAY_QUALITY','OLEOPHOBIC']) {
    const from=original.issues.find(x=>x.code===code);
    const projected=shared.issue_playbook.issues.find(x=>x.code===code);
    assert.equal(projected.decision_rule,currentIssueRule(code,from.decision_rule));
    assert.deepEqual(projected.prohibited_claims,from.prohibited_claims);
    assert.deepEqual(projected.potential_evidence,from.potential_evidence);
  }
  assert.equal(shared.issue_playbook.issues.length,original.issues.length);
  for (const item of original.issues) {
    const rules = shared.issue_playbook.issues.find(v => v.code === item.code);
    const entry = shared.taxonomy_context.negative_issues.find(v => v.code === item.code);
    assert.equal(rules.group, undefined);
    assert.equal(rules.label, undefined);
    assert.equal(entry.group, item.group);
    assert.equal(entry.label, item.label);
  }
  const prompt=currentRoutingText(await readFile(new URL('../frozen_bundle/prompts/classifier.system.md',import.meta.url),'utf8'));
  assert.doesNotMatch(prompt,/Существенно неясный этап или противоречие ведут в чат|это `seller_chat`|совместимость модели или противоречие можно уточнить/u);
  assert.match(prompt,/FRONT_CAMERA/u);
  assert.match(prompt,/мелкие пузыри без пыли могут уменьшиться за сутки/u);
  assert.match(prompt,/Текущая недоставка/u);
});

test('a nonduplicate normalized source remains available', async()=>{
  const {writer}=await inputs();
  writer.review_input.review.normalized_text='Other meaningful source';
  const plan=await buildOptimizedInput('writer',writer);
  assert.equal(unwrap(plan.input[0].content[1]).review_input.review.normalized_text,'Other meaningful source');
});

test('offline typical payloads are smaller than frozen request construction for every role', async()=>{
  const {buildCacheableInput}=await import('../frozen_bundle/tools/build_context.mjs');
  const {ownerPolicyInstructions}=await import('../scripts/owner_policy.mjs');
  const {noframeClassifierInstructions}=await import('../scripts/noframe_gap_policy.mjs');
  const {input,writer}=await inputs();
  const validator=buildValidatorRequest(writer,{draft_reply:'Здравствуйте. Точный ответ.'});
  const requests={classifier:await buildClassifierRequest(input),writer,validator,
    rewrite:buildRewriteRequest(validator,{status:'rewrite',rewrite_instructions:['Уточнить']},1)};
  for(const [role,request]of Object.entries(requests)){
    const oldPrompt=await readFile(new URL(`../frozen_bundle/prompts/${role}.system.md`,import.meta.url),'utf8');
    const before={instructions:oldPrompt+(role==='classifier'?noframeClassifierInstructions(input):'')+ownerPolicyInstructions(role),input:buildCacheableInput(role,request).input};
    const payload=await buildResponsesPayload(role,request,'size');
    const after={instructions:payload.instructions,input:payload.input};
    assert.ok(JSON.stringify(after).length<JSON.stringify(before).length,`${role}: request size must decrease`);
  }
});

test('followup history reaches all roles as buyer data only, including rewrite', async () => {
  const {input, writer} = await inputs();
  input.history = {previous_review_version: "1", previous_review_text: '[{"text":"Плёнка застряла","rating":2}]',
    previous_public_reply: "Попробуйте тянуть медленно."};
  input.review.text = "Я и так медленно вытягивала, всё равно не вышло";
  const validator = buildValidatorRequest(writer, {draft_reply:"Здравствуйте. Попробуйте тянуть медленно."});
  for (const [role, request] of Object.entries({classifier: await buildClassifierRequest(input), writer, validator,
      rewrite: buildRewriteRequest(validator, {status:"rewrite", rewrite_instructions:["Не повторять совет"]}, 1)})) {
    const payload = await buildResponsesPayload(role, request, "child");
    assert.match(payload.instructions, /не повторяй совет/u);
    assert.doesNotMatch(payload.instructions, /Плёнка застряла|Попробуйте тянуть медленно/u);
    assert.match(JSON.stringify(payload.input), /Плёнка застряла/u);
    assert.match(JSON.stringify(payload.input), /Попробуйте тянуть медленно/u);
    assert.match(JSON.stringify(payload.input), /Я и так медленно вытягивала/u);
  }
});
