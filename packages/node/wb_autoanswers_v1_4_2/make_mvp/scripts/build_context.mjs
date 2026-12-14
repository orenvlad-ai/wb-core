import {
  buildClassifierRequest, buildRewriteRequest, buildValidatorRequest,
  defaultDraftConstraints, generateCaseCode, loadStaticContexts, readJson
} from "../frozen_bundle/tools/build_context.mjs";
import {applyRouteGuards} from "./route_guard.mjs";
import {isOwnerDecision, OWNER_POLICY_VERSION} from "./owner_policy.mjs";
import {noframeSizeComplaint} from "./noframe_gap_policy.mjs";

export {buildClassifierRequest, buildRewriteRequest, buildValidatorRequest, readJson};

// Compose the writer only after the final decision. The frozen builder performs
// a second route selection internally, so it cannot be used for this operation.
export async function buildWriterRequest(reviewInput, rawClassification) {
  const contexts = await loadStaticContexts();
  const guard = applyRouteGuards(rawClassification, reviewInput);
  const classification = guard.classification;
  const finalRoute = classification.route;
  const codes = new Set((classification.issues || []).map(item => item.code));
  const positives = new Set((classification.positive_signals || []).map(item => item.code));
  const text = reviewInput.review.normalized_text.toLowerCase();
  const line = reviewInput.product.line;
  const productFacts = contexts.productContext.universal_facts.map(item => ({...item, source: "universal"}));
  (contexts.productContext.line_contexts?.[line]?.confirmed_facts || []).forEach((fact, index) => {
    productFacts.push({id: `LINE_${line.toUpperCase()}_${index + 1}`, fact, source: "product_line"});
  });
  if (noframeSizeComplaint(reviewInput, classification)) productFacts.push({id: "OWNER_NOFRAME_CASE_GAP",
    fact: "В линейке No Frame стекло чуть меньше экрана: небольшой отступ по периметру оставляет место для бортика чехла, чтобы он не поддевал край. Это не подтверждает, что любой описанный большой зазор нормален.", source: "product_line"});
  const constraints = defaultDraftConstraints(classification, finalRoute);
  if (isOwnerDecision(classification)) {
    constraints.target_chars = "Достаточно для ответа, без минимальной длины; обычно до 550";
    constraints.must_include.push(`Следовать актуальным правилам ${OWNER_POLICY_VERSION}. Коротко обработать все существенные темы, похвалу отразить один раз перед проблемой.`);
  }
  if (noframeSizeComplaint(reviewInput, classification)) constraints.must_include.push("Объяснить назначение небольшого отступа No Frame для бортика чехла, не объявлять любой зазор нормой и не подменять этим самостоятельную проблему.");
  const examples = contexts.approvedExamples.examples.filter(example => {
    if (example.route !== finalRoute || (example.issue_subtype && example.issue_subtype !== classification.primary_issue_subtype)) return false;
    if (!example.issue_codes.every(code => codes.has(code))) return false;
    if (example.case_id === "A03" && !/(как|где).{0,30}(написать|связаться).{0,30}продав/.test(text)) return false;
    if (example.case_id === "A08" && !/(реш|выслал|новое|новое стекло|всё хорошо)/.test(text)) return false;
    return true;
  }).slice(0, 3);
  return {request: {
    request_schema_version: "1.0.0", review_input: reviewInput, classification,
    final_route: finalRoute,
    case_code: finalRoute === "seller_chat" ? generateCaseCode(reviewInput.review.review_id, reviewInput.review.review_version) : null,
    product_facts: productFacts,
    playbook_fragments: contexts.playbook.issues.filter(item => codes.has(item.code)).map(item => ({
      code: item.code, label: item.label, allowed_routes: item.allowed_routes,
      decision_rule: item.decision_rule, potential_evidence: item.potential_evidence,
      prohibited_claims: item.prohibited_claims
    })),
    positive_guidance: contexts.playbook.positive_signals.filter(item => positives.has(item.code)),
    approved_examples: examples, draft_constraints: constraints
  }, guard_events: guard.events};
}
