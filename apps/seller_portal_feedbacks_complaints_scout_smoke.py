"""Local smoke checks for the read-only Seller Portal complaint scout."""

from __future__ import annotations

from pathlib import Path
import sys
import shutil
import tempfile
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apps import seller_portal_feedbacks_complaints_scout as scout
from apps.seller_portal_feedbacks_complaints_scout import (
    DEFAULT_WB_BOT_PYTHON,
    LOCAL_OUTPUT_ROOT,
    ScoutConfig,
    assert_safe_click_label,
    parse_complaint_categories_from_html,
    parse_feedback_rows_from_html,
    parse_my_complaints_rows_from_html,
    parse_row_menu_diagnostics_from_html,
    run_scout,
    score_feedback_match,
)


def main() -> None:
    _assert_feedback_parser()
    _assert_row_menu_parser()
    _assert_category_parser()
    _assert_my_complaints_parser()
    _assert_async_status_navigation()
    _assert_complaint_tab_readiness()
    if "--browser" in sys.argv:
        _assert_complaint_table_dom()
    _assert_matching_scores()
    _assert_no_submit_guard()
    _assert_session_missing_blocker()
    print("seller_portal_feedbacks_complaints_scout_smoke: OK")


def _assert_async_status_navigation() -> None:
    config = SimpleNamespace(start_url="https://fixture.invalid", timeout_ms=20000)
    for key, label, outcomes, expected, clicks in (
        ("pending", "Ждут ответа", ["ready"], True, []),
        ("answered", "Есть ответ", ["timeout", "ready"], True, ["Мои жалобы", "Есть ответ"]),
        ("pending", "Ждут ответа", ["timeout", "timeout"], False, ["Мои жалобы", "Ждут ответа"]),
        ("answered", "Есть ответ", ["login"], False, []),
    ):
        page = Mock()
        path = "/feedbacks/complaints-tab/" + ("not-answered" if key == "pending" else "answered")
        page.url = config.start_url + path
        results = iter(outcomes)

        def wait(page_arg, url, selected, timeout_ms):
            assert url == page.url and selected == label and timeout_ms == config.timeout_ms
            return next(results)

        with (patch.object(scout, "_wait_for_complaints_status_tab", side_effect=wait) as ready,
              patch.object(scout, "_looks_like_login", return_value=False),
              patch.object(scout, "_click_tab_like", return_value=True) as click,
              patch.object(scout, "_wait_settle")):
            result = scout.open_my_complaints_status_tab(page, config, key, label)
        assert result["ok"] is expected and ready.call_count == len(outcomes)
        assert [args.args[-1] for args in click.call_args_list] == clicks


def _assert_complaint_tab_readiness() -> None:
    url = "https://fixture.invalid/feedbacks/complaints-tab/not-answered"
    headers = "Мои жалобы Ждут ответа Есть ответ Товар Причина Описание"
    page = Mock()
    for path, body, observations, expected in (
        (url, headers + "\nЗагрузка…", [[], [{"review_date": "09.12.2026"}]], "ready"),
        (url, headers + "\nЗагрузка…", [[]], ""),
        (url, headers + "\nНет жалоб", [], "ready"),
        (url, headers + "\nУ вас пока нет жалоб\nЗагрузка…", [[]], ""),
        (url, "Войти по телефону", [], "login"),
        (url.replace("not-answered", "answered"), headers, [], ""),
    ):
        page.url = path
        page.locator.return_value.inner_text.return_value = body
        clock = [0.0]
        page.wait_for_timeout.side_effect = lambda ms: clock.__setitem__(0, clock[0] + ms / 1000)
        seen = list(observations)
        def rows(*args, **kwargs):
            return seen.pop(0) if seen else []
        with (patch.object(scout.time, "monotonic", side_effect=lambda: clock[0]),
              patch.object(scout, "extract_visible_complaint_rows", side_effect=rows)):
            assert scout._wait_for_complaints_status_tab(page, url, "Ждут ответа", 400) == expected
        assert not seen


