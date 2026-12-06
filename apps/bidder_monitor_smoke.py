"""Local end-to-end manual launch, concurrent cycle lock, and exact buyer-search guards."""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from pathlib import Path
import json
import re
import sys
import tempfile
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from playwright.sync_api import expect, sync_playwright
from apps.bidder_monitor_worker import perform
from apps.search_cluster_cleaner_web_fixture import PASSWORD, running_fixture
from packages.adapters import bidder_http
from packages.adapters.bidder_browser import GuestPage, ObservationError, StorefrontUnavailable, address_key, matches_address
from packages.adapters.bidder_weights import TARGETS
from packages.application.bidder_monitor import BidderError, DEPTH, MonitorStore, pickups
from packages.application.business_data_cycle_dispatch import _launcher_lock
from packages.contracts.wb_regional_supply import DISTRICT_KEYS


def weights(_root, _day):
    return [dict(t, category="Clean", name="iPhone 14", total=100, total_basis="search_impressions_with_known_position",
                 clusters={"стекло": 70, "плёнка": 15}) for t in TARGETS]


def run_ui(driver, folder):
    store = MonitorStore(folder)
    store.initialize()
    store.beat(recover=True)
    points = pickups()
    assert Counter(p["wb_region"] for p in points) == dict.fromkeys(DISTRICT_KEYS, 2)
    assert len(points) == len({p["key"] for p in points}) == len({p["address"] for p in points}) == 12
    calls = []

    @contextmanager
    def fixture_session(point):
        def read(phrase, skus):
            calls.append((point["key"], phrase))
            rank = 4 if point["key"] in {points[0]["key"], "yufo_rostov_krasnoarmeyskaya_87"} else 10
            return {"state": "ok", "ranks": {str(skus[0]): rank + (2 if phrase == "плёнка" else 0)},
                    "at": "2026-12-02T10:00:00+00:00", "depth": DEPTH, "dest": "1"}
        yield read

    with running_fixture() as f, patch.dict("os.environ", {"BIDDER_STATE_DIR": str(folder)}), \
            patch("packages.application.bidder_monitor.load_weights", weights):
        browser = driver.chromium.launch()
        page = browser.new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        base = f.base_url + bidder_http.PREFIX
        assert page.request.get(base + "/latest", headers={"Accept":"application/json"}).status == 401
        assert page.request.post(f.base_url + "/login", form={"username": "owner", "password": PASSWORD,
                                 "next": f.url.split(f.base_url)[1]}).status == 200
        url = f.url.replace("ads_tab=keyword-cleaner","ads_tab=bidder")
        page.goto(url, wait_until="domcontentloaded")
        start = page.get_by_role("button", name="Запустить замер")
        expect(start).to_be_visible()
        page.locator(".bidder-points summary").click()
        options = page.locator(".bidder-options input")
        select_all = page.get_by_role("checkbox", name="Выбрать все ПВЗ")
        expect(options).to_have_count(12)
        expect(select_all).to_have_js_property("indeterminate", True)
        expect(page.locator(".bidder-options legend")).to_have_text([
            "Центральный", "Северо-Западный", "Приволжский", "Уральский",
            "Южный и Северо-Кавказский", "Дальневосточный и Сибирский"])
        options.first.uncheck()
        south = page.get_by_role("group", name="Южный и Северо-Кавказский").get_by_role("checkbox")
        south.nth(0).check()
        south.nth(1).check()
        page.locator(".bidder-points summary").click()
        region_header = page.locator('[data-bidder-table] th[scope="colgroup"]')
        expect(region_header).to_have_text("ЮФО/СКФО")
        expect(region_header).to_have_attribute("colspan", "2")
        expect(page.locator("[data-bidder-table] thead tr").nth(1).locator("small")).to_have_text(
            ["Ростов", "Пятигорск"])
        assert page.request.post(base + "/runs", data={"id": str(uuid4()), "coverage": 90,
                                  "pickups": [points[0]["key"]]}).status == 403
        with _launcher_lock(f.runtime_dir):
            held = []
            page.route("**/ads/bidder/runs", lambda route: held.append(route), times=1)
            with page.expect_request("**/ads/bidder/runs"):
                start.click()
            progress = page.get_by_role("progressbar", name="Ход замера")
            expect(progress).to_be_visible()
            expect(progress).not_to_have_attribute("value", re.compile(".*"))
            expect(page.locator("[data-bidder-status]")).to_have_text("Запускаем замер…")
            held.pop().continue_()
            expect(page.locator("[data-bidder-progress]")).to_be_visible()
            expect(page.locator("[data-bidder-status]")).to_contain_text("В очереди")
            job = store.claim()
            assert job and len(job["settings"]["pickups"]) == 2
            store.update(job["id"], "running", "Проверяем ПВЗ", 0, 4)
            expect(page.locator("[data-bidder-status]")).to_contain_text("Измерено 0 из 4")
            expect(progress).to_be_visible()
            expect(progress).not_to_have_attribute("value", re.compile(".*"))
            store.update(job["id"], "running", "Проверяем ПВЗ", 1, 4)
            expect(progress).to_have_attribute("value", "1")
            assert store.submit(job["id"], "owner", [p["key"] for p in job["settings"]["pickups"]], 90) == job["id"]
            try:
                store.submit(str(uuid4()), "owner", [points[0]["key"]], 90)
                raise AssertionError("second simultaneous run was accepted")
            except BidderError as exc:
                assert exc.status == 409
            perform(store, job, weights=weights, session=fixture_session)
            expect(page.locator("[data-bidder-status]")).to_contain_text("Замер завершён · Измерено", timeout=9000)
        assert len(calls) == len(set(calls)) == 4
        expect(page.locator("[data-bidder-table]")).to_contain_text("Все ключи")
        expect(page.locator("[data-bidder-table]")).to_contain_text("4,4")
        expect(page.locator("[data-bidder-table]")).to_contain_text("10,4")
        page.get_by_role("button", name="iPhone 14").click()
        expect(page.locator(".bidder-detail")).to_contain_text("стекло")
        expect(page.get_by_role("button", name="No Frame")).to_have_count(0)
        page.reload(wait_until="domcontentloaded")
        expect(page.locator("[data-bidder-count]")).to_have_text("2")
        page.get_by_role("button",name="Рекламные ставки",exact=True).click()
        expect(page.locator("[data-bidder]")).to_be_hidden()
        page.get_by_role("button",name="Bidder",exact=True).click()
        expect(page.locator("[data-bidder]")).to_be_visible()
        page.locator(".bidder-points summary").click()
        select_all.check()
        expect(page.locator(".bidder-options input:checked")).to_have_count(len(points))
        select_all.uncheck()
        expect(page.locator(".bidder-options input:checked")).to_have_count(0)
        expect(start).to_be_disabled()
        options.first.check()
        for chosen in ([points[0]], points):
            if len(chosen) > 1:
                if not select_all.is_visible():
                    page.locator(".bidder-points summary").click()
                select_all.check()
            expected_keys = {p["key"] for p in chosen}
            expect(page.locator("[data-bidder-count]")).to_have_text(str(len(chosen)))
            calls.clear()
            if len(chosen) == 1:
                # The server accepts the POST, but the browser loses the reply.
                def lose_reply(route):
                    assert route.fetch().status == 202
                    route.abort("failed")
                page.route("**/ads/bidder/runs", lose_reply, times=1)
            start.click()
            if len(chosen) == 1:
                expect(page.locator("[data-bidder-status]")).to_have_text("Проверяем, принят ли замер…")
                expect(progress).to_be_visible()
            expect(page.locator("[data-bidder-progress]")).to_be_visible()
            expect(page.locator("[data-bidder-status]")).to_contain_text("В очереди")
            job = store.claim()
            assert job and {p["key"] for p in job["settings"]["pickups"]} == expected_keys
            perform(store, job, weights=weights, session=fixture_session)
            expect(page.locator("[data-bidder-status]")).to_contain_text("Замер завершён · Измерено", timeout=9000)
            assert Counter(calls) == Counter((key, phrase) for key in expected_keys for phrase in ("стекло", "плёнка"))
        page.reload(wait_until="domcontentloaded")
        page.locator(".bidder-points summary").click()
        expect(select_all).to_be_checked()
        expect(page.locator(".bidder-options input:checked")).to_have_count(12)
        expect(region_header).to_have_count(6)
        expect(page.locator("[data-bidder-table] thead tr").nth(1).locator("small")).to_have_count(12)
        page.get_by_role("button", name="iPhone 14").click()
        expect(page.locator(".bidder-detail thead tr").nth(1).locator("small")).to_have_count(12)
        if not select_all.is_visible():
            page.locator(".bidder-points summary").click()
        options.last.uncheck()
        expect(select_all).to_have_js_property("indeterminate", True)
        expect(page.locator("[data-bidder-count]")).to_have_text("11")
        # Open a retained run made before the WB report groups replaced eight districts.
        archived = dict(points[0], key="yufo_rostov_gorkogo_242", short="Горького", city="Ростов-на-Дону")
        old_settings = {"pickups":[archived], "coverage":90}
        with store.connection(write=True) as db:
            db.execute("UPDATE runs SET settings=? WHERE id=?", (json.dumps(old_settings), job["id"]))
        assert store.submit(job["id"], "owner", [archived["key"]], 90) == job["id"]
        try:
            store.submit(str(uuid4()), "owner", [archived["key"]], 90)
            raise AssertionError("retired point was accepted for a new run")
        except BidderError as exc:
            assert exc.status == 400
        page.reload(wait_until="domcontentloaded")
        expect(page.locator("[data-bidder-count]")).to_have_text("0")
        expect(page.locator("[data-bidder-table] th[scope=colgroup]")).to_have_text("Прошлый замер")
        expect(start).to_be_disabled()
        assert not errors, errors
        browser.close()

    run_id = str(uuid4())
    store.submit(run_id, "owner", [p["key"] for p in points[:2]], 90)
    @contextmanager
    def missing(point):
        if point == points[1]:
            raise ObservationError("ПВЗ недоступен")
        with fixture_session(point) as read:
            yield read
    perform(store, store.claim(), weights=weights, session=missing)
    result = store.status(run_id)["run"]
    assert result["state"] == "partial"
    assert (result["measured"], result["skipped"], result["errors"]) == (2, 2, 0)
    assert result["result"]["points"][points[1]["key"]]["summary"][str(TARGETS[0]["nm"])]["mean"] is None
    interrupted = str(uuid4())
    store.submit(interrupted, "owner", [points[0]["key"]], 90)
    job = store.claim()
    class Crash(BaseException):
        pass
    @contextmanager
    def broken(point):
        def read(phrase, skus):
            if phrase == "плёнка":
                raise Crash
            return {"state":"ok","ranks":{str(skus[0]):7},"depth":DEPTH,"dest":"1","at":"2026-12-02T10:00:00Z"}
        yield read
    # 90% selects the second phrase and simulates a hard stop before a point is complete.
    try:
        perform(store,job,weights=weights,session=broken)
        raise AssertionError("missing control crash")
    except Crash:
        pass
    store.beat(recover=True)
    recovered = store.status(interrupted)["run"]
    assert recovered["state"] == "interrupted"
    store.update(interrupted, "complete", "Позднее обновление", 2, 2, {"cards":[],"points":{}})
    assert store.status(interrupted)["run"] == recovered
    assert (recovered["measured"], recovered["skipped"], recovered["errors"]) == (1, 1, 0)
    assert recovered["result"]["points"][points[0]["key"]]["summary"][str(TARGETS[0]["nm"])]["mean"] == 7


