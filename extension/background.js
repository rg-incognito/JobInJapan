// JobFill service worker: talks to the local server (python src/autofill_server.py) for the content script.
const SERVER = "http://127.0.0.1:8765";

// ── Naukri resume refresh every 3 hours ───────────────────────────────
const REFRESH_ALARM  = "naukri_resume_refresh";
const REFRESH_MINS   = 180;   // 3 hours
const NAUKRI_PROFILE = "https://www.naukri.com/mnjuser/profile";

// Create alarm on install / SW startup (re-creates if already exists).
chrome.runtime.onInstalled.addListener(() => {
  chrome.alarms.create(REFRESH_ALARM, { periodInMinutes: REFRESH_MINS });
});
// Also create on service worker start (in case it was cleared)
chrome.alarms.get(REFRESH_ALARM, (a) => {
  if (!a) chrome.alarms.create(REFRESH_ALARM, { periodInMinutes: REFRESH_MINS });
});

chrome.alarms.onAlarm.addListener(async (alarm) => {
  if (alarm.name !== REFRESH_ALARM) return;
  await _doNaukriRefresh("alarm");
});

async function _doNaukriRefresh(trigger) {
  const logPfx = `[NaukriRefresh/${trigger}]`;
  try {
    // 1. Fetch resume b64 from local server
    const r = await fetch(`${SERVER}/resume_b64`);
    if (!r.ok) { console.warn(logPfx, "Server /resume_b64 returned", r.status); return; }
    const { b64, name } = await r.json();

    // 2. Find or open the Naukri profile tab (background, not active)
    const existing = await chrome.tabs.query({ url: "*://www.naukri.com/mnjuser/profile*" });
    let tab;
    if (existing.length) {
      tab = existing[0];
    } else {
      tab = await chrome.tabs.create({ url: NAUKRI_PROFILE, active: false });
      // Wait for the tab to fully load
      await new Promise((res, rej) => {
        const id = tab.id;
        const listener = (tid, info) => {
          if (tid === id && info.status === "complete") {
            chrome.tabs.onUpdated.removeListener(listener);
            res();
          }
        };
        chrome.tabs.onUpdated.addListener(listener);
        setTimeout(() => { chrome.tabs.onUpdated.removeListener(listener); rej(new Error("timeout")); }, 20000);
      });
    }

    // 3. Inject resume into #attachCV and fire change event
    const results = await chrome.scripting.executeScript({
      target: { tabId: tab.id },
      func: (b64, name) => {
        const inp = document.getElementById("attachCV");
        if (!inp) return { ok: false, error: "No #attachCV input" };
        try {
          const bytes = Uint8Array.from(atob(b64), c => c.charCodeAt(0));
          const file  = new File([bytes], name, { type: "application/pdf", lastModified: Date.now() });
          const dt    = new DataTransfer();
          dt.items.add(file);
          inp.files = dt.files;
          inp.dispatchEvent(new Event("change", { bubbles: true }));
          return { ok: true };
        } catch (e) {
          return { ok: false, error: String(e) };
        }
      },
      args: [b64, name],
    });

    const res = results?.[0]?.result;
    if (res?.ok) {
      console.log(logPfx, "✓ Resume uploaded:", name);
      // Log to server
      fetch(`${SERVER}/hunt_log`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ source: "extension", level: "OK", msg: `Naukri resume refreshed (${name})` }),
      }).catch(() => {});
    } else {
      console.warn(logPfx, "Upload failed:", res?.error);
    }
  } catch (e) {
    console.error(logPfx, "Error:", e.message || e);
  }
}

// Auto-inject naukri.js on every Naukri tab load.
// naukri.js has a window.__naukrifill guard so it never runs twice.
// This makes the hunt work across navigations without needing "On all sites"
// site-access permission in chrome://extensions.
chrome.tabs.onUpdated.addListener(async (tabId, info, tab) => {
  if (info.status !== "complete") return;
  if (!tab.url || !tab.url.includes("naukri.com")) return;
  try {
    await chrome.scripting.executeScript({ target: { tabId }, files: ["naukri.js"] });
  } catch (_) { /* tab may not be accessible (e.g. chrome:// pages) */ }
});

async function post(path, body) {
  const r = await fetch(SERVER + path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!r.ok) throw new Error(`${path} -> HTTP ${r.status}`);
  return r.json();
}

chrome.runtime.onMessage.addListener((msg, sender, reply) => {
  (async () => {
    if (msg.type === "context") {
      const urls = [sender.tab && sender.tab.url, sender.url, msg.frameUrl].filter(Boolean);
      try {
        const ctx = await post("/context", { urls, page_text: msg.pageText || "" });
        // cache profile + rules so the extension still fills basics if the server is down
        chrome.storage.local.set({ cache: { profile: ctx.profile, rules: ctx.rules } });
        reply({ ok: true, ctx, topUrl: sender.tab && sender.tab.url });
      } catch (e) {
        const { cache } = await chrome.storage.local.get("cache");
        if (cache) reply({ ok: true, offline: true, ctx: { ...cache, app_rules: [], job: null }, topUrl: sender.tab && sender.tab.url });
        else reply({ ok: false, error: String(e) });
      }
    } else if (msg.type === "report") {
      try {
        const r = await post("/report", { ...msg.payload, url_top: sender.tab && sender.tab.url, frame_url: sender.url });
        if (sender.tab) {
          const n = (msg.payload.report.needs || []).length + (msg.payload.report.consent || []).length;
          chrome.action.setBadgeText({ tabId: sender.tab.id, text: n ? String(n) : "✓" });
          chrome.action.setBadgeBackgroundColor({ tabId: sender.tab.id, color: n ? "#d97706" : "#16a34a" });
        }
        reply({ ok: true, saved: r.saved });
      } catch (e) {
        reply({ ok: false, error: String(e) });
      }
    } else if (msg.type === "learn") {
      try {
        const r = await post("/learn", { ...msg.payload, url_top: sender.tab && sender.tab.url });
        reply({ ok: true, ...r });
      } catch (e) {
        reply({ ok: false, error: String(e) });
      }
    } else if (msg.type === "applied") {
      try {
        const r = await post("/applied", { ...msg.payload, url_top: sender.tab && sender.tab.url });
        reply({ ok: true, ...r });
        // a tab JobFill submitted on its own is closed a few seconds after the confirmation page
        if (msg.close_tab && r.applied && sender.tab) setTimeout(() => chrome.tabs.remove(sender.tab.id).catch(() => {}), 6000);
      } catch (e) {
        reply({ ok: false, error: String(e) });
      }
    } else if (msg.type === "naukri_refresh") {
      await _doNaukriRefresh("manual");
      reply({ ok: true });
    } else if (msg.type === "health") {
      try {
        const r = await fetch(SERVER + "/health");
        reply({ ok: r.ok });
      } catch (e) {
        reply({ ok: false });
      }
    }
  })();
  return true; // async reply
});
