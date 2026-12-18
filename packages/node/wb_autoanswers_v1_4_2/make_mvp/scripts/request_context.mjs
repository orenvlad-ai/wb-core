// Only the server request boundary uses this projection. Contracts and frozen
// evaluator inputs remain intact, including all evidence and runtime checks.
import {createHash} from "node:crypto";
import {loadStaticContexts} from "../frozen_bundle/tools/build_context.mjs";
import {currentIssueRule, currentRoutePolicy} from "./context_policy_projection.mjs";
import {OWNER_POLICY_VERSION} from "./owner_policy.mjs";

export const REQUEST_CONTEXT_VERSION = "wb-request-context-2026-12-18-v3";
const tag = (name, value) => `<${name}>\n${JSON.stringify(value)}\n</${name}>`;
const hash = value => createHash("sha256").update(value).digest("hex");
const equal = (a, b) => JSON.stringify(a) === JSON.stringify(b);

function compactReview(input) {
  if (!input?.review) return input;
  const value = structuredClone(input);
  const r = value.review;
  const joined = [r.text, r.pros ? `Плюсы: ${r.pros}` : "", r.cons ? `Минусы: ${r.cons}` : ""].filter(Boolean).join("\n");
  // Remove only a byte-for-byte reconstructible duplicate, never a different
  // normalized representation or source text, tags, history, or media findings.
  if (r.normalized_text === joined) delete r.normalized_text;
  return value;
}

function safeFragments(items = []) {
  return items.map(({allowed_routes, ...facts}) => ({...facts,
    ...(facts.decision_rule ? {decision_rule: currentIssueRule(facts.code, facts.decision_rule)} : {})
  }));
}

export async function buildOptimizedInput(role, request) {
  const contexts = await loadStaticContexts();
  const projected = {...request, review_input: compactReview(request.review_input)};
  // These are historical routing instructions/examples, not buyer evidence.
  // Owner policy is the sole routing authority in the server request.
  if (projected.route_policy) projected.route_policy = currentRoutePolicy(projected.route_policy);
  delete projected.approved_examples;
  if (projected.issue_playbook) projected.issue_playbook = {
    ...projected.issue_playbook, issues: safeFragments(projected.issue_playbook.issues)
  };
  if (projected.playbook_fragments) projected.playbook_fragments = safeFragments(projected.playbook_fragments);
  let shared = {context_version: REQUEST_CONTEXT_VERSION, owner_policy_version: OWNER_POLICY_VERSION};
  let dynamic = projected;
  if (role === "classifier") {
    const {review_input, product_context = {}, ...common} = projected;
    const {line_contexts, sku_match, ...universal_product_context} = product_context;
    // Positive rules already occur once in taxonomy_context. Do not send a
    // second copy in issue_playbook.
    if (common.issue_playbook) {
      const {positive_signals, ...uniquePlaybook} = common.issue_playbook;
      // Keep one label and group per issue in the taxonomy. Do not discard
      // extra or differing facts if either catalogue changes independently.
      const catalogue = new Map((common.taxonomy_context?.negative_issues || []).map(item => [item.code, item]));
      uniquePlaybook.issues = uniquePlaybook.issues.map(({code, label, group, ...rules}) => {
        const entry = catalogue.get(code);
        return {code, ...(entry?.label !== label ? {label} : {}),
          ...(entry?.group !== group ? {group} : {}), ...rules};
      });
      common.issue_playbook = uniquePlaybook;
    }
    shared = {...shared, ...common, universal_product_context};
    dynamic = {review_input, product_line_context: line_contexts, ...(sku_match ? {sku_match} : {})};
  } else if (role !== "rewrite") {
    const universal = contexts.productContext.universal_facts.map(item => ({...item, source: "universal"}));
    const guidance = contexts.playbook.positive_signals;
    shared = {...shared, universal_product_facts: universal, positive_guidance_catalog: guidance};
    if (Array.isArray(projected.product_facts)) {
      dynamic = {...dynamic,
        product_facts: projected.product_facts.filter(fact => !universal.some(item => equal(item, fact))),
        universal_product_fact_ids: projected.product_facts.filter(fact => universal.some(item => equal(item, fact))).map(item => item.id)
      };
    }
    if (Array.isArray(projected.positive_guidance)) {
      dynamic = {...dynamic,
        positive_guidance: projected.positive_guidance.filter(item => !guidance.some(known => equal(known, item))),
        positive_guidance_codes: projected.positive_guidance.filter(item => guidance.some(known => equal(known, item))).map(item => item.code)
      };
    }
  }
  if (role === "rewrite") return {cacheable: false, static_prefix_hash: null,
    input: `${tag("static_context_json", shared)}\n${tag("request_json", dynamic)}`};
  const staticText = tag("static_context_json", shared);
  return {cacheable: true, static_prefix_hash: hash(staticText), input: [{type: "message", role: "user", content: [
    {type: "input_text", text: staticText, prompt_cache_breakpoint: {mode: "explicit"}},
    {type: "input_text", text: tag("request_json", dynamic)}
  ]}]};
}