def multi_ui(driver, folder):
    from packages.adapters.bidder_catalog import snapshot_path
    from packages.adapters.bidder_weights import _digest
    from packages.application.bidder_monitor import last_closed_day
    day = last_closed_day()
    path = snapshot_path(folder, day)
    path.parent.mkdir(parents=True)
    cards = [
        dict(nm=210183919, category="Clean", name="iPhone 14", campaigns=[1], total=100,
             clusters={"стекло":80, "плёнка":20}),
        dict(nm=222, category="Matte", name="iPhone 17 Pro Max", campaigns=[2], total=100,
             clusters={"стекло":60, "защита":40}),
        dict(nm=333, category="Matte", name="Нет кампании", campaigns=[], total=None,
             clusters={}, error={"code":"search_cpm_unconfirmed"}),
    ]
    snapshot = dict(schema="bidder_cards_v2", day=day.isoformat(), rows=cards)
    snapshot["sha256"] = _digest(snapshot)
    path.write_text(json.dumps(snapshot))
    store = MonitorStore(folder)
    store.initialize()
    store.beat()
    points = pickups()
    calls = []
    @contextmanager
    def session(point):
        def read(query, skus):
            calls.append((point["key"], query, set(skus)))
            first = point["key"] == points[0]["key"]
            ranks = {str(nm): 2 if first else 6 for nm in skus}
            if query == "плёнка":
                ranks = {"210183919":10} if first else {}
            return dict(state="ok", ranks=ranks, depth=100)
        yield read
    with running_fixture() as f, patch.dict("os.environ", {"BIDDER_STATE_DIR":str(folder)}):
        browser = driver.chromium.launch()
        page = browser.new_page(viewport={"width":1280,"height":800})
        page.request.post(f.base_url+"/login", form={"username":"owner","password":PASSWORD,"next":"/"})
        saved_catalog=path.read_bytes()
        path.unlink()
        page.goto(f.url.replace("ads_tab=keyword-cleaner","ads_tab=bidder"))
        expect(page.locator("[data-bidder-catalog-note]")).to_contain_text("ещё не подготовлен")
        path.write_bytes(saved_catalog)
        page.get_by_role("button",name="Рекламные ставки",exact=True).click()
        page.get_by_role("button",name="Bidder",exact=True).click()
        expect(page.locator("[data-bidder-catalog-note]")).to_have_text("")
        table = page.locator("[data-bidder-table]")
        sku_menu = page.locator(".bidder-skus summary")
        point_menu = page.locator(".bidder-points summary")
        expect(page.locator("[data-bidder-sku-count]")).to_have_text("1")
        before = table.bounding_box()["y"]
        sku_menu.click()
        assert abs(before - table.bounding_box()["y"]) < 1
        page.get_by_role("searchbox", name="Поиск карточки").fill("222")
        expect(page.get_by_role("checkbox", name=re.compile("iPhone 17 Pro Max"))).to_have_count(1)
        page.get_by_role("searchbox", name="Поиск карточки").fill("")
        expect(page.get_by_role("checkbox", name=re.compile("Нет кампании"))).to_be_disabled()
        page.get_by_role("checkbox", name="Matte", exact=True).check()
        page.keyboard.press("Escape")
        expect(sku_menu).to_be_focused()
        point_menu.click()
        assert abs(before - table.bounding_box()["y"]) < 1
        page.locator(".bidder-options input").nth(1).check()
        page.get_by_role("button",name="Запустить замер").click()
        job=store.claim()
        assert job and sorted(job["settings"]["skus"]) == [222,210183919]
        prepared=json.loads(job["result"])
        store.update(job["id"],"running","Большой замер",0,150,dict(prepared,incremental=True))
        store.checkpoint(job["id"],"Получена выдача",1,150,points[0]["key"],"стекло",
                         dict(state="partial", ranks={"210183919":2}, unverified=["222"]))
        progress_url=f.base_url+bidder_http.PREFIX+"/runs/"+job["id"]+"/progress"
        info=page.request.get(progress_url).json()["run"]
        assert (info["total"],info["partial"],info["skipped"])==(150,1,0) and "result" not in info
        # Observe the large run through the actual polling path.
        page.reload()
        expect(page.locator("[data-bidder-status]")).to_contain_text("Частично 1")
        with page.expect_response(lambda response: response.url==progress_url):
            expect(page.get_by_role("progressbar")).to_be_visible()

        try:
            store.submit(job["id"],"owner",[p["key"] for p in points[:2]],90,[222])
            raise AssertionError("same id with different SKU was accepted")
        except BidderError as exc:
            assert exc.status==409
        for skus in ([], None, [True], ["222"], [222,222], [333], [444]):
            try:
                store.submit(str(uuid4()),"owner",[points[0]["key"]],90,skus)
                raise AssertionError("invalid/unavailable SKU accepted")
            except BidderError:
                pass
        # The queued plan must remain usable even when a new catalogue is published.
        saved=path.read_bytes()
        path.unlink()
        perform(store,job,session=session)
        path.write_bytes(saved)
        expect(page.locator("[data-bidder-status]")).to_contain_text("Измерено 6 из 6")
        with store.connection() as db:
            assert not db.execute("SELECT 1 FROM bidder_readings WHERE run_id=?",(job["id"],)).fetchone()
        assert page.request.get(progress_url).json()["run"]["state"]=="complete"
        assert len(calls)==6 and [ids for key,q,ids in calls if q=="стекло"]==[{210183919,222}]*2
        expect(page.locator(".bidder-category th")).to_have_text(["Clean","Matte"])
        first=page.get_by_role("row").filter(has=page.get_by_role("button",name="▸ iPhone 14",exact=True))
        expect(first.locator("td").nth(3)).to_have_text("4,790%")
        point_menu.click()
        page.get_by_role("checkbox",name="Выбрать все ПВЗ").check()
        point_menu.click()
        page.get_by_role("button",name="▸ iPhone 14",exact=True).click()
        for size in (1024,1280,1440):
            page.set_viewport_size({"width":size,"height":800})
            assert table.evaluate("(e)=>e.scrollWidth<=e.clientWidth+1 && e.getBoundingClientRect().right<=innerWidth")
            assert table.locator("table").count()==2
        page.route("**/ads/bidder/skus", lambda route:route.fulfill(status=503,json={"error":"нет справочника"}))
        page.reload()
        expect(page.locator("[data-bidder-status]")).to_contain_text("Замер завершён")
        expect(page.locator(".bidder-category th")).to_have_text(["Clean","Matte"])
        expect(page.get_by_role("button",name="Запустить замер")).to_be_disabled()
        browser.close()


