import assert from 'node:assert/strict';
import test from 'node:test';
import {applyReceiptChatPolicy, explicitBrokenGlassOnArrival} from '../scripts/receipt_chat_policy.mjs';
import {applyRouteGuards, assertGuardInvariants} from '../scripts/route_guard.mjs';
import {OWNER_POLICY_MARKER} from '../scripts/owner_policy.mjs';
import {missingKitReplacement} from '../scripts/missing_kit_policy.mjs';
import {returnQuestionReplacement} from '../scripts/return_question_policy.mjs';
function c(text, code='SPONTANEOUS_BREAKAGE', route='seller_chat') {
  return {primary_issue:code, issues:[{code,evidence:[{source_type:'review_text',excerpt:text}]}],
    route,route_reason:OWNER_POLICY_MARKER,required_evidence:[],risk_flags:[],review_mode:'negative'};
}
test('receipt-only chat is explicit and independent of previous selected route',()=>{
 for(const text of ['Стекло пришло разбитое','Треснувшее на пол экрана пришло','Стекло пришло лопнутое','Открыла коробку через неделю, стекло уже разбито','При распаковке стекло разбито, салфетки нет','Стекло пришло с трещиной','Пришло битое','Пришло разбитое, заметили только после получения, и не доложили салфетку с наклейками от пыли']) {
  assert.equal(explicitBrokenGlassOnArrival(text),true,text);
  const out=applyRouteGuards(c(text,'SPONTANEOUS_BREAKAGE','wb_return')).classification;
  assert.equal(out.route,'seller_chat',text); assert.deepEqual(assertGuardInvariants(out),[],text);
 }
});
test('elapsed time, vague damage and packaging do not establish receipt glass damage',()=>{
 for(const text of ['Пришло целым, через час уже разбитое','Боялся, что придет разбитое','Если пришло разбитое, что делать?','Стекло пришло отличное, через час уже разбитое','Не пришло разбитым','Получилось разбитое стекло','Стекло треснуло через 3 часа','На следующий день треснуло','Не прошло суток, треснуло','Сразу треснуло','Быстро крошится','Треснуло','Пришла сломанная рамка','Пришла разбитая коробка','Стекло пришло целое, наклеила и через 3 часа треснуло','Не разбитое стекло пришло','Получил стекло, треснуло спустя час','пришло стекло, треснуло через час','пришло стекло с разбитой рамкой','открыл упаковку и разбил стекло','пришло быстро, треснуло сразу','не пришло разбитым','получила с целой пленкой, повредила стекло']) {
  assert.equal(explicitBrokenGlassOnArrival(text),false,text);
  assert.equal(applyRouteGuards(c(text)).classification.route,'public_only',text);
 }
});
test('independent risks, submitted returns and installation failure win',()=>{
 for(const [text,code,expected] of [
 ['Стекло пришло разбитое, порезался','INJURY_CLAIM','wb_return'],
 ['Стекло пришло разбитое, экран поврежден','DEVICE_DAMAGE_CLAIM','wb_return'],
 ['Стекло пришло разбитое, заявка подана','WB_REFUND_STATUS','wb_support'],
 ['Стекло разбилось при установке','INSTALL_BREAKAGE','wb_return'],
 ['Сломанная рамка, наклеить не удалось','INSTALL_MECHANISM','wb_return'],
 ['Механизм не работает','INSTALL_MECHANISM','public_only'],
 ['Вручную успешно наклеил','INSTALL_MECHANISM','public_only'],
 ['Неполный комплект','MISSING_PARTS','public_only']]) {
  assert.equal(applyReceiptChatPolicy(c(text,code),{text}).route,expected,text);
 }
});
test('deterministic replacements never create a chat or a code',()=>{
 const kit=missingKitReplacement({review:{rating:1,text:'',pros:'',cons:'',wb_tags:['неполный комплект']}});
 assert.equal(kit.final_route,'public_only');assert.equal(kit.case_code,null);assert.match(kit.final_reply,/Если.*наклеить/u);
 const generic=returnQuestionReplacement({review:{text:'Как оформить возврат?',wb_tags:[]}});
 assert.equal(generic.final_route,'public_only');assert.equal(generic.case_code,null);
});

test('delivery tags, inferred facts and wrong issue codes cannot establish receipt damage',()=>{
 const wrong=c('Стекло треснуло через 3 часа','DEFECT_OUT_OF_BOX','wb_return');
 assert.equal(applyReceiptChatPolicy(wrong,{text:'Стекло треснуло через 3 часа',wb_tags:['пришло разбитое']}).route,'public_only');
 assert.equal(explicitBrokenGlassOnArrival('Стекло треснуло через 3 часа'),false);
 const inferred={issues:[{code:'DELIVERY_DAMAGE',evidence:[{source_type:'review_text',excerpt:'Треснуло',observed_fact:'Стекло пришло разбитое'}]}]};
 assert.equal(applyReceiptChatPolicy({...inferred,route:'seller_chat'},{text:'Треснуло'}).route,'public_only');
 assert.equal(applyReceiptChatPolicy(c('Через 3 часа треснуло','INSTALL_BREAKAGE','wb_return'),{text:'Через 3 часа треснуло'}).route,'public_only');
});

