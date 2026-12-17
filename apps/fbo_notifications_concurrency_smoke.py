"""Run the actual bell script with controlled replies and no browser, network or real timers."""
from pathlib import Path
import subprocess


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "packages/adapters/templates/sheet_vitrina_v1_fbo_notifications.js"


def main():
    subprocess.run(["node", "-", str(SCRIPT)], text=True, check=True, timeout=15, input=r"""
const assert = require("node:assert/strict");
const vm = require("node:vm");
const source = require("node:fs").readFileSync(process.argv[2], "utf8");
const settle = () => new Promise(resolve => setImmediate(resolve));
const empty = "Нет уведомлений";
const fbo = {id:"fbo:1", title:"Supply", status:"shortage"};
const ads = {id:"ads", title:"Ads", detail:"1 SKU", type:"ads"};

function bell() {
  const elements = {}, events = {}, waiting = [], calls = [], timers = new Map();
  let required = [], failBots = false, enabled, showAds = false, seq = 0;
  let supply = true, prefsStatus = 200, botPrefsStatus = 200;
  let malformed;
  function element(id) {
    return elements[id] = {
      dataset:{}, hidden:false, children:[], textContent:"",
      addEventListener(type, fn) { events[id + ":" + type] = fn; },
      querySelector(key) { return elements[key]; }, setAttribute(){}, focus(){},
      appendChild(child) { this.children.push(child); }, replaceChildren(){ this.children = []; }
    };
  }
  const document = element("document"), window = element("window");
  document.createElement = () => element("child");
  document.getElementById = () => null;
  const timer = (fn, ms) => { timers.set(ms, fn); return ms; };
  window.setInterval = timer;
  element("[data-notifications]");
  const node = key => elements["[data-notification-" + key + "]"];
  for (const key of ["bell","panel","dot","list","feedback","count","close"]) element("[data-notification-" + key + "]");
  node("panel").hidden = node("dot").hidden = true;
  const storage = {getItem:()=>null, setItem(){}, removeItem(){}};
  const ok = body => ({ok:true, status:200, json:async()=>body});
  const fetch = async (url, options) => {
    calls.push([url, options.signal.ms]);
    if (url === "/fbo") return new Promise((resolve, reject) => waiting.push({resolve, reject}));
    if (url === "/preferences" && prefsStatus !== 200) return {ok:false, status:prefsStatus};
    if (url === "/preferences" && malformed !== undefined) return ok(malformed);
    if (url === "/preferences?scope=bots" && botPrefsStatus !== 200) return {ok:false, status:botPrefsStatus};
    if (url === "/preferences") return ok({channels:{ads:true, bots:true, ...(supply ? {fbo:true} : {})},
      values:supply && enabled !== undefined ? {fbo:enabled} : {},
      ads:showAds ? [ads] : [], ads_scope:"shop", ads_checked_at:"2026-01-01T14:00:00Z"});
    if (url === "/preferences?scope=bots") return ok({channels:{bots:true}, values:{bots:true}});
    if (url !== "/alerts") throw Error("unexpected route");
    if (failBots) return {ok:false, status:503};
    seq++;
    return ok({notifications:required.map(bot => ({id:bot, type:"wb_bot", bot, detail:"Login"})),
      decisions:Object.fromEntries(["buyer","seller"].map(bot =>
        [bot, {at:seq, status:required.includes(bot) ? "required" : "confirmed"}]))});
  };
  const config = {allowed_tabs:["factory-order","ads"], fbo_notifications_path:"/fbo",
    wb_bot_preferences_path:"/preferences?scope=bots", wb_bot_notifications_path:"/alerts",
    notification_prefs_path:"/preferences", user_config_key:"test"};
  return {
    calls, waiting, timers,
    start() { vm.runInNewContext(source, {document, window, WEB_VITRINA_CONFIG:config, fetch,
      AbortSignal:{timeout:ms=>({ms})}, setTimeout:timer, clearTimeout:ms=>timers.delete(ms),
      sessionStorage:storage, localStorage:storage}); },
    click() { events["[data-notification-bell]:click"](); },
    focus() { events["window:focus"](); },
    bots(...keys) { required = keys; }, fail(value) { failBots = value; },
    preferences(fbo, show) { enabled = fbo; showAds = show; this.focus(); },
    revoke() { supply = false; this.focus(); },
    malformed(value) { malformed = value; this.focus(); },
    deny(prefs, bots) { prefsStatus = prefs; botPrefsStatus = bots; this.focus(); },
    reply(...items) { waiting.shift().resolve(ok({status:"ready", notifications:items})); },
    forbidden() { waiting.shift().resolve({ok:false, status:403}); },
    timeout() { waiting.shift().reject(new Error("TimeoutError")); },
    cards() { return node("list").children.map(row=>row.dataset.notificationId).sort(); },
    dot() { return !node("dot").hidden; },
    message() { return node("feedback").textContent; }
  };
}

(async () => {
  const first = bell();
  first.start(); await settle();
  assert(!first.message().includes(empty));
  first.bots("buyer","seller");
  first.click(); await settle();
  assert.deepEqual(first.cards(), ["buyer","seller"]);
  first.click();
  assert(first.dot());
  first.timeout(); await settle();
  assert.match(first.message(), /FBO/);
  assert(first.dot());
  assert.equal(first.calls.filter(([url]) => url === "/fbo").length, 1);
  assert(first.calls.every(([url, ms]) => ms === (url === "/fbo" ? 18000 : 9000)));
  first.bots();
  first.timers.get(30000)(); await settle();
  assert.match(first.message(), /FBO/);
  assert(!first.message().includes(empty));
  assert.equal(first.calls.at(-1)[0], "/alerts");

  const failed = bell();
  failed.fail(true); failed.start(); await settle();
  failed.timers.get(4000)(); await settle();
  assert(!failed.timers.has(4000));
  assert.equal(failed.calls.filter(([url]) => url === "/alerts").length, 2);
  failed.reply(); await settle();
  assert.match(failed.message(), /уведомления WB/);
  assert(!failed.message().includes(empty));
  failed.fail(false); failed.timers.get(30000)(); await settle();
  assert(failed.message().includes(empty));

  const pending = bell();
  pending.start(); await settle();
  pending.reply(fbo); await settle();
  pending.focus(); await settle();
  pending.timeout(); await settle();
  assert.deepEqual(pending.cards(), ["fbo:1"]);
  pending.bots("buyer"); pending.focus(); await settle();
  pending.preferences(false, true); await settle();
  assert.deepEqual(pending.cards(), ["ads","buyer"]);
  pending.reply(fbo); await settle();
  assert.deepEqual(pending.cards(), ["ads","buyer"]);
  assert.equal(pending.waiting.length, 0);
  assert(!pending.message().includes("FBO"));
  pending.preferences(true, true); await settle();
  pending.reply(fbo); await settle();
  assert.deepEqual(pending.cards(), ["ads","buyer","fbo:1"]);

  const refresh = bell();
  refresh.start(); await settle();
  refresh.focus(); await settle();
  refresh.focus(); await settle();
  assert.equal(refresh.waiting.length, 1);
  refresh.reply(); await settle();
  assert(!refresh.message().includes(empty));
  refresh.reply(fbo); await settle();
  assert.deepEqual(refresh.cards(), ["fbo:1"]);
  assert.equal(refresh.calls.filter(([url]) => url === "/fbo").length, 2);

  // A principal change invalidates both displayed and in-flight supplies,
  // including a refresh queued while the first read is still pending.
  for (const [general, bots] of [[401,401], [412,412], [403,200], [200,412]]) {
    const switched = bell();
    switched.start(); await settle();
    switched.reply(fbo); await settle();
    assert.deepEqual(switched.cards(), ["fbo:1"]);
    switched.focus(); await settle();
    switched.focus(); await settle();
    switched.deny(general, bots); await settle();
    assert.deepEqual(switched.cards(), []);
    switched.reply(fbo); await settle();
    assert.deepEqual(switched.cards(), []);
    assert(!switched.message().includes(empty));
    assert.equal(switched.calls.filter(([url]) => url === "/fbo").length, 2);
  }

  const revoked = bell();
  revoked.bots("buyer");
  revoked.start(); await settle();
  revoked.reply(fbo); await settle();
  revoked.focus(); await settle();
  revoked.revoke(); await settle();
  assert.deepEqual(revoked.cards(), ["buyer"]);
  revoked.reply(fbo); await settle();
  revoked.click(); await settle();
  assert.deepEqual(revoked.cards(), ["buyer"]);
  assert.equal(revoked.calls.filter(([url]) => url === "/fbo").length, 2);

  for (const value of [null, {}, {channels:{fbo:true}}, {channels:{}, values:[]}]) {
    const bad = bell();
    bad.start(); await settle();
    bad.reply(fbo); await settle();
    bad.focus(); await settle();
    bad.malformed(value); await settle();
    bad.reply(fbo); await settle();
    assert.deepEqual(bad.cards(), []);
    assert.match(bad.message(), /настройки/);
    assert(!bad.message().includes(empty));
    bad.malformed(undefined); await settle();
    bad.reply(); await settle();
    assert(bad.message().includes(empty));
  }

  const partial = bell();
  partial.bots("seller");
  partial.start(); await settle();
  partial.forbidden(); await settle();
  assert.deepEqual(partial.cards(), ["seller"]);
  assert(partial.dot());
  assert.match(partial.message(), /FBO/);
  partial.deny(200, 403); await settle();
  partial.reply(fbo); await settle();
  assert.deepEqual(partial.cards(), ["fbo:1"]);
  console.log("Independent WB, FBO and ads updates, bounded retries, retained alerts and revoked feed: OK");
})().catch(error => { console.error(error); process.exitCode = 1; });
""")


if __name__ == "__main__":
    main()
