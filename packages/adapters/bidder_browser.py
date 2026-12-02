"""Observe the ordinary Wildberries buyer storefront in an ephemeral guest Chromium context."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import re
import ssl
from pathlib import Path
import time
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import urlopen

from packages.application.bidder_monitor import DEPTH

HOME = "https://www.wildberries.ru/"
SEARCH = HOME + "catalog/0/search.aspx?"
ADDRESS = "[data-testid=geo-delivery-points-popup-open], header [class*='--address'], header [data-wba-header-name='address'], header [data-wba-header-name='delivery-address']"


class ObservationError(Exception):
    """Operator-safe description; never persist cookies, page text or raw URLs."""


class StorefrontUnavailable(ObservationError):
    """The storefront denied this browser, independent of the selected pickup."""


def address_key(text):
    text = text.lower().replace("ё", "е").replace("пр-т", "проспект")
    text = re.sub(r"\bул\.(?=\s|$)", "улица ", text)
    text = re.sub(r"\b(?:г\.|россия\b)", "", text)
    text = re.sub(r"\bд\.\s*(?=\d)", "", text)
    text = re.sub(r"(?<=\d)\s*(?:корпус|корп\.|к\.)\s*(?=\d)", "к", text)
    text = re.sub(r"(?<=\d)\s*(?:строение|стр\.)\s*(?=\d)", "с", text)
    tokens = re.findall(r"[а-яa-z0-9]+", text)
    return sorted(tokens), [part for part in tokens if any(c.isdigit() for c in part)]


def header(page):
    control = page.locator(ADDRESS).filter(visible=True)
    control.first.wait_for()
    return control.first


def matches_address(text, point):
    # Guest headers may repeat the city as "Москва, г Москва, …".
    city = re.escape(point["city"]) if point.get("city") else ""
    if city:
        text = re.sub(rf"^({city}),?\s+г\.?\s+{city}\b", r"\1", text, flags=re.I)
    return address_key(text) == address_key(point["address"])


def check_header(page, point):
    if not matches_address(header(page).inner_text(), point):
        raise ObservationError("WB не подтвердил адрес выбранного ПВЗ")


def find_address_dialog_item(dialog, point, *, timeout=5):
    # WB sometimes separates city, street and building with different punctuation.
    # The complete normalized address must match before selecting the point.
    limit = time.monotonic() + timeout
    while time.monotonic() < limit:
        texts = dialog.locator("span, label, li, button, div, p").evaluate_all("""els => els.filter(el =>
          el.getClientRects().length && el.childElementCount === 0).map(el => el.textContent.trim())
          .filter(t => t.length > 5 && t.length < 220)""")
        for text in texts:
            if matches_address(text, point):
                item = dialog.get_by_text(text, exact=True).filter(visible=True)
                if item.count() == 1:
                    return item
        time.sleep(.25)
    return None


def select_point(page, point):
    address = header(page)
    if matches_address(address.inner_text(), point):
        return
    address.click()
    dialog = page.get_by_role("dialog").last
    dialog.get_by_text("Пункт выдачи", exact=True).first.wait_for()
    search_label = "Поиск мест и адресов"
    search = dialog.get_by_role("textbox", name=search_label)
    item = None if search.is_visible() else find_address_dialog_item(dialog, point, timeout=1)
    if not item:
        if not search.is_visible():
            dialog.get_by_role("button", name="Добавить пункт выдачи или адрес").click()
            dialog = page.get_by_role("dialog").last
            search = dialog.get_by_role("textbox", name=search_label)
        search.fill(point["address"])
        dialog.get_by_role("button", name="Найти", exact=True).click()
        item = find_address_dialog_item(dialog, point)
    if not item:
        raise ObservationError("WB не показал точный ПВЗ в гостевом выборе адреса")
    item.click()
    confirm = dialog.locator(".j-btn-select-poo").filter(visible=True)
    if not confirm.count():
        confirm = dialog.get_by_role("button", name=re.compile("Заберу отсюда|Выбрать пункт выдачи|Выбрать этот пункт", re.I))
    confirm.click()
    dialog.wait_for(state="hidden", timeout=8000)
    check_access(page.reload(wait_until="domcontentloaded"), "проверке выбранного ПВЗ")
    check_header(page, point)


def check_pickup_mode(page, point):
    check_header(page, point)
    header(page).click()
    dialog = page.get_by_role("dialog").last
    radio = dialog.get_by_role("radio", name="Пункт выдачи", exact=True)
    radio.wait_for()
    if not radio.is_checked():
        raise ObservationError("Для этого адреса WB не подтвердил доставку в пункт выдачи")
    # A reload closes the chooser without confirming a change.
    check_access(page.reload(wait_until="domcontentloaded"), "проверке выбранного ПВЗ")
    check_header(page, point)


def delivery_destination(point):
    """Resolve the public pickup coordinates independently of the search response."""
    query = urlencode({"currency": "RUB", "latitude": point["lat"], "longitude": point["lon"]})
    try:
        tls = ssl.create_default_context()
        if not tls.get_ca_certs() and Path("/etc/ssl/cert.pem").is_file():
            tls.load_verify_locations("/etc/ssl/cert.pem")
        with urlopen("https://user-geo-data.wildberries.ru/get-geo-info?" + query, timeout=9, context=tls) as response:
            raw = response.read(32769)
            if len(raw) > 32768:
                raise ValueError("oversize")
            geo = json.loads(raw)
        if (abs(float(geo["latitude"]) - point["lat"]) > 0.00001
                or abs(float(geo["longitude"]) - point["lon"]) > 0.00001):
            raise ValueError("coordinates")
        dest, = parse_qs(geo["xinfo"])["dest"]
        if not re.fullmatch(r"-?\d+", dest) or str(geo["destinations"][-1]) != dest:
            raise ValueError("destination")
        return dest
    except (KeyError, IndexError, TypeError, ValueError, OSError) as exc:
        raise ObservationError("WB не подтвердил регион доставки для координат ПВЗ") from exc


def catalog_destination(url, phrase):
    u = urlsplit(url)
    if u.scheme != "https" or not any((u.hostname or "").endswith("." + domain)
                                     or u.hostname == domain for domain in ("wildberries.ru", "wb.ru")):
        return None
    params = parse_qs(u.query)
    if (params.get("resultset") != ["catalog"] or params.get("query") != [phrase]
            or params.get("sort") != ["popular"] or params.get("page", ["1"]) != ["1"]):
        return None
    dest = params.get("dest", [])
    return dest[0] if len(dest) == 1 and re.fullmatch(r"-?\d+", dest[0]) else None


def check_access(response, stage):
    if response and response.status in (401, 403, 429, 498):
        raise StorefrontUnavailable(f"WB ограничил гостевой доступ при {stage} (HTTP {response.status})")


def measure(page, point, phrase, skus, *, expected_dest):
    from playwright.sync_api import Error as PlaywrightError
    try:
        with page.expect_response(lambda response: catalog_destination(response.url, phrase) is not None,
                                  timeout=16000) as pending:
            check_access(page.goto(SEARCH + urlencode({"search": phrase}), wait_until="domcontentloaded"),
                         "открытии страницы поиска")
        response = pending.value
        check_access(response, "получении списка товаров")
        dest = catalog_destination(response.url, phrase)
        if expected_dest and dest != expected_dest:
            raise ObservationError("Регион выдачи WB не совпал с подтверждённым для ПВЗ")
        if response.status != 200 or response.from_service_worker:
            raise ObservationError("WB не отдал свежую поисковую выдачу")
        payload = response.json()
        products = payload.get("products")
        if not isinstance(products, list):
            raise ObservationError("Неизвестный формат каталога WB")
        ids = [str(p["id"]) for p in products[:DEPTH]]
        if len(ids) != DEPTH or len(set(ids)) != DEPTH:
            raise ObservationError("WB не подтвердил первые 40 уникальных карточек")
        page.get_by_role("heading", name=phrase, exact=True).wait_for()
        page.get_by_role("button", name="По популярности", exact=True).wait_for()
        page.wait_for_function("""expected => {
          const cards = Array.from(document.querySelectorAll('article')).slice(0, expected.length);
          return expected.length === cards.length && cards.every((card, i) =>
            card.querySelector('a[href*="/catalog/"]')?.getAttribute('href')?.match(/\\/catalog\\/(\\d+)\\//)?.[1] === expected[i]);
        }""", arg=ids, timeout=8000)
        check_header(page, point)
        return {"state": "ok", "dest": dest, "depth": len(ids),
                "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "ranks": {str(nm): ids.index(str(nm)) + 1 for nm in skus if str(nm) in ids}}
    except (PlaywrightError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise ObservationError("WB не подтвердил запрос, сортировку и первые 40 карточек") from exc


def prepare_guest(page, point):
    check_access(page.goto(HOME, wait_until="domcontentloaded"), "открытии главной страницы, до выбора ПВЗ")
    select_point(page, point)
    check_pickup_mode(page, point)


@contextmanager
def point_session(point):
    """One anonymous browser per selected pickup; no login, disk profile or imported state."""
    from playwright.sync_api import sync_playwright, Error as PlaywrightError
    try:
        dest = delivery_destination(point)
        with sync_playwright() as driver:
            browser = driver.chromium.launch()
            try:
                context = browser.new_context(
                    locale="ru-RU", service_workers="block",
                    geolocation={"latitude": point["lat"], "longitude": point["lon"]},
                    permissions=["geolocation"], viewport={"width": 1500, "height": 900})
                page = context.new_page()
                page.set_default_timeout(9000)
                page.set_default_navigation_timeout(15000)
                # Routing disables the HTTP cache. Browser requests keep their original headers.
                page.route("**/*", lambda route: route.continue_())
                prepare_guest(page, point)
                yield lambda phrase, skus: measure(page, point, phrase, skus, expected_dest=dest)
            finally:
                browser.close()
    except (OSError, PlaywrightError) as exc:
        raise ObservationError("Не удалось открыть или подтвердить гостевую выдачу WB") from exc
