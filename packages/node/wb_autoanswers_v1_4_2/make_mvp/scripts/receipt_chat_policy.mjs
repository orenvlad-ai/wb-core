import {OWNER_POLICY_MARKER} from "./owner_policy.mjs";

// Only input text / exact quotations can establish receipt damage. A model's
// route_reason or inferred observed_fact is not independent evidence.
export function routingText(classification, reviewInput) {
  const review = reviewInput?.review || reviewInput;
  const parts = review ? [review.text, review.pros, review.cons, ...(review.wb_tags || [])]
    : (classification.issues || []).flatMap(i => (i.evidence || [])
      .filter(e => ["review_text", "pros", "cons", "wb_tag"].includes(e.source_type)).map(e => e.excerpt));
  return [...new Set(parts.filter(Boolean))].join(". ").normalize("NFKC").toLowerCase().replaceAll("ё", "е");
}
const BREAK = /(?:разбит|разбил|тресн|трещин|треска|лопну|лопает|раскол|крошит|скол)/u;
// Require a receipt event and an existing state of the glass, not two
// independent keywords anywhere in the sentence.
const RECEIPT_WORDS = String.raw`(?:пришло|приехало|получил[аи]?|доставили|привезли|прислали|принес(?:ла)?\s+домой[,\s]+(?:вскрыл|открыл)[аи]?|при получении|при распаковке|при вскрытии|распаковал[аи]?|(?:вскрыл|открыл)[аи]?\s+(?:коробку|упаковку))`;
const BROKEN_STATE = String.raw`(?:разбит(?:ое|ым|о)|бит(?:ое|ым)|треснувш(?:ее|им)|треснутое|лопнувш(?:ее|им)|лопнутое|расколот(?:ое|ым|о)|с\s+(?:трещин(?:ой|ами)|(?:множественными\s+)?трещинами|осколками))`;
const LINK = String.raw`(?:[\s,:\-–—]+(?:(?:а\s+)?(?:там|внутри|оно|стекл(?:о|ышко))|защитное|товар|обнаружил[аи]?|увидел[аи]?|заметил[аи]?|нашел|нашла|и|что|уже|было|оказалось|мне|все|прямо|сразу|изначально|полностью|вдребезги|на пол экрана|в коробке|ко мне)){0,7}[\s,:\-–—]+`;
const BOUND_STATE = new RegExp(`(?<!\\p{L})(?:${RECEIPT_WORDS}${LINK}${BROKEN_STATE}|${BROKEN_STATE}${LINK}${RECEIPT_WORDS})(?!\\p{L})`, "u");
export function receiptChatDecision(classification, reviewInput) {
  const review = reviewInput?.review || reviewInput;
  const quoted = {...classification, issues: (classification.issues || []).map(item => ({...item,
    evidence: (item.evidence || []).filter(e => e.source_type !== "wb_tag")}))};
  const text = routingText(quoted, review ? {...review, wb_tags: []} : undefined);
  for (const sentence of text.match(/[^.!?;\n]+[?!]?/gu) || []) {
    // An interrogative or quoted hypothesis cannot independently establish receipt.
    if (sentence.endsWith("?") && !/[,—]\s*(?:что делать|как быть|как вернуть|что мне делать)/u.test(sentence)) continue;
    const clause = sentence.replace(/[!?]$/u, "");
    // An elapsed time before opening the sealed box is not time in use.
    const receipt = clause.replace(/((?:(?:вскрыл|открыл)[аи]?\s+(?:коробку|упаковку)|распаковал[аи]?))\s+через\s+(?:\d+\s+)?(?:неделю|день|дня|сутки|часа?|часов|дней)/gu, "$1");
    if (!BOUND_STATE.test(receipt)) continue;
    // The object may come before the delivery verb ("рамку привезли с трещиной").
    if (/(?:рамк|коробк|упаковк|телефон|экран|зеркал|камер|футляр|кольц|устройств|креплени|приспособлени|пленк)[а-я]*\s+(?:(?:мне|уже)\s+)?(?:получил[аи]?|привезли|прислали|доставили)\s+/u.test(receipt)
      || /стекл[а-я]*\s+(?:камеры|телефона|дисплея)|(?:разбит|бит|треснут|расколот|лопнут)[а-я]*\s+(?:окно|другое\s+изделие)/u.test(receipt)
      || /стекло\s+(?:целое|целым|в порядке|без трещин)/u.test(receipt)) continue;
    if (/(?<!\p{L})(?:если|вдруг|боюсь|боимся|боял[а-я]+|опасаюсь|опасал[а-я]+|пережива[а-я]+|показалось|лишь бы|чтобы|могло|(?:по)?думал[аи]?|неужели|надеял[ась]+|ожидал[аи]?|казалось|будто)(?!\p{L})/u.test(clause)) continue;
    if (new RegExp(`(?<!\\p{L})не\\s+${RECEIPT_WORDS}`, "u").test(clause)) continue;
    if (/(?<!\p{L})(?:не|не было)\s+(?:разбит|тресну|лопну)|(?:целое|целым)/u.test(clause)) continue;
    // Reject another damaged object even if 'glass' also occurs nearby.
    if (/(?:разбит|бит|треснувш|лопнувш|расколот|трещиной|трещинами|осколками)[а-я]*\s+(?:рамк|коробк|упаковк|телефон|экран|зеркал|камер|футляр|кольц|устройств|креплени|приспособлени|пленк)/u.test(clause)
      || /(?:рамк|коробк|упаковк|телефон|экран|зеркал|камер|футляр|кольц|устройств|креплени|приспособлени)[а-я]*\s+(?:был[аи]?\s+)?(?:разбит|тресну|лопну)/u.test(clause)) continue;
    if (/(?:коробк|упаковк|рамк|экран|телефон|диспле)[а-я]*\s+(?:уже\s+)?с\s+трещин|(?:на|у)\s+(?:коробк|упаковк|рамк|экране|телефоне|пленке|камере)/u.test(clause)) continue;
    if (/(?:наклеил|наклеила|пользовал|после установки|после наклейки|разбил[аи]?\s+стекло)/u.test(clause)) continue;
    return {basis: "protective_glass_broken_on_receipt", evidence: clause.trim()};
  }
  return null;
}

