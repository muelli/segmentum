/**
 * Copyright (C) 2020 Hari Saksena <antiquete@proton.me>
 * Copyright (C) 2026 Tobias Mueller
 *
 * This file is part of StreamDL.
 *
 * SPDX-License-Identifier: GPL-3.0-or-later AND AGPL-3.0-or-later
 *
 * Upstream notice:
 *
 * StreamDL is free software: you can redistribute it and/or modify
 * it under the terms of the GNU General Public License as published by
 * the Free Software Foundation, either version 3 of the License, or
 * (at your option) any later version.
 *
 * StreamDL is distributed in the hope that it will be useful,
 * but WITHOUT ANY WARRANTY; without even the implied warranty of
 * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
 * GNU General Public License for more details.
 *
 * You should have received a copy of the GNU General Public License
 * along with StreamDL.  If not, see <http://www.gnu.org/licenses/>.
 *
 * The modifications by Tobias Mueller (2026) are free software: you can
 * redistribute and/or modify them under the terms of the GNU Affero General
 * Public License as published by the Free Software Foundation, either version 3
 * of the License, or (at your option) any later version.
 *
 * Section 13 of the GNU GPL v3 permits combining this file with work licensed
 * under the GNU AGPL v3. Segmentum as a whole is distributed under the GNU Affero
 * General Public License, version 3 or later (see COPYING). The upstream parts of
 * this file remain available under the GNU GPL, version 3 or later (see
 * LICENSES/GPL-3.0-or-later.txt).
 *
 * @format
 */

import { FileTypes } from "../FileTypes";
import { isEndlessAudio } from "../endless";
import { DownloadStates } from "../DownloadStates";
import { t } from "../i18n";
import { errorText, Log, LogType, safeFetch } from "../common";
import { rules } from "../../siterules";
import { captionsFor, groupKey, matchesAny, qualityLabel, ruleFor, type SiteRule } from "../../sites";
import { MAX_LISTING, parseVideoPage, sameSite, type LinkCandidate } from "../../listing";
import { usableTitle } from "../../pagetitle";
import type { DetectedReq } from "../engine/Engine";
// Only Chromium builds use chrome.* (no @types/chrome here).
declare const chrome: any;
import type { EngineHost } from "../engine/hooks";
import { loadSettings, type Settings } from "../settings";
import { addHistory, clearHistory, loadActive, loadHistory, removeHistory, saveActive, type HistoryEntry } from "../history";
import { api, apply as applyMissing, has, loadCaps, probeDownloads, report as capsReport } from "../caps";
import { EVENT_PAGE, bootState, clearOnStartup, keepaliveNow, listenAlarm, startKeepalive, writeState } from "../eventpage";
import { EMPTY_RULES, isBlocked, loadRules as loadHideRules, Matcher, RULES_KEY, saveRules, type Rules } from "../hiderules";
// Vite sets this (wxt.config.ts). It is true only in test builds (build-chrome.sh, tests/test_firefox.py).
declare const __STREAMDL_TEST__: boolean;

/**
 * Background: detects downloadable responses and connects popup and engine.
 * It also does the tasks that need a background context (downloads, declarativeNetRequest, tab titles).
 * The engine needs Workers and Blob URLs. Chromium service workers have neither.
 * Thus on Chromium the engine runs in an offscreen document. On Firefox, the background page runs it.
 * Firefox MV3: the background is an event page that Firefox stops when it is idle. src/js/eventpage.ts keeps the state
 * (storage.session) and the running downloads (keepalive, alarm). A new page restores both (restoreSession).
 */

interface iReq {
  id: string,
  source: string,
  referer: string | undefined,
  tabId: number,
  fileType: FileTypes | null,
  /** Request type ("media", "xhr", "main_frame", ...), "dom" (content script), "inline", "paste" or "api". */
  via?: string,
  size?: number,
  /** URL of the first request before redirects. */
  original?: string,
  /** <source> list of one media element (content script): group id and quality name. */
  group?: string,
  label?: string,
  /** Name for the file, when the tab title is not it (a video page that a list page links to). */
  title?: string
}

/** Page data from the top frame of a tab (content script). Cleared when the tab navigates. */
interface TabInfo { siteName?: string, title?: string, ogTitle?: string, ruleTitle?: string, rule?: string, lang?: string, at?: number }
const Tabs = new Map<number, TabInfo>();
/** For each tab: the last main_frame URL (no fragment), and the last URL that the tab showed (SPA navigation). */
const mainNav = new Map<number, string>();
const pageUrl = new Map<number, string>();
const noHash = (u: string) => u.split("#")[0];
const Requests = new Map<string, iReq>();
const Logs: string[] = ((globalThis as any).__streamdlLogs ??= []);   // shared with Log() in common.ts

function errStr(e: unknown): string {
  return e instanceof Error ? `${e.name}: ${e.message}\n${e.stack ?? ""}` : String(e);
}

/** Open popups (and test pages that show popup.html). All of them get engine signals. */
const ports = new Set<Browser.runtime.Port>();
let portSeq = 0;

function detectFiletype(contentType: string | undefined, req: iReq) {
  // No Content-Type (for example a 304 for a cached playlist): only URL rules can match.
  contentType ??= "";

  for (const rule of rules) {
    const matchContentType: boolean = rule.match.content_type != undefined;
    const matchSources: boolean = rule.match.sources != undefined && rule.match.sources.length > 0;
    const matchReferers: boolean = rule.match.referers != undefined && rule.match.referers.length > 0;

    if (!matchContentType || (contentType && new RegExp(rule.match.content_type!.source, "i").test(contentType)))
      if (!matchSources || rule.match.sources?.some(s => new RegExp(s.source, "i").test(req.source)))
        if (!matchReferers || rule.match.referers?.some(s => new RegExp(s.source, "i").test(req.referer as string))) {
          Log(LogType.SUCCESS, req.id, "DETECT: " + contentType);
          return rule.loader as FileTypes;
        }
  }

  Log(LogType.TRACE, req.id, "DETECT(" + contentType + "): None")

  return null;
}

// ---- engine access -------------------------------------------------------------------------------------------

let engineCall: (cmd: any) => Promise<any>;

async function ensureOffscreen() {
  const existing = await chrome.runtime.getContexts({ contextTypes: ["OFFSCREEN_DOCUMENT"] });
  if (existing.length > 0)
    return;
  await (creatingOffscreen ??= chrome.offscreen.createDocument({
    url: "offscreen.html",
    reasons: ["WORKERS", "BLOBS"],
    justification: "Download stream segments in worker threads and assemble the result as a Blob."
  }).finally(() => { creatingOffscreen = undefined; }));
}
let creatingOffscreen: Promise<void> | undefined;

// ---- host services (what the engine asks of the background) --------------------------------------------------

let nextRuleId = 1;
const refererRules = new Map<string, number>();   // host -> DNR rule id
let rulesLoaded: Promise<void> | undefined;

/** Session rules stay when the service worker restarts. A new worker must not use their ids again. */
function loadRules(): Promise<void> {
  return rulesLoaded ??= (async () => {
    for (const r of await chrome.declarativeNetRequest.getSessionRules()) {
      nextRuleId = Math.max(nextRuleId, r.id + 1);
      for (const host of r.condition?.requestDomains ?? [])
        refererRules.set(host, r.id);
    }
  })().catch(e => Log(LogType.WARN, "#SW", "could not read the session rules: " + errStr(e)));
}

async function setReferer(urls: string[], referer: string | undefined) {
  if (!referer || !import.meta.env.CHROME)
    return;
  await loadRules();
  let origin: string;
  try { origin = new URL(referer).origin; } catch { return; }
  const hosts: string[] = [...new Set(urls.map(u => { try { return new URL(u).hostname; } catch { return ""; } }).filter(Boolean))];
  const add: any[] = [];
  const remove: number[] = [];
  for (const host of hosts) {
    const old = refererRules.get(host);
    if (old !== undefined)
      remove.push(old);
    const id = nextRuleId++;
    refererRules.set(host, id);
    add.push({
      id, priority: 1,
      action: {
        type: "modifyHeaders",
        requestHeaders: [
          { header: "referer", operation: "set", value: referer },
          { header: "origin", operation: "set", value: origin }
        ]
      },
      condition: {
        requestDomains: [host],
        tabIds: [-1],   // requests from the extension, not from pages
        resourceTypes: ["xmlhttprequest", "other"]
      }
    });
  }
  await chrome.declarativeNetRequest.updateSessionRules({ removeRuleIds: remove, addRules: add });
  Log(LogType.TRACE, "#SW", "Referer rule for " + hosts.join(",") + " -> " + referer);
}

// ---- save without the downloads API (docs/ANDROID.md) -----------------------------------------------------------------

interface PendingSave { url: string, filename: string, clicked: boolean, tapped: () => void, done: (ok: boolean) => void }
const pendingSaves = new Map<string, PendingSave>();
let saveSeq = 0;
/** After the tap, the page can stay open. Then the save ends after this time. */
const SAVE_PAGE_LIMIT_MS = 10 * 60_000;

/**
 * The browser has no downloads API: a tab with a link to the file. The user taps it and the browser saves it.
 * The engine keeps the file until the tab closes, because the browser can still read it.
 */
function saveByPage(url: string, filename: string): Promise<undefined> {
  const token = Date.now().toString(36) + "-" + (++saveSeq);
  return new Promise<undefined>((resolve, reject) => {
    let timer: ReturnType<typeof setTimeout> | undefined;
    const done = (ok: boolean) => {
      clearTimeout(timer);
      if (!pendingSaves.delete(token))
        return;
      if (ok)
        resolve(undefined);
      else
        reject(new Error("not saved: the save page was closed before the file was saved"));
    };
    const tapped = () => { timer ??= setTimeout(() => done(true), SAVE_PAGE_LIMIT_MS); };
    pendingSaves.set(token, { url, filename, clicked: false, tapped, done });
    Log(LogType.TRACE, "#SW", "no downloads API: save page for " + filename);
    Promise.resolve(browser.tabs.create({ url: browser.runtime.getURL("/save.html" as any) + "?s=" + token, active: true }))
      // Some Android builds open the tab in the background. Bring it to the front.
      .then(tab => { if (tab?.id !== undefined) void Promise.resolve(browser.tabs.update(tab.id, { active: true })).catch(() => { }); })
      .catch(e => { pendingSaves.delete(token); reject(new Error("the browser refused the save page: " + (e?.message ?? e))); });
  });
}

