import {
  applyRouteGuards as applyLegacyRouteGuards,
  assertGuardInvariants as assertLegacyGuardInvariants
} from "../frozen_bundle/tools/route_guard.mjs";
import {chatDecision, isOwnerDecision, OWNER_POLICY_VERSION, OWNER_POLICY_MARKER} from "./owner_policy.mjs";

// Historical callers without an owner-policy decision retain their frozen
// behavior. Runtime decisions made under the new rules must not pass through a
// second lexical classifier: absent dictionary matches are not contrary facts.
export function applyRouteGuards(classification) {
  if (!isOwnerDecision(classification)) return applyLegacyRouteGuards(classification);
  const guarded = structuredClone(classification);
  const codes = new Set([guarded.primary_issue, ...(guarded.issues || []).map(item => item.code)]);
  const events = [];
  guarded.required_evidence = (guarded.required_evidence || []).filter(item =>
    item !== "installation_video_required" && !(codes.has("TOUCH_SENSITIVITY") && item === "touch_issue_video"));
  const risk = codes.has("INJURY_CLAIM") || codes.has("DEVICE_DAMAGE_CLAIM")
    || (guarded.risk_flags || []).some(flag => ["injury", "device_damage"].includes(flag));
  // Conflicting high-priority classes require review; never silently erase one.
  if (risk && codes.has("WB_REFUND_STATUS")) throw new Error("OWNER_POLICY_CONFLICT:RISK_AND_REFUND_STATUS");
  const forced = risk ? "wb_return" : codes.has("WB_REFUND_STATUS") ? "wb_support" : null;
  if (forced && guarded.route !== forced) {
    events.push({guard_id: risk ? "G004" : "G005", from: guarded.route, to: forced,
      reason: "Независимый приоритет риска или текущего статуса заявки"});
    guarded.route = forced;
    guarded.route_reason = `${events[0].reason} ${OWNER_POLICY_MARKER}`;
  }
  if (guarded.route !== "seller_chat") {
    guarded.seller_investigation_subject = false;
    guarded.evidence_potential = false;
    guarded.required_evidence = [];
  }
  events.push({guard_id: OWNER_POLICY_VERSION, from: classification.route, to: guarded.route,
    reason: guarded.route_reason});
  return {classification: guarded, events};
}

export function assertGuardInvariants(classification) {
  if (!isOwnerDecision(classification)) return assertLegacyGuardInvariants(classification);
  const codes = new Set([classification.primary_issue, ...(classification.issues || []).map(item => item.code)]);
  const errors = [];
  const risk = codes.has("INJURY_CLAIM") || codes.has("DEVICE_DAMAGE_CLAIM")
    || (classification.risk_flags || []).some(flag => ["injury", "device_damage"].includes(flag));
  if (classification.text_image_consistency === "conflicting") errors.push("OWNER_MEDIA_FACTS_CONFLICT");
  if (classification.review_mode === "positive" && classification.route !== "public_only") errors.push("OWNER_POSITIVE_ACTION_CONFLICT");
  if (risk && classification.route !== "wb_return")
    errors.push("G004: риск травмы или повреждения устройства не направлен в wb_return");
  if (codes.has("WB_REFUND_STATUS") && classification.route !== "wb_support")
    errors.push("G005: статус возврата не направлен в wb_support");
  if (classification.route === "seller_chat") {
    if (!(classification.seller_investigation_subject && classification.evidence_potential))
      errors.push("G002: seller_chat без предмета и потенциала доказательств");
    if (!chatDecision(classification)) errors.push("OWNER_CHAT_DECISION_REQUIRED");
  }
  if (classification.primary_issue_subtype === "seller_support_no_response" && classification.route !== "seller_chat")
    errors.push("G016: оставшееся без ответа обращение не направлено в seller_chat");
  errors.push(...assertLegacyGuardInvariants(classification).filter(error => error.startsWith("G018:")));
  if (classification.primary_issue_subtype === "delivery_delay" && classification.route !== "public_only")
    errors.push("G014: завершившаяся задержка не оставлена public_only");
  if (classification.primary_issue_subtype === "promo_access_blocked" && classification.route !== "public_only")
    errors.push("G017: техническая проблема промо не получила законченный публичный совет");
  return errors;
}
