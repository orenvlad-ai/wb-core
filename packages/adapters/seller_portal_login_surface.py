"""Read-only seller UI classifier shared by the saved-state probe and the report page."""
from urllib.parse import urlsplit


def surface(page):
    url = page.url
    parsed = urlsplit(url)
    host = parsed.hostname
    if parsed.scheme != "https" or host not in {"seller.wildberries.ru", "seller-auth.wildberries.ru"}:
        return "unexpected_page"
    try:
        state = page.locator("body").evaluate(_VISIBLE, timeout=1000)
    except Exception:
        return "unverified_page"
    if page.url != url:
        return "unverified_page"
    if state.get("challenge"):
        return "security_challenge"
    if state.get("denied"):
        return "access_denied"
    if state.get("code"):
        return "two_factor_required"
    if state.get("phone"):
        return "login_page"
    if host == "seller-auth.wildberries.ru":
        return "login_redirect" if state.get("login") else "unverified_page"
    if parsed.path.rstrip("/") == "/search-analytics/my-search-queries" and state.get("report"):
        return "report"
    return "unverified_page"


# Read visible text nodes, never input values. A menu and a report can have
# identical titles. Exclude the menu by ancestry, not by string replacement.
_VISIBLE = r"""body => {
  const ignore = 'nav,header,footer,aside,[role="navigation"],[role="menu"],[hidden],[aria-hidden="true"],script,style';
  const visible = el => !el.closest(ignore) && el.getClientRects().length &&
    getComputedStyle(el).visibility === "visible";
  const text = s => s.toLowerCase().replace(/\s+/g, " ").trim();
  const words = [], walk = document.createTreeWalker(body, NodeFilter.SHOW_TEXT);
  while (walk.nextNode()) {
    const node = walk.currentNode;
    if (node.data.trim() && visible(node.parentElement)) words.push(node.data);
  }
  const content = text(words.join(" "));
  const report = /поисковые запросы/.test(content) &&
    /переходы|средняя позиция|конверси|частотность|видимость|в корзину|нет данных|выгрузить отч|скачать отч/.test(content) &&
    /период|артикул|динамика|заказ/.test(content);
  const auth = location.hostname === "seller-auth.wildberries.ru";
  let code = false, phone = false, login = false, challenge = false;
  for (const el of body.querySelectorAll('input:enabled,[role="textbox"],[role="checkbox"],button:enabled,iframe')) {
    if (!visible(el) || el.closest('table,[role="grid"],[role="row"]')) continue;
    const area = el.closest('form,dialog,[role="dialog"],[role="form"]');
    const label = text((area || (auth ? body : el.parentElement)).innerText || "");
    const hint = text([el.autocomplete, el.inputMode, el.type, el.placeholder, el.getAttribute("aria-label")].join(" "));
    const field = el.matches('input:not([type="checkbox"]),[role="textbox"]');
    if (field && (auth || area || /one-time-code|numeric|tel|код|телефон/.test(hint))) {
      code ||= /введите код|код из смс|отправили код/.test(label + " " + hint);
      phone ||= /вход в wb партнёры|вход на портал|введите номер телефона|введите телефон для входа|получить код/.test(label + " " + hint);
    }
    login ||= el.matches("button") && text(el.innerText) === "войти";
    challenge ||= /подтвердите, что вы не робот|verify you are human|введите капчу/.test(label);
  }
  return {report, code, phone, login, challenge, denied:/доступ запрещ|access denied|forbidden/.test(content)};
}"""


def access_request(reason):
    if reason in {"login_redirect", "login_page"}:
        return "login_required"
    if reason in {"two_factor_required", "security_challenge"}:
        return reason
    return ""