/** Port of a save page ("save:<token>"). */
function onSavePort(port: Browser.runtime.Port) {
  const p = pendingSaves.get(port.name.slice(5));
  if (!p) {
    try { port.postMessage({ type: "gone" }); } catch { }
    return;
  }
  port.postMessage({ type: "file", url: p.url, filename: p.filename });
  port.onMessage.addListener((m: any) => {
    if (m?.type === "clicked" && !p.clicked) {
      p.clicked = true;
      p.tapped();
      Log(LogType.TRACE, "#SW", "save page: link tapped for " + p.filename);
    }
  });
  port.onDisconnect.addListener(() => p.done(p.clicked));
}

async function saveBlob(url: string, filename: string): Promise<number | undefined> {
  await probeDownloads();
  if (!has("downloads") || typeof api("downloads.download") !== "function")
    return saveByPage(url, filename);
  const settings = await loadSettings();
  const path = settings.subfolder ? settings.subfolder + "/" + filename : filename;
  let downloadId: number;
  // The engine sends the call again when a service worker stopped during the save. Do not save the file two times.
  const earlier = (await browser.downloads.search({ url }).catch(() => [])).find((d: any) => d.state !== "interrupted");
  if (earlier) {
    downloadId = earlier.id;
    Log(LogType.TRACE, "#SW", "downloads.download was already called -> " + downloadId);
  } else try {
    const options = { url, filename: path, conflictAction: "uniquify" as const };
    // MDN: Firefox for Android does not know saveAs. Then save without the dialog.
    downloadId = settings.saveAs ? await browser.downloads.download({ ...options, saveAs: true })
      .catch((e: any) => /saveAs/.test(String(e?.message ?? e)) ? browser.downloads.download(options) : Promise.reject(e))
      : await browser.downloads.download(options);
  } catch (e: any) {
    // The user closed the save dialog. Firefox rejects, Chromium reports an interrupted download.
    throw new Error(/cancel/i.test(String(e?.message ?? e)) ? "not saved: the save dialog was cancelled" : "the browser refused the download: " + (e?.message ?? e));
  }
  if (downloadId === undefined)
    throw new Error("the browser refused the download: " + ((globalThis as any).chrome?.runtime?.lastError?.message ?? "no download id"));
  if (!earlier)
    Log(LogType.TRACE, "#SW", "downloads.download -> " + downloadId + " as " + path);
  await new Promise<void>((resolve, reject) => {
    const listener = (delta: any) => {
      if (delta.id !== downloadId || !delta.state)
        return;
      if (delta.state.current === "complete") {
        browser.downloads.onChanged.removeListener(listener);
        resolve();
      } else if (delta.state.current === "interrupted") {
        browser.downloads.onChanged.removeListener(listener);
        const why = delta.error?.current ?? "";
        reject(new Error(why === "USER_CANCELED" ? "not saved: the save dialog or the download was cancelled" : "the browser could not write the file: " + why));
      }
    };
    browser.downloads.onChanged.addListener(listener);
    // The download can finish before the listener is attached.
    browser.downloads.search({ id: downloadId }).then(([d]: any[]) => d?.state === "complete" && listener({ id: downloadId, state: { current: "complete" } } as any));
  });
  return downloadId;
}

async function getSettings() {
  return loadSettings();
}

async function addToHistory(entry: HistoryEntry) {
  if ((await loadSettings()).keepHistory)
    await addHistory(entry);
}

// ---- hide rules and sites without detection (hiderules.ts) --------------------------------------------------------
// Only this part of the background applies them: the engine and the popup do not read the rules.

let matcher = new Matcher(EMPTY_RULES);
let rulesReady: Promise<void> = Promise.resolve();
function reloadRules(): Promise<void> {
  return rulesReady = loadHideRules().then(r => { matcher = new Matcher(r); })
    .catch(e => Log(LogType.ERROR, "#SW", "could not read the hide rules: " + errStr(e)));
}

const blocked = (pageUrl: string | undefined) => isBlocked(matcher.rules, pageUrl);

/** An entry as the popup gets it. `hidden` names the rule that hides it. Pasted and history items are never hidden. */
function annotate(e: any): any {
  if (!e || !(e.tabId >= 0))
    return e;
  const r = matcher.hiddenBy(e.url, e.size);
  return r ? { ...e, hidden: r.pattern } : e;
}

async function annotatedList(): Promise<any[]> {
  await rulesReady;
  return ((await engineCall({ op: "list" })) as any[]).map(annotate);
}

/** The rules changed: remove the found items of blocked sites, then send the list again and update the badges. */
async function applyRules() {
  await reloadRules();
  for (const tab of await browser.tabs.query({}))
    if (tab.id !== undefined && blocked(mainNav.get(tab.id) ?? tab.url)) {
      const tabId = tab.id;
      forwardChain = forwardChain.then(() => engineCall({ op: "clearTab", tabId }));
    }
  await forwardChain.catch(() => { });
  const list = await annotatedList();
  list.forEach(e => wasHidden.set(e.id, (e.hidden ? "h" : "") + e.state));
  for (const p of ports)
    try { p.postMessage({ type: "list", data: list }); } catch { ports.delete(p); }
  for (const tabId of new Set(list.map(e => e.tabId)))
    refreshBadge(tabId);
  for (const tab of await browser.tabs.query({}))
    if (tab.id !== undefined && blocked(tab.url))
      refreshBadge(tab.id);
}

// ---- badge: number of items of a tab ----------------------------------------------------------------------------

const badgeTimers = new Map<number, ReturnType<typeof setTimeout>>();
function refreshBadge(tabId: number) {
  if (!(tabId >= 0) || badgeTimers.has(tabId))
    return;
  badgeTimers.set(tabId, setTimeout(async () => {
    badgeTimers.delete(tabId);
    try {
      const items = await tabItems(tabId);
      const n = items.length;
      await action().setBadgeText({ tabId, text: n > 0 ? String(n) : "" });
      await action().setBadgeBackgroundColor?.({ tabId, color: "#3273dc" });
      await setQuick(tabId, items);
    } catch { /* tab gone */ }
  }, 100));
}

/** Sends engine signals to the popup and updates the badge. */
function onEngineSignal(signal: any) {
  if ((signal?.type === "entryAdded" || signal?.type === "entryUpdated") && signal.data?.entry)
    signal = { ...signal, data: { ...signal.data, entry: annotate(signal.data.entry) } };
  for (const p of ports)
    try { p.postMessage(signal); } catch { ports.delete(p); }
  const e = signal?.data?.entry;
  // Added, removed and changed items: the stored page state follows. A download that starts or ends changes the keepalive.
  if (signal?.type === "entryAdded" || signal?.type === "entryRemoved" || (signal?.type === "entryUpdated" && lastState.get(e?.id) !== e?.state)) {
    if (e) lastState.set(e.id, e.state);
    touchSession();
    if (EVENT_PAGE && signal?.type === "entryUpdated")
      keepaliveNow();
  }
  // A size can become known later. Then a size rule hides the item, and the badge changes.
  // A state change can start or stop the quick download of the tab.
  const mark = (x: any) => (x?.hidden ? "h" : "") + x?.state;
  if (signal?.type === "entryAdded" || (signal?.type === "entryUpdated" && wasHidden.get(e?.id) !== mark(e))) {
    wasHidden.set(e?.id, mark(e));
    refreshBadge(e?.tabId);
  } else if (signal?.type === "entryRemoved") {
    wasHidden.delete(signal.data?.downloadId);
    refreshBadge(signal.data?.tabId);
  }
}
const wasHidden = new Map<number, string>();
const lastState = new Map<number, DownloadStates>();

/** Host in the same context, for Firefox, where the engine runs in this page. */
const localHost: EngineHost = {
  emit: onEngineSignal,
  saveBlob, setReferer, getSettings, saveActive, loadActive,
  addHistory: addToHistory
};

// ---- toolbar button, context menu, keyboard shortcuts --------------------------------------------------------------

const action = () => (browser as any).action ?? (browser as any).browserAction;
const MENU_THIS = "streamdl-this", MENU_ALL = "streamdl-all", MENU_LIST = "streamdl-list";
let prefs: Pick<Settings, "toolbarClick" | "contextMenu" | "thumbnails"> = { toolbarClick: "popup", contextMenu: true, thumbnails: true };
let prefsReady: Promise<void> = Promise.resolve();
/** Tabs where a click on the button downloads: the id of the only item. */
const quickItem = new Map<number, number>();
/** Tabs whose popup we changed. */
const touched = new Set<number>();
/** Tabs where "open the list" set the popup again until the list closes. */
const forced = new Set<number>();
/** What contextMenus.create accepted. There is no API to read the menu back. */
let menuState: any[] = [];
let menuChain: Promise<void> = Promise.resolve();

function popupPath(): string {
  const m: any = browser.runtime.getManifest();
  return (m.action ?? m.browser_action)?.default_popup ?? "popup.html";
}

/** An item that can start with the default choices. */
const ready = (e: any) => e?.state === DownloadStates.IDLE && e.startable && !e.protected;

/** The items of a tab that the popup shows (not hidden), oldest first. */
async function tabItems(tabId: number): Promise<any[]> {
  try {
    if (blocked((await browser.tabs.get(tabId)).url))
      return [];
  } catch {
    return [];
  }
  return (await annotatedList()).filter(i => i.tabId === tabId && !i.hidden).sort((a, b) => a.id - b.id);
}

