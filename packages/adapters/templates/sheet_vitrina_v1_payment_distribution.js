(() => {
  "use strict";
  const base = "/v1/sheet-vitrina-v1/supply/cny-account/distributions";
  const format = value => Number(value).toLocaleString("ru-RU", {minimumFractionDigits: 2, maximumFractionDigits: 2});
  function element(tag, text) {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    return node;
  }
  async function api(path, body) {
    const options = {headers: {Accept: "application/json"}};
    if (body !== undefined) {
      options.method = "POST";
      if (body instanceof FormData) options.body = body;
      else {
        options.headers["Content-Type"] = "application/json";
        options.body = JSON.stringify(body);
      }
    }
    const response = await fetch(path, options);
    const data = await response.json();
    if (!response.ok || data.error) {
      const err = new Error(data.error || "Не удалось открыть данные.");
      err.rejected = response.status === 400 || response.status === 403 || data.status === "rejected";
      throw err;
    }
    return data;
  }
  function upload(file, sid, probe = false) {
    const body = new FormData();
    body.append("file", file, file.name);
    body.append("shipment_id", sid || "");
    if (probe) body.append("only_if_payment", "1");
    return api(base, body);
  }
  window.openPaymentDistributions = async function ({shipmentId = "", paymentId = "", initial = null, onChange = () => {}} = {}) {
    const dialog = element("dialog");
    dialog.className = "payment-distribution-dialog";
    dialog.setAttribute("aria-label", "Распределение платежа по инвойсам");
    const title = element("h2", "Платежи по инвойсам");
    const main = element("div");
    const status = element("p");
    status.setAttribute("role", "status");
    const close = element("button", "Закрыть");
    close.onclick = () => dialog.close();
    dialog.append(title, main, status, close);
    document.body.append(dialog);
    dialog.addEventListener("close", () => dialog.remove(), {once:true});
    dialog.showModal();
    let changed = false;
    dialog.addEventListener("close", () => { if (changed) onChange(); }, {once:true});
    let busy = false;
    const run = async fn => {
      if (busy) return;
      busy = true;
      main.inert = true;
      status.textContent = "Загрузка…";
      try { await fn(); status.textContent = ""; }
      catch (err) { status.textContent = err.message || String(err); }
      finally { busy = false; main.inert = false; }
    };
    function button(text, fn) {
      const node = element("button", text);
      node.type = "button"; node.onclick = () => run(fn);
      return node;
    }
    function pickFile(label, use) {
      const file = element("input"); file.type = "file"; file.accept = ".pdf,application/pdf";
      const box = element("label", label + " "); box.append(file);
      file.onchange = () => { if (file.files[0]) run(() => use(file.files[0])); };
      return box;
    }
    function link(text, path) {
      const node = element("a", text);
      node.href = path; node.target = "_blank"; node.rel = "noopener";
      return node;
    }
    function field(name, node) {
      const label = element("label", name + " ");
      node.setAttribute("aria-label", name);
      label.append(node);
      return label;
    }
    function option(value, label) {
      const node = element("option", label); node.value = value; return node;
    }
    async function list() {
      const {payments} = await api(base);
      title.textContent = "Платежи по инвойсам"; main.replaceChildren();
      main.append(pickFile("Загрузить платёжное поручение", async file => render(await upload(file, shipmentId))));
      for (const item of payments) {
        const row = element("p");
        row.append(button("ПП № " + item.number + " от " + item.date + " · " + format(item.amount_cny) +
          " CNY · " + ({draft:"К распределению", correction_draft:"Черновик исправления", confirmed:"Распределено"}[item.status] || item.status),
          async () => render(await api(base + "/" + item.document_id))));
        main.append(row);
      }
    }
    function render(data) {
      main.replaceChildren();
      const path = base + "/" + encodeURIComponent(data.document_id);
      title.textContent = "ПП № " + data.number + " · " + format(data.bank_amount_cny) + " CNY";
      main.append(link("Открыть оригинал ПП", data.file_path));
      if (data.document_date) main.append(element("p", "Дата платёжного поручения " + data.document_date));
      if (data.archived) { main.append(element("p", "Платёж в архиве")); return; }
      const date = element("input"); date.type = "date"; date.value = data.execution_date || "";
      date.readOnly = data.execution_source === "bank";
      main.append(field("Дата исполнения", date));
      const list = element("div");
      const difference = element("p");
      const rows = [];
      const confirmed = data.confirmed_distribution || {};
      function recalc() {
        let cents = Math.round(Number(data.bank_amount_cny) * 100);
        for (const row of rows) {
          const sum = Number(row.amount.value) || 0;
          const invoice = data.candidates.find(item => item.shipment_id === row.invoice.value);
          cents -= Math.round(sum * 100);
          row.balance.textContent = invoice ? invoice.blocked || ("Остаток после оплаты " + format(Number(invoice.remaining_cny) - sum) +
            " CNY · доля платежа " + (sum * 100 / Number(data.bank_amount_cny)).toLocaleString("ru-RU", {maximumFractionDigits:4}) + "%" +
            (invoice.dated_limit ? " · " + invoice.dated_limit : "")) : "";
        }
        difference.textContent = "Осталось распределить " + format(cents / 100) + " CNY";
      }
      function add(line = {}) {
        const tr = element("fieldset");
        const invoice = element("select");
        invoice.append(option("", "Выберите инвойс"));
        data.candidates.forEach(candidate => {
          const opt = option(candidate.shipment_id, candidate.invoice_no + " · " + (candidate.blocked || format(candidate.remaining_cny) + " CNY"));
          opt.disabled = Boolean(candidate.blocked); invoice.append(opt);
        });
        invoice.value = line.shipment_id || "";
        const amount = element("input"); amount.type = "number"; amount.step = "0.01"; amount.min = "0.01"; amount.value = line.amount_cny || "";
        const purpose = element("select"); purpose.append(option("settlement","Расчёт"), option("advance","Аванс")); purpose.value = line.purpose || "settlement";
        const balance = element("small");
        const row = {invoice, amount, purpose, balance};
        rows.push(row);
        tr.append(field("Инвойс", invoice), field("Сумма, CNY", amount), field("Назначение", purpose),
          button("Убрать", () => { rows.splice(rows.indexOf(row), 1); tr.remove(); recalc(); }), balance);
        amount.oninput = recalc; invoice.onchange = recalc;
        list.append(tr); recalc();
      }
      main.append(list);
      (data.lines.length ? data.lines : [{}]).forEach(add);
      main.append(button("Добавить инвойс", () => add()), difference);
      if (data.status === "draft" && confirmed.revision) main.append(element("p", "Открыт черновик исправления. В учёте действуют ранее подтверждённые суммы."));
      if (confirmed.comment) main.append(element("p", "Комментарий к проведённому распределению · " + confirmed.comment));
      const note = element("textarea"); note.value = data.status === "draft" ? data.comment || "" : "";
      main.append(field(confirmed.revision || !date.readOnly ? "Основание или комментарий" : "Комментарий", note));
      const controls = element("p");
      const config = document.querySelector("#sheet-vitrina-v1-supplier-config, #sheet-vitrina-v1-operator-config");
      const actor = config && JSON.parse(config.textContent).user_config_key || "local_operator";
      const storageKey = "wbc_invoice_distribution:" + actor + ":" + data.document_id;
      async function readSubmission() {
        const saved = JSON.parse(localStorage.getItem(storageKey) || "null");
        if (!saved) return;
        let receipt;
        try { receipt = await api(saved.path); }
        catch (err) {
          if (err.rejected) localStorage.removeItem(storageKey);
          throw err;
        }
        if (receipt.status === "accepted" && receipt.readback_confirmed) {
          localStorage.removeItem(storageKey);
          changed = true;
          render(await api(path));
          return;
        }
        if (receipt.status === "rejected" && receipt.settled) {
          localStorage.removeItem(storageKey);
          render(await api(path));
          throw new Error(receipt.results?.[0]?.error || "Сохранение отклонено. Проверьте данные в карточке.");
        }
        throw new Error("Подтверждение ожидает проверки. Откройте состояние операции ещё раз.");
      }
      async function submit(url, owner, body) {
        if (localStorage.getItem(storageKey)) return readSubmission();
        const id = crypto.randomUUID();
        const receiptPath = "/v1/sheet-vitrina-v1/supply/supplier-shipments/" + encodeURIComponent(owner) +
          "/financial-documents?request_id=" + encodeURIComponent(id);
        localStorage.setItem(storageKey, JSON.stringify({path:receiptPath}));
        try {
          await api(url, {...body, request_id:id});
          localStorage.removeItem(storageKey);
        } catch (err) {
          if (err.rejected) { localStorage.removeItem(storageKey); throw err; }
          return readSubmission();
        }
        changed = true;
        render(await api(path));
      }
      if (localStorage.getItem(storageKey)) {
        main.append(element("p","Проверяется результат отправленного подтверждения."),
          button("Проверить состояние операции", readSubmission));
        return;
      }
      for (const [action, label] of [["draft","Сохранить черновик"], ["confirm",confirmed.revision ? "Подтвердить исправление" : "Провести платёж"]]) {
        controls.append(button(label, async () => {
          const body = {revision:data.revision, evidence:data.evidence, action, execution_date:date.value, comment:note.value,
            lines:rows.filter(r => r.invoice.value).map(r => ({shipment_id:r.invoice.value, amount_cny:r.amount.value, purpose:r.purpose.value}))};
          if (action === "confirm") {
            if (!body.lines.length) throw new Error("Выберите инвойс и сумму.");
            await submit(path, data.bank_order_id || body.lines[0].shipment_id, body);
          } else {
            const fresh = await api(path, {...body, request_id:crypto.randomUUID()});
            changed = true; render(fresh);
          }
        }));
      }
      main.append(controls);
      if (!confirmed.revision) return;
      main.append(element("p", (data.payment_applied ? "Списание подтверждено" : "Списание ожидает пересчёта") +
        " · " + confirmed.actor + " · " + confirmed.confirmed_at.substring(0,10)));
      main.append(element("p", data.costs_complete ? "Себестоимость пересчитана" : "Себестоимость ожидает пересчёта"));
      for (const item of data.processing || []) {
        if (!item.complete) main.append(link("Состояние обработки", item.detail_path));
      }
      if (confirmed.history && confirmed.history.length) {
        const history = element("details");
        history.append(element("summary","История распределения"));
        for (const item of confirmed.history) {
          history.append(element("p", item.confirmed_at.slice(0,10) + " · " + item.actor + " · " +
            item.lines.map(r => r.invoice_no + " — " + format(r.amount_cny) + " CNY").join(", ") +
            (item.comment ? ". " + item.comment : "")));
        }
        main.append(history);
      }
      main.append(element("h3","Комиссии по выписке"));
      for (const fee of data.fees) {
        const line = element("p");
        line.append(link((fee.category || "Банковская комиссия") + " · " + format(fee.amount) + " " + fee.currency, fee.file_path));
        line.append(element("small", confirmed.lines.map(r => r.invoice_no + " — " + format(fee.parts[r.shipment_id]) + " " + fee.currency).join(" · ")));
        main.append(line);
      }
      if (data.zero_fee && data.zero_fee.current) {
        main.append(element("p", "Отсутствие комиссий подтвердил " + data.zero_fee.actor + ". " + data.zero_fee.reason));
      } else if (!data.fees.length) {
        main.append(element("p","Комиссии ожидают подтверждения"));
      }
      if (data.zero_fee && data.zero_fee.status === "revoked") {
        main.append(element("p", "Отметку об отсутствии комиссий заменила подтверждённая выписка."));
      }
      if (!data.payment_applied) return;
      const previewHost = element("section");
      async function showPreview(preview) {
        previewHost.replaceChildren();
        previewHost.append(element("h4","Банковские строки по этому ПП"));
        if (data.zero_fee && data.zero_fee.current && preview.groups.some(g => g.import_allowed)) {
          previewHost.append(element("p","Подтверждение списаний из выписки заменит отметку об отсутствии комиссий."));
        }
        const selected = [];
        const ambiguous = [];
        for (const group of preview.groups) {
          const pick = element("input"); pick.type = "checkbox"; pick.disabled = !group.import_allowed;
          const text = (group.operation_status === "already_imported" ? "Уже учтено · " : "") + format(group.amount) + " " + group.currency;
          const label = element("label"); label.append(pick, document.createTextNode(" " + text)); previewHost.append(label);
          selected.push([pick, group.logical_fee_id]);
          for (const row of group.atomic_rows) {
            previewHost.append(element("small", (row.fee_category_label || row.fee_category) + " · " + format(row.amount) + " " + row.currency + " · № " + (row.bank_document_number || "—")));
            if (row.ambiguous_anchors) {
              const select = element("select"); select.append(option("", "Выберите ПП по выписке"));
              row.ambiguous_anchors.filter(c => c.selectable).forEach(c => select.append(option(c.document_id, "ПП № " + c.number + " · " + format(c.amount_cny) + " CNY")));
              const reason = element("input"); previewHost.append(field("Платёж",select),field("Основание по выписке", reason));
              ambiguous.push([row.semantic_operation_id,select,reason]);
            }
          }
        }
        if (!preview.groups.length) previewHost.append(element("p","В этой выписке не найдено комиссий данного платежа."));
        if (ambiguous.length) previewHost.append(button("Сверить выбранные платежи", async () => {
          const choices = Object.fromEntries(ambiguous.filter(([,s]) => s.value).map(([id,s,r]) => [id,{document_id:s.value,reason:r.value}]));
          await showPreview(await api(path + "/statement", {source_sha256:preview.source_sha256,anchor_choices:choices}));
        }));
        if (preview.groups.some(g => g.import_allowed)) previewHost.append(button("Подтвердить выбранные комиссии", async () => {
          const ids = selected.filter(([pick]) => pick.checked).map(([,id]) => id);
          if (!ids.length) throw new Error("Выберите комиссии для этого ПП.");
          const url = "/v1/sheet-vitrina-v1/supply/supplier-shipments/" + encodeURIComponent(preview.bank_order_id) +
            "/financial-documents/" + encodeURIComponent(preview.document_id) + "/confirm-import";
          await submit(url, preview.bank_order_id, {selected_operation_ids:ids, source_sha256:preview.source_sha256, target_revision:preview.target_revision});
        }));
      }
      main.append(pickFile("Разобрать выписку", async file => {
        const body = new FormData(); body.append("file",file,file.name); await showPreview(await api(path + "/statement",body));
      }));
      if (data.statements.length) {
        const select = element("select"); select.append(option("","Выберите выписку"));
        data.statements.forEach(s => select.append(option(s.sha,s.name)));
        main.append(field("Уже загружена",select), button("Открыть выписку",async () => {
          if (!select.value) throw new Error("Выберите выписку.");
          await showPreview(await api(path + "/statement",{source_sha256:select.value}));
        }));
      }
      main.append(previewHost);
    }
    await run(async () => initial ? render(initial) : paymentId ? render(await api(base+"/"+encodeURIComponent(paymentId))) : list());
  };
  window.stageInvoicePayment = upload;
})();
