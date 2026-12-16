// The clock, dates, priorities and closure decisions belong to the service.
const dayIndicator = (() => {
  const button = document.querySelector("[data-day-indicator]");
  const tip = document.getElementById("day-tooltip");
  const dialog = document.getElementById("day-dialog");
  const details = dialog.querySelector("[data-day-details]");
  const colors = {green: "#29B474", gray: "#A6A9AF", yellow: "#F5BD35", red: "#EB5757"};
  const labels = {main: "Основные", finance: "Финансы WB"};
  const startLabels = {
    pending: "Ждём запуска", on_time: "Вовремя", late: "С опозданием",
    missed: "Пропущен", interrupted: "Прерван до первого этапа", refused: "Отказ", unknown: "Старт уточняется"
  };
  const localTime = new Intl.DateTimeFormat("ru-RU", {
    timeZone: "Asia/Tbilisi", dateStyle: "short", timeStyle: "medium"
  });
  const stamp = value => value && localTime.format(new Date(value));
  const day = value => value.split("-").reverse().join(".");
  const last = {};
  let busy = false;
  let lines = [];
  let previous;
  function element(tag, value) {
    const node = document.createElement(tag);
    node.textContent = value;
    return node;
  }

  function describe(key, line) {
    const item = last[key];
    const section = document.createElement("section");
    section.append(element("h3", line));
    if (!item) return section;
    const fields = document.createElement("dl");
    const row = (label, value) => {
      if (value) fields.append(element("dt", label), element("dd", value));
    };
    row("Проверяем", day(item.as_of_date));
    if (item.displayed_date !== item.as_of_date) row("Показан результат", day(item.displayed_date));
    if (item.displayed_date !== item.as_of_date) row("Новая проверка", item.checking_reason);
    if (key === "main") {
      row("План по Тбилиси", stamp(item.scheduled_at));
      row("Старт 05:00", startLabels[item.start]);
      row("Первый этап", stamp(item.first_stage_at));
      row("Остановка", item.failed_stage);
      row("Утренний цикл", item.cycle_id);
      if (item.journal_unknown) row("Журнал", "Уточняем данные о запуске");
    } else {
      row("Срок по Тбилиси", "18:00");
    }
    const check = item.check;
    row("Результат по Тбилиси", stamp(item.confirmed_at));
    if (check) {
      if (key === "finance" || item.cycle_id !== check.cycle_id) row("Проверка", check.cycle_id);
      row("Подробности", check.details);
      row("Не хватает SKU", check.missing_nm_ids.join(", "));
      row("Источники", check.source_version);
      row("Состав", check.scope_version);
      row("Правила", check.rules_version);
      const proof = check.publication;
      if (proof) {
        row("Подтверждение", proof.confirmation_id);
        row("Витрина", proof.snapshot_id);
        row("История", proof.history_edition);
      }
    }
    section.append(fields);
    return section;
  }

  function position() {
    if (tip.hidden) return;
    const box = button.getBoundingClientRect();
    const left = Math.min(box.left + box.width / 2 - tip.offsetWidth / 2, innerWidth - tip.offsetWidth - 8);
    tip.style.left = Math.max(8, left) + "px";
    tip.style.top = (box.bottom + tip.offsetHeight + 12 < innerHeight
      ? box.bottom + 8 : Math.max(8, box.top - tip.offsetHeight - 8)) + "px";
  }
  function render(data) {
    const signature = JSON.stringify(data);
    if (signature === previous) return;
    previous = signature;
    const keys = Object.keys(labels);
    const next = keys.map(key => {
      const item = data && data[key];
      if (item && item.part === key && Object.hasOwn(colors, item.color) && item.tooltip) {
        last[key] = item;
        button.style.setProperty("--day-" + key, colors[item.color]);
        return item.tooltip;
      }
      return last[key] ? last[key].tooltip + " · нет связи" : labels[key] + " — статус недоступен";
    });
    lines = next;
    tip.replaceChildren(...lines.map(line => element("div", line)));
    button.setAttribute("aria-label", "Полнота дня. " + lines.join(". "));
    if (dialog.open) details.replaceChildren(...keys.map((key, i) => describe(key, lines[i])));
    position();
  }
  async function refresh() {
    if (busy || document.hidden || !isVitrinaTabActive()) return;
    busy = true;
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 5000);
    try {
      const response = await fetch(WEB_VITRINA_CONFIG.day_indicator_path, {
        cache: "no-store", signal: controller.signal
      });
      render(response.ok ? await response.json() : null);
    } catch {
      render(null);
    } finally {
      clearTimeout(timeout);
      busy = false;
    }
  }
  function show() {
    if (dialog.open) return;
    tip.hidden = false;
    position();
  }
  function hide() { tip.hidden = true; }
  button.addEventListener("pointerenter", show);
  button.addEventListener("pointerleave", hide);
  button.addEventListener("focus", show);
  button.addEventListener("blur", hide);
  button.addEventListener("keydown", event => { if (event.key === "Escape") hide(); });
  button.addEventListener("click", () => {
    hide();
    details.replaceChildren(...Object.keys(labels).map((key, i) => describe(key, lines[i])));
    dialog.showModal();
  });
  dialog.addEventListener("close", hide);
  window.addEventListener("resize", position);
  window.addEventListener("scroll", hide, true);
  window.addEventListener("online", refresh);
  document.addEventListener("visibilitychange", refresh);
  setInterval(refresh, 10000);
  render(null);
  return {refresh};
})();
