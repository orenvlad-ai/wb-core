  (function operationalNotifications() {
    const root = document.querySelector("[data-notifications]");
    const endpoint = WEB_VITRINA_CONFIG.fbo_notifications_path;
    const allowed = Array.isArray(WEB_VITRINA_CONFIG.allowed_tabs) && WEB_VITRINA_CONFIG.allowed_tabs.includes("factory-order");
    const tabs = WEB_VITRINA_CONFIG.allowed_tabs || [];
    const principal = WEB_VITRINA_CONFIG.user_config_key || "local_operator";
    const preferenceKey = "wbc:notifications:update:" + principal;
    const botKey = "wbc:bot-notifications:" + principal;
    const botEndpoint = WEB_VITRINA_CONFIG.wb_bot_notifications_path;
    const feeds = {fbo: [], bots: [], ads: []};
    if (!root || (!botEndpoint && (!endpoint || !allowed) && !tabs.includes("ads"))) return;
    root.hidden = false;
    const bell = root.querySelector("[data-notification-bell]");
    const panel = root.querySelector("[data-notification-panel]");
    const dot = root.querySelector("[data-notification-dot]");
    const list = root.querySelector("[data-notification-list]");
    const feedback = root.querySelector("[data-notification-feedback]");
    const readKey = "wbc:operational-notifications:seen:v1:" + String(WEB_VITRINA_CONFIG.user_config_key || "local_operator");
    let items = [], seen = [], loading = false, available = false;
    try { const saved = JSON.parse(localStorage.getItem(readKey) || "[]"); if (Array.isArray(saved)) seen = saved; } catch (_) {}
    function marker(item) { return JSON.stringify([String(item.id || ""), String(item.reason_revision || "")]); }
    function markSeen() {
      seen = Array.from(new Set(seen.concat(items.map(marker)))).slice(-1000);
      try { localStorage.setItem(readKey, JSON.stringify(seen)); } catch (_) {}
      dot.hidden = true;
    }
    function close(restoreFocus) {
      panel.hidden = true; bell.setAttribute("aria-expanded", "false");
      if (restoreFocus) bell.focus();
    }
    function number(value) { return value === null || value === undefined ? "—" : Number(value).toLocaleString("ru-RU"); }
    function render() {
      root.querySelector("[data-notification-count]").textContent = available ? "Требуют действия · " + items.length : "Состояние не загружено";
      list.replaceChildren();
      items.forEach(function(item) {
        const article = document.createElement("article"); article.className = "notification-item";
        article.dataset.notificationId = String(item.id || "");
        const title = document.createElement("h3"); title.className = "notification-title";
        const kind = String(item.type || item.status || item.reason || "");
        title.textContent = item.title || (kind === "missing_source" ? "Укажите склад отгрузки" : kind === "reservation_pending" ? "Завершите резервирование" : kind === "shortage" ? "Не хватает товара для резерва" : kind === "fbo_cost_unallocated" ? "Уточните распределение стоимости" : "Поставка требует проверки");
        article.appendChild(title);
        const supply = item.supply || {};
        const detail = document.createElement("p"); detail.className = "notification-detail";
        const destination = item.warehouse_display || item.destination || supply.warehouse_display;
        const qty = item.quantity_added ?? item.quantity ?? supply.quantity_added;
        const facts = ["Поставка № " + String(item.number_label || supply.number_label || item.supply_id || "—"), destination].filter(Boolean).join(" · ");
        const shortages = Array.isArray(item.shortages) ? item.shortages : [];
        const shortageText = shortages.map(function(row) { return "SKU " + String(row.nm_id || row.vendor_code || "—") + ": не хватает " + number(row.missing) + " шт."; }).join("\n");
        detail.textContent = [facts, qty !== undefined && qty !== null ? number(qty) + " шт." : "", item.detail || (["missing_source", "reservation_pending"].includes(kind) ? "Товар ещё не зарезервирован." : ""), shortageText].filter(Boolean).join("\n");
        article.appendChild(detail);
        if (kind === "wb_bot" || kind === "ads") {
          detail.textContent = item.detail;
          const action = document.createElement("button");
          action.type = "button";
          action.textContent = kind === "ads" ? "Показать товары" : "Войти";
          action.onclick = () => {
            if (kind === "ads") { openProducts(item); return; }
            const url = new URL(WEB_VITRINA_CONFIG.settings_path, location.origin);
            url.hash = "sources-sessions";
            url.searchParams.set("bot", item.bot);
            try { sessionStorage.setItem("wbc:open-wb-login", item.bot); } catch (_) {}
            location.assign(url.toString());
          };
          article.appendChild(action);
        } else if (item.supply_id) {
          const action = document.createElement("button"); action.type = "button";
          action.textContent = kind === "fbo_cost_unallocated" ? "Открыть" : "Уточнить";
          action.addEventListener("click", function() { openSupply(String(item.supply_id)); });
          article.appendChild(action);
        }
        list.appendChild(article);
      });
      dot.hidden = !items.some(function(item) { return !seen.includes(marker(item)); });
      if (!panel.hidden) markSeen();
    }
    function products(item, section) {
      section.replaceChildren();
      const heading = document.createElement("h3");
      heading.textContent = item.title + " · " + item.detail;
      const dismiss = document.createElement("button");
      dismiss.type = "button";
      dismiss.className = "button secondary";
      dismiss.textContent = "Закрыть список";
      dismiss.onclick = () => {
        section.remove();
        document.querySelector('[data-sku-management-subtab="ads"]')?.click();
      };
      const rows = document.createElement("ul");
      for (const row of item.rows) {
        const line = document.createElement("li");
        line.textContent = [row.nm_id, row.article, row.name, "Остаток " + number(row.stock),
          "Заказы " + number(row.orders)].filter(Boolean).join(" · ");
        rows.append(line);
      }
      section.append(heading, rows, dismiss);
    }
    async function openProducts(item) {
      const workspace = document.querySelector('[data-unified-tab-button="sku-management"]');
      const tab = document.querySelector('[data-sku-management-subtab="ads"]');
      const target = document.querySelector('[data-sku-management-subpanel="ads"]');
      if (!tabs.includes("ads") || !tab || tab.disabled || !workspace || !target) return;
      let current;
      try {
        const prefs = await get(WEB_VITRINA_CONFIG.notification_prefs_path);
        current = prefs.channels.ads && prefs.values.ads !== false && prefs.ads?.find(row => row.id === item.id);
      } catch (_) {}
      if (!current) {
        document.getElementById("notification-products")?.remove();
        feedback.textContent = "Список недоступен. Обновите уведомления.";
        return;
      }
      close(false);
      document.getElementById("notification-products")?.remove();
      const section = document.createElement("section");
      section.id = "notification-products";
      section.dataset.shopKey = current.id;
      section.className = "panel";
      products(current, section);
      target.prepend(section);
      workspace.click();
      tab.click();
      section.querySelector("button").focus();
      section.scrollIntoView({block: "nearest"});
    }
    let pending = false;
    async function get(url) {
      const response = await fetch(url, {signal:AbortSignal.timeout(9000), headers: {Accept: "application/json", "X-WebCore-User-Config-Key": principal}, cache: "no-store"});
      if (!response.ok) throw new Error("unavailable");
      return response.json();
    }
    function reconcile() {
      const unique = new Map();
      for (const row of Object.values(feeds).flat()) if (row && row.id) unique.set(String(row.id), row);
      items = Array.from(unique.values());
      available = true;
    }
    let botsEnabled = false, botRequest = null;
    async function readBots() {
      if (!botsEnabled) { feeds.bots = []; return; }
      if (botRequest) return botRequest;
      botRequest = (async () => {
        const data = await get(botEndpoint);
        if (!Array.isArray(data.notifications)) throw new Error();
        if (botsEnabled) feeds.bots = data.notifications.concat(
          feeds.bots.filter(item => data.unavailable?.includes(item.bot)));
      })();
      try { await botRequest; } finally { botRequest = null; }
    }
    async function pollBots() {
      if (!botEndpoint || document.hidden || loading || botRequest) return;
      if (!available) { void load(); return; }
      if (!botsEnabled) return;
      try {
        await readBots();
        if (loading) return;
        reconcile();
        render();
        if (!items.length) feedback.textContent = "Нет уведомлений, требующих действия.";
        else if (feedback.textContent === "Нет уведомлений, требующих действия.") feedback.textContent = "";
      } catch (_) {
        feedback.textContent = "Не удалось обновить уведомления WB.";
      }
    }
    async function load() {
      if (loading) { pending = true; return; }
      loading = true;
      feedback.textContent = "Читаем уведомления…";
      try {
        const prefs = WEB_VITRINA_CONFIG.notification_prefs_path ? await get(WEB_VITRINA_CONFIG.notification_prefs_path) : {values:{}};
        let legacyBots = true;
        try { legacyBots = localStorage.getItem(botKey) !== "off"; } catch (_) {}
        botsEnabled = Boolean((prefs.values.bots ?? legacyBots) && botEndpoint);
        const urls = {fbo: allowed && prefs.values.fbo !== false && endpoint, bots: botsEnabled};
        feeds.ads = tabs.includes("ads") && prefs.values.ads !== false ? prefs.ads || [] : [];
        const section = document.getElementById("notification-products");
        if (section) {
          const current = feeds.ads.find(row => row.id === section.dataset.shopKey);
          if (current) products(current, section);
          else section.remove();
        }
        root.hidden = !allowed && !botEndpoint && !prefs.channels?.ads;
        let failed = false, unavailable = false;
        await Promise.all(Object.entries(urls).map(async ([key, url]) => {
          if (!url) { feeds[key] = []; return; }
          try {
            if (key === "bots") { await readBots(); return; }
            const payload = await get(url);
            if (!Array.isArray(payload.notifications)) throw new Error("missing feed");
            if (key === "fbo") unavailable = ["disabled", "schema_absent"].includes(payload.status);
            feeds[key] = payload.notifications;
          } catch (_) { failed = true; } // Keep known unresolved work from this feed on transient failure.
        }));
        reconcile();
        feedback.textContent = failed ? "Не удалось обновить часть уведомлений." :
          items.length ? "" : unavailable ? "Уведомления FBO пока недоступны." : "Нет уведомлений, требующих действия.";
        if (prefs.ads_unavailable) feedback.textContent += " Не удалось прочитать проверку кампаний.";
        else if (prefs.ads_checked_at === null) feedback.textContent += " Поиск ещё не проверен.";
        if (!pending) render();
      } catch (_) {
        document.getElementById("notification-products")?.remove();
        feedback.textContent = "Не удалось прочитать настройки уведомлений.";
      } finally {
        loading = false;
        if (pending) { pending = false; void load(); }
      }
    }
    function openSupply(supplyId) {
      const button = document.querySelector('[data-unified-tab-button="factory-order"]');
      const frame = document.querySelector('[data-operator-embed-frame="factory-order"]');
      if (!button || !frame) { feedback.textContent = "Раздел поставок недоступен."; return; }
      close(false); button.click();
      let operatorReady = false;
      try {
        // A child redirect does not update the iframe's src attribute. Check
        // the live document, which must also have advertised WB-detail support.
        const current = new URL(frame.contentWindow.location.href);
        const operator = new URL(WEB_VITRINA_CONFIG.operator_path, location.origin);
        operatorReady = frame.dataset.notificationReady === "true" &&
          current.origin === operator.origin && current.pathname === operator.pathname;
      } catch (_) {}
      if (operatorReady && frame.contentWindow) {
        frame.contentWindow.postMessage({type: "wbc_open_notification_supply", supply_id: supplyId}, location.origin);
      } else {
        const url = new URL(WEB_VITRINA_CONFIG.operator_path, location.origin);
        url.searchParams.set("embedded_tab", "factory-order"); url.searchParams.set("supply_mode", "wildberries");
        url.searchParams.set("notification_supply_id", supplyId);
        frame.dataset.notificationReady = "false";
        frame.setAttribute("src", url.toString());
      }
    }
    bell.addEventListener("click", function() {
      if (!panel.hidden) { close(false); return; }
      panel.hidden = false; bell.setAttribute("aria-expanded", "true"); markSeen(); render(); void load();
    });
    root.querySelector("[data-notification-close]").addEventListener("click", function() { close(true); });
    document.addEventListener("pointerdown", function(event) { if (!root.contains(event.target)) close(false); });
    document.addEventListener("keydown", function(event) { if (event.key === "Escape" && !panel.hidden) { close(true); event.preventDefault(); } });
    window.addEventListener("message", function(event) {
      if (event.origin === location.origin && event.data?.type === "wbc_login_finished" &&
          event.source === document.querySelector("[data-settings-embed-frame]")?.contentWindow) {
        void pollBots();
        return;
      }
      if (event.origin === location.origin && event.data?.type === "wbc_notification_preferences" &&
          event.data.user === principal) { void load(); return; }
      const frame = document.querySelector('[data-operator-embed-frame="factory-order"]');
      if (event.origin !== location.origin || !frame || event.source !== frame.contentWindow) return;
      if ((event.data || {}).type === "wbc_notification_supply_ready") {
        frame.dataset.notificationReady = event.data.can_open_notification_supply === true ? "true" : "false";
      }
      if ((event.data || {}).type === "wbc_fbo_notifications_changed") void load();
      if ((event.data || {}).type === "sheet_vitrina_v1_operator_embed_pointerdown") close(false);
    });
    window.addEventListener("storage", function(event) {
      if (event.key === preferenceKey || event.key === botKey) { void load(); return; }
      if (event.key !== readKey) return;
      try { const value = JSON.parse(event.newValue || "[]"); if (Array.isArray(value)) seen = value; } catch (_) {}
      render();
    });
    window.addEventListener("focus", function() { void load(); });
    if (botEndpoint) {
      window.setInterval(pollBots, 30000);
      window.addEventListener("online", () => { if (!document.hidden) void load(); });
      window.addEventListener("pageshow", event => { if (event.persisted) void load(); });
      document.addEventListener("visibilitychange", () => { if (!document.hidden) void load(); });
    }
    void load();
  }());
