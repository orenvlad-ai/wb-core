/* Receipt evidence comes from the current server revision. Never persist approvals in a draft. */
(function () {
  "use strict";
  const keys = ["invoice", "packing", "settlement", "bank", "customs", "logistics", "cost"];
  const labels = {ok:"Проверено", review:"Требуется решение", blocked:"Не подтверждено"};
  const rub = new Intl.NumberFormat("ru-RU", {style:"currency", currency:"RUB"});
  function node(tag, text, cls) {
    const el = document.createElement(tag);
    if (text != null) el.textContent = text;
    if (cls) el.className = cls;
    return el;
  }
  function button(label, click) {
    const el = node("button", label, "compact");
    el.type = "button";
    el.addEventListener("click", click);
    return el;
  }
  function evidence(text) {
    return String(text).replace(/\b(\d{4})-(\d\d)-(\d\d)\b/g, "$3.$2.$1")
      .replace(/(^|\s)(\d+\.\d{2}) ₽/g, (_, space, amount) => space + rub.format(Number(amount)));
  }
  function acceptedAt(value) {
    if (!value || !Number.isFinite(Date.parse(value))) return value;
    const time = new Intl.DateTimeFormat("ru-RU", {
      timeZone:"Asia/Tbilisi", day:"2-digit", month:"2-digit", year:"numeric",
      hour:"2-digit", minute:"2-digit", second:"2-digit"
    });
    return time.format(new Date(value)) + " (Тбилиси)";
  }
  function entryText(row) {
    const amount = row.amount_rub;
    return evidence(row.label) + (amount == null || amount === "" || !Number.isFinite(Number(amount))
      ? "" : " · " + rub.format(Number(amount)));
  }
  function showCase(parent, item, exclusions, pending = false) {
    parent.append(node("strong", evidence(item.title)), node("p", item.expected), node("p", evidence(item.found)));
    for (const row of item.entries) {
      const removed = row.excluded || exclusions.has(row.id);
      parent.append(node("p", (pending ? "Будет исключено · " : removed ? "Исключено · " : "В расчёте · ") + entryText(row),
        pending || removed ? "ff-check-removed" : "ff-check-entry"));
    }
  }
  function edit(item, saved, exclusions, accept) {
    const dialog = node("dialog", null, "ff-check-dialog");
    const title = node("h3", "Подтвердить исключение");
    title.id = "ffCheckDialogTitle";
    dialog.setAttribute("aria-labelledby", title.id);
    dialog.append(title);
    showCase(dialog, item, exclusions, item.actions.every(action => action.value === "exclude"));
    const choice = node("select");
    choice.setAttribute("aria-label", "Решение по отклонению");
    for (const action of item.actions) choice.add(new Option(action.label, action.value));
    if (saved) choice.value = saved.action;
    const reason = node("textarea");
    reason.maxLength = 1000;
    reason.rows = 3;
    reason.value = saved ? saved.comment : "";
    reason.placeholder = "Укажите причину этого решения";
    const label = node("label", "Комментарий к исключению");
    label.append(reason);
    const actions = node("div", null, "system-modal-actions");
    const confirm = button("Подтвердить", () => {
      if (!valid()) return;
      accept({id:item.id, action:choice.value, comment:reason.value.trim()});
      dialog.close();
    });
    confirm.classList.add("primary");
    const valid = () => choice.value && /[\p{L}\p{N}]/u.test(reason.value)
      && !/[\p{Cf}\p{Cs}\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f-\u009f]/u.test(reason.value);
    const update = () => { confirm.disabled = !valid(); };
    reason.addEventListener("input", update);
    choice.addEventListener("change", update);
    update();
    actions.append(button("Отмена", () => dialog.close()), confirm);
    dialog.append(choice, label, actions);
    dialog.addEventListener("close", () => dialog.remove(), {once:true});
    document.body.append(dialog);
    dialog.showModal();
    reason.focus();
  }

  function complete(data) {
    return data && Array.isArray(data.items) && keys.every(key => data.items.filter(row => row.key === key).length === 1)
      && data.items.length === keys.length && Array.isArray(data.exceptions)
      && Object.hasOwn(labels, data.status) && data.items.every(item => Object.hasOwn(labels, item.status));
  }
  function mount(root, data, onChange, receipt) {
    const readOnly = !onChange;
    if (!complete(data)) throw new Error("Нет полной проверки документов. Заново откройте приёмку.");
    const cases = data.exceptions;
    const blocked = data.status === "blocked" || data.items.some(row => row.status === "blocked");
    const selected = new Map((readOnly ? data.decisions || [] : []).map(row => [row.id, row]));
    const resolved = item => item.status === "ok" || (item.status === "review"
      && cases.some(row => row.key === item.key && row.required)
      && cases.filter(row => row.key === item.key && row.required).every(row => selected.has(row.id)));
    const ready = () => !blocked && data.items.every(resolved)
      && cases.every(row => !row.required || selected.has(row.id));
    const message = () => blocked ? "Приёмка остановлена. Проверьте отмеченные пункты."
      : !ready() ? "Подтвердите каждое отклонение или дождитесь недостающих документов."
      : selected.size ? "Исключения выбраны. Перед проведением проверьте итоговую стоимость."
      : "Комплект проверен. При проведении сервер ещё раз сверит документы.";
    const groups = new Map();
    function render() {
      const exclusions = new Set(cases.filter(row => selected.get(row.id)?.action === "exclude")
        .flatMap(row => row.entries.map(entry => entry.id)));
      const heading = node("div", null, "ff-check-heading");
      heading.append(node("strong", "Комплект поставки"), node("span",
        data.items.filter(resolved).length + " из " + keys.length + " проверено"));
      root.replaceChildren(heading);
      if (receipt) {
        const amount = receipt.capital_normalization?.canonical_total_rub ?? receipt.canonical_total_rub;
        const received = receipt.accepted_quantity;
        const expected = receipt.expected_quantity;
        if (amount == null || !/^\d+(\.\d+)?$/.test(String(amount)) || !Number.isFinite(Number(amount))
            || !Number.isSafeInteger(received) || !Number.isSafeInteger(expected)) {
          throw new Error("Нет подтверждённой суммы приёмки. Обновите проверку.");
        }
        root.append(node("strong", "Приёмка на ФФ · " + received + " из " + expected +
          " шт. · " + rub.format(Number(amount)), "ff-check-receipt"));
      }
      for (const item of data.items) {
        const relevant = cases.filter(row => row.key === item.key);
        const section = node("details");
        const state = resolved(item) ? "ok" : item.status;
        section.dataset.check = item.key;
        section.dataset.state = state;
        section.open = groups.get(item.key) ?? (state !== "ok" || relevant.some(row => selected.has(row.id)));
        const summary = node("summary", item.title);
        const changed = relevant.some(row => selected.has(row.id));
        summary.append(node("span", changed && state === "ok" ? "С исключением" : labels[state]));
        section.append(summary);
        const body = node("div", null, "ff-check-body");
        for (const line of item.messages) body.append(node("p", evidence(line)));
        for (const doc of item.documents) {
          if (!/^\/v1\/sheet-vitrina-v1\/supply\/supplier-shipments\/[^/]+\/(?:invoice|financial-documents\/[^/]+\/file)$/.test(doc.url)) continue;
          const link = node("a", doc.label);
          link.href = doc.url;
          if (link.origin !== location.origin) continue;
          link.target = "_blank";
          link.rel = "noopener noreferrer";
          body.append(link);
        }
        function change(row, decision) {
          for (const el of root.querySelectorAll("details[data-check]")) groups.set(el.dataset.check, el.open);
          if (decision) selected.set(row.id, decision);
          else selected.delete(row.id);
          render();
          onChange();
          root.querySelector('[data-check="' + item.key + '"] summary')?.focus({preventScroll:true});
        }
        for (const row of relevant) {
          const decision = selected.get(row.id);
          if (!row.required && !decision) continue;
          const box = node("div", null, "ff-check-case");
          showCase(box, row, exclusions);
          if (decision) {
            const label = row.actions.find(action => action.value === decision.action)?.label || decision.action;
            box.append(node("p", label + " · " + decision.comment, "ff-check-reason"));
            if (decision.actor || decision.accepted_at) {
              const author = decision.actor && "Автор — " + decision.actor;
              const reviewer = decision.confirmed_by && "Провёл — " + decision.confirmed_by;
              box.append(node("small", [author, reviewer, acceptedAt(decision.accepted_at)].filter(Boolean).join(" · ")));
            }
          }
          if (!blocked && !readOnly) {
            box.append(button(decision ? "Изменить решение" : "Подтвердить исключение", () =>
              edit(row, decision, exclusions, value => change(row, value))));
            if (decision) box.append(button("Отменить решение", () => change(row, null)));
          }
          body.append(box);
        }
        const optional = relevant.filter(row => !row.required && !selected.has(row.id));
        if (!readOnly && !blocked && optional.length) {
          const options = node("details", null, "ff-check-optional");
          options.append(node("summary", "Исключить отдельное списание"));
          for (const row of optional) {
            const line = node("div");
            line.append(node("span", evidence(row.title) + " · " + row.entries.map(entryText).join(", ")),
              button("Исключить…", () => edit(row, null, exclusions, value => change(row, value))));
            options.append(line);
          }
          body.append(options);
        }
        if (!readOnly && exclusions.size && item.key === "cost") {
          body.replaceChildren(node("p", "Вы изменили состав комиссий. Итог появится после проверки, до проведения."));
          section.open = true;
        }
        section.append(body);
        root.append(section);
      }
    }
    render();
    return {ready, message, decisions: () => [...selected.values()]};
  }
  window.SupplierFfChecklist = Object.freeze({mount, complete});
}());