/** Without a popup, a click on the button sends onClicked. Thus only a tab with one ready item loses its popup. */
async function setQuick(tabId: number, items: any[]) {
  const id: number | undefined = prefs.toolbarClick === "quick" && items.length === 1 && ready(items[0]) ? items[0].id : undefined;
  if (id === undefined)
    quickItem.delete(tabId);
  else
    quickItem.set(tabId, id);
  if ((id === undefined && !touched.has(tabId)) || forced.has(tabId))
    return;
  if (id === undefined)
    touched.delete(tabId);
  else
    touched.add(tabId);
  await action().setPopup({ tabId, popup: id === undefined ? popupPath() : "" });
}

function loadPrefs(): Promise<void> {
  return prefsReady = loadSettings().then(s => { prefs = { toolbarClick: s.toolbarClick, contextMenu: s.contextMenu, thumbnails: s.thumbnails }; })
    .catch(e => Log(LogType.ERROR, "#SW", "could not read the settings: " + errStr(e)));
}

async function refreshAllTabs() {
  for (const tab of await browser.tabs.query({}))
    if (tab.id !== undefined)
      refreshBadge(tab.id);
}

/** Makes the menu again. Menus stay when a service worker stops, thus removeAll first. */
function setupMenus(): Promise<void> {
  return menuChain = menuChain.then(async () => {
    // Firefox for Android has no context menu.
    const menus = api("contextMenus");
    menuState = [];
    if (!menus)
      return;
    await menus.removeAll();
    if (!prefs.contextMenu)
      return;
    const page = ["page", "frame", "video", "audio", "link"];
    const items = [
      { id: MENU_THIS, title: t("menuDownloadThis"), contexts: ["video", "audio", "link"] },
      { id: MENU_ALL, title: t("menuDownloadAll"), contexts: page },
      // Also on the button: with quick download, a click does not always open the list.
      { id: MENU_LIST, title: t("menuOpenList"), contexts: [...page, import.meta.env.MANIFEST_VERSION === 3 ? "action" : "browser_action"] }
    ];
    for (const it of items)
      await new Promise<void>(resolve => menus.create(it, () => {
        const err = (globalThis as any).chrome?.runtime?.lastError ?? browser.runtime.lastError;
        if (err)
          Log(LogType.ERROR, "#SW", "contextMenus.create " + it.id + ": " + (err.message ?? err));
        else
          menuState.push(it);
        resolve();
      }));
  }).catch(e => Log(LogType.ERROR, "#SW", "context menu failed: " + errStr(e)));
}

/** Test builds: the list of removed APIs changed. The real menu goes, then the menu is made again. */
async function testSwitched() {
  if (__STREAMDL_TEST__) {
    await (browser as any).contextMenus?.removeAll();
    await setupMenus();
  }
}

/** Opens the list of a tab. Call it before any await: Firefox opens a popup only during a user action. */
function openList(tabId: number): Promise<string> {
  if (tabId >= 0 && touched.has(tabId)) {
    forced.add(tabId);
    void action().setPopup({ tabId, popup: popupPath() });
  }
  let opening: Promise<unknown>;
  try {
    opening = Promise.resolve(action().openPopup());
  } catch (e) {
    opening = Promise.reject(e);
  }
  return opening.then(() => "popup", () => {
    // No user action or no focused window: the list in a small window. Firefox for Android has no windows: a tab.
    const url = browser.runtime.getURL("/popup.html" as any) + (tabId >= 0 ? "?tab=" + tabId : "");
    if (!has("windows"))
      return Promise.resolve(browser.tabs.create({ url })).then(() => "tab");
    return api("windows").create({ url, type: "popup", width: 480, height: 640 }).then(() => "window");
  });
}

/** Starts an item with its default choices. A playlist that still loads gets time to finish. */
async function startItem(id: number): Promise<string> {
  let e = await engineCall({ op: "get", id });
  if (e?.state === DownloadStates.FETCHING)
    e = await engineCall({ op: "waitFor", id, state: "IDLE", timeoutMs: 20000 }).catch(() => e);
  if (!e || !e.startable || e.protected)
    return "refused";
  await engineCall({ op: "start", id });
  return "started " + id;
}

async function downloadAll(tabId: number): Promise<string> {
  const items = (await tabItems(tabId)).filter(ready);
  for (const e of items)
    await engineCall({ op: "start", id: e.id });
  return "started " + items.map(e => e.id).join(",");
}

async function downloadFirst(tabId: number): Promise<string> {
  const e = (await tabItems(tabId)).find(ready);
  return e ? startItem(e.id) : "none";
}

/** The item of the element or link. An unknown URL goes the way of "Download from URL". */
async function downloadThis(tabId: number, info: any): Promise<string> {
  await rulesReady;
  const url = validWebUrl(String(info.srcUrl || info.linkUrl || ""));
  // A MediaSource player has a blob: URL. Its stream is an item of the tab.
  if (!url)
    return downloadFirst(tabId);
  const found = await engineCall({ op: "find", tabId, url });
  if (found !== null)
    return startItem(found);
  const page = [info.frameUrl, info.pageUrl].map(u => u && validWebUrl(String(u))).find(Boolean) ?? "";
  const r = await addUrls([url], page);
  const added = r.added.length ? await engineCall({ op: "find", tabId: -1, url }) : null;
  return added !== null ? startItem(added) : "not media";
}

async function currentTab(tab: any): Promise<number> {
  return tab?.id ?? (await browser.tabs.query({ active: true, currentWindow: true }))[0]?.id ?? -1;
}

function onActionClick(tab: any): Promise<string> {
  const tabId = tab?.id ?? -1;
  // Firefox MV2 keeps the background page, thus its map is correct. A new service worker or event page must ask the engine.
  if (!quickItem.has(tabId) && !import.meta.env.CHROME && !EVENT_PAGE)
    return openList(tabId);
  return (async () => {
    await prefsReady;
    const items = await tabItems(tabId);
    const one = prefs.toolbarClick === "quick" && items.length === 1 && ready(items[0]) ? items[0] : undefined;
    const r = one ? await startItem(one.id) : await openList(tabId);
    refreshBadge(tabId);
    return r;
  })().catch(e => { Log(LogType.ERROR, "#SW", "toolbar button failed: " + errStr(e)); return "failed"; });
}

function onMenu(info: any, tab: any): Promise<string> {
  const tabId = tab?.id ?? -1;
  const run = info.menuItemId === MENU_LIST ? openList(tabId)
    : info.menuItemId === MENU_ALL ? downloadAll(tabId)
    : info.menuItemId === MENU_THIS ? downloadThis(tabId, info) : Promise.resolve("none");
  return run.catch(e => { Log(LogType.ERROR, "#SW", "context menu " + info.menuItemId + " failed: " + errStr(e)); return "failed"; });
}

function onCommand(name: string, tab?: any): Promise<string> {
  const run = name === "open-list" ? openList(tab?.id ?? -1)
    : currentTab(tab).then(tabId => name === "download-first" ? downloadFirst(tabId) : name === "download-all" ? downloadAll(tabId) : "none");
  return run.catch(e => { Log(LogType.ERROR, "#SW", "command " + name + " failed: " + errStr(e)); return "failed"; });
}

// ---- page-side detection (content script) -------------------------------------------------------------------------

const AUDIO_EXT = /\.(mp3|m4a|aac|oga|ogg|opus|flac|wav|weba)$/i;
const VIDEO_EXT = /\.(mp4|m4v|webm|mkv|mov|ogv)$/i;
const SEGMENT_EXT = /\.(ts|m4s|cmf[va]|m4f)$/i;

/** Type of a media element URL from the page. */
function typeOfElementUrl(url: string, tag: string): FileTypes | null {
  let path: string;
  try { path = new URL(url).pathname; } catch { return null; }
  if (/\.m3u8$/i.test(path)) return FileTypes.VIDEO_M3U8_REMOTE;
  if (/\.mpd$/i.test(path)) return FileTypes.VIDEO_DASH_XML;
  if (SEGMENT_EXT.test(path)) return null;
  if (AUDIO_EXT.test(path)) return FileTypes.AUDIO_FILE;
  if (VIDEO_EXT.test(path)) return FileTypes.VIDEO_FILE;
  return tag === "audio" ? FileTypes.AUDIO_FILE : FileTypes.VIDEO_FILE;   // unknown extension: use the element type
}

/**
 * The title for file names: the site rule, the best title of the content script (JSON-LD, meta, og:title, tab title,
 * without the site name), else the tab title if it names a video. Never only the site name ("YouTube").
 */
function pageTitleOf(info: TabInfo | undefined, pageUrl: string | undefined, tabTitle?: string): string {
  let host = "";
  try { host = new URL(pageUrl ?? "").hostname; } catch { }
  return info?.ruleTitle || info?.ogTitle || usableTitle(tabTitle ?? info?.title, host, info?.siteName);
}

