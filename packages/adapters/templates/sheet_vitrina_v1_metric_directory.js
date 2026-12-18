/* Settings UI. Only the server can resolve a selection and commit its preview. */
window.WbcMetricDirectory = (() => {
  "use strict";
  const config = JSON.parse(document.getElementById("sheet-vitrina-v1-settings-config").textContent);
  const root = document.getElementById("wbc-mt2");
  const el = id => document.getElementById("mt-" + id);
  const box = el("box");
  const pageSize = 12;
  const display = {shown: "Показано", collapsed: "Свёрнуто", hidden: "Скрыто"};
  const labels = {display: "Моя витрина", group: "Группа", rule: "Правило полноты"};
  const stock = "Достаточно остатка WB или FBS в любой момент дня либо заказа. Учитываем ассортимент на дату и новые SKU до решения.";
  const roles = {main: "Основные данные", finance: "Финансы WB", deferred: "Отдельная проверка выкупа",
    reference: "Справочно", retired: "Выводится из работы", unknown: "Требуется сверка"};
  const selected = new Set();
  let data, page = 0, result = [], sorting = "", reverse = false, busy = false, rulesTab = false;
  let prefBusy = false;
  const esc = value => String(value ?? "").replaceAll("&", "&amp;").replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;").replaceAll('"', "&quot;").replaceAll("'", "&#39;");
  const norm = value => String(value).trim().toLowerCase().replaceAll("ё", "е").replaceAll("дрр", "drr");
  const button = (text, fn, style = "") => {
    const node = document.createElement("button");
    node.type = "button";
    node.textContent = text;
    node.className = style;
    node.onclick = fn;
    return node;
  };
  const options = (choices, chosen) => Object.entries(choices).map(([key, name]) =>
    '<option value="' + esc(key) + '"' + (key === chosen ? " selected" : "") + '>' + esc(name) + "</option>").join("");
  const rules = () => Object.fromEntries(Object.entries(data.rules).map(([k, r]) => [k, r.name]));
  const choices = key => key === "display" ? display : key === "rule" ? {"": "Авто", ...rules()} : data.groups;
  const archive = () => el("view").value === "archive";
  const linked = key => data.rows.filter(row => row.rule === key);
  function feedback(message = "", error = false) {
    const out = box.open && error ? el("error") : el("feedback");
    out.textContent = message;
    out.classList.toggle("error", error);
    out.hidden = !message;
  }
  async function request(path, payload) {
    const headers = {"Accept": "application/json", "X-WebCore-User-Config-Key": config.user_config_key};
    const init = {cache: "no-store", headers};
    if (payload) {
      headers["Content-Type"] = "application/json";
      init.method = "POST";
      init.body = JSON.stringify(payload);
    }
    const response = await fetch(path, init);
    const value = await response.json();
    if (!response.ok) throw new Error(value.error || "Перечитайте настройки.");
    return value;
  }
  function filterOptions() {
    const fill = (id, values) => {
      const old = el(id).options.length ? el(id).value : Object.keys(values)[0];
      el(id).innerHTML = options(values, old);
    };
    fill("group", {"": "Все группы", ...data.groups});
    fill("rule", {"*": "Все правила", "": "Авто", ...rules()});
    fill("view", {"": "Все активные", ...display, archive: "Архив"});
    fill("action", data.admin ? labels : {display: labels.display});
    updateAction();
  }
  function updateAction() {
    el("value").innerHTML = options(choices(el("action").value), el("value").value);
    updateSelection();
  }
  function updateSelection() {
    if (!data) return;
    const n = selected.size;
    el("all").checked = n > 0 && n === result.length;
    el("all").indeterminate = n > 0 && n < result.length;
    el("all").disabled = !result.length || (archive() && !data.admin);
    el("archive").classList.toggle("ready", n > 0);
    el("archive").disabled = !data.admin;
    el("archive").textContent = archive() ? "Вернуть из архива" : "В архив";
    el("archive").dataset.tooltip = data.admin ? "Для всех пользователей. История сохранится." : "Доступно администратору";
    el("goto").hidden = archive() || !data.rows.some(r => r.archived);
    el("batch").hidden = !n;
    for (const id of ["action", "value", "apply"]) el(id).hidden = archive();
    const changed = result.filter(row => selected.has(row.id) &&
      (archive() || row[el("action").value] !== el("value").value)).length;
    el("selected").textContent = "Выбрано " + n + " · изменится " + changed;
    el("apply").disabled = !changed;
  }
  function field(row, key) {
    const disabled = row.archived || (!data.admin && key !== "display");
    const cls = key === "rule" ? row.rule ? "usesrule" : "auto" : key === "display" ? "view" : "";
    const opt = Object.entries(choices(key)).map(([k, name]) => {
      const incompatible = key === "rule" && k && data.rules[k].condition && !row.compatible;
      return '<option value="' + esc(k) + '"' + (k === row[key] ? " selected" : "") +
        (incompatible || (key === "group" && k === "other") ? " disabled" : "") + ">" + esc(name) + "</option>";
    }).join("");
    return '<span class="inline ' + cls + '"><select data-field="' + key + '" data-id="' + esc(row.id) +
      '" aria-label="' + esc(labels[key] + " · " + row.name) + '"' + (disabled ? " disabled" : "") + ">" + opt + "</select></span>";
  }
  function render() {
    const query = norm(el("find").value);
    const rule = el("rule").value, group = el("group").value, view = el("view").value;
    result = data.rows.filter(r => r.archived === archive() && (!group || r.group === group) &&
      (rule === "*" || r.rule === rule) && (archive() || !view || r.display === view) &&
      norm([r.name, r.total, r.sku].join(" ")).includes(query));
    if (sorting) {
      const name = r => sorting === "group" ? data.groups[r.group] + " " + r.name : r.name;
      result.sort((a, b) => name(a).localeCompare(name(b), "ru") * (reverse ? -1 : 1));
    }
    const pages = Math.max(1, Math.ceil(result.length / pageSize));
    page = Math.min(page, pages - 1);
    el("n").textContent = data.rows.filter(r => !r.archived).length;
    el("nr").textContent = Object.keys(data.rules).length;
    el("body").innerHTML = result.slice(page * pageSize, (page + 1) * pageSize).map(row => {
      const checked = selected.has(row.id);
      return '<tr class="' + (checked ? "sel" : "") + '"><td class="check"><label><input type="checkbox" data-pick="' +
        esc(row.id) + '" aria-label="' + esc("Выбрать " + row.name) + '"' + (checked ? " checked" : "") +
        (archive() && !data.admin ? " disabled" : "") + '></label></td><td><button type="button" class="name" data-open="' +
        esc(row.id) + '" data-tooltip="' + esc(row.source) + '" aria-haspopup="dialog" aria-description="' + esc(row.source) + '">' +
        esc(row.name) + '</button><span class="sm">' + esc(data.groups[row.group]) + '</span><span class="sm visible">' +
        display[row.display] + '</span></td><td class="mut gcell">' + field(row, "group") + "</td><td>" +
        field(row, "rule") + '</td><td class="vcell">' + field(row, "display") + "</td></tr>";
    }).join("") || '<tr><td colspan="5">По этим условиям метрик нет.</td></tr>';
    el("page").textContent = (page + 1) + " / " + pages;
    el("info").textContent = (archive() ? "В архиве " : "Найдено ") + result.length;
    el("prev").disabled = !page;
    el("next").disabled = page + 1 >= pages;
    el("new").hidden = !data.admin;
    el("rbody").innerHTML = Object.entries(data.rules).map(([key, rule]) =>
      '<tr><td><button type="button" class="name" data-rule="' + esc(key) + '">' + esc(rule.name) +
      '</button></td><td class="rdesc">' + (rule.condition ? stock : "Условие не задано") +
      '</td><td>По метрике</td><td><button type="button" class="link" data-linked="' + esc(key) +
      '" aria-label="' + esc("Связанные метрики · " + rule.name) + '">' + linked(key).length + "</button></td></tr>").join("");
    updateSelection();
  }
  function tab(rulesMode) {
    rulesTab = rulesMode;
    el("table").hidden = el("archivebar").hidden = rulesMode;
    el("library").hidden = !rulesMode;
    el("list").setAttribute("aria-selected", String(!rulesMode));
    el("rules").setAttribute("aria-selected", String(rulesMode));
    feedback();
  }
  function dialog(title, body, actions) {
    hideTooltip();
    el("title").textContent = title;
    el("edit").innerHTML = body;
    el("actions").replaceChildren(...actions);
    el("error").hidden = true;
    if (!box.open) box.showModal();
    el("close").focus({preventScroll: true});
  }
  const dismiss = () => button("Отмена", () => box.close());
  function card(row) {
    const policy = row.policy;
    const levels = [policy.levels.TOTAL && "Итого", policy.levels.GROUP && "Группы",
      policy.levels.SKU && "SKU"].filter(Boolean).join(" · ");
    const actions = [button(row.archived ? "Вернуть из архива" : "В архив", () =>
      preview({action: row.archived ? "restore" : "archive", ids: [row.id]}), "danger")];
    actions[0].disabled = !data.admin;
    dialog(row.name, '<p class="dtext">' + esc([roles[policy.role], levels, policy.deadline].filter(Boolean).join(" · ")) +
      '</p><p class="dtext">' + esc(row.source) +
      '</p><div class="fields">' + ["group", "rule", "display"].map(key =>
      "<label>" + labels[key] + field(row, key) + "</label>").join("") + "</div>", actions);
  }
  const linkedList = names => names.length ? "<ul>" + names.map(n => "<li>" + esc(n) + "</li>").join("") + "</ul>" : "<p>Нет привязок.</p>";
  function ruleEditor(key = "", copy = false) {
    const rule = data.rules[key] || {name: "", condition: ""};
    const canEdit = data.admin && (copy || key !== "stock");
    const actions = [];
    if (data.admin && key && !copy) actions.push(button("Копировать", () => ruleEditor(key, true)));
    if (canEdit && key && !copy && !linked(key).length) actions.push(button("Удалить", () => preview({action: "delete", key}), "danger"));
    if (canEdit) actions.push(button("Сохранить", () => {
      const name = el("name").value.trim(), condition = el("condition").value;
      preview(copy ? {action: "copy", key, name} : key ? {action: "edit", key, name, condition} : {action: "create", name, condition});
    }, "pri"));
    dialog(copy ? "Копия правила" : key ? rule.name : "Создать правило",
      '<div class="fields"><label>Название<input id="mt-name" type="text" maxlength="70" value="' +
      esc((copy ? "Копия · " : "") + rule.name) + '"' + (canEdit ? "" : " disabled") +
      '></label><label>Условие<select id="mt-condition"' + (canEdit && !copy ? "" : " disabled") + ">" +
      options({"": "Не задано", stock: "Остаток или заказ"}, rule.condition) +
      '</select></label></div><p class="dtext" id="mt-condition-hint"></p><p class="dtext">Срок и влияние пропуска указаны в карточке метрики.</p>' +
      (key && !copy ? linkedList(linked(key).map(r => r.name)) : ""), actions);
    el("condition").onchange = () => { el("condition-hint").textContent = el("condition").value ? stock : ""; };
    el("condition").onchange();
    if (canEdit) el("name").focus();
  }
  async function preview(command) {
    if (busy || !data) return;
    busy = true;
    const payload = {...command, token: data.token};
    try {
      const check = await request(config.metric_directory_path, payload);
      const title = {archive: "В архив для всех пользователей", restore: "Вернуть для всех пользователей", delete: "Удалить правило",
                     create: "Создать правило", edit: "Изменить общее правило", copy: "Создать копию"}[command.action] || labels[command.action];
      const affected = check.affected ? linkedList(check.affected) : "";
      const who = command.action === "display" ? "Изменится только ваша витрина." : "Изменение общее для всех пользователей.";
      const target = command.ids ? choices(command.action)?.[command.value] : command.name || data.rules[command.key]?.name;
      const single = command.ids?.length === 1 ? data.rows.find(row => row.id === command.ids[0]).name : "";
      const confirm = button("Подтвердить", async () => {
        if (busy) return;
        busy = confirm.disabled = true;
        try {
          data = await request(config.metric_directory_path, {...payload, confirm: check.confirm});
          box.close();
          selected.clear();
          filterOptions();
          render();
          feedback("Сохранено. Изменений " + check.changed + ".");
          window.parent.postMessage({type: "wbc_metric_directory_changed", user: config.user_config_key}, location.origin);
        } catch (error) {
          feedback(error.message + " Перечитайте список перед повторным изменением.", true);
        } finally { busy = false; }
      }, "pri");
      confirm.disabled = !check.changed;
      dialog(title, "<p>" + esc([single, target].filter(Boolean).join(" → ")) + "</p><p>Выбрано " + check.selected + " · изменится " + check.changed +
        '</p><p class="dtext">' + who + " " + esc(check.effect || "") + "</p>" + affected, [dismiss(), confirm]);
    } catch (error) { feedback(error.message, true); }
    finally { busy = false; }
  }
  async function load() {
    if (busy || !config.metric_directory_path) return;
    busy = true;
    try {
      const fresh = await request(config.metric_directory_path);
      if (data && data.token !== fresh.token) selected.clear();
      data = fresh;
      filterOptions();
      render();
      feedback();
    } catch (error) { feedback(error.message, true); }
    finally { busy = false; }
  }
  function filtered() { page = 0; selected.clear(); if (data) render(); }
  function sort(key) { reverse = sorting === key && !reverse; sorting = key; page = 0; if (data) render(); }
  for (const id of ["find", "group", "rule", "view"]) el(id).addEventListener("input", filtered);
  el("sortname").onclick = () => sort("name");
  el("sortgroup").onclick = () => sort("group");
  el("list").onclick = () => tab(false);
  el("rules").onclick = () => tab(true);
  el("new").onclick = () => ruleEditor();
  el("reload").onclick = load;
  el("close").onclick = () => box.close();
  el("prev").onclick = () => { page--; render(); };
  el("next").onclick = () => { page++; render(); };
  el("goto").onclick = () => {
    el("view").value = "archive";
    el("find").value = el("group").value = "";
    el("rule").value = "*";
    filtered();
  };
  el("all").onchange = () => {
    selected.clear();
    if (el("all").checked) result.forEach(row => selected.add(row.id));
    render();
  };
  el("clear").onclick = () => { selected.clear(); render(); };
  el("archive").onclick = () => selected.size ? preview({action: archive() ? "restore" : "archive", ids: [...selected]})
                                               : feedback("Отметьте строки слева от названия метрики.");
  el("action").onchange = updateAction;
  el("value").onchange = updateSelection;
  el("apply").onclick = () => preview({action: el("action").value, ids: [...selected], value: el("value").value});
  root.addEventListener("change", event => {
    const node = event.target, {pick, field, id} = node.dataset;
    if (pick) {
      if (node.checked) selected.add(pick); else selected.delete(pick);
      node.closest("tr").classList.toggle("sel", node.checked);
      updateSelection();
    }
    if (field) {
      const value = node.value;
      node.value = data.rows.find(row => row.id === id)[field];
      preview({action: field, ids: [id], value});
    }
  });
  root.addEventListener("click", event => {
    const {open, rule, linked: key} = event.target.dataset;
    if (open) card(data.rows.find(r => r.id === open));
    if (rule) ruleEditor(rule);
    if (key) dialog(data.rules[key].name, linkedList(linked(key).map(r => r.name)), [
      button("К метрикам", () => {
        box.close(); tab(false); el("rule").value = key; el("group").value = el("find").value = el("view").value = ""; filtered();
      })]);
  });
  let tooltipOwner = null;
  function hideTooltip() {
    tooltipOwner = null;
    el("tip").hidden = true;
  }
  function tooltip(event) {
    const node = event.target.closest("[data-tooltip]");
    if (!node || box.open) return;
    tooltipOwner = node;
    const tip = el("tip"), rect = node.getBoundingClientRect();
    tip.textContent = node.dataset.tooltip;
    tip.hidden = false;
    tip.style.left = Math.max(6, Math.min(rect.left, innerWidth - tip.offsetWidth - 8)) + "px";
    tip.style.top = (rect.bottom + tip.offsetHeight + 12 < innerHeight ? rect.bottom + 5 : rect.top - tip.offsetHeight - 5) + "px";
  }
  for (const key of ["mouseover", "focusin"]) root.addEventListener(key, tooltip);
  root.addEventListener("mouseout", event => {
    // A layout change can deliver a sibling's mouseout after keyboard focus moved.
    if (!tooltipOwner?.contains(event.target) || tooltipOwner.contains(event.relatedTarget) ||
        tooltipOwner.contains(document.activeElement)) return;
    hideTooltip();
  }, true);
  for (const key of ["focusout", "keydown", "scroll"]) root.addEventListener(key, hideTooltip, true);
  document.querySelector('[data-settings-tab-button="metrics"]').hidden = !config.metric_directory_path;

  const descriptions = {
    fbo: ["Поставки FBO", "Нужно уточнить склад, резерв, состав поставки или распределение расходов."],
    bots: ["Боты WB", "Покупателю или продавцу нужно войти в WB."],
    ads: ["Рекламные кампании", "У товара из ассортимента есть остаток или заказ, но нет активной кампании в поиске."]
  };
  // 0275 owns the existing local preference. Forward its event only after the server accepts it.
  let forwardBotChange = false;
  el("channels").addEventListener("change", event => {
    if (event.target.id !== "botAlertsEnabled" || forwardBotChange) return;
    event.stopImmediatePropagation();
    void event.target.onchange();
  }, true);
  async function notifications() {
    if (prefBusy) return;
    prefBusy = true;
    const out = el("channel-state");
    el("channel-retry").hidden = true;
    try {
      let prefs = await request(config.notification_prefs_path);
      const list = el("channels");
      const original = document.getElementById("botAlertsEnabled");
      const oldLabel = original?.closest(".bot-preference");
      list.replaceChildren();
      for (const [key, available] of Object.entries(prefs.channels)) {
        const [name, detail] = descriptions[key];
        const label = document.createElement("label");
        label.className = "notice-row";
        label.innerHTML = "<span>" + name + "<small>" + detail + "</small></span>";
        list.append(label);
        if (!available) {
          label.insertAdjacentHTML("beforeend", '<small class="pending">Ожидает подключения</small>');
          continue;
        }
        // Move the actual bot preference and retain its local migration and 0275 event handler.
        const control = key === "bots" ? original : document.createElement("input");
        if (!control) throw new Error("Нет настройки входа WB.");
        control.type = "checkbox";
        control.setAttribute("role", "switch");
        control.setAttribute("aria-label", name);
        control.checked = prefs.values[key] ?? (key === "bots" ? control.checked : true);
        label.append(control);
        control.onchange = async () => {
          if (prefBusy || forwardBotChange) return;
          prefBusy = true;
          list.inert = true;
          try {
            prefs = await request(config.notification_prefs_path, {revision: prefs.revision, channel: key, enabled: control.checked});
            if (key === "bots") {
              forwardBotChange = true;
              try { control.dispatchEvent(new Event("change")); } finally { forwardBotChange = false; }
            }
            out.textContent = "";
            window.parent.postMessage({type: "wbc_notification_preferences", user: config.user_config_key}, location.origin);
            try { localStorage.setItem("wbc:notifications:update:" + config.user_config_key, String(Date.now())); } catch (_) {}
          } catch (error) {
            control.checked = !control.checked;
            out.textContent = error.message;
            el("channel-retry").hidden = false;
          } finally { list.inert = false; prefBusy = false; }
        };
      }
      if (oldLabel) oldLabel.remove();
      out.textContent = list.children.length ? "" : "Доступных уведомлений пока нет.";
    } catch (error) {
      out.textContent = error.message;
      el("channel-retry").hidden = false;
    } finally { prefBusy = false; }
  }
  window.addEventListener("message", event => {
    if (event.origin === location.origin && event.source === parent && event.data?.type === "wbc_refresh_directory" &&
        !root.hidden && !box.open && !document.getElementById("directoriesGroupPanel").hidden) load();
  });
  const oldBots = document.getElementById("botAlertsEnabled")?.closest(".bot-preference");
  if (oldBots) oldBots.hidden = true;
  el("channel-retry").onclick = notifications;
  return {load, notifications};
})();
