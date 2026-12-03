// Read the visible WB controls in the current document. Input dispatch is handled by Chrome.
(action, value) => {
  const visible = el => !!el?.getClientRects().length;
  const all = (scope, selector) => Array.from(scope?.querySelectorAll(selector) || []).filter(visible);
  const header = all(document, '[data-testid=geo-delivery-points-popup-open],header [class*="--address"],header [data-wba-header-name="address"],header [data-wba-header-name="delivery-address"]')[0];
  const dialog = all(document, '[role="dialog"],dialog').at(-1);
  const text = el => el?.innerText?.trim() || '';
  const byText = (scope, selector, pattern) => all(scope, selector).find(el => pattern.test(text(el)));
  const radio = all(dialog, 'input[type=radio]').find(el =>
    el.value === 'self' || text(el.closest('label')) === 'Пункт выдачи');
  const guest = !!byText(document, 'header a,header button,nav a', /^войти( в профиль)?$/i);
  if (action === 'revealMore') {
    const cards = all(document, 'article');
    const anchor = cards[Math.min(value, cards.length - 1)];
    if (anchor) anchor.scrollIntoView({block:'center'});
    return !!anchor;
  }
  if (action === 'page') {
    return {url:location.href, guest, address:text(header), dialog:!!dialog, pickup:!!radio?.checked,
      heading:text(all(document, 'h1')[0]), search_input:all(document,'input[type="search"]')[0]?.value || '',
      popular:!!byText(document, 'button', /^По популярности$/),
      ids:all(document, 'article').slice(0, value).map(card =>
        card.querySelector('a[href*="/catalog/"]')?.getAttribute('href')?.match(/\/catalog\/(\d+)\//)?.[1] || '')};
  }
  const items = all(dialog, '.address-item__name-text').length
    ? all(dialog, '.address-item__name-text')
    : all(dialog, 'button,li,span,label').filter(el => !el.childElementCount);
  if (action === 'addresses') return items.map(text);
  let el;
  switch (action) {
    case 'address': el = header; break;
    case 'locate': el = all(dialog, '[data-testid=map-controls-geolocation]')[0]; break;
    case 'add': el = byText(dialog,'button',/Добавить пункт выдачи или адрес/); break;
    case 'field': el = all(dialog,'input').find(x => x.placeholder === 'Поиск мест и адресов'); break;
    case 'find': el = byText(dialog,'button',/^Найти$/); break;
    case 'point': {
      const matches = items.filter(x => text(x) === value);
      if (matches.length === 1) el = matches[0];
      break;
    }
    case 'confirm': el = byText(dialog,'button',/^(Заберу отсюда|Выбрать пункт выдачи|Выбрать этот пункт)$/i); break;
  }
  if (!el) return null;
  el.scrollIntoView({block:'nearest'});
  // An inline address can wrap. The center of its combined box can lie between lines.
  for (const rect of el.getClientRects()) {
    const x = rect.left + rect.width / 2, y = rect.top + rect.height / 2;
    if (rect.width && rect.height && el.contains(document.elementFromPoint(x, y))) return [x, y];
  }
  return null;
}