def _assert_complaint_table_dom() -> None:
    url = "https://fixture.invalid/feedbacks/complaints-tab/not-answered"
    html = """<main>Мои жалобы Ждут ответа Есть ответ
      <div role="status">Загрузка…</div>
      <table style="width:100%"><thead><tr style="height:45px"><th>Товар</th><th>Причина</th>
        <th>Описание</th><th>Статус</th><th>Отзыв</th></tr></thead><tbody></tbody></table></main>"""
    with scout.sync_playwright() as playwright:
        chrome = shutil.which("google-chrome") or playwright.chromium.executable_path
        browser = playwright.chromium.launch(executable_path=chrome)
        try:
            page = browser.new_page()
            page.route("**/*", lambda route: route.fulfill(content_type="text/html; charset=utf-8", body=html))
            page.goto(url)
            assert scout.extract_visible_complaint_rows(page, max_rows=20) == []
            assert scout._wait_for_complaints_status_tab(page, url, "Ждут ответа", 150) == ""
            page.evaluate("""() => { setTimeout(() => {
                document.querySelector('[role=status]').remove();
                document.querySelector('tbody').innerHTML = '<tr style="height:50px" role="button" data-testid="Base-table-row">' +
                    '<th data-testid="Base-table-cell">Защитное стекло</th>' +
                    '<th data-testid="Base-table-cell">Причина Спам-реклама</th>' +
                    '<th data-testid="Base-table-cell">Описание Отзыв от 09.12.2026</th></tr>';
            }, 250); }""")
            assert scout._wait_for_complaints_status_tab(page, url, "Ждут ответа", 1500) == "ready"
            assert len(scout.extract_visible_complaint_rows(page, max_rows=20)) == 1
            _assert_distinct_complaint_rows(page)
            _assert_status_identity(page)
            _assert_conflicting_complaint_ids(page)
            page.locator("tbody").evaluate("el => el.replaceChildren()")
            page.locator("main").evaluate("el => el.insertAdjacentHTML('beforeend','<div role=status>Нет жалоб</div>')")
            assert scout._wait_for_complaints_status_tab(page, url, "Ждут ответа", 500) == "ready"
        finally:
            browser.close()


def _assert_distinct_complaint_rows(page) -> None:
    row = page.locator("tbody tr")
    row.evaluate("""el => {
        el.dataset.feedbackId = 'one-feedback-id';
        el.dataset.complaintId = 'complaint-A';
        const other = el.cloneNode(true);
        other.dataset.complaintId = 'complaint-B';
        el.after(other);
    }""")
    for expected in (["complaint-A", "complaint-B"], ["complaint-B", "complaint-A"]):
        rows, _ = scout.collect_complaint_rows_with_scroll(page, max_rows=2)
        assert [r["data_attributes"]["data-complaint-id"] for r in rows] == expected
        capped, stats = scout.collect_complaint_rows_with_scroll(page, max_rows=1)
        assert len(capped) == 1 and stats["overflow_feedback_ids"] == ["one-feedback-id"]
        page.locator("tbody").evaluate("el => el.prepend(el.lastElementChild)")
    page.locator("tbody tr").last.evaluate("el => el.remove()")
    with patch.object(scout, "_wait_settle"):
        rows, stats = scout.collect_complaint_rows_with_scroll(page, max_rows=2)
    assert len(rows) == 1 and rows[0]["data_attributes"]["data-complaint-id"] == "complaint-A"
    assert not stats["overflow_feedback_ids"]
    assert stats["scroll_attempts"] > 1


