// Apply current routing policy to trusted, immutable prompt assets only. Never
// run this on buyer text, classifications, drafts, validation, or evidence.
export function currentRoutingText(text) {
  return text
    .replace(/, `антишпион не работает`/gu, '')
    .replace(/ либо anti-spy не работает/gu, '')
    // The owner policy carries the complete current breakage rule; retain the
    // issue definition without the old receipt/uncertain-stage routes.
    .replace(/^[- ]*(?:`?SPONTANEOUS_BREAKAGE`?)[ —-].*$/gmu,
      '- SPONTANEOUS_BREAKAGE — трещина без указанного удара; этап и срок сами по себе не определяют маршрут. Применяй актуальные правила владельца о разбитом стекле.')
    // Old sentences assigning chat by uncertainty/contact alone conflict with
    // receipt-only chat. Other sentences and detailed technical advice survive.
    .replace(/[^.!?\n]*(?:(?<!\p{L})чат(?:а|е)?(?!\p{L})|seller_chat)[^.!?\n]*(?:[.!?]|$)/gmu, '')
    .replace(/повреждение товара ведёт в `wb_return`/gu, 'повреждение товара кроме прямо полученного разбитым самого стекла ведёт в `wb_return`')
    .replace(/повреждение до использования или при установке/gu, 'иной дефект до использования (кроме прямо полученного разбитым самого стекла) или повреждение при установке');
}

export function currentIssueRule(code, text) {
  if (code === 'ALIGNMENT') return 'Мешающий перекос после штатной установки — возврат. Если исправлено или смещение небольшое и покупатель доволен, без нового действия. Не требуй переклейки.';
  if (code === 'INSTALL_MECHANISM') return 'Сбой механизма и невозможность установки — возврат. При неизвестном результате сбоя допустим условный совет. При успешном результате признай неудобство. Само упоминание механизма и вопросы об инструкции не свидетельствуют о сбое.';
  if (code === 'ADHESION') return 'Локальное отслоение — приподнять ближайший край и разгладить. Если клея нет, этот совет не поможет. При невозможности пользоваться, безуспешном исправлении или выброшенном после неудачи стекле — возврат. Давление чехла не доказывает брак.';
  if (code === 'DISPLAY_QUALITY') return currentRoutingText(text) + ' При ряби или сетке ответь именно про помехи, одного описания затемнения недостаточно.';
  if (code === 'SPONTANEOUS_BREAKAGE') return 'Трещина без указанного удара: применяй актуальное правило владельца. Срок, быстрое разрушение, крошение и неизвестный этап сами по себе не основание для чата.';
  if (code === 'DELIVERY_DAMAGE') return 'Код требует прямой связи с логистическим событием: повреждённая упаковка, транспортировка, курьер или ПВЗ. Одно «пришло разбитое» без логистического факта означает DEFECT_OUT_OF_BOX. Повреждённая коробка при целом товаре — публичное объяснение. Прямо получено разбитым само стекло — правило владельца о чате; иное повреждение товара или комплекта — возврат. Текущая недоставка, неверный статус, действие курьера или ПВЗ без полученного повреждённого товара — OTHER_SPECIFIC(delivery_not_received), поддержка WB.';
  return currentRoutingText(text
    .replace(/Если неясно, воздух это или пылинка и совет зависит от этого — чат\./gu, 'При неясности между воздухом и пылинкой дай условный публичный совет для каждого варианта.')
    .replace(/При существенно неясном результате — чат;/gu, 'При существенно неясном результате — условный публичный совет;'));
}

export function currentRoutePolicy(policy) {
  return {...policy,
    routes: {...policy.routes, seller_chat: {...policy.routes.seller_chat,
      purpose: 'Только прямо получено разбитым само защитное стекло, по актуальной owner policy.'},
      wb_return: {...policy.routes.wb_return, purpose: `${policy.routes.wb_return.purpose} Исключение: прямо получено разбитым само стекло — актуальная owner policy о чате.`}},
    priority_order: policy.priority_order.filter(item => !/uncertainty|unanswered_seller/.test(item)),
    deterministic_guards: policy.deterministic_guards.map(item => {
      const replacements = {
        G002: 'seller_chat только для явно полученного разбитым самого стекла, seller_investigation_subject=true и evidence_potential=true.',
        G016: 'Общий вопрос связи с продавцом без нерешенной товарной проблемы — public_only с разделом «Вопросы». Неотвеченное обращение само по себе не открывает чат.',
        G023: 'Подтвержденное несоответствие заказу — wb_return; обычный конструктивный отступ — public_only. Неизвестная совместимость сама по себе не открывает чат: условный публичный совет без обвинений.'
      };
      if (replacements[item.id]) return {...item, rule: replacements[item.id]};
      return {...item, rule: item.rule.replace(/ либо anti-spy не работает/gu, '')};
    })
  };
}
