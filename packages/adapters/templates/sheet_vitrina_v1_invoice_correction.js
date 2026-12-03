(() => {
  "use strict";
  const el = (tag, text) => {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    return node;
  };
  const number = value => value == null ? "—" : Number(value).toLocaleString("ru-RU", {maximumFractionDigits: 4});
  const statusText = {
    complete: "Пересчёт завершён", completed: "Пересчёт завершён", pending: "Ожидает пересчёта",
    queued: "В очереди на пересчёт", running: "Выполняется пересчёт", error: "Ошибка пересчёта",
    awaiting_publication: "Склад пересчитан. Ожидается публикация результата",
    needs_attention: "Пересчёт требует проверки", delivered: "Передано на пересчёт",
    superseded: "Сохранена более новая версия"
  };
  window.openInvoiceCorrection = async ({shipmentId, base, actor, fetchJson, refresh}) => {
    const dialog = document.getElementById("invoiceCorrection");
    const field = key => dialog.querySelector('[data-field="' + key + '"]');
    const button = key => dialog.querySelector('[data-action="' + key + '"]');
    const endpoint = base + "/" + encodeURIComponent(shipmentId) + "/invoice-correction/";
    const key = "webcore.invoiceCorrection." + actor + "." + shipmentId;
    const post = (action, data) => fetchJson(endpoint + action, {
      method: "POST", headers: {"Content-Type":"application/json"}, body: JSON.stringify(data)
    });
    let token = "", saved = false, inFlight = false, generation = 0;
    const message = text => {field("message").textContent = text;};
    function invalidate() {
      generation++;
      token = "";
      button("confirm").hidden = true;
      field("comparison").replaceChildren();
    }
    function row(data) {
      const tr = el("tr");
      const product = data.line_type === "product";
      tr.dataset.type = data.line_type;
      tr.append(el("td", product ? "Товар" : "Доп. строка"));
      for (const [name, value] of [["identity", product ? data.barcode : data.model_raw], ["qty", data.qty], ["unit_price", data.unit_price]]) {
        const cell = el("td"), input = el("input");
        input.dataset.key = name;
        input.value = value ?? "";
        input.setAttribute("aria-label", {identity: product ? "Штрихкод товара" : "Наименование", qty:"Количество", unit_price:"Цена"}[name]);
        if (name === "identity" && product) input.setAttribute("list", "invoiceCorrectionCatalog");
        if (name !== "identity") { input.type = "number"; input.min = "0"; input.step = name === "qty" ? "1" : "0.000001"; }
        cell.append(input); tr.append(cell);
      }
      const cell = el("td"), remove = el("button", "Убрать");
      remove.type = "button"; remove.onclick = () => { tr.remove(); invalidate(); };
      cell.append(remove); tr.append(cell); field("rows").append(tr);
    }
    function lines() {
      return Array.from(field("rows").children, tr => {
        const val = name => tr.querySelector('[data-key="' + name + '"]').value;
        const identity = tr.dataset.type === "product" ? {barcode:val("identity")} : {model_raw:val("identity")};
        return {line_type:tr.dataset.type, ...identity, qty:val("qty"), unit_price:val("unit_price")};
      });
    }
    function render(result) {
      const host = field("comparison");
      host.replaceChildren();
      const table = el("table"), head = el("tr");
      ["Позиция", "Было, шт.", "Стало, шт.", "Цена до", "Цена после", "Разница, CNY"].forEach(label => head.append(el("th", label)));
      table.append(head);
      result.changes.forEach(change => {
        const tr = el("tr");
        [change.name + (change.barcode ? " · " + change.barcode : ""), number(change.before.qty),
          number(change.after.qty), number(change.before.unit_price), number(change.after.unit_price),
          number((change.after.amount || 0) - (change.before.amount || 0))].forEach(v => tr.append(el("td", v)));
        table.append(tr);
      });
      host.append(table);
      const summary = el("dl");
      const items = {"goods_cny":"Товар и упаковка", "compensation_cny":"Компенсация",
        "purchase_cny":"Стоимость закупки", "average_purchase_cny":"Средняя закупочная цена за штуку",
        "freight_cny":"Доставка по инвойсу", "supplier_advance_cny":"Перенесено из аванса",
        "net_before_payments_cny":"По инвойсу после зачётов", "paid_cny":"Оплачено по заказу",
        "balance_cny":"Остаток к оплате"};
      const comparison = (before, after) => before == null || Number(before) === Number(after) ?
        number(after) : number(before) + " → " + number(after);
      summary.append(el("dt","Товар"), el("dd",comparison(result.previous_product_qty, result.product_qty_total) + " шт."));
      for (const [name,label] of Object.entries(items)) summary.append(el("dt",label), el("dd",comparison(result.previous_settlement?.[name], result.settlement[name]) + " CNY"));
      for (const credit of result.credits) summary.append(el("dt",credit.source_invoices.join(" + ")), el("dd",number(credit.amount_cny) + " CNY"));
      host.append(summary);
    }
    async function check(errorMessage = "") {
      const id = sessionStorage.getItem(key);
      if (!id) return;
      const result = await fetchJson(endpoint + "status?operation_id=" + encodeURIComponent(id));
      if (result.source_saved) {
        saved = true; token = ""; button("confirm").hidden = true;
        message("Корректировка сохранена. " + (statusText[result.recalculation] || result.recalculation));
        render(result);
        await refresh(shipmentId);
        if (["completed","superseded"].includes(result.recalculation)) {
          sessionStorage.removeItem(key); button("status").hidden = true;
        }
      } else {
        message(errorMessage || "Проведение этой версии пока не подтверждено. Проверьте результат ещё раз.");
      }
    }
    const perform = fn => async () => {
      if (inFlight) return;
      inFlight = true;
      try { await fn(); } catch (err) { message(err.message || String(err)); }
      finally { inFlight = false; }
    };
    dialog.oninput = () => { if (!saved) invalidate(); };
    field("mode").onchange = () => {
      dialog.querySelector('[data-pane="manual"]').hidden = field("mode").value !== "manual";
      dialog.querySelector('[data-pane="upload"]').hidden = field("mode").value !== "upload";
    };
    button("add").onclick = () => {row({line_type:"product"}); invalidate();};
    button("extra").onclick = () => {row({line_type:"extra"}); invalidate();};
    button("close").onclick = () => {if (!inFlight) dialog.close();};
    button("preview").onclick = perform(async () => {
      invalidate(); saved = false;
      const requestedAt = generation;
      const data = {effective_date:field("date").value, reason:field("reason").value.trim()};
      if (!data.reason || !data.effective_date) throw Error("Укажите дату и основание");
      if (field("mode").value === "upload") {
        const file = field("file").files[0];
        if (!file) throw Error("Выберите XLSX фабрики");
        const form = new FormData(); form.append("file", file);
        data.upload_id = (await fetchJson(endpoint + "import", {method:"POST",body:form})).upload_id;
      } else data.lines = lines();
      const result = await post("preview", data);
      if (requestedAt !== generation) {message("Данные изменились. Сравните ещё раз."); return;}
      token = result.preview_id; render(result); button("confirm").hidden = false;
      message("Проверьте состав, зачёты и остаток к оплате.");
    });
    button("confirm").onclick = perform(async () => {
      if (!token || saved) return;
      sessionStorage.setItem(key, token); button("status").hidden = false;
      try { await post("confirm", {preview_id:token}); } catch (err) {
        await check(err.message); return;
      }
      await check();
    });
    button("status").onclick = perform(() => check());
    field("mode").value = "upload"; field("mode").onchange();
    field("file").value = ""; field("reason").value = "";
    field("rows").replaceChildren(); invalidate();
    field("history").hidden = true; field("editor").hidden = true;
    button("preview").disabled = true;
    button("status").hidden = !sessionStorage.getItem(key);
    dialog.showModal(); message("Загрузка заказа…");
    try {
      const model = await fetchJson(endpoint + "model");
      dialog.querySelector("datalist").replaceChildren(...model.catalog.map(item => {
        const option = el("option"); option.value = item.barcode; option.label = item.name || String(item.nm_id); return option;
      }));
      field("date").value = model.business_today;
      model.lines.forEach(row);
      field("editor").hidden = Boolean(model.guard_error);
      button("preview").hidden = Boolean(model.guard_error);
      button("preview").disabled = Boolean(model.guard_error);
      const version = field("version");
      version.replaceChildren(el("option", "Выберите редакцию"));
      version.firstChild.value = "";
      model.versions.forEach(item => {
        const option = el("option", item.effective_date + " · " + item.actor + " · " + item.reason);
        option.value = item.operation_id; version.append(option);
      });
      field("history").hidden = !model.versions.length;
      version.onchange = perform(async () => {
        const item = model.versions.find(v => v.operation_id === version.value);
        if (!item) return;
        invalidate();
        const result = await fetchJson(endpoint + "status?operation_id=" + encodeURIComponent(item.operation_id));
        render(result);
        field("audit").textContent = item.actor + " · " + item.reason + " · " + item.created_at;
        for (const edition of ["before","after"])
          field(edition).href = endpoint + "file?operation_id=" + encodeURIComponent(item.operation_id) + "&edition=" + edition;
      });
      message(model.guard_error || "");
      if (model.versions.length) {
        version.value = model.versions[0].operation_id;
        await version.onchange();
      }
      if (sessionStorage.getItem(key)) await check();
    } catch (err) {message(err.message || String(err));}
  };
})();