def document_identity():
    """A previous page with the same query can finish after Page.navigate returns."""
    url = "https://www.wildberries.ru/catalog/0/search.aspx?search=glass"
    for requested_status, final_loader, accepted in (
        (200, "old", False), (200, "new", True),
        (498, "old", False), (498, "self-reload", True),
    ):
        guest = GuestPage()
        guest.frame, guest.session = "frame", "session"
        active = "old"

        def reply(method, params=None):
            nonlocal active
            if method == "Page.getFrameTree":
                return {"frameTree":{"frame":{"loaderId":active}}}
            assert method == "Page.navigate"
            for loader, status in (("new", requested_status), (final_loader, 200)):
                guest.event({"method":"Network.responseReceived", "sessionId":"session",
                             "params":{"frameId":"frame", "loaderId":loader, "type":"Document",
                                       "response":{"status":status, "url":url}}})
            active = final_loader
            return {"loaderId":"new"}

        guest.call = reply
        guest.ui = lambda action: {"url":url, "address":"Москва", "guest":True}
        with patch("packages.adapters.bidder_browser.SURFACE_SECONDS", .02):
            try:
                guest.navigate(url, "glass")
            except ObservationError:
                assert not accepted, (requested_status, final_loader)
            else:
                assert accepted and guest.loader == final_loader