let domSeq = 0;
function onContent(m: any, sender: any) {
  const tabId: number = sender?.tab?.id ?? -1;
  if (tabId < 0 || blocked(sender.tab.url))
    return;
  const top = sender.frameId === 0;
  // Players request their playlist before the content script runs. The page language then comes late.
  // In the forward chain: after the items that are on their way to the engine.
  if (top && m.lang && Tabs.get(tabId)?.lang !== m.lang)
    forwardChain = forwardChain.then(() => engineCall({ op: "langs", tabId, langs: [m.lang, uiLanguage()] }))
      .catch(e => Log(LogType.ERROR, "#SW", "langs failed: " + errStr(e)));
  // The page rule comes with the first report of the page. A player may request its playlist before that.
  if (top && m.rule && Tabs.get(tabId)?.rule !== m.rule) {
    const captions = captionsFor(ruleFor(sender.tab.url, undefined, m.rule), sender.tab.url);
    if (captions)
      forwardChain = forwardChain.then(() => engineCall({ op: "captions", tabId, captions }))
        .catch(e => Log(LogType.ERROR, "#SW", "captions failed: " + errStr(e)));
  }
  if (top && (m.title !== undefined || m.ogTitle !== undefined)) {
    const prev = Tabs.get(tabId);
    const before = pageTitleOf(prev, sender.tab.url);
    Tabs.set(tabId, { siteName: m.siteName || undefined, title: m.title || undefined, ogTitle: m.ogTitle || undefined, ruleTitle: m.ruleTitle || undefined, rule: m.rule || undefined, lang: m.lang || undefined, at: Date.now() });
    touchSession();
    // The page sets its title late, or a single-page app changes it: the items that wait get the new name.
    const title = pageTitleOf(Tabs.get(tabId), sender.tab.url);
    // The first report also counts: an item that waited for it was named from the tab title, which can be the site name.
    if (title !== before || !prev)
      forwardChain = forwardChain.then(() => engineCall({ op: "retitle", tabId, title })).catch(e => Log(LogType.ERROR, "#SW", "retitle failed: " + errStr(e)));
  }
  // Also in the forward chain: a page change that waits there must not clear these marks of the new page.
  if (m.mse)
    forwardChain = forwardChain.then(() => engineCall({ op: "mse", tabId })).catch(e => Log(LogType.ERROR, "#SW", "mse failed: " + errStr(e)));
  if (m.drm)
    forwardChain = forwardChain.then(() => engineCall({ op: "drm", tabId })).catch(e => Log(LogType.ERROR, "#SW", "drm failed: " + errStr(e)));
  for (const it of (m.media ?? []) as { url: string, tag: string, group?: string, label?: string }[]) {
    if (!/^https?:/i.test(it.url))
      continue;
    const fileType = typeOfElementUrl(it.url, it.tag);
    if (fileType === null)
      continue;
    const req: iReq = { id: "#DOM" + (++domSeq), source: it.url, referer: sender.url, tabId, fileType, via: "dom", group: it.group, label: it.label };
    Log(LogType.TRACE, req.id, "DOM(" + it.tag + (top ? "" : ", frame " + sender.frameId) + "): " + it.url);
    enqueue(req);
  }
}

/** Longest thumbnail data URL (about 15 KB of JPEG). The content script makes them smaller. */
const THUMB_MAX = 20 * 1024;

/** A thumbnail from a page (content script). Only a small JPEG data URL passes. */
function onThumb(m: any, sender: any) {
  const tabId: number = sender?.tab?.id ?? -1;
  const data = String(m.data ?? "");
  if (tabId < 0 || blocked(sender.tab.url) || !prefs.thumbnails || data.length > THUMB_MAX || !/^data:image\/jpeg;base64,[A-Za-z0-9+/]+=*$/.test(data))
    return;
  const urls = (Array.isArray(m.urls) ? m.urls : []).map(String).filter((u: string) => /^https?:/i.test(u)).slice(0, 20);
  const kind = ["poster", "frame", "page"].includes(m.kind) ? m.kind : "frame";
  // After the items that are on their way to the engine.
  forwardChain = forwardChain.then(() => engineCall({ op: "thumb", tabId, urls, data, kind }))
    .catch(e => Log(LogType.ERROR, "#SW", "thumb failed: " + errStr(e)));
}

/** Total size of a response: the Content-Range total for partial responses, else Content-Length. */
function responseSize(details: any): number | undefined {
  const h = (n: string) => details.responseHeaders?.find((x: any) => x.name.toLowerCase() === n)?.value;
  const range = h("content-range")?.match(/\/(\d+)\s*$/);
  if (range)
    return Number(range[1]);
  const len = h("content-length");
  if (details.statusCode === 200 && len !== undefined && /^\d+$/.test(len.trim()))
    return Number(len);
  return undefined;
}

// ---- detection ------------------------------------------------------------------------------------------------

/**
 * A new page in the tab starts with an empty list. `since`: start time of its main_frame request.
 * Firefox can send that event after tabs.onUpdated and after the new page reported its media.
 * Thus remove only what came before the start.
 */
function pageStarted(tabId: number, since: number) {
  Log(LogType.TRACE, "#SW", "new page in tab " + tabId + " since " + since);
  if ((Tabs.get(tabId)?.at ?? 0) < since) {
    Tabs.delete(tabId);
    touchSession();
  }
  forwardChain = forwardChain.then(() => engineCall({ op: "clearTab", tabId, before: since }))
    .catch(e => Log(LogType.ERROR, "#SW", "clearTab failed: " + errStr(e)));
}

async function forward(req: DetectedReq) {
  await engineCall({ op: "detected", req });
}
let forwardChain: Promise<unknown> = Promise.resolve();

/** The browser language, the second choice for the audio track. */
function uiLanguage(): string {
  try { return browser.i18n.getUILanguage(); } catch { return navigator.language ?? ""; }
}

/** Referer for our requests by the site rule: the page URL, its origin, or none. */
function ruleReferer(rule: SiteRule | undefined, referer: string | undefined): string | undefined {
  if (!referer || !rule?.referer || rule.referer === "page")
    return referer;
  if (rule.referer === "none")
    return undefined;
  try { return new URL(referer).origin + "/"; } catch { return referer; }
}

function enqueue(req: iReq) {
  forwardChain = forwardChain.then(async () => {
    let tabTitle: string | undefined;
    let referer = req.referer;
    let pageUrl = req.via === "paste" ? req.source : undefined;
    const info = req.tabId >= 0 ? Tabs.get(req.tabId) : undefined;
    if (req.tabId >= 0) {
      try {
        const tab = await browser.tabs.get(req.tabId);
        // og:title is usually the video name. The tab title often also has the site name.
        tabTitle = req.title || pageTitleOf(info, tab.url, tab.title) || undefined;
        referer ||= tab.url;   // no Referer: use the page URL
        pageUrl = tab.url;
      } catch { }
      // Before the engine gets it: a blocked site causes no request of ours.
      await rulesReady;
      if (blocked(mainNav.get(req.tabId) ?? pageUrl)) {
        Log(LogType.TRACE, req.id, "SKIP (detection is off on this site) " + req.source);
        return;
      }
    }
    const rule = ruleFor(pageUrl, undefined, info?.rule);
    if (rule && matchesAny(rule.ignore, req.source)) {
      Log(LogType.TRACE, req.id, `SKIP (site rule ${rule.id}: ignored URL) ${req.source}`);
      return;
    }
    const isFile = req.fileType === FileTypes.VIDEO_FILE || req.fileType === FileTypes.AUDIO_FILE;
    const ruleGroup = isFile ? groupKey(rule, req.source) : undefined;
    const group = ruleGroup ?? (isFile && req.group ? "el:" + req.group : undefined);
    // A media file of a background tab (list page that builds its video in script) belongs to the tab of the list page.
    const hidden = HiddenTabs.get(req.tabId);
    if (hidden) {
      hidden.found.add(req.source);
      hidden.seen();
    }
    await forward({
      id: req.id, source: req.source, referer: ruleReferer(rule, referer), tabId: hidden ? hidden.listTab : req.tabId, tabTitle, fileType: req.fileType!, via: hidden ? "listing" : req.via, size: req.size,
      aliases: req.original && req.original !== req.source ? [req.original] : undefined,
      groupKey: group, label: group ? (ruleGroup ? qualityLabel(rule, req.source) : req.label || qualityLabel(undefined, req.source)) : undefined,
      langs: [info?.lang ?? "", uiLanguage()].filter(Boolean),
      captions: captionsFor(rule, pageUrl)
    });
  }).catch(e => Log(LogType.ERROR, req.id, "forwarding to the engine failed: " + errStr(e)));
  return forwardChain;
}

// ---- download from URL (popup) ----------------------------------------------------------------------------------

const PASTE_EXT = /\.(m3u8|mpd|mp4|m4v|webm|mkv|mov|ogv|mp3|m4a|aac|oga|ogg|opus|flac|wav|weba)$/i;

/** Loader type of a pasted URL: by its extension, else by the Content-Type of the server. */
async function typeOfPasted(url: string): Promise<FileTypes | null> {
  if (PASTE_EXT.test(new URL(url).pathname))
    return typeOfElementUrl(url, "a");
  try {
    // A radio server may keep the response open, so the GET stops after its headers.
    const ctl = new AbortController();
    try {
      let res = await fetch(url, { method: "HEAD", credentials: "include", signal: ctl.signal });
      if (!res.ok)
        res = await fetch(url, { headers: { Range: "bytes=0-0" }, credentials: "include", signal: ctl.signal });
      if (!res.ok)
        return null;
      const type = res.headers.get("Content-Type")?.toLowerCase() ?? "";
      const found = detectFiletype(type, { id: "#PASTE", source: url, referer: undefined, tabId: -1, fileType: null });
      return found === FileTypes.AUDIO_FILE && isEndlessAudio(n => res.headers.get(n), res.status) ? FileTypes.AUDIO_LIVE : found;
    } finally {
      ctl.abort();
    }
  } catch (e) {
    Log(LogType.WARN, "#PASTE", "could not read " + url + ": " + errStr(e));
    return null;
  }
}

/** Only http and https. Everything else (file:, data:, javascript:, chrome:) is refused. */
function validWebUrl(text: string): string | null {
  try {
    const u = new URL(text.trim());
    return u.protocol === "http:" || u.protocol === "https:" ? u.href : null;
  } catch {
    return null;
  }
}