test('do not remove independent returns or misread an incidental installation', () => {
  for (const text of ['Сломанная рамка, стекло наклеилось неровно', 'С помощью автоустановщика установить не было возможности, остались царапины']) {
    assert.equal(applyReceiptChatPolicy(c(text, 'INSTALL_MECHANISM', 'wb_return'), {text}).route, 'wb_return');
  }
  const positive = 'Пока клеил, все было удобно';
  assert.equal(applyReceiptChatPolicy(c(positive, 'INSTALL_GENERAL', 'public_only'), {text: positive}).route, 'public_only');
  assert.equal(applyReceiptChatPolicy(c('Пришло разбитое, деньги вернули'), {text:'Пришло разбитое, деньги вернули'}).route,'public_only');
});

test('affirmation, damaged object, separate returns and resolved cases', () => {
  for (const [text,code,from,to] of [
    ['Одно стекло пришло разбитое. На втором стекле заводской скол и царапины под плёнкой.','DEFECT_OUT_OF_BOX','wb_return','wb_return'],
    ['Стекло пришло разбитое. Продавец уже заменил стекло, теперь всё в порядке.','DEFECT_OUT_OF_BOX','public_only','public_only'],
    ['Стекло пришло разбитое. Прошу, чтобы его заменили.','DEFECT_OUT_OF_BOX','seller_chat','seller_chat'],
    ['Стекло пришло разбитое. Хотелось бы, чтобы прислали новое.','DEFECT_OUT_OF_BOX','seller_chat','seller_chat'],
    ['Стекло пришло разбитое. Продавец не заменил стекло.','DEFECT_OUT_OF_BOX','seller_chat','seller_chat'],
    ['Стекло пришло разбитое? Нет, было без трещин.','SPONTANEOUS_BREAKAGE','public_only','public_only'],
    ['Через день вскрыла упаковку и увидела, что стекло уже разбито.','DEFECT_OUT_OF_BOX','seller_chat','seller_chat'],
    ['Стекло пришло разбитое, заметила до установки','DEFECT_OUT_OF_BOX','wb_return','seller_chat'],
    ['Защитное стекло треснуло при автоустановке.','INSTALL_BREAKAGE','wb_return','wb_return'],
    ['При установке стекло треснуло прямо в рамке.','INSTALL_MECHANISM','wb_return','wb_return'],
    ['Пришло разбитое зеркало, с защитным стеклом все в порядке','OTHER_SPECIFIC','seller_chat','public_only'],
    ['При получении обнаружила, что стекло уже разбито','DEFECT_OUT_OF_BOX','public_only','seller_chat'],
    ['Рамка треснула при установке, но стекло наклеила вручную, все хорошо','INSTALL_MECHANISM','wb_return','public_only'],
    ['Опасных сколов нет, отличное стекло','POSITIVE_NO_PROBLEM','public_only','public_only'],
    ['Стекло пришло с царапинами, есть заводской скол до наклейки','DEFECT_OUT_OF_BOX','wb_return','wb_return'],
    ['На следующий день из-за бракованной рамки пришлось выбросить стекло','INSTALL_MECHANISM','wb_return','wb_return'],
    ['Механизм не работает, стекло еще не пробовал клеить','INSTALL_MECHANISM','wb_return','public_only'],
    ['Стекло пришло разбитое. Оформил возврат, его уже одобрили, деньги пришли.','DEFECT_OUT_OF_BOX','public_only','public_only']
  ]) assert.equal(applyReceiptChatPolicy(c(text,code,from),{text}).route,to,text);
});

test('linked delivery or opening identifies glass; time, negation and other items do not', () => {
  for (const text of [
    'Принесла домой, открыла, а оно полностью разбито',
    'Не стала проверять на пункте выдачи, а тут привезли разбитое стекло, неприятно',
    'Мне привезли разбитое стекло', 'Привезли мне разбитое стекло',
    'Открыла коробку, а там разбитое стекло', 'Привезли стекло с трещиной',
    'При получении стекло оказалось разбитым', 'Принес домой, открыл, а стекло разбито',
  ]) {
    assert.equal(explicitBrokenGlassOnArrival(text), true, text);
    for (const route of ['public_only', 'wb_return', 'seller_chat']) {
      const guarded = applyRouteGuards(c(text, 'DEFECT_OUT_OF_BOX', route), {review: {cons: text}}).classification;
      assert.equal(guarded.route, 'seller_chat', text);
      assert.deepEqual(assertGuardInvariants(guarded, {review: {cons: text}}), []);
    }
  }
  for (const text of ['Через 30 секунд после наклейки треснуло в кармане', 'Стекло оказалось треснутым',
    'Привезли с трещиной рамку', 'Привезли с трещиной коробку', 'Привезли с трещиной рамку. Стекло в порядке',
    'Рамку привезли с трещиной, стекло в порядке', 'Упаковку привезли с трещиной',
    'Боюсь, что привезли разбитое стекло. Пока не открывал',
    'Подумала, что привезли разбитое стекло. Оказалось, что это пленка',
    'Привезли разбитое стекло. Вернули деньги.', 'Привезли разбитое стекло. Возврат одобрили.',
    'Привезли разбитое зеркало', 'Привезли разбитое стекло камеры', 'Привезли целое, лопнуло через час',
    'Если мне привезли разбитое стекло, как быть?', 'Боялась, что привезли разбитое стекло',
    'Открыла коробку, а там разбитая рамка', 'Принесла домой, наклеила, а через день всё разбито',
    'Привезли не разбитое стекло', 'Не привезли разбитое стекло', 'Привезли стекло. На следующий день разбито',
    'Привезли разбитую коробку, стекло целое', 'Треснуло на сл день', 'Пользовался три дня, треснуло']) {
    assert.equal(explicitBrokenGlassOnArrival(text), false, text);
  }
  assert.equal(applyReceiptChatPolicy(c('Привезли разбитое стекло. Деньги уже вернули.')).route,'public_only');
});

