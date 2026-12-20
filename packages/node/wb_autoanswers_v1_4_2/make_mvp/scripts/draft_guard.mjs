import {deterministicDraftChecks} from "../frozen_bundle/tools/draft_guard.mjs";

import {installationFacts, resolvedIssue, routingText} from "./receipt_chat_policy.mjs";

const CTA_BY_ROUTE = Object.freeze({
  public_only: "none",
  seller_chat: "seller_chat",
  wb_return: "wb_return",
  wb_support: "wb_support"
});

const EVIDENCE_WORDS = /(?:фото(?:граф(?:ию|ии|ий|ия|ии))?|видео(?:запись)?|скриншот(?:ы|а|ов)?|этикетк(?:у|и)|маркировк(?:у|и)|доказательств(?:о|а)?|материал(?:ы|ов)?)/iu;
const CHAT_CTA = /(?:^|[^\p{L}])чат(?:е|а|у|ом)?(?!\p{L})(?!\s+розыгрыша)|(?:напис|напиш|обратит|свяжит|связат|сообщит|уточнит|обращай|пишит|переходите)[а-яё]*\s+(?:пожалуйста[,\s]+)?(?:нам|с нами|продавцу|к продавцу|с продавцом|в личн)|код обращения|(?:личн[а-я]*\s+сообщени|связь\s+с\s+продавцом)/iu;
const STAGE_QUESTION = /(?:уточн|подскаж|сообщ|расскаж|напиш|выясн|опиш)[^.!?]{0,100}(?:когда|в какой момент|на каком этапе|при получении|после установки)|(?:до|при)[^.!?]{0,40}или после|(?:когда|на каком этапе|в какой момент)[^.!?]*\?/iu;
// Remove only the approved informational sentence. A separate return
// instruction, promise or second CTA must still fail the ordinary checks.
function withoutPublicGuidance(text, request) {
  const review = request.review_input?.review;
  const codes = (request.classification?.issues || []).map(item => item.code);
  const guidance = text.replace("Здравствуйте. Заявку на возврат можно оформить в разделе покупок Wildberries: выберите товар и укажите причину возврата.", "");
  if (review) {
    const source = routingText({}, review);
    const facts = installationFacts(source);
    if (facts.manual || facts.slight || resolvedIssue(source) || request.classification?.review_mode === "positive"
        || (!facts.glue && !facts.malfunction && !facts.missing && !codes.includes("MISSING_PARTS"))) {
      return guidance;
    }
  }
  return guidance
    .replace(/(?:^|[.]\s+)если\s+[^.!?]{0,95}(?:наклеить|установить|установка)[^.!?]{0,45}не (?:удается|удаётся|удалось|получилось|получится|удалась), можно оформить заявку на возврат через Wildberries\./iu, " ");
}
// Action verbs distinguish a second instruction from nominal status/context.
const RETURN_ACTION = "(?:оформи(?:те)?|оформить|оформляй(?:те)?|подай(?:те)?|подать|подавай(?:те)?|заполни(?:те)?|заполнить|направь(?:те)?|направить|отправляй(?:те)?|создай(?:те)?|создать|отправь(?:те)?|отправить)(?!\\p{L})";
const RETURN_CTA = new RegExp(`${RETURN_ACTION}.{0,35}возврат|возврат.{0,25}${RETURN_ACTION}`, "iu");
// Past action is context, not another instruction. Remove only the tightly
// bound historical infinitive; any subsequent independent CTA remains visible.
function hasReturnAction(text) {
  const historical = /(?:пришлось|удалось|успели|смогли|решили|пытались|вынуждены\s+были)\s+(?:уже\s+)?(?:оформить|подать|направить|отправить)\s+(?:(?:заявку|заявление)\s+на\s+)?возврат|возврат\s+(?:вам\s+)?(?:пришлось|удалось|успели|смогли|решили|пытались)\s+(?:оформить|подать)/giu;
  return RETURN_CTA.test(text.replace(historical, " "));
}
const SUPPORT_CTA = /(?:поддержк\w*.{0,25}(?:wildberries|wb)|(?:wildberries|wb).{0,25}поддержк|раздел\w*.{0,20}поддержк)/iu;
const EXTRA_PROMISE = /(?:деньги.{0,25}(?:вернут|возвратят|будут\s+возвращены)|(?:мы\s+)?заменим|получите.{0,25}(?:деньги|компенсац|замен)|возврат.{0,25}(?:будет\s+)?одобр|(?:wb|wildberries).{0,25}одобрит)/iu;