// The writer and the last offline guard both use the buyer's words. Merely
// mentioning the automatic installer does not establish an attempted install.
export function installationFacts(text) {
  const parts = text.split(/[.!?;\n,]/u);
  const manual = parts.some(part =>
    /(?<!\p{L})(?:в\s*ручную|сам[аи]?)(?!\p{L})[^.!?]{0,35}(?:наклеил|приклеил|установил|получилось)|(?:наклеил|приклеил|установил|получилось)[а-я]*\s+(?:в\s*ручную|сам[аи]?)(?!\p{L})/u.test(part)
    && !/(?:не (?:получилось|удалось|смог|наклеил|приклеил|установил)|криво|не\s*ровно|пробовал|пытал)/u.test(part));
  const mechanism = /автоустанов|механизм|установщик|рамк|пленк|язычок|язычка|бокс/u;
  const fault = /порвал|оборвал|оторвал|сломал|сломан|поврежден|заело|застря|остал[а-я]* внутри|не (?:сработ|работ|откле|отдел|вытян|потян|тян|прикле|накле)|не (?:удалось|получилось|смог[лаи]*)\s+(?:потянуть|вытянуть|снять|отклеить|отделить)/u;
  const malfunction = parts.some(part => mechanism.test(part) && fault.test(part)
    && !/не (?:порвал|оборвал|оторвал|сломал|заело|застря)|не работает (?:видео|ссылка|инструкц)/u.test(part));
  const glue = parts.some(part =>
    /(?:вообще|совсем|абсолютно)\s+не\s+липк|(?:нет|отсутствует)\s+(?:клея|клеев[а-я]*\s+сло[яй])|(?:кле[яй]|клеев[а-я]*\s+сло[яй])\s+(?:вообще\s+)?(?:нет|отсутствует)/u.test(part)
    || (/клеев[а-я]*\s+сло[а-я]*/u.test(part) && /гряз[нь]|загрязнен/u.test(part)
      && !/не (?:гряз|загряз)|без грязи|грязи нет/u.test(part)));
  const missing = /(?:нет|не было|не хватает|отсутству[а-я]+|не положили|без)\s+(?:влажн[а-я]*\s+|сух[а-я]*\s+)?(?:салфет|стикер|наклеек|скреб|рамк|аппликатор)|неполный комплект/u.test(text)
    || /(?:салфет|стикер|наклеек|скреб|рамк|аппликатор)[а-я]*\s+(?:в комплекте\s+)?(?:нет|не было|не хватает|отсутству[а-я]+|не положили)(?!\p{L})/u.test(text);
  // "Не смогла найти инструкцию по автоустановке" is not a failed installation.
  const failed = /(?:наклеил|встал|установил)[а-я]*\s+(?:не\s*ровно|криво|с перекосом)|(?:не удалось|не получилось|не смог[лаи]*|невозможно)\s+(?:ровно\s+)?(?:наклеить|приклеить|установить|поклеить)|(?:наклеить|приклеить|установить|поклеить)(?:\s+стекло)?\s+(?:не удалось|не получилось|не смог[лаи]*|не было возможности)|(?:стекло[^.!?]{0,25}(?:выкин|выброс)|(?:выкин|выброс)[а-я]*\s+стекло)/u.test(text);
  const slight = /(?:немного|чуть(?:-чуть)?|слегка)\s+(?:не\s*ровно|криво|сместил|с перекосом)/u.test(text)
    && /(?:в целом|в остальном|а так)\s+(?:все\s+)?(?:хорошо|отлично|супер|устраивает)/u.test(text)
    && !/мешает|не работает|закрывает|перекрыва|не совпад|не подош|пузыр|отходит|не прикле|царап|скол|трещин|невозмож|неудоб|меша[ею]т|не держит/u.test(text);
  const installed = parts.some(part => /(?:установил|наклеил|приклеил)[а-я]*\s+(?:успешно|ровно|без проблем)|(?:все|стекло)\s+(?:получилось|встало ровно|легло идеально)|удалось\s+(?:установить|наклеить)/u.test(part)
    && !/не (?:удалось|получилось|наклеил|приклеил|установил)|криво/u.test(part));
  return {manual: manual || installed, malfunction, glue, slight, failed, missing};
}

