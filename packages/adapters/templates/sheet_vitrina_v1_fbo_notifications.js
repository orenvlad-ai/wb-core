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
    const adsKey = "wbc:ads:last:v1";
    const adsFailure = "Не удалось обновить проверку кампаний.";
    let lastAds, adsStale = false, prefsVersion = 0, lastFailure = 0;
    let acceptedPrefs = {version: 0, data: null};
    if (!root || (!botEndpoint && (!endpoint || !allowed) && !tabs.includes("ads"))) return;
    root.hidden = false;
    const bell = root.querySelector("[data-notification-bell]");
    const panel = root.querySelector("[data-notification-panel]");
    const dot = root.querySelector("[data-notification-dot]");
    const list = root.querySelector("[data-notification-list]");
    const feedback = root.querySelector("[data-notification-feedback]");
    const notices = {bots:"", botPreferences:"", preferences:"", fbo:"", action:""};
    let fboRequest = null;
    const readKey = "wbc:operational-notifications:seen:v1:" + String(WEB_VITRINA_CONFIG.user_config_key || "local_operator");
    let items = [], seen = [], loading = false, available = false;
    try { const saved = JSON.parse(localStorage.getItem(readKey) || "[]"); if (Array.isArray(saved)) seen = saved; } catch (_) {}
    function marker(item) { return JSON.stringify([String(item.id || ""), String(item.reason_revision || "")]); }
    function markSeen() {
      seen = Array.from(new Set(seen.concat(items.filter(item => item.type !== "wb_bot").map(marker)))).slice(-1000);
      try { localStorage.setItem(readKey, JSON.stringify(seen)); } catch (_) {}
    }
    function showDot() {
      dot.hidden = !panel.hidden || !(feeds.bots.length || items.some(item => !seen.includes(marker(item))));
    }
    function close(restoreFocus) {
      panel.hidden = true; bell.setAttribute("aria-expanded", "false");
      showDot();
      if (restoreFocus) bell.focus();
    }
    function number(value) { return value === null || value === undefined ? "—" : Number(value).toLocaleString("ru-RU"); }
    function renderFeedback() {
      // A successful empty reply settles only its own channel.
      const messages = Object.values(notices).filter(Boolean);
      if (adsStale && !feeds.ads.length) messages.push(adsFailure);
      else if (!adsStale && acceptedPrefs.data?.ads_checked_at === null) messages.push("Поиск ещё не проверен.");
      const reading = loading || (fboRequest && (!fboRequest.cancelled || fboRequest.pending)) ||
        (botEndpoint && (botsEnabled === null || prefsRequest || (botsEnabled && botRequest)));
      const settled = available && !reading && !messages.length;
      root.querySelector("[data-notification-count]").textContent = settled || items.length ?
        "Требуют действия · " + items.length : "Состояние не загружено";
      const text = messages.join(" ") || (reading ? "Читаем уведомления…" :
        settled && !items.length ? "Нет уведомлений, требующих действия." : "");
      if (feedback.textContent !== text) feedback.textContent = text;
    }
    function render() {
      renderFeedback();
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
          if (kind === "ads" && adsStale) detail.textContent += "\n" + adsFailure;
          const action = document.createElement("button");
          action.type = "button";
          action.textContent = kind === "ads" ? "Показать товары" : "Требуется вход";
          action.disabled = kind === "ads" && adsStale;
          if (kind === "wb_bot" && detail.textContent === action.textContent) detail.hidden = true;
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
      if (!panel.hidden) markSeen();
      showDot();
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
      const scope = lastAds?.scope;
      let current;
      try {
        const prefs = await readPreferences(true);
        if (!prefs || lastAds?.scope !== scope) return;
        if (prefs.ads === feeds.ads) current = feeds.ads.find(row => row.id === item.id);
      } catch (_) {}
      if (!current) {
        document.getElementById("notification-products")?.remove();
        notices.action = "Список недоступен. Обновите уведомления.";
        renderFeedback();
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
    async function get(url, timeout = 9000) {
      const response = await fetch(url, {signal:AbortSignal.timeout(timeout), headers: {Accept: "application/json", "X-WebCore-User-Config-Key": principal}, cache: "no-store"});
      // A principal change on either preferences request invalidates even a
      // newer in-flight read. A bots-only 403 says nothing about ads access.
      if ([401, 412].includes(response.status) ||
          (response.status === 403 && url === WEB_VITRINA_CONFIG.notification_prefs_path)) {
        acceptedPrefs = {version: ++prefsVersion, data: null};
        notices.preferences = "Не удалось прочитать настройки уведомлений.";
        applyPreferences({});
      }
      if (!response.ok) throw Object.assign(new Error("unavailable"), {status:response.status});
      return response.json();
    }
    function reconcile() {
      const unique = new Map();
      for (const row of Object.values(feeds).flat()) if (row && row.id) unique.set(String(row.id), row);
      items = Array.from(unique.values());
      available = true;
    }
    // WB requires an explicit recovery. Acknowledgement is only an unread
    // marker for FBO and advertising. Keep the last decision for each bot
    // across reloads and partial responses, scoped to this operator.
    const botNames = ["seller", "buyer"];
    const botState = {};
    const cacheKey = key => "wbc:login:v1:" + principal + ":" + key;
    let botsEnabled = null, botRequest = null, prefsRequest = null, refreshPrefs = false;
    let refreshBots = false, botRetry;
    function mergeDecision(key, next) {
      if (!next || !Number.isSafeInteger(next.at) || next.at < 0 ||
          !["required","confirmed"].includes(next.status) ||
          !/^(?:[0-9]{20})?$/.test(next.order || "")) return;
      if (next.status === "required" && (next.item?.type !== "wb_bot" ||
          next.item.bot !== key || !next.item.id)) return;
      if (next.status === "confirmed" && (!next.at || next.item)) return;
      const old = botState[key];
      if (old) {
        if (next.at < old.at) return;
        if (next.at === old.at) {
          if (next.order && old.order && next.order !== old.order) {
            if (next.order < old.order) return;
          } else if (next.status !== "required" || old.status === "required") return;
        }
      }
      botState[key] = next;
    }
    function restoreBots() {
      for (const key of botNames) {
        try { mergeDecision(key, JSON.parse(localStorage.getItem(cacheKey(key)))); } catch (_) {}
      }
    }
    function renderBots() {
      const rows = botsEnabled ? botNames.map(k => botState[k]?.item).filter(Boolean) : [];
      if (available && JSON.stringify(feeds.bots) === JSON.stringify(rows)) return;
      feeds.bots = rows;
      reconcile();
      render();
    }
    function acceptBots(data) {
      if (!Array.isArray(data?.notifications) ||
          (data.unavailable !== undefined && !Array.isArray(data.unavailable))) throw new Error();
      restoreBots();
      for (const key of botNames) {
        if (data.unavailable?.includes(key)) continue;
        const item = data.notifications.find(row => row?.type === "wb_bot" && row.bot === key && row.id);
        const proof = data.decisions?.[key];
        const old = botState[key];
        // A legacy feed can raise a signal but cannot prove its resolution.
        if (item && (!proof || proof.status === "required")) {
          mergeDecision(key, {...(proof || {status:"required", at:0}), item});
        } else if (!item && proof?.status === "confirmed") mergeDecision(key, proof);
        if (botState[key] !== old) {
          try { localStorage.setItem(cacheKey(key), JSON.stringify(botState[key])); } catch (_) {}
        }
      }
      renderBots();
    }
    function setBotChannel(enabled) {
      botsEnabled = enabled;
      if (!enabled) notices.bots = notices.botPreferences = "";
      try { sessionStorage.setItem(cacheKey("enabled"), enabled ? "on" : "off"); } catch (_) {}
      if (enabled) restoreBots();
      renderBots();
    }
    function denied(error) { return [401, 403, 412].includes(error.status); }
    function adsTime(value) {
      // Preserve the server's ISO microseconds across UTC offsets.
      if (typeof value !== "string") return NaN;
      const parts = /^(.+T\d\d:\d\d(?::\d\d)?)(?:\.(\d{1,6}))?(Z|[+-]\d\d:\d\d)$/.exec(value);
      if (!parts) return NaN;
      return Date.parse(parts[1] + parts[3]) * 1000 + Number((parts[2] || "").padEnd(6, "0"));
    }
    function fboEnabled() {
      const prefs = acceptedPrefs.data;
      return allowed && endpoint && prefs?.channels?.fbo === true && prefs.values &&
        typeof prefs.values === "object" && !Array.isArray(prefs.values) &&
        (!("fbo" in prefs.values) || prefs.values.fbo === true);
    }
    function applyPreferences(prefs, failedSince = false) {
      // Even a preference read from the ads panel can revoke supply access.
      // Invalidate the old request and its queued refresh before rendering.
      if (!fboEnabled()) {
        if (fboRequest) { fboRequest.cancelled = true; fboRequest.pending = false; }
        feeds.fbo = [];
        notices.fbo = "";
      }
      const scope = tabs.includes("ads") && prefs.channels?.ads === true && prefs.values &&
        prefs.values.ads !== false && prefs.ads_scope;
      // Only a fresh permission and matching server-side user/shop binding
      // allow a reload to reuse a summary. Never persist the product list.
      if (scope && lastAds === undefined) {
        try { lastAds = JSON.parse(sessionStorage.getItem(adsKey)); } catch (_) {}
      }
      const sameScope = scope && lastAds?.scope === scope;
      if (!sameScope || !Array.isArray(lastAds.items)) lastAds = null;
      // A fresh GET may have read an older backup. Empty results count too.
      const checkedAt = scope ? adsTime(prefs.ads_checked_at) : NaN;
      const verified = !prefs.ads_unavailable && Array.isArray(prefs.ads) && Number.isSafeInteger(checkedAt) &&
        (!Number.isSafeInteger(lastAds?.checkedAt) || checkedAt >= lastAds.checkedAt);
      if (verified) {
        const summaries = prefs.ads.map(({id, reason_revision, title, detail}) =>
          ({id, reason_revision, title, detail, type:"ads"}));
        lastAds = {scope, checkedAt, items:summaries};
      }
      try {
        if (lastAds) sessionStorage.setItem(adsKey, JSON.stringify(lastAds));
        else sessionStorage.removeItem(adsKey);
      } catch (_) {}
      adsStale = (!verified || failedSince) && Boolean(lastAds || (scope && prefs.ads_unavailable));
      feeds.ads = verified && !adsStale ? prefs.ads : lastAds?.items || [];
      const section = document.getElementById("notification-products");
      if (section) {
        const current = sameScope && !adsStale && feeds.ads.find(row => row.id === section.dataset.shopKey);
        if (current) products(current, section);
        else section.remove();
      }
      reconcile();
      render();
    }
    async function readPreferences(forProducts = false) {
      // A failed product request is not a decision about permissions. Apply
      // the newest answered preference read and let the bell still load FBO.
      const version = ++prefsVersion;
      try {
        const prefs = await get(WEB_VITRINA_CONFIG.notification_prefs_path);
        if (version > acceptedPrefs.version) {
          const valid = [prefs?.channels, prefs?.values].every(
            part => part && typeof part === "object" && !Array.isArray(part));
          acceptedPrefs = {version, data:valid ? prefs : null};
          if (!valid) notices.preferences = "Не удалось прочитать настройки уведомлений.";
          applyPreferences(valid ? prefs : {}, version < lastFailure);
        }
      } catch (error) {
        if (version === prefsVersion) {
          lastFailure = version;
          if (feeds.ads.length) { adsStale = true; render(); }
          throw error;
        }
        if (version > acceptedPrefs.version) return null;
      }
      if (forProducts && version !== prefsVersion) return null;
      return acceptedPrefs.data;
    }
    async function pollBots(retry = false) {
      if (!botEndpoint || document.hidden) return;
      if (botsEnabled === null) { void loadBotPreference(); return; }
      if (!botsEnabled) return;
      // An earlier GET can predate a login completion or the return to this tab.
      if (botRequest) { refreshBots = true; return; }
      clearTimeout(botRetry);
      botRequest = get(botEndpoint);
      try {
        const data = await botRequest;
        if (!botsEnabled) return;
        acceptBots(data);
        if (data.unavailable?.length) throw new Error();
        notices.bots = "";
      } catch (error) {
        if (denied(error)) setBotChannel(false);
        else if (botsEnabled) {
          notices.bots = "Не удалось обновить уведомления WB.";
          // One bounded retry of saved evidence only, within the minute.
          if (!retry && !refreshBots) botRetry = setTimeout(() => pollBots(true), 4000);
        }
      } finally {
        botRequest = null;
        if (refreshBots) { refreshBots = false; void pollBots(); }
        renderFeedback();
      }
    }
    async function loadBotPreference() {
      if (!botEndpoint || document.hidden) return;
      if (prefsRequest) { refreshPrefs = true; return; }
      const path = WEB_VITRINA_CONFIG.wb_bot_preferences_path || WEB_VITRINA_CONFIG.notification_prefs_path;
      try {
        let legacy = true;
        try { legacy = localStorage.getItem(botKey) !== "off"; } catch (_) {}
        prefsRequest = path ? get(path) : Promise.resolve({channels:{bots:true}, values:{}});
        const prefs = await prefsRequest;
        if (refreshPrefs) return;
        if (prefs?.channels?.bots === false || prefs?.values?.bots === false) return setBotChannel(false);
        if (prefs?.channels?.bots !== true || !prefs.values || typeof prefs.values !== "object" ||
            Array.isArray(prefs.values) || ("bots" in prefs.values && prefs.values.bots !== true)) throw new Error();
        notices.botPreferences = "";
        setBotChannel(prefs.values.bots ?? legacy);
        void pollBots();
      } catch (error) {
        if (denied(error)) return setBotChannel(false);
        // Reuse only this tab's last verified permission for this principal,
        // and only if the shell still exposes the authorized WB endpoint.
        if (botsEnabled === null) {
          try {
            if (sessionStorage.getItem(cacheKey("enabled")) === "on" && localStorage.getItem(botKey) !== "off")
              setBotChannel(true);
          } catch (_) {}
        }
        notices.botPreferences = "Не удалось прочитать настройки уведомлений WB.";
        if (botsEnabled) void pollBots();
      } finally {
        prefsRequest = null;
        if (refreshPrefs) { refreshPrefs = false; void loadBotPreference(); }
        renderFeedback();
      }
    }
    async function loadFbo() {
      if (!fboEnabled()) return;
      // Coalesce real refresh events without blocking ads or WB. A disabled
      // channel must not be repopulated by an older in-flight response.
      if (fboRequest) { fboRequest.pending = true; return; }
      const request = fboRequest = {};
      try {
        const payload = await get(endpoint, 18000);
        if (request.cancelled) return;
        if (!Array.isArray(payload.notifications)) throw new Error("missing feed");
        feeds.fbo = payload.notifications;
        notices.fbo = ["disabled", "schema_absent"].includes(payload.status) ? "Уведомления FBO пока недоступны." : "";
      } catch (error) {
        if (request.cancelled) return;
        if (denied(error)) { feeds.fbo = []; request.pending = false; }
        notices.fbo = "Не удалось обновить уведомления FBO.";
      } finally {
        fboRequest = null;
        if (request.pending) void loadFbo();
        if (!request.cancelled) { reconcile(); render(); }
        else renderFeedback();
      }
    }
    async function load(opening = false) {
      void loadBotPreference();
      if (loading) { if (!opening) pending = true; return; }
      const joinFbo = opening && fboRequest && !fboRequest.cancelled;
      loading = true;
      notices.action = "";
      renderFeedback();
      try {
        const prefs = WEB_VITRINA_CONFIG.notification_prefs_path ? await readPreferences() : {values:{}};
        if (!prefs) { notices.preferences = "Не удалось прочитать настройки уведомлений."; return; }
        notices.preferences = "";
        root.hidden = !allowed && !botEndpoint && !prefs.channels?.ads;
        if (!joinFbo) void loadFbo();
      } catch (error) {
        document.getElementById("notification-products")?.remove();
        notices.preferences = "Не удалось прочитать настройки уведомлений.";
      } finally {
        loading = false;
        if (pending) { pending = false; void load(); }
        renderFeedback();
      }
    }
    function openSupply(supplyId) {
      const button = document.querySelector('[data-unified-tab-button="factory-order"]');
      const frame = document.querySelector('[data-operator-embed-frame="factory-order"]');
      if (!button || !frame) { notices.action = "Раздел поставок недоступен."; renderFeedback(); return; }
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
      panel.hidden = false; bell.setAttribute("aria-expanded", "true"); render(); void load(true);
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
      if (botsEnabled && botNames.some(key => event.key === cacheKey(key))) {
        restoreBots();
        renderBots();
        return;
      }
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