def storefront(driver):
    # Serve only synthetic HTML inside a private browser; exercise the actual selection and rank parser.
    browser = driver.chromium.launch()
    page = browser.new_page()
    point = {"address": "Казань, улица Баумана, 12"}
    page.set_default_timeout(3500)
    def respond(route):
        url = urlsplit(route.request.url)
        if url.path == "/search/exactmatch/ru/common/v18/search":
            limit = 190 if parse_qs(url.query).get("query") == ["короткий ответ"] else 201
            query=parse_qs(url.query)["query"][0]
            meta={"original":query if query=="опечатка" else "посторонний запрос", "title":"исправленный запрос"}
            route.fulfill(json={"products":[{"id":i} for i in range(101,limit)],"metadata":meta}); return
        html = """<header><button class="menu--address"></button><a>Войти</a></header><dialog role="dialog">
          <label><input type="radio" checked>Пункт выдачи</label><button id="point">Казань, улица Баумана, 12</button>
          <button id="confirm">Заберу отсюда</button></dialog><main></main><script>
          const addr=document.querySelector('header button'),d=document.querySelector('dialog');
          addr.textContent=localStorage.getItem('place')||'Москва, улица Ленина 1';
          addr.onclick=()=>d.showModal();document.querySelector('#point').onclick=()=>{};
          document.querySelector('#confirm').onclick=()=>{localStorage.setItem('place',document.querySelector('#point').textContent);d.close()};
          const phrase=new URLSearchParams(location.search).get('search');
          if(phrase){document.querySelector('main').innerHTML='<h1></h1><button>По популярности</button>';
            document.querySelector('h1').textContent=phrase;
            if (phrase==='опечатка' || phrase==='чужой заголовок') {
              document.querySelector('h1').textContent='Исправленный запрос';
              const input=document.createElement('input');input.type='search';input.value='исправленный запрос';
              document.querySelector('header').append(input);
            }
            fetch('/search/exactmatch/ru/common/v18/search?resultset=catalog&sort=popular&dest=88&query='+encodeURIComponent(phrase))
              .then(r=>r.json()).then(x=>{
                let drawn = 0, warmup = phrase === "поздняя отрисовка";
                function batch(){
                  for(const p of x.products.slice(drawn, drawn+40)){
                    const el=document.createElement('article');
                    const id=phrase==='перестановка' && p.id===199 ? 999 : p.id;
                    el.style.height='52px';
                    el.innerHTML='<a href="/catalog/'+id+'/detail.aspx">товар</a>';
                    document.querySelector('main').append(el);
                    drawn++;
                  }
                }
                batch();
                addEventListener('scroll',()=>{
                  if(warmup){warmup=false;return;}
                  if(scrollY+innerHeight>=document.documentElement.scrollHeight-500)batch();
                });
              });}
          </script>"""
        route.fulfill(content_type="text/html; charset=utf-8",body=html)
    page.route("**/*",respond)
    # Drive the same CDP adapter as the server through the fixture browser.
    cdp = page.context.new_cdp_session(page)
    guest = GuestPage()
    guest.call = lambda method, params=None: cdp.send(method, params or {})
    guest.frame = guest.call("Page.getFrameTree")["frameTree"]["frame"]["id"]
    guest.session = "fixture"
    for method in ("Network.responseReceived", "Network.loadingFinished"):
        cdp.on(method, lambda params, method=method: guest.event(
            {"method":method, "sessionId":guest.session, "params":params}))
    guest.call("Network.enable")
    guest.navigate("https://www.wildberries.ru/")
    guest.select(point)
    obs = guest.measure(point,"плёнка",[110,155,200,999],"88")
    assert obs["ranks"] == {"110":10,"155":55,"200":100} and obs["depth"] == 100
    corrected = guest.measure(point,"опечатка",[110],"88")
    assert corrected["displayed_query"]=="Исправленный запрос" and corrected["ranks"]=={"110":10}
    with patch("packages.adapters.bidder_browser.SURFACE_SECONDS", 1):
        try:
            guest.measure(point,"чужой заголовок",[110],"88")
            raise AssertionError("a correction from a different original request was accepted")
        except ObservationError:
            pass
    late = guest.measure(point,"поздняя отрисовка",[200],"88")
    assert late["ranks"] == {"200":100} and late["depth"] == 100
    top = guest.measure(point,"перестановка",[110],"88")
    assert top["ranks"] == {"110":10} and top["depth"] == 10 and top["limit"] == 100
    short = guest.measure(point,"короткий ответ",[155],"88")
    assert short["ranks"] == {"155":55} and short["depth"] == 55
    with patch("packages.adapters.bidder_browser.SURFACE_SECONDS", 2):
        partial = guest.measure(point,"перестановка",[110,200,999],"88")
        assert partial["state"] == "partial" and partial["ranks"] == {"110":10}
        assert set(partial["unverified"]) == {"200","999"}
    for phrase, sku in (("перестановка", 999), ("перестановка", 200), ("короткий ответ", 999)):
        with patch("packages.adapters.bidder_browser.SURFACE_SECONDS", 2):
            try:
                guest.measure(point,phrase,[sku],"88")
                raise AssertionError("unfinished or mismatched top-100 produced a position")
            except ObservationError as exc:
                assert "карточек" in str(exc)
    try:
        guest.measure(point,"плёнка",[110],"77")
        raise AssertionError("wrong delivery destination produced a ranking")
    except ObservationError as exc:
        assert "Регион" in str(exc)
    page.route("**/catalog/0/search.aspx?*", lambda r:r.fulfill(status=498, body="Restricted"))
    with patch("packages.adapters.bidder_browser.SURFACE_SECONDS", .8):
        try:
            guest.measure(point,"стекло",[110],"88")
            raise AssertionError("persistent search document denial must stop the run")
        except StorefrontUnavailable as exc:
            assert "498" in str(exc)
    # Two separate line fragments; the center of the union is blank.
    page.set_content('<dialog role="dialog" open><div style="font:16px/48px sans-serif">'
                     '<span class="address-item__name-text">Нижний Новгород,<br>улица Белинского, 55</span>'
                     '</div></dialog>')
    label = page.locator(".address-item__name-text")
    assert label.evaluate("(e) => e.getClientRects().length") >= 2
    assert not label.evaluate("(e) => { const r = e.getBoundingClientRect(); "
                              "return e.contains(document.elementFromPoint(r.x+r.width/2,r.y+r.height/2)); }")
    assert guest.click("point", label.inner_text())
    nizhny = next(p for p in pickups() if p["key"] == "pfo_nizhny_belinskogo_55")
    assert matches_address("Нижегородская область, Нижний Новгород, улица Белинского, д. 55", nizhny)
    assert not matches_address("Свердловская область, Нижний Новгород, улица Белинского, д. 55", nizhny)
    assert not matches_address("Нижегородская область, Нижний Новгород, улица Белинского, д. 55а", nizhny)
    spb = {"city":"Санкт-Петербург","address":"Санкт-Петербург, Чкаловский проспект, 8"}
    assert matches_address("г Санкт-Петербург, Чкаловский Проспект 8", spb)
    assert not matches_address("г Санкт-Петербург, Чкаловский Проспект 8К", spb)
    assert not matches_address("г Москва, Чкаловский Проспект 8", spb)
    assert address_key("Москва 1-я улица 2") != address_key("Москва 2-я улица 1")
    browser.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory, sync_playwright() as driver:
        document_identity()
        run_ui(driver, Path(directory))
        multi_ui(driver, Path(directory) / "multi")
        storefront(driver)
    print("Bidder UI, queue, cycle lock, pickup and weighted rankings OK")