export function resolvedIssue(text) {
  return text.split(/[.!;\n]/u).some(sentence => {
    // A hoped-for replacement/refund is not a report about a completed one.
    if (/\?|(?:прошу|просил|хоч|хотел|хотим|жду|ждем|чтоб|если|можно|надеюсь|нужно|требую|обещал|лишь бы|заменили бы|прислали бы|так и не|еще не)/u.test(sentence)) return false;
    return /(?<!не\s)(?:одобрил[аи]?\s+возврат|вернул[аи]?\s+(?:мне\s+)?деньги)|возврат\s+(?:уже\s+)?(?:одобрен|одобрили|заверш)|деньги\s+(?:уже\s+)?(?:получил|вернули|пришли)|вопросов нет|(?:вопрос|проблем[ау]|ситуаци[юя])\s+(?:уже\s+)?(?:решен|решил|урегулировал)|(?:теперь|сейчас|в итоге)\s+все\s+(?:хорошо|отлично|в порядке|устраивает)/u.test(sentence)
      || /(?<!не\s)(?:заменил[аи]?|поменял[аи]?|прислал[аи]?\s+новое|получил[аи]?\s+замену)(?!\p{L})/u.test(sentence);
  });
}

export function applyReceiptChatPolicy(classification, reviewInput) {
  const out = structuredClone(classification);
  const codes = new Set([out.primary_issue, ...(out.issues || []).map(i => i.code)]);
  const text = routingText(out, reviewInput);
  const risk = codes.has("INJURY_CLAIM") || codes.has("DEVICE_DAMAGE_CLAIM")
    || (out.risk_flags || []).some(f => ["injury", "device_damage"].includes(f));
  const refund = codes.has("WB_REFUND_STATUS");
  if (risk && refund) throw new Error("OWNER_POLICY_CONFLICT:RISK_AND_REFUND_STATUS");
  const receipt = receiptChatDecision(out, reviewInput);
  // A completed resolution, including an exchange, must not open a new conversation.
  const resolved = out.review_mode === "positive" || resolvedIssue(text);
  const clauses = text.split(/[.!?;\n,]/u);
  const dangerousEdge = clauses.some(part =>
    /(?:остр[а-я]*|опасн[а-я]*)\s+(?:скол|край|оскол)|(?:скол|оскол)[^.!?]{0,30}(?:реж|порез|опасн)/u.test(part)
    && !/(?:нет|без|не было|не опас|не реж|не остр|никаких)(?!\p{L})|отсутству/u.test(part));
  const installBreak = clauses.some(part =>
    /(?:при|во время|в процессе)\s+(?:автоустановк|установк|наклейк|поклейк|наклеивани)|(?:пока|когда)\s+(?:устанавливал|клеил|наклеивал)/u.test(part)
    && /(?:разби|трес|лоп|раскол)/u.test(part)
    && !/не\s+(?:разби|трес|лоп|раскол)/u.test(part)
    && (/(?:стекл[а-я]*\s+(?:само\s+)?(?:разби|трес|лоп|раскол)|(?:разбилось|треснуло|лопнуло|раскололось)\s+(?:само\s+)?стекло)/u.test(part)
      || !/(?:рамка|пленка|механизм|аппликатор)/u.test(part)));
  const {manual: manualSuccess, malfunction, glue, slight, failed} = installationFacts(text);
  const mechanism = codes.has("INSTALL_MECHANISM") || malfunction;
  const other = [...codes].some(c => c && !["INSTALL_BREAKAGE","INSTALL_MECHANISM","INSTALL_GENERAL","INSTRUCTIONS","SPONTANEOUS_BREAKAGE","IMPACT_BREAKAGE","DELIVERY_DAMAGE","DEFECT_OUT_OF_BOX","MISSING_PARTS","KIT_QUALITY","VAGUE_QUALITY","OTHER_SPECIFIC","POSITIVE_NO_PROBLEM"].includes(c));
  // A time of discovery alone is not a second defect. A distinct problem
  // in the same package keeps its own return even alongside broken glass.
  const factoryDefect = /(?:заводск[а-я]+ (?:дефект|скол|брак)|царапин|пустая коробка|без самого стекла|стекла (?:внутри )?нет|(?:нет|отсутствует|не было|не хватало)[^.!?]{0,20}(?:самого стекла|стекла))/u.test(text);
  const beforeUse = /до наклейки|до установки|до использован/u.test(text);
  const independentReturn = out.route === "wb_return" && (other || factoryDefect || (!receipt && beforeUse) ||
    (codes.has("MISSING_PARTS") && failed) || (!receipt && codes.has("INSTALL_BREAKAGE") && !mechanism && !/(?:через|спустя|на следующий|прошло|прослужил)/u.test(text)));
  let reason = out.route_reason || "Сохранено решение на основании отзыва";
  let route = out.route;
  if (risk || dangerousEdge || installBreak) {
    route = "wb_return";
    reason = "Самостоятельное основание возврата: риск или повреждение стекла при установке";
  } else if (refund) {
    route = "wb_support";
    reason = "Статус уже поданной заявки";
  } else if (!independentReturn && resolved && (receipt || route === "seller_chat")) {
    route = "public_only";
    reason = "Вопрос решен";
  } else if (slight && codes.has("ALIGNMENT") && !receipt && !factoryDefect
      && [...codes].every(code => !code || ["ALIGNMENT", "INSTALL_GENERAL"].includes(code))) {
    route = "public_only";
    reason = "Небольшое смещение, покупатель доволен. Признать замечание без нового действия.";
  } else if (glue && codes.has("ADHESION") && !receipt && !independentReturn && !failed && !resolved) {
    route = "public_only";
    reason = "Ответь о клеевом слое. Не давай совет про пузырь. Если наклеить стекло не удается, можно оформить заявку на возврат через Wildberries.";
  } else if (mechanism && failed && !manualSuccess && !resolved) {
    route = "wb_return";
    reason = "Установка не удалась";
  } else if (!independentReturn && receipt) {
    route = "seller_chat";
    reason = "Само защитное стекло уже разбито при получении или распаковке";
  } else if (!independentReturn && mechanism && !other) {
    route = "public_only";
    reason = (manualSuccess || resolved) ? "Результат достигнут. Без нового действия."
      : !malfunction ? "Сбой в тексте не установлен. Ответь по существу без совета о возврате."
      : "Результат установки неизвестен. Можно добавить: Если наклеить стекло не удается, можно оформить заявку на возврат через Wildberries.";
  } else if (!independentReturn && codes.has("INSTRUCTIONS") && !other && !malfunction && !factoryDefect) {
    route = "public_only";
    reason = "Вопрос об инструкции, без сбоя. Ответь на вопрос без предложения возврата.";
  } else if (!independentReturn && BREAK.test(text) && !other) {
    route = "public_only";
    reason = "Трещина без самостоятельного основания возврата: объяснить защитную функцию без выяснения момента и без предположений об ударе или использовании";
  } else if (!independentReturn && codes.has("MISSING_PARTS") && !other) {
    route = "public_only";
    reason = (manualSuccess || resolved) ? "Установка завершена. Без нового действия." : "Некомплект без установленной непригодности: условный совет о возврате WB, если наклеить не удается";
  } else if (route === "seller_chat") {
    route = "public_only";
    reason = "Нет прямого указания на получение разбитого стекла. Дать содержательный публичный ответ";
  }
  out.route = route;
  out.route_reason = reason.includes(OWNER_POLICY_MARKER) ? reason : `${reason} ${OWNER_POLICY_MARKER}`;
  out.seller_investigation_subject = route === "seller_chat";
  out.evidence_potential = route === "seller_chat";
  out.required_evidence = [];
  return out;
}

export function explicitBrokenGlassOnArrival(text) {
  const source = routingText({}, {text: String(text || "")});
  return !resolvedIssue(source) && Boolean(receiptChatDecision({issues: []}, {text: source}));
}