def _assert_status_identity(page) -> None:
    from apps.seller_portal_feedbacks_complaints_status_sync import _apply_status_updates
    from packages.application.feedback_complaints_dispatch import ComplaintDeferred
    from packages.application.feedback_complaints_readback import exact_fresh_confirmation

    identity = "native-id-000001"
    direct = f'data-feedback-id="{identity}"'
    foreign = 'data-supplier-id="another-seller"'
    conflict = 'data-review-id="another-feedback"'
    for row_attrs, cell_attrs, decision, expected in (
        ("", "", "Отклонена", None),
        (direct, foreign, "Отклонена", None),
        (f"{direct} {foreign}", "", "Отклонена", None),
        (direct, conflict, "Отклонена", None),
        (conflict, direct, "Отклонена", None),
        ("", direct, "Отклонена", "rejected"),
        (direct, "", "Одобрена", "satisfied"),
        (direct, "", "Принята к рассмотрению", None),
        (direct, "", "Не одобрена", None),
        (direct, "", "", None),
    ):
        page.locator("tbody").evaluate("(el, html) => el.innerHTML = html", f"""
            <tr style="height:50px" {row_attrs}>
              <td>Защитное стекло</td><td>Причина спам</td><td>Описание жалобы</td>
              <td>{decision}</td><td {cell_attrs}>Отзыв: одобрена feedbackId={identity}</td>
            </tr>""")
        rows, stats = scout.collect_complaint_rows_with_scroll(page, max_rows=1)
        assert len(rows) == 1
        tabs = {"success": True, "pending": {"rows": []}, "answered": {"rows": rows, "collection_stats": stats}}
        report = {
            "my_complaints": tabs, "run_id": "read", "finished_at": "now",
            "readback_contract": "seller_feedback_exact_v1",
            "session": {"ok": True, "live_supplier_context": {"supplier_id": "fixture"}},
        }
        journal = Mock()
        journal.update_status.side_effect = lambda key, **kw: {"complaint_status": kw["status"]}
        records = [{"feedback_id": identity, "complaint_status": "waiting_response"}]
        _apply_status_updates(report, journal, records, tabs, run_id="read", strict_identity=True)
        assert [u["status"] for u in report["updates"]] == ([expected] if expected else [])
        try:
            proof = exact_fresh_confirmation(report, feedback_id=identity, seller_id="fixture", request_id="read")
        except ComplaintDeferred:
            assert expected is None
        else:
            assert proof["status"] == expected


def _assert_conflicting_complaint_ids(page) -> None:
    from packages.application.feedback_complaints_readback import verified_statuses

    first = """<tr data-complaint-id="one" data-feedback-id="target">
        <td>Описание жалобы на отзыв</td><td data-column="status">Отклонена</td></tr>"""
    for complaint, feedback, text in (
        ("two", "target", "A"),
        ("two", "target", "Отзыв: ИИ-ответы подключены"),
        ("one", "another", "Описание жалобы на отзыв"),
    ):
        second = f"""<tr data-complaint-id="{complaint}" data-feedback-id="{feedback}">
            <td>{text}</td><td data-column="status">Отклонена</td></tr>"""
        for html in (first + second, second + first):
            page.locator("tbody").evaluate("(el, html) => el.innerHTML = html", html)
            for limit in (1, 2):
                rows, stats = scout.collect_complaint_rows_with_scroll(page, max_rows=limit)
                assert len(rows) == limit and all(r["decision_label"] == "rejected" for r in rows)
                tabs = {"answered": {"rows": rows, "collection_stats": stats}}
                assert not verified_statuses(tabs, "fixture")
            assert not verified_statuses(
                {"pending": {"rows": rows[:1]}, "answered": {"rows": rows[1:]}}, "fixture"
            )