test('installation advice needs a failure and must account for the remaining problem', () => {
  for (const [text, code, route, hint] of [
    ['Автоустановка удобная, всё быстро', 'INSTALL_MECHANISM','public_only',false],
    ['Норм стекло с автоустановкой. Что сыпали в видео инструкции?', 'INSTRUCTIONS','public_only',false],
    ['При установке плёнка порвалась', 'INSTALL_MECHANISM','public_only',true],
    ['Не смогла найти инструкцию по автоустановке', 'INSTRUCTIONS','public_only',false],
    ['Не смогла открыть видеоинструкцию по автоустановке', 'INSTRUCTIONS','public_only',false],
    ['Пленка не потянулась', 'INSTALL_MECHANISM','public_only',true],
    ['Плёнка порвалась, но в ручную наклеила, всё хорошо', 'INSTALL_MECHANISM','public_only',false],
    ['Пленка порвалась, наклеить не смогла', 'INSTALL_MECHANISM','wb_return',false],
    ['Пришлось клеить вручную, не подходит по размеру', 'SIZE_FIT','wb_return',false],
    ['Немного не ровно приклеился, но в целом все отлично', 'ALIGNMENT','public_only',false],
    ['Чуть криво, в целом отлично, но закрывает камеру', 'ALIGNMENT','wb_return',false],
    ['Стекло немного криво, не работает камера', 'ALIGNMENT','wb_return',false],
  ]) {
    const guarded=applyReceiptChatPolicy(c(text,code,'wb_return'),{text});
    assert.equal(guarded.route,route,text);
    assert.equal(guarded.route_reason.includes('можно оформить заявку'),hint,text);
  }
  for(const text of ['Вообще не липкое, не приклеилось', 'Приклеилось с пузырьками, по бокам нет клея']) {
    const result=applyReceiptChatPolicy(c(text,'ADHESION','public_only'),{text});
    assert.match(result.route_reason,/клеевом слое.*возврат/u);
    assert.equal(applyReceiptChatPolicy(c(text,'ADHESION','wb_return'),{text}).route,'wb_return');
  }
});

test('exact-public-text guard rejects refunds on an instruction or a resolved installation',async()=>{
  const {runDraftGuard}=await import('../scripts/draft_guard.mjs');
  const draft={route:'public_only',case_code:null,applied_cta:'none',covered_positive_codes:[],
    draft_reply:'Здравствуйте. Если наклеить стекло не удаётся, можно оформить заявку на возврат через Wildberries.'};
  const verify=text=>runDraftGuard(draft,{review_input:{review:{text}},final_route:'public_only',case_code:null});
  for (const text of ['Вопрос об автоустановке', 'Автоустановка — топ!', 'Не смогла найти инструкцию по автоустановке',
    'Плёнка порвалась, вручную наклеил без проблем']) assert.ok(verify(text).includes('CTA_MISMATCH'),text);
  for (const text of ['Плёнка порвалась','По бокам нет клея', 'Клеевой слой загрязнен',
    'На клеевом слое грязь', 'Клеевого слоя нет', 'Упаковка помята, в комплекте не было салфетки.']) assert.deepEqual(verify(text),[],text);
  for (const text of ['Упаковка помята, салфетку не положили', 'Упаковка помята, салфетки нет']) {
    for (const codes of [['DELIVERY_DAMAGE', 'MISSING_PARTS'], ['DELIVERY_DAMAGE']]) {
      assert.deepEqual(runDraftGuard(draft, {review_input:{review:{text}}, final_route:'public_only', case_code:null,
        classification:{issues:codes.map(code => ({code}))}}), [],text);
    }
  }
  draft.draft_reply='Здравствуйте. Обязательно учтём ваше замечание.';
  assert.ok(verify('В целом отлично').includes('PROMISE_UNAUTHORIZED'));
});