let pasteSeq = 0;
/** Adds pasted URLs as items without a tab. Also returns the refused lines and the URLs that are not media. */
async function addUrls(lines: string[], refererText: string): Promise<{ added: string[], refused: string[], unknown: string[] }> {
  const out = { added: [] as string[], refused: [] as string[], unknown: [] as string[] };
  const referer = refererText.trim() ? validWebUrl(refererText) : undefined;
  if (referer === null) {
    out.refused.push(refererText.trim());
    return out;
  }
  for (const line of lines.map(l => l.trim()).filter(Boolean).slice(0, 100)) {
    const url = validWebUrl(line);
    if (!url) {
      out.refused.push(line);
      continue;
    }
    const fileType = await typeOfPasted(url);
    if (fileType === null) {
      out.unknown.push(url);
      continue;
    }
    const req: iReq = { id: "#PASTE" + (++pasteSeq), source: url, referer, tabId: -1, fileType, via: "paste" };
    Log(LogType.TRACE, req.id, "PASTED: " + url + (referer ? " (Referer " + referer + ")" : ""));
    await enqueue(req);
    out.added.push(url);
  }
  return out;
}

// ---- list pages (popup: "Videos on this page") -----------------------------------------------------------------------
// The content script gives the links that look like video pages, when the popup asks. Nothing is fetched until the user
// clicks "Find video" or "Find all". Then the background fetches the page of the link (2 at a time, same site, with the
// cookies of the browser), looks for media in its text, and adds what it finds as items of the list page's tab.

interface ListEntry { url: string, title: string, status: "idle" | "resolving" | "found" | "none" | "error", count?: number, error?: string }
interface Listing {
  tabId: number, pageUrl: string, entries: ListEntry[], queue: ListEntry[], running: number,
  /** "Find and download all": the ids that were listed at the click, and how many downloads the end of the run started. */
  download?: { before: Set<number> }, started?: number
}
const Listings = new Map<number, Listing>();
const LISTING_CONCURRENCY = 2;
const LISTING_TIMEOUT_MS = 20_000;
/** Most bytes of a video page that we read. */
const LISTING_PAGE_MAX = 2 * 1024 * 1024;
let listSeq = 0;

function listingData(l: Listing | undefined, tabId: number) {
  return { tabId, pageUrl: l?.pageUrl ?? "", entries: l ? l.entries.map(e => ({ ...e })) : [], started: l?.started };
}

function listingSend(tabId: number) {
  const data = listingData(Listings.get(tabId), tabId);
  for (const p of ports)
    try { p.postMessage({ type: "listing", data }); } catch { ports.delete(p); }
}

/** Asks the page for its candidate links. The statuses of links that stay are kept. */
async function listingRefresh(tabId: number) {
  let url = "", links: LinkCandidate[] = [];
  try {
    const tab = await browser.tabs.get(tabId);
    await rulesReady;
    if (tab.url && /^https?:/i.test(tab.url) && !blocked(tab.url)) {
      const r: any = await browser.tabs.sendMessage(tabId, { type: "streamdl-links" }, { frameId: 0 });
      url = String(r?.url ?? tab.url);
      links = (Array.isArray(r?.links) ? r.links : []).slice(0, MAX_LISTING)
        .filter((x: any) => typeof x?.url === "string" && /^https?:/i.test(x.url) && sameSite(x.url, url, ruleFor(url)))
        .map((x: any) => ({ url: String(x.url), title: String(x.title ?? "").slice(0, 200) }));
    }
  } catch {
    // No content script (a page of the browser, or not loaded yet): no list.
  }
  const old = Listings.get(tabId);
  const keep = old && old.pageUrl === url ? old : undefined;
  const entries: ListEntry[] = links.map(l => keep?.entries.find(e => e.url === l.url) ?? { url: l.url, title: l.title, status: "idle" });
  // Entries that work or that the user used stay in the list, also when the page no longer shows the link.
  for (const e of keep?.entries ?? [])
    if (!entries.includes(e) && e.status !== "idle")
      entries.push(e);
  Listings.set(tabId, { tabId, pageUrl: url, entries, queue: keep?.queue ?? [], running: keep?.running ?? 0, download: keep?.download, started: keep?.started });
  listingSend(tabId);
}

/** Reads at most LISTING_PAGE_MAX bytes of the body as text. */
async function readText(res: Response): Promise<string> {
  if (!res.body)
    return (await res.text()).slice(0, LISTING_PAGE_MAX);
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let text = "", size = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done)
      break;
    size += value.byteLength;
    text += decoder.decode(value, { stream: true });
    if (size >= LISTING_PAGE_MAX) {
      await reader.cancel().catch(() => { });
      break;
    }
  }
  return text;
}

async function listingResolve(l: Listing, e: ListEntry) {
  const id = "#LIST" + (++listSeq);
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), LISTING_TIMEOUT_MS);
  try {
    Log(LogType.TRACE, id, "LISTING page: " + e.url);
    const res = await safeFetch(e.url, l.pageUrl, { signal: ctl.signal });
    const type = res.headers.get("Content-Type")?.toLowerCase() ?? "";
    // The page may redirect to another site: the media then is not ours to read.
    if (!sameSite(res.url || e.url, l.pageUrl, ruleFor(l.pageUrl)))
      throw new Error("the page moved to another site");
    const page = /html|xml|json|text\//.test(type) || !type ? parseVideoPage(await readText(res), res.url || e.url, ruleFor(l.pageUrl)) : { title: "", media: [] };
    let count = 0;
    for (const m of page.media) {
      const fileType = typeOfElementUrl(m.url, m.tag);
      if (fileType === null)
        continue;
      count++;
      await enqueue({ id: id + "." + count, source: m.url, referer: res.url || e.url, tabId: l.tabId, fileType, via: "listing", title: page.title || e.title });
    }
    // Nothing in the text: the page may build its video in script. A background tab runs it (only after the click).
    if (!count && (await loadSettings()).listingTab && !blocked(e.url))
      count = await hiddenResolve(l, e, id);
    e.count = count;
    e.status = count ? "found" : "none";
    Log(LogType.TRACE, id, "LISTING result: " + count + " media in " + e.url);
  } catch (err) {
    e.status = "error";
    e.error = ctl.signal.aborted ? "timeout" : errorText(err);
    Log(LogType.WARN, id, "LISTING failed: " + e.url + ": " + e.error);
  } finally {
    clearTimeout(timer);
  }
}

// ---- list pages: a page that builds its video in script ----------------------------------------------------------------
// The page of a link opens in a background tab (tabs.create with active false: no permission needed). The normal detection
// (webRequest and the content script) reports its media. enqueue() gives them to the tab of the list page, as items
// of "via listing". The tab closes a short time after the first media, or after HIDDEN_TIMEOUT_MS. One tab at a time.
// The user's tab and its list stay as they are. Without tabs.create (a failure) the caller reports "nothing found".

const HIDDEN_TIMEOUT_MS = 15_000;
/** Time after the first media for more media and for the page title. */
const HIDDEN_GRACE_MS = 1_500;
/** Time after the load of a page that shows no media: scripts of players start late. Then the tab closes. */
const HIDDEN_SETTLE_MS = 4_000;
interface HiddenJob { listTab: number, found: Set<string>, seen: () => void, loaded: () => void }
/** Background tab id -> the job that it belongs to. */
const HiddenTabs = new Map<number, HiddenJob>();
let hiddenChain: Promise<unknown> = Promise.resolve();

function hiddenResolve(l: Listing, e: ListEntry, id: string): Promise<number> {
  const run = async (): Promise<number> => {
    let tabId: number | undefined;
    let timer: ReturnType<typeof setTimeout> | undefined;
    try {
      let done!: () => void;
      const finished = new Promise<void>(res => { done = res; });
      let graceTimer: ReturnType<typeof setTimeout> | undefined, settleTimer: ReturnType<typeof setTimeout> | undefined;
      const job: HiddenJob = {
        listTab: l.tabId, found: new Set(),
        seen: () => { graceTimer ??= setTimeout(done, HIDDEN_GRACE_MS); },
        loaded: () => { settleTimer ??= setTimeout(done, HIDDEN_SETTLE_MS); }
      };
      const tab = await browser.tabs.create({ url: e.url, active: false });
      tabId = tab.id;
      if (tabId === undefined)
        return 0;
      HiddenTabs.set(tabId, job);
      Log(LogType.TRACE, id, "LISTING background tab " + tabId + ": " + e.url);
      timer = setTimeout(done, HIDDEN_TIMEOUT_MS);
      await finished;
      clearTimeout(graceTimer);
      clearTimeout(settleTimer);
      await forwardChain;
      if (job.found.size) {
        // The title of the page is known now: waiting items of this page get it as their name.
        let title = "";
        try {
          const t = await browser.tabs.get(tabId);
          title = pageTitleOf(Tabs.get(tabId), t.url, t.title) || e.title;
        } catch { title = e.title; }
        await engineCall({ op: "retitle", tabId: l.tabId, title, sources: [...job.found] });
      }
      return job.found.size;
    } catch (err) {
      Log(LogType.WARN, id, "LISTING background tab failed: " + errStr(err));
      return 0;
    } finally {
      clearTimeout(timer);
      if (tabId !== undefined) {
        HiddenTabs.delete(tabId);
        browser.tabs.remove(tabId).catch(() => { });
      }
    }
  };
  const p = hiddenChain.then(run, run);
  hiddenChain = p.catch(() => { });
  return p;
}

/** "Find and download all" has read all pages: starts the new items of the tab. The engine queues them (maxDownloads). */
async function listingAutoStart(l: Listing) {
  const job = l.download;
  l.download = undefined;
  if (!job)
    return;
  await forwardChain;
  const items: any[] = await engineCall({ op: "list" });
  let started = 0;
  for (const it of items.sort((a, b) => a.id - b.id))
    if (it.tabId === l.tabId && !job.before.has(it.id) && it.state === DownloadStates.IDLE && it.startable && !it.protected) {
      started++;
      engineCall({ op: "start", id: it.id }).catch(err => Log(LogType.ERROR, "#SW", "start failed: " + errStr(err)));
    }
  l.started = started;
  listingSend(l.tabId);
}

