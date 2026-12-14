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
