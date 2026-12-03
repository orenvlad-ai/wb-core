"""Measure a verified Wildberries search page in an isolated guest Chrome process."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
import signal
import subprocess
import tempfile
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


class PickupUnavailable(ObservationError):
    """Guest setup failed for this pickup before any query could be measured."""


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


def matches_address(text, point):
    # WB uses both "г Санкт-Петербург" and "Москва, г Москва" in visible labels.
    region = point.get("administrative_region")
    if region:
        text = re.sub(rf"^(?:Россия,\s*)?{re.escape(region)}\s*,\s*", "", text.strip(), flags=re.I)
    city = re.escape(point["city"]) if point.get("city") else ""
    if city:
        text = re.sub(rf"\bг\.?\s+(?={city}\b)", "", text, flags=re.I)
        text = re.sub(rf"^({city}),?\s+{city}\b", r"\1", text, flags=re.I)
    return address_key(text) == address_key(point["address"])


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



UI = Path(__file__).with_name("bidder_storefront.js").read_text(encoding="utf-8")
SURFACE_SECONDS = 45
PICKER_SECONDS = 65


class GuestPage:
    """Read only the active guest tab. Associate catalog replies with its current navigation."""

    def __init__(self):
        self.session = self.frame = self.loader = self.phrase = ""
        self.document_status = None
        self.documents = {}
        self.catalog = {}
        self.finished = set()
        self.pipe = None

    def event(self, event):
        if event.get("sessionId") != self.session or not self.session:
            return
        params = event.get("params", {})
        method = event["method"]
        rid = params.get("requestId")
        if method == "Network.loadingFinished" and rid in self.catalog:
            self.finished.add(rid)
        if method != "Network.responseReceived" or params.get("frameId") != self.frame:
            return
        response = params["response"]
        if params["type"] == "Document":
            self.documents[params["loaderId"]] = (response["url"], int(response["status"]), time.monotonic_ns())
        elif self.phrase:
            dest = catalog_destination(response["url"], self.phrase)
            if dest is not None:
                self.catalog[rid] = (params["loaderId"], dest, int(response["status"]),
                                     response.get("fromDiskCache") or response.get("fromServiceWorker") or response.get("fromPrefetchCache"))

    def call(self, method, params=None):
        return self.pipe.call(method, params or {}, session=self.session, timeout=25)

    def ui(self, action, value=None):
        if action == "page":
            value = DEPTH
        expression = "(" + UI + ")(" + json.dumps(action) + "," + json.dumps(value) + ")"
        reply = self.call("Runtime.evaluate", {"expression": expression, "returnByValue": True})
        if reply.get("exceptionDetails"):
            raise ObservationError("WB изменил интерфейс страницы")
        return reply.get("result", {}).get("value")

    def click(self, action, value=None):
        coords = self.ui(action, value)
        if not coords:
            return False
        for event in ("mousePressed", "mouseReleased"):
            self.call("Input.dispatchMouseEvent", {"type": event, "x": coords[0], "y": coords[1],
                                                  "button": "left", "clickCount": 1})
        return True

    def wait(self, predicate, message, timeout=None):
        deadline = time.monotonic() + (SURFACE_SECONDS if timeout is None else timeout)
        while time.monotonic() < deadline:
            status = self.document_status
            if status in (401, 403, 429):
                raise StorefrontUnavailable(f"WB ограничил гостевой доступ (HTTP {status})")
            result = predicate()
            if result:
                return result
            time.sleep(.3)
        if self.document_status == 498:
            raise StorefrontUnavailable("WB ограничил гостевой доступ (HTTP 498)")
        raise ObservationError(message)

    def navigate(self, url, phrase=""):
        previous = self.call("Page.getFrameTree")["frameTree"]["frame"]["loaderId"]
        self.catalog.clear()
        self.finished.clear()
        self.documents.clear()
        self.document_status = None
        self.loader = ""
        self.phrase = phrase
        nav = self.call("Page.navigate", {"url": url})
        requested = nav.get("loaderId")
        if nav.get("errorText") or not requested:
            raise ObservationError("WB не открыл новый документ поиска")

        def same_url(candidate):
            observed, expected = urlsplit(candidate), urlsplit(url)
            return (observed.scheme, observed.netloc, observed.path, parse_qs(observed.query)) == (
                expected.scheme, expected.netloc, expected.path, parse_qs(expected.query))

        def ready():
            # Events may precede the Page.navigate reply. Never adopt a previous document,
            # even when its address and query are identical. WB can reload its own 498 page.
            active = self.call("Page.getFrameTree")["frameTree"]["frame"]["loaderId"]
            first = self.documents.get(requested)
            current = self.documents.get(active)
            if not first or not current:
                return False
            allowed_reload = (first[1] == 498 and same_url(first[0])
                              and active != previous and current[2] > first[2])
            if not same_url(current[0]) or (active != requested and not allowed_reload):
                return False
            self.document_status = current[1]
            if self.document_status != 200:
                return False
            page = self.ui("page")
            if not same_url(page["url"]) or not page["guest"] or not page["address"]:
                return False
            return active, page

        self.loader, page = self.wait(ready, "WB не подтвердил гостевую страницу и адрес доставки")
        return page

    def select(self, point):
        self.wait(lambda: self.click("address"), "WB не открыл выбор адреса")
        self.wait(lambda: self.ui("page")["pickup"], "WB не подтвердил режим «Пункт выдачи»")
        self.click("locate")
        if self.click("field") or (self.click("add") and self.wait(lambda: self.click("field"), "WB не открыл поиск ПВЗ")):
            self.call("Input.insertText", {"text": point["address"]})
            self.wait(lambda: self.click("find"), "WB не показал поиск адреса")
        def exact():
            labels = [label for label in self.ui("addresses") if matches_address(label, point)]
            return len(labels) == 1 and self.click("point", labels[0])
        self.wait(exact, "WB не показал точный ПВЗ в списке", PICKER_SECONDS)
        self.wait(lambda: self.click("confirm"), "WB не дал подтвердить выбранный ПВЗ")
        self.wait(lambda: not self.ui("page")["dialog"], "WB не закрыл выбор ПВЗ после подтверждения")

    def measure(self, point, phrase, skus, dest):
        url = SEARCH + urlencode({"search": phrase})
        page = self.navigate(url, phrase)
        if not matches_address(page["address"], point):
            raise ObservationError("Адрес ПВЗ изменился при открытии выдачи")
        def catalog():
            # The private CDP pipe delivers queued network events while reading a reply.
            self.call("Page.getFrameTree")
            for rid, (loader, region, status, cached) in self.catalog.items():
                if loader != self.loader:
                    continue
                if status in (401, 403, 429, 498):
                    raise StorefrontUnavailable(f"WB ограничил доступ к поисковой выдаче (HTTP {status})")
                if region != dest:
                    raise ObservationError("Регион выдачи WB не совпал с выбранным ПВЗ")
                if status == 200 and not cached and rid in self.finished:
                    return rid
            return None
        rid = self.wait(catalog, "WB не подтвердил свежий каталог по запросу")
        raw = self.call("Network.getResponseBody", {"requestId": rid})
        if raw.get("base64Encoded"):
            raise ObservationError("Неизвестный формат ответа каталога WB")
        catalog_body = json.loads(raw["body"])
        products = catalog_body["products"]
        metadata = catalog_body.get("metadata")
        correction = ""
        if isinstance(metadata, dict) and metadata.get("original") == phrase and isinstance(metadata.get("title"), str):
            correction = metadata["title"].strip().casefold()
        ids = [str(p["id"]) for p in products[:DEPTH]]
        if not ids or len(set(ids)) != len(ids) or not all(x.isdecimal() and int(x) > 0 for x in ids):
            raise ObservationError("WB не подтвердил уникальные карточки каталога")
        ranks = {str(nm): ids.index(str(nm)) + 1 for nm in skus if str(nm) in ids}
        # An exact rank requires the entire prefix through that SKU. Absence requires all 100.
        required = max(ranks.values()) if ranks and len(ranks) == len(skus) else DEPTH
        if len(ids) < required and (not ranks or len(skus) == 1):
            raise ObservationError(f"WB вернул меньше {DEPTH} карточек для проверки границы выдачи")
        last_anchor = attempts = matched_count = 0
        last_scroll = 0.0
        last_valid = None

        def matches():
            nonlocal last_anchor, last_scroll, attempts, matched_count, last_valid
            last_valid = None
            active = self.call("Page.getFrameTree")["frameTree"]["frame"]["loaderId"]
            if active != self.loader:
                raise ObservationError("WB сменил страницу во время замера")
            shown = self.ui("page")
            heading = shown["heading"].casefold()
            # WB can explicitly correct the original phrase on its own results page.
            same_search = heading == phrase.casefold() or (
                bool(correction) and correction == heading == shown.get("search_input", "").casefold())
            if (not same_search or not shown["popular"] or not shown["guest"]
                    or not matches_address(shown["address"], point)
                    or parse_qs(urlsplit(shown["url"]).query).get("search") != [phrase]):
                return False
            visible = shown["ids"]
            rendered_count = len(visible)
            matched_count = next((i for i, (left, right) in enumerate(zip(visible, ids)) if left != right),
                                 min(rendered_count, len(ids)))
            last_valid = shown
            if matched_count >= min(required, len(ids)):
                return shown
            if rendered_count and matched_count == rendered_count < required:
                if rendered_count != last_anchor:
                    last_anchor, attempts = rendered_count, 0
                # On a fresh page the first rows may precede WB's infinite-scroll listener.
                now = time.monotonic()
                if attempts == 0 or (attempts < 3 and now - last_scroll >= 3):
                    offset = (3, min(20, max(3, rendered_count // 2)), 1)[attempts]
                    self.ui("revealMore", max(0, rendered_count - offset))
                    attempts += 1
                    last_scroll = now
            return False
        try:
            verified = self.wait(matches, "WB не подтвердил порядок карточек на странице")
        except StorefrontUnavailable:
            raise
        except ObservationError as exc:
            if last_valid is None or not any(rank <= matched_count for rank in ranks.values()):
                raise ObservationError(f"{exc}. Сверено {matched_count} из {required}") from exc
            verified = last_valid
        depth = min(required, matched_count)
        confirmed = {nm: rank for nm, rank in ranks.items() if rank <= depth}
        unverified = [str(nm) for nm in skus if str(nm) not in confirmed and depth < DEPTH]
        observed = {
            "state": "partial" if unverified else "ok", "dest": dest,
            "confirmed_address": verified["address"], "depth": depth, "limit": DEPTH,
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "ranks": confirmed, "unverified": unverified,
        }
        if verified["heading"].casefold() != phrase.casefold():
            observed["displayed_query"] = verified["heading"]
        return observed


@contextmanager
def point_session(point):
    """Sandboxed system Chrome on its own display and profile, with a private debugging pipe."""
    from apps.wb_buyer_chrome_auth import ChromePipe
    from apps.wb_buyer_chrome_runtime import CHROME
    chrome = Path(os.environ.get("BIDDER_CHROME", str(CHROME)))
    if os.geteuid() == 0 or not chrome.is_file() or not os.environ.get("DISPLAY"):
        raise ObservationError("Исполнителю Bidder нужен системный Chrome и графический экран")
    dest = delivery_destination(point)
    with tempfile.TemporaryDirectory(prefix="bidder-guest-") as tmp:
        root = Path(tmp)
        env = {k: os.environ[k] for k in ("PATH", "DISPLAY", "XAUTHORITY", "LANG") if k in os.environ}
        env.update(HOME=tmp, XDG_CONFIG_HOME=tmp, XDG_CACHE_HOME=tmp)
        page = GuestPage()
        ipc = root / "ipc"
        ipc.mkdir(mode=0o700)
        pipe = ChromePipe(ipc, on_event=page.event)
        page.pipe = pipe
        browser = None
        try:
            # Chrome's local DevTools transport uses descriptors 3/4. No listener or login profile.
            cmd = ["/bin/sh", "-c", 'exec 3<>"$1" 4<>"$2"; shift 2; exec "$@"',
                   "bidder-chrome", str(pipe.input), str(pipe.output), str(chrome),
                   "--user-data-dir=" + str(root / "profile"), "--no-first-run", "--remote-debugging-pipe",
                   "--use-gl=angle", "--use-angle=swiftshader", "about:blank"]
            browser = subprocess.Popen(cmd, env=env, start_new_session=True, stdin=subprocess.DEVNULL,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            pipe.connect()
            targets = pipe.call("Target.getTargets", timeout=20)["targetInfos"]
            tab = next(t for t in targets if t["type"] == "page" and t["url"] == "about:blank")
            page.session = pipe.call("Target.attachToTarget", {"targetId": tab["targetId"], "flatten": True})["sessionId"]
            page.frame = page.call("Page.getFrameTree")["frameTree"]["frame"]["id"]
            page.call("Network.enable")
            page.call("Network.setCacheDisabled", {"cacheDisabled": True})
            pipe.call("Browser.grantPermissions", {"origin": HOME.rstrip("/"), "permissions": ["geolocation"]})
            page.call("Emulation.setGeolocationOverride", {"latitude": point["lat"], "longitude": point["lon"], "accuracy": 25})
            prepared = False
            def read(phrase, skus):
                nonlocal prepared
                try:
                    if not prepared:
                        try:
                            page.navigate(SEARCH + urlencode({"search": phrase}), phrase)
                            page.select(point)
                        except StorefrontUnavailable:
                            raise
                        except ObservationError as exc:
                            raise PickupUnavailable(str(exc)) from exc
                        prepared = True
                    return page.measure(point, phrase, skus, dest)
                except (ValueError, TypeError, KeyError, OSError, RuntimeError) as exc:
                    raise ObservationError("Не удалось прочитать подтверждённую выдачу WB") from exc
        except (StopIteration, ValueError, OSError, RuntimeError, KeyError) as exc:
            raise ObservationError("Не удалось запустить гостевой Chrome Bidder") from exc
        else:
            yield read
        finally:
            if browser:
                try:
                    os.killpg(browser.pid, signal.SIGTERM)
                    browser.wait(timeout=6)
                except subprocess.TimeoutExpired:
                    os.killpg(browser.pid, signal.SIGKILL)
                    browser.wait(timeout=5)
                except ProcessLookupError:
                    browser.wait(timeout=5)
            pipe.close()