function listingPump(l: Listing) {
  while (l.running < LISTING_CONCURRENCY && l.queue.length) {
    const e = l.queue.shift()!;
    l.running++;
    listingResolve(l, e).finally(() => {
      l.running--;
      listingSend(l.tabId);
      listingPump(l);
      if (!l.running && !l.queue.length && l.download)
        listingAutoStart(l).catch(err => Log(LogType.ERROR, "#SW", "listing start failed: " + errStr(err)));
    });
  }
}

/** The user asked for these URLs (all idle or failed entries when `urls` is empty). Only URLs of the list are fetched. */
async function listingStart(tabId: number, urls: string[], download = false) {
  const l = Listings.get(tabId);
  if (!l)
    return;
  l.started = undefined;
  if (download) {
    // The items that exist now are not started: only what this run finds.
    const items: any[] = await engineCall({ op: "list" });
    l.download = { before: new Set(items.map(i => i.id)) };
  }
  const pick = urls.length ? l.entries.filter(e => urls.includes(e.url)) : l.entries;
  for (const e of pick) {
    if (e.status === "resolving" || (e.status === "found" && urls.length === 0) || (e.status === "none" && urls.length === 0))
      continue;
    e.status = "resolving";
    delete e.error;
    l.queue.push(e);
  }
  listingSend(tabId);
  if (download && !l.queue.length && !l.running) {
    // Nothing to read (all entries done before): start what the tab has not started.
    listingAutoStart(l).catch(err => Log(LogType.ERROR, "#SW", "listing start failed: " + errStr(err)));
    return;
  }
  listingPump(l);
}

// ---- single-page apps -------------------------------------------------------------------------------------------

/** Asks the content script of the top frame: does a media element of the old URL still play the same source? */
/** Asks the top frame if the media of the old URL still plays, and which old sources stopped. */
async function sameMedia(tabId: number): Promise<{ same: boolean, gone: string[] }> {
  try {
    const r: any = await browser.tabs.sendMessage(tabId, { type: "streamdl-same-media" }, { frameId: 0 });
    return { same: r?.same === true, gone: Array.isArray(r?.gone) ? r.gone.map(String) : [] };
  } catch {
    return { same: false, gone: [] };   // no content script (yet): a new page
  }
}

// ---- event page (Firefox MV3): state across wake-ups --------------------------------------------------------------------

let rawEngineCall: (cmd: any) => Promise<any>;
let restored: Promise<void> = Promise.resolve();
/** Facts about the start of this page, for the test API. */
const boot = { wake: false, marker: undefined as number | undefined, items: 0, resumed: 0, count: 0, at: Date.now() };
/** Engine commands that change what exportTabs returns. */
const MUTATING = new Set(["detected", "clearTab", "mse", "drm", "thumb", "retitle", "captions", "langs", "select", "output", "rename", "remove", "cancel", "start", "redownload", "clearThumbs"]);

/**
 * A new event page: the page state (titles, URLs, engine items) comes back from storage.session.
 * Without the marker of an earlier page, the browser just started: no state, and interrupted downloads wait for Resume.
 * With the marker, the page was stopped while the browser ran: running downloads continue from their kept data.
 */
async function restoreSession() {
  const b = await bootState();
  boot.wake = b.wake;
  boot.marker = b.marker;
  if (__STREAMDL_TEST__) {
    boot.count = (Number((await browser.storage.local.get("__streamdlBoots")).__streamdlBoots) || 0) + 1;
    await browser.storage.local.set({ __streamdlBoots: boot.count });
  }
  Log(LogType.TRACE, "#SW", "event page started, " + (b.wake ? "wake-up" : "first start of this browser session"));
  const live = (await browser.tabs.query({})).map(t => t.id!).filter(id => id !== undefined);
  if (b.wake && b.state) {
    const keep = (id: number) => live.includes(id);
    for (const [id, info] of b.state.tabs ?? []) if (keep(id)) Tabs.set(id, info);
    for (const [id, u] of b.state.mainNav ?? []) if (keep(id)) mainNav.set(id, u);
    for (const [id, u] of b.state.pageUrl ?? []) if (keep(id)) pageUrl.set(id, u);
    if (b.state.engine)
      boot.items = await rawEngineCall({ op: "importTabs", state: b.state.engine, tabs: live })
        .catch(e => { Log(LogType.ERROR, "#SW", "restoring the items failed: " + errStr(e)); return 0; });
  }
  // The toolbar button of a tab with a quick download has no popup. This page knows nothing of that yet.
  for (const id of live) {
    try { if ((await action().getPopup({ tabId: id })) === "") touched.add(id); } catch { }
    refreshBadge(id);
  }
  // No await: a download needs time to start, and the popup must not wait for it.
  void rawEngineCall({ op: "autoResume", run: b.wake })
    .then(n => { boot.resumed = n; })
    .catch(e => Log(LogType.ERROR, "#SW", "resume at wake-up failed: " + errStr(e)))
    .finally(() => keepaliveNow());
}

let sessionTimer: ReturnType<typeof setTimeout> | undefined;
/** The page state changed. One write for a group of changes. */
function touchSession() {
  if (EVENT_PAGE)
    sessionTimer ??= setTimeout(() => void flushSession(), 400);
}

async function flushSession() {
  clearTimeout(sessionTimer);
  sessionTimer = undefined;
  try {
    await restored;
    const engine = await rawEngineCall({ op: "exportTabs" });
    await writeState({ tabs: [...Tabs], mainNav: [...mainNav], pageUrl: [...pageUrl], engine });
  } catch (e) {
    Log(LogType.WARN, "#SW", "could not store the page state: " + errStr(e));
  }
}