def _assert_feedback_parser() -> None:
    rows = parse_feedback_rows_from_html(
        """
        <article data-scout-feedback-row data-feedback-id="feedback-abc-12345678">
          <div>Товар: Крем для рук</div>
          <div>Артикул WB 123456789</div>
          <div>Артикул продавца 777777</div>
          <div>Оценка 2 звезды</div>
          <div>Дата 28.04.2026</div>
          <div>Отзыв</div><div>Упаковка пришла мятая, запах не соответствует описанию.</div>
          <button aria-label="Ещё">⋮</button>
        </article>
        """,
        max_rows=3,
    )
    if len(rows) != 1:
        raise AssertionError(f"expected one feedback row, got {rows}")
    row = rows[0]
    if row["hidden_feedback_id"] != "feedback-abc-12345678":
        raise AssertionError(f"feedback id not extracted: {row}")
    if row["rating"] != "2" or row["review_date"] != "28.04.2026":
        raise AssertionError(f"rating/date not extracted: {row}")
    if not row["three_dot_menu_found"]:
        raise AssertionError(f"three-dot menu not detected: {row}")

    live_like_rows = parse_feedback_rows_from_html(
        """
        <tr data-scout-feedback-row>
          <td><a href="https://www.wildberries.ru/catalog/428855306/detail.aspx">
            Защитное стекло матовое на iPhone 15 / 16
          </a></td>
          <td><button>(Matte) iPhone 15 / 16</button><button>428855306</button></td>
          <td>01.05.2026 в 16:38</td>
          <td><div>Плюсы: Упаковала</div><div>Минусы: Плохое качество</div><div>Комментарий: Спасибо</div></td>
          <td><button>...</button></td>
        </tr>
        """,
        max_rows=3,
    )
    live_row = live_like_rows[0]
    if live_row["supplier_article"] != "(Matte) iPhone 15 / 16" or live_row["wb_article"] != "428855306":
        raise AssertionError(f"live-like articles not extracted: {live_row}")
    if live_row["review_datetime"] != "01.05.2026 в 16:38":
        raise AssertionError(f"review datetime not extracted: {live_row}")
    if live_row["pros_snippet"] != "Упаковала" or live_row["cons_snippet"] != "Плохое качество":
        raise AssertionError(f"pros/cons not extracted: {live_row}")
    if live_row["review_tags"] != ["Плохое качество"] or live_row["cons_tags"] != ["Плохое качество"]:
        raise AssertionError(f"visible WB chips/tags not extracted: {live_row}")


def _assert_row_menu_parser() -> None:
    global_only = parse_row_menu_diagnostics_from_html(
        """
        <main>
          <button>Пожаловаться на отзыв</button>
        </main>
        """
    )
    if global_only["complaint_action_found"]:
        raise AssertionError(f"global complaint action must not count as row menu: {global_only}")

    menu = parse_row_menu_diagnostics_from_html(
        """
        <div data-scout-row-menu class="Dropdown-list">
          <button>Запросить возврат</button>
          <button>Пожаловаться на отзыв</button>
        </div>
        """
    )
    if menu["menu_items_found"] != ["Запросить возврат", "Пожаловаться на отзыв"]:
        raise AssertionError(f"row menu items not parsed: {menu}")
    if not menu["complaint_action_found"]:
        raise AssertionError(f"complaint action not found in row menu: {menu}")


def _assert_category_parser() -> None:
    modal = parse_complaint_categories_from_html(
        """
        <section role="dialog">
          <h2>Пожаловаться на отзыв</h2>
          <label><input type="radio">Отзыв не относится к товару</label>
          <label><input type="radio">Спам-реклама в тексте</label>
          <label><input type="radio">Другое</label>
          <textarea placeholder="Опишите причину жалобы"></textarea>
          <div>Выберите причину, описание до 1000 символов</div>
          <button>Отправить</button>
        </section>
        """
    )
    if modal["categories"] != ["Отзыв не относится к товару", "Спам-реклама в тексте", "Другое"]:
        raise AssertionError(f"category list mismatch: {modal}")
    if not modal["submit_button_seen"]:
        raise AssertionError(f"submit button must be detected, not clicked: {modal}")
    if not modal["validation_hints"]:
        raise AssertionError(f"validation hints not extracted: {modal}")