// The same check runs before the bounded rewrite loop and on the exact
// composed message. The validator still checks what the buyer actually said.
function acknowledgesPositive(text, signals) {
  if (/(?:^|[^\p{L}])(?:спасибо|благодар\p{L}*|рады|радует|приятно|отметили|оценили)(?!\p{L})/iu.test(text)) return true;
  return signals.length === 1 && signals[0] === "POS_INSTALLATION"
    && /(?:^|[.!?,]\s*|что\s+)(?:сначала\s+|поначалу\s+)?(?:стекло\s+)?(?:(?:легло|наклеилось|установилось)\s+(?:хорошо|ровно|легко|нормально|без проблем)|(?:хорошо|ровно|легко|нормально)\s+(?:легло|наклеилось|установилось)|установка прошла (?:хорошо|легко|успешно|без проблем))(?!\p{L})/iu.test(text);
}

/** Frozen guard plus orchestration invariants. It only adds stricter checks. */
export function runDraftGuard(draft, writerRequest) {
  const errors = [...deterministicDraftChecks(draft, writerRequest)];
  const finalRoute = writerRequest.final_route;
  if (draft.route !== finalRoute) errors.push("ROUTE_MISMATCH");
  if (draft.applied_cta !== CTA_BY_ROUTE[finalRoute]) errors.push("CTA_MISMATCH");
  if (draft.case_code !== writerRequest.case_code) errors.push("CASE_CODE_INVALID");
  if (EXTRA_PROMISE.test(draft.draft_reply) || /обязательно\s+(?:учт[её]м|передадим|проверим|исправим)/iu.test(draft.draft_reply)) errors.push("PROMISE_UNAUTHORIZED");

  const hasChatCta = CHAT_CTA.test(draft.draft_reply);
  const hasReturnCta = hasReturnAction(finalRoute === "public_only" ? withoutPublicGuidance(draft.draft_reply, writerRequest) : draft.draft_reply);
  if (finalRoute !== "seller_chat" && draft.case_code != null) errors.push("CASE_CODE_INVALID");
  if (STAGE_QUESTION.test(draft.draft_reply)) errors.push("CHAT_STAGE_QUESTION");
  const hasSupportCta = SUPPORT_CTA.test(draft.draft_reply);
  if (finalRoute === "public_only" && (hasChatCta || hasReturnCta || hasSupportCta)) errors.push("CTA_MISMATCH");
  if (finalRoute === "seller_chat" && (hasReturnCta || hasSupportCta)) errors.push("MULTIPLE_ROUTES");
  if (finalRoute === "wb_return" && (!hasReturnCta || hasChatCta || hasSupportCta)) errors.push("CTA_MISMATCH");
  if (finalRoute === "wb_support" && (!hasSupportCta || hasChatCta || hasReturnCta)) errors.push("CTA_MISMATCH");

  if (finalRoute === "seller_chat") {
    if (!hasChatCta || !/(?:^|[^\p{L}])чат(?:е)?\s+(?:с продавцом|продавца)/iu.test(draft.draft_reply)) {
      errors.push("SELLER_CHAT_INVITATION_MISSING");
    }
    if (EVIDENCE_WORDS.test(draft.draft_reply)) errors.push("SELLER_CHAT_PUBLIC_EVIDENCE_REQUEST");
    if ((draft.requested_materials || []).length !== 0) errors.push("SELLER_CHAT_PUBLIC_EVIDENCE_REQUEST");
  }

  const requiredPositive = writerRequest.draft_constraints?.positive_signals_to_reflect
    || (writerRequest.classification?.positive_signals || []).map(item => item.code);
  const coveredPositive = draft.covered_positive_codes || [];
  if (requiredPositive.some(code => !coveredPositive.includes(code))) errors.push("POSITIVE_COVERAGE_MISSING");
  if (requiredPositive.length && !acknowledgesPositive(draft.draft_reply, requiredPositive)) errors.push("POSITIVE_ACK_MISSING");
  if (new Set(coveredPositive).size !== coveredPositive.length) errors.push("POSITIVE_COVERAGE_DUPLICATE");
  // A model's coverage array is necessary but not sufficient: the semantic
  // validator checks the exact prose. Never repair this by appending praise.
  return [...new Set(errors)];
}

export {deterministicDraftChecks};