export default defineBackground(() => {
  // Log errors that the worker would otherwise lose.
  (self as any).addEventListener("error", (e: any) => Log(LogType.ERROR, "#SW", "uncaught: " + e.message + " @" + e.filename + ":" + e.lineno));
  (self as any).addEventListener("unhandledrejection", (e: any) => Log(LogType.ERROR, "#SW", "unhandled rejection: " + errStr(e.reason)));
  Log(LogType.TRACE, "#SW", "background started");
  void reloadRules();
  // Test builds can remove APIs here, before the menus are made (tests simulate Firefox for Android).
  void loadCaps(() => void testSwitched()).then(loadPrefs).then(setupMenus);
  // Listeners at the top level: a service worker that an event wakes must have them at once.
  action().onClicked.addListener((tab: any) => void onActionClick(tab));
  api("contextMenus")?.onClicked.addListener((info: any, tab: any) => void onMenu(info, tab));
  api("commands")?.onCommand.addListener((name: string, tab?: any) => void onCommand(name, tab));

  if (import.meta.env.CHROME) {
    engineCall = async (cmd: any) => {
      await ensureOffscreen();
      const r = await chrome.runtime.sendMessage({ target: "engine", cmd });
      if (!r?.ok)
        throw new Error(r?.error ?? "no answer from the engine");
      return r.result;
    };
  } else {
    const ready = import("../engine/Engine").then(m => new m.Engine(localHost));
    rawEngineCall = async (cmd: any) => (await ready).handle(cmd);
    engineCall = rawEngineCall;
    if (EVENT_PAGE) {
      // Commands wait until the state of the earlier page is back.
      restored = restoreSession();
      engineCall = async (cmd: any) => {
        await restored;
        const r = await rawEngineCall(cmd);
        if (MUTATING.has(cmd.op))
          touchSession();
        return r;
      };
      void restored.then(() => startKeepalive(() => rawEngineCall({ op: "busy" })))
        .catch(e => Log(LogType.ERROR, "#SW", "keepalive failed: " + errStr(e)));
      clearOnStartup();
      listenAlarm();
      // No onSuspend handler: an API call in it would cancel the stop (Firefox). The state is stored 0.4 s after each change.
    }
  }

  browser.runtime.onMessage.addListener((signal: any, _sender: any, sendResponse: (r?: any) => void) => {
    // Content script: an inline playlist in the page.
    if (signal.type == "content-m3u8") {
      const req: iReq = { id: "#M3U8" + Date.now(), fileType: FileTypes.VIDEO_M3U8_INLINE, referer: _sender?.url ?? "", tabId: _sender?.tab?.id ?? -1, source: signal.data, via: "inline" };
      Log(LogType.SUCCESS, req.id, "LISTING (inline)");
      enqueue(req);
      return;
    }
    // Content script: media elements, MediaSource or EME use, page title.
    if (signal.type == "content-media") {
      onContent(signal, _sender);
      return;
    }
    if (signal.type == "content-thumb") {
      onThumb(signal, _sender);
      return;
    }
    // Options page: delete the kept data of interrupted downloads. Only pages of this extension send it.
    if (signal.type == "clearKept" && _sender?.id === browser.runtime.id && String(_sender?.url ?? "").startsWith(location.origin)) {
      engineCall({ op: "clearKept" }).then(n => sendResponse({ ok: true, result: n }), e => sendResponse({ ok: false, error: errStr(e) }));
      return true;
    }
    // From the offscreen engine.
    if (signal.target !== "sw")
      return;
    if (signal.signal) {
      onEngineSignal(signal.signal);
      return;
    }
    const run = signal.host === "saveBlob" ? saveBlob(signal.url, signal.filename)
      : signal.host === "setReferer" ? setReferer(signal.urls, signal.referer)
      : signal.host === "getSettings" ? getSettings()
      : signal.host === "saveActive" ? saveActive(signal.list)
      : signal.host === "loadActive" ? loadActive()
      : signal.host === "addHistory" ? addToHistory(signal.entry)
      : Promise.reject(new Error("unknown host call"));
    run.then(result => sendResponse({ ok: true, result }), e => { Log(LogType.ERROR, "#SW", "host call failed: " + errStr(e)); sendResponse({ ok: false, error: errStr(e) }); });
    return true;
  });

  // Popup: a port. Its commands go to the engine.
  browser.runtime.onConnect.addListener(port => {
    if (port.name.startsWith("save:"))
      return onSavePort(port);
    ports.add(port);
    // Previews of this popup. They stop when it closes, so that no request stays.
    const portId = ++portSeq;
    const previewing = new Set<string>();
    // Send the full list to this popup. Later changes come as signals.
    annotatedList().then(entries => { try { port.postMessage({ type: "list", data: entries }); } catch { } })
      .catch(e => Log(LogType.ERROR, "#SW", "list failed: " + errStr(e)));

    port.onMessage.addListener(signal => {
      const id = signal.data?.downloadId;
      let cmd: any;
      switch (signal.type) {
        case "start": case "pause": case "stop": case "remove": case "cancel":
          cmd = { op: signal.type, id }; break;
        case "rename":
          cmd = { op: "rename", id, fileName: signal.data.fileName }; break;
        case "qualitySelect":
          cmd = {
            op: "select", id, video: signal.data.videoTrack, audio: signal.data.audioTrack, subtitle: signal.data.subtitle,
            format: signal.data.format, audioOnly: signal.data.audioOnly, separate: signal.data.separate
          }; break;
        case "addUrls":
          addUrls(Array.isArray(signal.data?.urls) ? signal.data.urls.map(String) : [], String(signal.data?.referer ?? ""))
            .then(r => { try { port.postMessage({ type: "urlsAdded", data: r }); } catch { } })
            .catch(e => Log(LogType.ERROR, "#SW", "addUrls failed: " + errStr(e)));
          return;
        case "listingGet":
          listingRefresh(Number(signal.data?.tabId)).catch(e => Log(LogType.ERROR, "#SW", "listing failed: " + errStr(e)));
          return;
        case "listingResolve":
          listingStart(Number(signal.data?.tabId), Array.isArray(signal.data?.urls) ? signal.data.urls.map(String) : [], signal.data?.download === true)
            .catch(e => Log(LogType.ERROR, "#SW", "listing failed: " + errStr(e)));
          return;
        case "historyRemove":
          removeHistory(String(signal.data.id)).catch(e => Log(LogType.ERROR, "#SW", "history remove failed: " + errStr(e)));
          return;
        case "historyClear":
          clearHistory().catch(e => Log(LogType.ERROR, "#SW", "history clear failed: " + errStr(e)));
          return;
        case "historyRedownload":
          loadHistory().then(list => {
            const entry = list.find(h => h.id === String(signal.data.id));
            return entry && engineCall({ op: "redownload", entry });
          }).catch(e => Log(LogType.ERROR, "#SW", "redownload failed: " + errStr(e)));
          return;
        case "preview": {
          const token = portId + ":" + id;
          previewing.add(token);
          engineCall({ op: "preview", id, token })
            .catch(e => ({ ok: false, code: "failed", message: errStr(e).split("\n")[0] }))
            .then(r => { try { port.postMessage({ type: "preview", data: { downloadId: id, ...r } }); } catch { } })
            .finally(() => previewing.delete(token));
          return;
        }
        case "previewStop":
          cmd = { op: "previewStop", token: portId + ":" + id }; break;
        case "sendLogs":
          Promise.all([engineCall({ op: "logs", n: 5000 }).catch(() => []), Promise.resolve(Logs)])
            .then(([e, sw]) => port.postMessage({ type: "logs", data: [...sw, ...e].sort() }));
          return;
        default: return;
      }
      engineCall(cmd).catch(e => Log(LogType.ERROR, "#SW", signal.type + " failed: " + errStr(e)));
    });

    port.onDisconnect.addListener(() => {
      ports.delete(port);
      for (const token of previewing)
        engineCall({ op: "previewStop", token }).catch(e => Log(LogType.ERROR, "#SW", "previewStop failed: " + errStr(e)));
      previewing.clear();
      // The list closed: give the quick download back to the tabs.
      for (const tabId of forced) {
        forced.delete(tabId);
        refreshBadge(tabId);
      }
    });
  });

  // Listen for new streams.
  const filters: Browser.webRequest.RequestFilter = { urls: ["<all_urls>"], types: ["xmlhttprequest", "media", "main_frame"] };

  // Track from onBeforeRequest. Firefox skips onBeforeSendHeaders for responses from the HTTP cache.
  browser.webRequest.onBeforeRequest.addListener((details): undefined => {
    // Our own requests (playlists, segments) are not downloads (Chromium: initiator, Firefox: originUrl).
    const origin = (details as any).initiator ?? (details as any).originUrl ?? "";
    if (details.tabId < 0 && origin.startsWith(location.origin))
      return;
    // A new page in the tab starts with an empty list.
    if (details.type === "main_frame" && details.tabId >= 0)
      { mainNav.set(details.tabId, noHash(details.url)); touchSession(); }   // also after redirects (each hop has a new onBeforeRequest)
    if (details.type === "main_frame" && details.tabId >= 0 && !Requests.has(details.requestId))
      pageStarted(details.tabId, details.timeStamp);
    // After a redirect the request comes again with the same id. Keep its first URL.
    const prev = Requests.get(details.requestId);
    Requests.set(details.requestId, {
      id: details.requestId,
      source: details.url,
      referer: undefined,
      tabId: details.tabId,
      fileType: null,
      via: details.type === "xmlhttprequest" ? "xhr" : details.type,
      original: prev && prev.source !== details.url ? prev.original ?? prev.source : prev?.original
    });
  }, filters);

  browser.webRequest.onBeforeSendHeaders.addListener((details) => {
    const req = Requests.get(details.requestId);
    if (req) {
      req.referer = details.requestHeaders?.find(r => r.name.toLowerCase() === "referer")?.value;
      if (req.source !== details.url)
        req.original ??= req.source;   // the first URL of a redirect chain
      req.source = details.url;   // after a redirect
      Log(LogType.TRACE, details.requestId, "TRACK(" + req.referer + "): " + details.url);
    }
    return { requestHeaders: details.requestHeaders };
  }, filters, import.meta.env.CHROME ? ['requestHeaders', 'extraHeaders'] : ['requestHeaders'])   // Chromium hides Referer without extraHeaders

  const onResponse = (details: any) => {
    try {
      const req = Requests.get(details.requestId);
      // A redirect: the request continues with the next URL.
      if (!req || (details.statusCode >= 300 && details.statusCode < 400))
        return;
      Requests.delete(details.requestId);
      if (req.source !== details.url)
        req.original ??= req.source;
      req.source = details.url;

      const contentType = details.responseHeaders?.find((h: any) => h.name.toLowerCase() === "content-type")?.value;
      let fileType = detectFiletype(contentType?.toLowerCase(), req);
      const len = details.responseHeaders?.find((h: any) => h.name.toLowerCase() === "content-length");
      // Endless audio (a radio stream) is not a file: it is recorded until the user stops it.
      if (fileType === FileTypes.AUDIO_FILE && isEndlessAudio(n => details.responseHeaders?.find((h: any) => h.name.toLowerCase() === n)?.value, details.statusCode))
        fileType = FileTypes.AUDIO_LIVE;

      if (fileType !== null) {
        Log(LogType.TRACE, details.requestId, "SET(" + contentType + "|" + len?.value + (details.fromCache ? "|cache" : "") + "): " + FileTypes[fileType]);
        req.fileType = fileType;
        req.size = responseSize(details);
        if (fileType == FileTypes.ENC1_REF)
          req.source = req.referer!;
        enqueue(req);
      }
    } catch (e) {
      Log(LogType.ERROR, details.requestId, "onHeadersReceived threw: " + errStr(e));
    }
  };
  browser.webRequest.onHeadersReceived.addListener((details) => { onResponse(details); return {}; }, filters, ["responseHeaders"]);
  // Cache hits can show only here. The first event to arrive handles the request.
  browser.webRequest.onResponseStarted.addListener(onResponse, filters, ["responseHeaders"]);
  browser.webRequest.onErrorOccurred.addListener((details) => { Requests.delete(details.requestId); }, filters);

  // "Keep history" switched off: delete the stored history (PRIVACY.md).
  browser.storage.onChanged.addListener((changes: any, area: string) => {
    if (area === "local" && changes.keepHistory?.newValue === false)
      clearHistory().catch(e => Log(LogType.ERROR, "#SW", "history clear failed: " + errStr(e)));
    if (area === "local" && changes[RULES_KEY])
      applyRules().catch(e => Log(LogType.ERROR, "#SW", "applying the hide rules failed: " + errStr(e)));
    if (area === "local" && changes.thumbnails?.newValue === false)
      engineCall({ op: "clearThumbs" }).catch(e => Log(LogType.ERROR, "#SW", "clearThumbs failed: " + errStr(e)));
    if (area === "local" && (changes.toolbarClick || changes.contextMenu || changes.thumbnails))
      loadPrefs().then(() => Promise.all([changes.contextMenu && setupMenus(), changes.toolbarClick && refreshAllTabs()]))
        .catch(e => Log(LogType.ERROR, "#SW", "applying the settings failed: " + errStr(e)));
  });

  browser.tabs.onRemoved.addListener((tabId: number) => {
    Tabs.delete(tabId); mainNav.delete(tabId); pageUrl.delete(tabId);
    quickItem.delete(tabId); touched.delete(tabId); forced.delete(tabId); Listings.delete(tabId);
    touchSession();
  });

  // Single-page apps change the URL with history.pushState. There is no request, but the page has new media.
  // tabs.onUpdated reports the URL change, so webNavigation is not necessary.
  // A change with a main_frame request is a normal navigation. A change of only the fragment is not a new page.
  browser.tabs.onUpdated.addListener((tabId: number, info: any) => {
    if (info.status === "complete")
      HiddenTabs.get(tabId)?.loaded();
    if (!info.url)
      return;
    const url = noHash(info.url);
    const last = pageUrl.get(tabId);
    pageUrl.set(tabId, url);
    touchSession();
    if (last === undefined || last === url || mainNav.get(tabId) === url)
      return;
    mainNav.set(tabId, url);
    touchSession();
    const at = Date.now();
    // A player that rewrites the query (replaceState) keeps its media element and its source: the same page.
    forwardChain = forwardChain.then(async () => {
      const media = await sameMedia(tabId);
      if (media.same) {
        Log(LogType.TRACE, "#SW", "URL change in tab " + tabId + ", the same media plays (KEEP items): " + last + " -> " + url);
        return;
      }
      Log(LogType.TRACE, "#SW", "SPA navigation in tab " + tabId + ": " + last + " -> " + url);
      await engineCall({ op: "clearTab", tabId, spa: true, gone: media.gone, before: at });
    }).catch(e => Log(LogType.ERROR, "#SW", "clearTab failed: " + errStr(e)));
  });

  // Control interface for tests and tools (Playwright worker.evaluate, CDP Runtime.evaluate on the worker).
  // All calls are async, because the engine can be in a different document.
  // Release builds do not have it: Rollup removes the block, scripts/release-check.mjs makes sure.
  if (__STREAMDL_TEST__) (globalThis as any).__streamdl = {
    api: 2,
    /** Trace lines of this worker and of the engine, sorted by time. */
    logs: async (n = 200) => [...new Set([...Logs, ...(await engineCall({ op: "logs", n: 5000 }).catch(() => []))])].sort().slice(-n),   // one Set, because on Firefox the engine shares this page and its log
    clearLogs: async () => { Logs.length = 0; await engineCall({ op: "clearLogs" }); },
    /** Scratch directories (OPFS) that the engine still has. Empty when no download runs. */
    scratch: () => engineCall({ op: "scratch" }),
    /** Files of a scratch directory with their sizes, and a cut file (as after a crash during a write). */
    scratchFiles: (name: string) => engineCall({ op: "scratchFiles", name }),
    scratchCut: (name: string, file: string, bytes: number) => engineCall({ op: "scratchCut", name, file, bytes }),
    /** Time limit and stall timeout (ms) of live audio recordings. */
    radioLimits: (limits: { maxMs?: number, stallMs?: number }) => engineCall({ op: "radioLimits", limits }),
    /** Deletes the kept data of interrupted downloads (as the options page does). */
    clearKept: () => engineCall({ op: "clearKept" }),
    /** All items found until now, as the popup sees them (`hidden`: pattern of the hide rule). */
    list: () => annotatedList(),
    /** Hide rules and sites without detection (hiderules.ts), as stored. */
    rules: () => loadHideRules(),
    setRules: (r: Rules) => saveRules(r),
    get: (id: number) => engineCall({ op: "get", id }),
    /** Requests seen but not yet answered (diagnostics). */
    pending: () => [...Requests.values()].map(r => ({ ...r })),
    /** Sends a response through the real detection path, as if the browser saw it. */
    detect: async (url: string, contentType: string, tabId = -1, referer = "") => {
      const req: iReq = { id: "#API" + Date.now(), source: url, referer, tabId, fileType: null };
      const fileType = detectFiletype(contentType.toLowerCase(), req);
      if (fileType === null)
        return { detected: false };
      req.fileType = fileType;
      await enqueue(req);
      return { detected: true, fileType: FileTypes[fileType] };
    },
    /** Download from URL, as the popup sends it. */
    addUrls: (urls: string[], referer = "") => addUrls(urls, referer),
    /** The list of a tab (links of a list page and their status). */
    listingState: (tabId: number) => listingData(Listings.get(tabId), tabId),
    /** As the popup: reads the links of the tab, asks for `urls` (all when empty) and waits until no page is being read. */
    listingFind: async (tabId: number, urls: string[] = [], download = false) => {
      await listingRefresh(tabId);
      await listingStart(tabId, urls, download);
      const l = Listings.get(tabId);
      for (const end = Date.now() + 20_000; l && (l.running || l.queue.length) && Date.now() < end;)
        await new Promise(r => setTimeout(r, 100));
      await forwardChain;
      return listingData(Listings.get(tabId), tabId);
    },
    /** Site rule of a page URL, and the group key and quality name of a media URL on it (docs/SITERULES.md). */
    siteRule: (page: string, media = "") => {
      const r = ruleFor(page);
      return r ? { id: r.id, groupKey: media ? groupKey(r, media) ?? null : null, label: media ? qualityLabel(r, media) : null } : null;
    },
    start: (id: number) => engineCall({ op: "start", id }),
    pause: (id: number) => engineCall({ op: "pause", id }),
    stop: (id: number) => engineCall({ op: "stop", id }),
    /** Stops a download and deletes its files (back to IDLE). Resolves when the scratch files are gone. */
    cancel: (id: number) => engineCall({ op: "cancel", id }),
    /** Settings as the engine sees them (storage.local with defaults). */
    settings: () => loadSettings(),
    remove: (id: number) => engineCall({ op: "remove", id }),
    rename: (id: number, fileName: string) => engineCall({ op: "rename", id, fileName }),
    /** `subtitle`: index into qualities.subtitles, -1 for none, omit to keep the current one. */
    select: (id: number, video: number, audio: number, subtitle?: number) => engineCall({ op: "select", id, video, audio, subtitle }),
    /** Output of item `id`: `format` "mp4" or "mkv", `audioOnly` and `separate` (two files) true or false. Undefined keeps the value. */
    output: (id: number, format?: string, audioOnly?: boolean, separate?: boolean) => engineCall({ op: "output", id, format, audioOnly, separate }),
    /** Resolves when item `id` gets to the state (for example "IDLE", "COMPLETED", "FAILED"). Rejects on timeout. */
    waitFor: (id: number, state: string, timeoutMs = 30000) => engineCall({ op: "waitFor", id, state, timeoutMs }),
    /** Page state of each tab: titles from the content script, MediaSource and EME tabs from the engine. */
    tabs: async () => ({ info: Object.fromEntries(Tabs), ...(await engineCall({ op: "tabs" })) }),
    /** Badge text of a tab (number of its items, "" for none). */
    badge: (tabId: number) => ((browser as any).action ?? (browser as any).browserAction).getBadgeText({ tabId }),
    /** Id of the first tab whose URL contains `part` (tests). */
    tabIdOf: async (part: string) => (await browser.tabs.query({})).find(t => t.url?.includes(part))?.id ?? -1,
    /** As a main_frame request of tab `tabId` that started at `since` (ms), also a late one. */
    pageStarted: async (tabId: number, since: number) => { pageStarted(tabId, since); await forwardChain; },
    /** Context menu entries as created (contextMenus has no getter). */
    menus: () => menuState.map(m => ({ ...m })),
    /** Calls the handlers of the real listeners. `info` as contextMenus.onClicked gives it. */
    menuClick: (info: any, tabId: number) => onMenu(info, { id: tabId }),
    command: (name: string, tabId: number) => onCommand(name, { id: tabId }),
    actionClick: (tabId: number) => onActionClick({ id: tabId }),
    /** Popup of a tab: "" when a click downloads at once. */
    popup: (tabId: number) => action().getPopup({ tabId }),
    quickItem: (tabId: number) => quickItem.get(tabId) ?? null,
    /** Open popups and list windows (connected ports). */
    lists: () => ports.size,
    commands: () => api("commands")?.getAll() ?? [],
    /** The optional APIs (caps.ts) as the code sees them. */
    caps: () => capsReport(),
    /** Probe `downloads` again (the tests make `downloads.search` fail like Firefox for Android 162). */
    reprobe: async () => { await probeDownloads(true); return capsReport(); },
    /** Removes APIs as Firefox for Android lacks them (caps.ts). Stored: a new background starts without them. */
    setMissing: async (list: string[]) => {
      await browser.storage.local.set({ __streamdlTestMissing: list });
      applyMissing(list);
      await testSwitched();
      return capsReport();
    },
    /** Save pages that wait for a tap or for their tab to close. */
    pendingSaves: () => [...pendingSaves.values()].map(p => ({ filename: p.filename, clicked: p.clicked })),
    /** Preview of item `id` without its data: { ok, size } or { ok: false, code, message }. `maxBytes` lowers the cap. */
    preview: (id: number, maxBytes?: number) => engineCall({ op: "preview", id, token: "api:" + id, maxBytes, noData: true }),
    previewStop: (id: number) => engineCall({ op: "previewStop", token: "api:" + id }),
    /** Previews that still run in the engine. */
    previews: () => engineCall({ op: "previews" }),
    /** Files the browser downloaded (chrome.downloads), for tests. */
    downloads: () => browser.downloads.search({}),
    /** Stored download history, newest first. */
    history: () => loadHistory(),
    /** Event page (Firefox MV3): how this page started, and the stored page state. */
    boot: async () => { await restored; return { ...boot, eventPage: EVENT_PAGE }; },
    /** Alarms of the keepalive (name, period). */
    alarms: () => browser.alarms?.getAll() ?? [],
    /** Sets the alarm of the keepalive to go off after `minutes` (tests: a short time). */
    alarmIn: (minutes: number) => browser.alarms.create("streamdl-wake", { delayInMinutes: minutes }),
    /** Withdraws the host permission, as the user can in about:addons (Firefox MV3). */
    revokeHost: () => browser.permissions.remove({ origins: ["<all_urls>"] }),
    /** Host access as the popup sees it, and the marker of this browser session (removed: the next page start counts as a browser start). */
    hostAccess: () => browser.permissions.contains({ origins: ["<all_urls>"] }),
    dropMarker: () => ((browser.storage as any).session ?? browser.storage.local).remove("streamdlBoot"),
    session: async () => {
      await restored;
      return (await ((browser.storage as any).session ?? browser.storage.local).get("streamdlPage")).streamdlPage ?? null;
    },
    /** Stored running and interrupted downloads (what a new engine recovers). */
    active: () => loadActive(),
  };
});