def _assert_my_complaints_parser() -> None:
    rows = parse_my_complaints_rows_from_html(
        """
        <tr data-scout-complaint-row data-complaint-id="complaint-1">
          <td>Товар: Крем для рук</td>
          <td>Артикул WB 123456789</td>
          <td>Причина</td><td>Другое</td>
          <td>Описание</td><td>Просим проверить отзыв</td>
          <td>Отзыв</td><td>Упаковка пришла мятая.</td>
          <td>Оценка 2 звезды</td>
          <td>Дата 28.04.2026</td>
          <td data-column="status">Отклонена</td>
        </tr>
        """,
        max_rows=3,
    )
    if len(rows) != 1:
        raise AssertionError(f"expected one complaint row, got {rows}")
    row = rows[0]
    if row["complaint_reason"] != "Другое":
        raise AssertionError(f"reason not extracted: {row}")
    if row["decision_label"] != "rejected":
        raise AssertionError(f"decision not extracted: {row}")
    if row["review_rating"] != "2":
        raise AssertionError(f"review rating not extracted: {row}")


def _assert_matching_scores() -> None:
    exact = score_feedback_match(
        {"feedback_id": "fb-1", "text": "Очень длинный отзыв про товар", "rating": "2"},
        {"hidden_feedback_id": "fb-1", "text_snippet": "другой текст"},
    )
    if exact["status"] != "exact" or exact["score"] != 1.0:
        raise AssertionError(f"exact match failed: {exact}")

    high = score_feedback_match(
        {
            "text": "Упаковка пришла мятая, запах не соответствует описанию товара",
            "rating": "2",
            "created_at": "2026-04-28 10:25",
            "nm_id": "123456789",
        },
        {
            "text_snippet": "Упаковка пришла мятая, запах не соответствует описанию товара",
            "rating": "2",
            "review_datetime": "28.04.2026 в 10:25",
            "review_date": "28.04.2026",
            "nm_id": "123456789",
        },
    )
    if high["status"] != "high" or high["score"] < 0.82:
        raise AssertionError(f"high match failed: {high}")
    if "same exact datetime" not in high["reasons"]:
        raise AssertionError(f"datetime match reason missing: {high}")

    ambiguous = score_feedback_match(
        {"text": "Короткий похожий отзыв", "rating": "3", "created_date": "2026-04-28"},
        {"text_snippet": "Короткий похожий отзыв", "rating": "3", "review_date": "2026-04-28"},
    )
    if ambiguous["status"] != "ambiguous":
        raise AssertionError(f"ambiguous match failed: {ambiguous}")

    missing = score_feedback_match({"text": "Совсем другой отзыв"}, {"text_snippet": "Нет совпадения"})
    if missing["status"] != "not_found":
        raise AssertionError(f"not_found match failed: {missing}")


def _assert_no_submit_guard() -> None:
    assert_safe_click_label("Пожаловаться на отзыв", purpose="open_complaint_modal")
    assert_safe_click_label("Закрыть", purpose="close_modal")
    assert_safe_click_label("Отмена", purpose="close_modal")
    for label in ("Отправить", "Подать жалобу", "Сохранить", "Пожаловаться"):
        try:
            assert_safe_click_label(label, purpose="tab_navigation")
        except RuntimeError:
            continue
        raise AssertionError(f"submit-like label was not blocked: {label}")


def _assert_session_missing_blocker() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        config = ScoutConfig(
            mode="full-scout",
            storage_state_path=Path(tmp) / "missing_storage_state.json",
            wb_bot_python=DEFAULT_WB_BOT_PYTHON,
            output_root=LOCAL_OUTPUT_ROOT,
            start_url="https://seller.wildberries.ru",
            max_feedback_rows=1,
            max_complaint_rows=1,
            max_modal_reviews=0,
            open_complaint_modal=False,
            headless=True,
            timeout_ms=5000,
            write_artifacts=False,
        )
        report = run_scout(config)
    if report["session"]["status"] != "seller_portal_session_missing":
        raise AssertionError(f"missing session blocker not surfaced: {report}")
    if report["read_only_guards"]["complaint_submit_clicked"]:
        raise AssertionError(f"submit guard violated: {report}")


if __name__ == "__main__":
    main()
