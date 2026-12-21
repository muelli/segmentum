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
 */

// The popup shows the items of this tab, of all tabs, the active downloads, or the download history.
// The engine has the state. This page only draws the entries that it gets and sends commands.
// Port "popup" sends "list" first, then entryAdded/entryUpdated/entryRemoved/progressChanged.
// All text from pages (names, URLs, track names) goes in with textContent, never as HTML.
// The history comes from storage.local (history.ts). Changes to it go to the background, the only writer.
// Thumbnails and previews stay in this page's memory. A preview Blob URL is revoked when it closes.

import "@fortawesome/fontawesome-free/css/all.css";
import "./style.css";

import { FileTypes } from "../../FileTypes";
import { DownloadStates } from "../../DownloadStates";
import { applyTheme, localize, t } from "../../i18n";
import { HISTORY_KEY, loadHistory, type HistoryEntry } from "../../history";
import { isBlocked, loadRules, normDomain, RULES_KEY, saveRules } from "../../hiderules";
import { api, has, loadCaps } from "../../caps";

type View = "tab" | "all" | "downloads" | "history";
interface Entry {
  id: number; type: string; url: string; fileName: string; state: DownloadStates; tabId: number;
  progress: any; drm: boolean; drmCertain?: boolean; drmMaybe?: boolean; protected: boolean; live: boolean; startable: boolean; fetched: boolean;
  error: string; downloadId?: number; size: number | null; sizeExact: boolean; duration: number | null;
  /** The files of the save: two when video and audio are kept separate. */
  fileNames?: string[];
  qualities: { video: string[], audio: string[], subtitles: string[] };
  selected: { video: number, audio: number, subtitle: number };
  output?: { format: string, audioOnly: boolean, formats: boolean, audioOnlyOffered: boolean, audioSeparate: boolean, separate: boolean, mkvCodecs: string[], mkvAuto: boolean };
  /** Pattern of the hide rule that hides the item (the background sets it). */
  hidden?: string;
  /** JPEG data URL from the page, or null. */
  thumb?: string | null;
  /** Interrupted with kept data: Retry continues it. */
  kept?: { done: number, total: number, bytes: number } | null;
  /** Why the last start began from zero: "changed", "live", "gone", or "". */
  notice?: string;
}

const NOTICES: Record<string, string> = { changed: "noticeChanged", live: "noticeLive", gone: "noticeGone" };

const S = DownloadStates;
const ACTIVE = new Set([S.INITIALIZING, S.STARTED, S.PAUSED, S.QUEUED]);
const entries = new Map<number, Entry>();
const panel = document.querySelector<HTMLElement>("#dl-entries")!;
const template = document.querySelector<HTMLTemplateElement>("#entry-template")!;
const historyPanel = document.querySelector<HTMLElement>("#history")!;
const historyTemplate = document.querySelector<HTMLTemplateElement>("#history-template")!;
let history: HistoryEntry[] = [];
let keepHistory = true;
let view: View = "tab";
let viewPicked = false;
/** The user chose a view (a click), so no automatic change of the view. */
let userPicked = false;
let activeTabId: number | undefined;
let port: Browser.runtime.Port;
/** Items that the user selected for a batch action (checkboxes). */
const picked = new Set<number>();
/** Also show the items that a hide rule hides. */
let showHidden = false;
/** URL of the active tab, and whether detection is off on its site. */
let tabUrl: string | undefined;
let siteOff = false;
let showThumbs = true;
/** Links of the page that look like video pages, with the status of each (the background keeps it). */
interface ListEntry { url: string, title: string, status: "idle" | "resolving" | "found" | "none" | "error", count?: number, error?: string }
let listed: ListEntry[] = [];
/** Downloads that "Find and download all" started (the background tells it at the end), or undefined. */
let listedStarted: number | undefined;
let listingOpened = false;
/** Open previews: item id -> Blob URL, "" while the engine makes it. */
const previews = new Map<number, string>();

// ---- formatting --------------------------------------------------------------------------------------------------

function bytes(n: number | null | undefined): string {
  if (n === null || n === undefined || !Number.isFinite(n) || n < 0)
    return "?";
  const units = ["B", "kB", "MB", "GB", "TB"];
  let i = 0;
  while (n >= 1000 && i < units.length - 1) {
    n /= 1000;
    i++;
  }
  return (i === 0 ? String(Math.round(n)) : n.toFixed(n < 10 ? 1 : 0)) + " " + units[i];
}

function clock(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds) || seconds < 0)
    return "";
  const s = Math.round(seconds), h = Math.floor(s / 3600), m = Math.floor(s / 60) % 60, r = s % 60;
  return (h ? h + ":" + String(m).padStart(2, "0") : String(m)) + ":" + String(r).padStart(2, "0");
}

function host(url: string): string {
  try { return new URL(url).hostname; } catch { return ""; }
}

function kindOf(e: { type: string | FileTypes }): { icon: string, label: string, category: string } {
  switch (e.type as any) {
    case FileTypes.VIDEO_M3U8_REMOTE: case FileTypes.VIDEO_M3U8_INLINE: return { icon: "fa-tower-broadcast", label: "HLS", category: "stream" };
    case FileTypes.VIDEO_DASH_XML: case FileTypes.VIDEO_DASH_JSON: return { icon: "fa-satellite-dish", label: "DASH", category: "stream" };
    case FileTypes.VIDEO_FILE: return { icon: "fa-film", label: t("kindVideo"), category: "file" };
    case FileTypes.AUDIO_FILE: return { icon: "fa-headphones", label: t("kindAudio"), category: "file" };
    case FileTypes.AUDIO_LIVE: return { icon: "fa-radio", label: t("kindLiveAudio"), category: "live" };
    case FileTypes.SUB_VTT: case FileTypes.SUB_SRT: case FileTypes.SUB_TTML: return { icon: "fa-closed-captioning", label: t("kindSubtitles"), category: "subtitle" };
    default: return { icon: "fa-file", label: "", category: "other" };
  }
}

/**
 * The type badge of an item: how the media is delivered. HLS and DASH are streams. A plain file shows its container
 * from the extension of the URL (else of the file name): MP4, WEBM, MP3 ... ; FILE when there is none.
 */
function badgeOf(e: Pick<Entry, "type" | "url" | "fileName">): { text: string, title: string, kind: string } | null {
  switch (e.type as any) {
    case FileTypes.VIDEO_M3U8_REMOTE: case FileTypes.VIDEO_M3U8_INLINE: return { text: "HLS", title: t("badgeHls"), kind: "hls" };
    case FileTypes.VIDEO_DASH_XML: case FileTypes.VIDEO_DASH_JSON: return { text: "DASH", title: t("badgeDash"), kind: "dash" };
    case FileTypes.AUDIO_LIVE: return { text: "LIVE", title: t("badgeLiveAudio"), kind: "live" };
    case FileTypes.VIDEO_FILE: case FileTypes.AUDIO_FILE: case FileTypes.SUB_VTT: case FileTypes.SUB_SRT: case FileTypes.SUB_TTML: {
      let path = "";
      try { path = new URL(e.url).pathname; } catch { }
      const ext = (/\.([A-Za-z0-9]{2,5})$/.exec(path) ?? /\.([A-Za-z0-9]{2,5})$/.exec(e.fileName))?.[1].toUpperCase() ?? "";
      const text = { M4V: "MP4", OGV: "OGG", OGA: "OGG", MOV: "MOV" }[ext] ?? ext;
      const subs = [FileTypes.SUB_VTT, FileTypes.SUB_SRT, FileTypes.SUB_TTML].includes(e.type as FileTypes);
      return { text: text || "FILE", title: t(subs ? "badgeSubs" : text ? "badgeFile" : "badgeFileUnknown", text), kind: "file" };
    }
    default: return null;
  }
}

function fillSelect(select: HTMLSelectElement, options: [number, string][], selected: number) {
  const key = JSON.stringify(options);
  if (select.dataset.options !== key) {
    select.replaceChildren(...options.map(([v, label]) => {
      const o = document.createElement("option");
      o.value = String(v);
      o.textContent = label;
      return o;
    }));
    select.dataset.options = key;
  }
  select.value = String(selected);
}

// ---- drawing -----------------------------------------------------------------------------------------------------

function element(id: number): HTMLElement | null {
  return panel.querySelector<HTMLElement>(`.entry[data-id="${id}"]`);
}

function upsert(e: Entry) {
  entries.set(e.id, e);
  let el = element(e.id);
  if (!el) {
    el = (template.content.firstElementChild!.cloneNode(true)) as HTMLElement;
    el.dataset.id = String(e.id);
    el.id = "dl-" + e.id;
    localize(el);
    wire(el);
    // Newest first.
    const after = [...panel.querySelectorAll<HTMLElement>(".entry")].find(x => Number(x.dataset.id) < e.id);
    panel.insertBefore(el, after ?? null);
  }
  draw(el, e);
  refreshView();
}

/** Startable now: found, finished or failed, not protected. */
function startable(e: Entry): boolean {
  return e.startable && !e.protected && [S.IDLE, S.COMPLETED, S.STOPPED, S.FAILED].includes(e.state);
}

function draw(el: HTMLElement, e: Entry) {
  const kind = kindOf(e);
  el.querySelector<HTMLInputElement>(".pick")!.checked = picked.has(e.id);
  el.dataset.tab = String(e.tabId);
  el.dataset.state = S[e.state];
  el.dataset.category = kind.category;
  el.classList.toggle("is-hidden", !!e.hidden);
  el.querySelector(".type")!.className = "type fas " + kind.icon;
  const badge = el.querySelector<HTMLElement>(".badge")!;
  const b = badgeOf(e);
  badge.hidden = !b;
  badge.textContent = b?.text ?? "";
  badge.title = b?.title ?? "";
  badge.dataset.kind = b?.kind ?? "";
  const name = el.querySelector<HTMLElement>(".name")!;
  name.textContent = e.fileName;
  name.title = (e.fileNames?.length ?? 0) > 1 ? e.fileNames!.join("\n") : e.fileName;
  const thumb = el.querySelector<HTMLImageElement>(".thumb")!;
  const src = showThumbs && typeof e.thumb === "string" && e.thumb.startsWith("data:image/jpeg;") ? e.thumb : "";
  // A new src for each draw would decode the image again.
  if ((thumb.getAttribute("src") ?? "") !== src) {
    if (src)
      thumb.src = src;
    else
      thumb.removeAttribute("src");
  }
  thumb.hidden = !src;

  // tags: DRM, LIVE, state
  const tags: [string, string, string][] = [];
  if (e.hidden)
    tags.push(["tag-hidden", t("tagHidden"), t("hiddenBy", e.hidden)]);
  // DRM: certain when the manifest shows protection (refused), a guess when only the page uses EME (tried).
  if (e.drmCertain)
    tags.push(["tag-drm", "DRM", t(e.protected ? "drmProtectedHint" : "drmSomeHint")]);
  else if (e.drmMaybe)
    tags.push(["tag-maybe", t("drmMaybe"), t("drmPageHint")]);
  if (e.live)
    tags.push(["tag-live", "LIVE", t("liveHint")]);
  const stateTag: Partial<Record<DownloadStates, [string, string]>> = {
    [S.QUEUED]: ["tag-queued", t("stateQueued")], [S.PAUSED]: ["tag-paused", t("statePaused")],
    [S.COMPLETED]: ["tag-done", t("stateCompleted")], [S.STOPPED]: ["tag-stopped", t("stateStopped")],
    [S.FAILED]: ["tag-failed", t("stateFailed")], [S.FETCHING]: ["tag-fetching", t("stateFetching")]
  };
  const st = stateTag[e.state];
  if (st)
    tags.push([st[0], st[1], ""]);
  el.querySelector(".tags")!.replaceChildren(...tags.map(([cls, text, title]) => {
    const s = document.createElement("span");
    s.className = "tag " + cls;
    s.textContent = text;
    if (title)
      s.title = title;
    return s;
  }));

  // meta: host · kind · size · duration
  const size = e.size !== null ? (e.sizeExact ? "" : "~") + bytes(e.size) : "";
  el.querySelector(".meta")!.textContent = [host(e.url), kind.label, size, clock(e.duration)].filter(Boolean).join(" · ");
  el.querySelector<HTMLElement>(".meta")!.title = e.url;

  // pickers
  const busy = ACTIVE.has(e.state) || e.state === S.FETCHING;
  const v = el.querySelector<HTMLSelectElement>(".q-video")!;
  const a = el.querySelector<HTMLSelectElement>(".q-audio")!;
  const sub = el.querySelector<HTMLSelectElement>(".q-subs")!;
  const video = e.qualities.video ?? [];
  const audio = e.qualities.audio ?? [];
  const subs = e.qualities.subtitles ?? [];
  fillSelect(v, video.map((q, i) => [i, q]), e.selected.video);
  fillSelect(a, audio.map((q, i) => [i, q === "None" ? t("noAudio") : q]), e.selected.audio);
  fillSelect(sub, [[-1, t("noSubtitles")], ...subs.map((q, i) => [i, t("subtitlesNamed", q)] as [number, string])], e.selected.subtitle ?? -1);
  // Output: container (streams) and audio only. The name above shows the resulting extension.
  const o = e.output;
  const fmt = el.querySelector<HTMLSelectElement>(".q-format")!;
  const ao = el.querySelector<HTMLLabelElement>(".q-audio-only")!;
  const aoBox = ao.querySelector("input")!;
  const av = el.querySelector<HTMLSelectElement>(".q-av")!;
  fmt.value = o?.format ?? "mp4";
  // Sound in the video (one muxed track) cannot become two files.
  av.value = o?.separate && o.audioSeparate ? "separate" : "merge";
  aoBox.checked = !!o?.audioOnly;
  // Audio only from a separate track does not use the video quality.
  v.hidden = video.length <= 1 || (!!o?.audioOnly && o.audioSeparate);
  a.hidden = audio.length <= 1 || audio.every(x => x === "Auto");
  sub.hidden = subs.length === 0 || !!o?.audioOnly;
  fmt.hidden = !o?.formats || !!o?.audioOnly;
  ao.hidden = !o?.audioOnlyOffered;
  ao.title = t(o?.audioSeparate ? "audioOnlyHint" : "audioOnlyMuxedHint");
  av.hidden = !o?.audioOnlyOffered || !!o?.audioOnly;
  av.title = t(o?.audioSeparate ? "avHint" : "avMuxedHint");
  for (const s of [v, a, sub, fmt, aoBox, av])
    s.disabled = busy;
  av.disabled ||= !o?.audioSeparate;
  el.querySelector<HTMLElement>(".pickers")!.hidden = v.hidden && a.hidden && sub.hidden && fmt.hidden && ao.hidden && av.hidden;

  const err = el.querySelector<HTMLElement>(".error")!;
  const resumable = e.state === S.FAILED && !!e.kept && e.error.startsWith("Interrupted, can resume");
  // VP8 and Vorbis (WebM): MP4 players mostly cannot play them. MKV is the default for them.
  const codecs = !o?.audioOnly && o?.mkvCodecs?.length ? o.mkvCodecs.join(" + ") : "";
  const codecNotice = codecs && (o!.mkvAuto || o!.format === "mp4") ? t(o!.mkvAuto ? "noticeMkvAuto" : "noticeMkvAdvised", codecs) : "";
  const notice = e.state === S.FAILED ? "" : e.notice && NOTICES[e.notice] ? t(NOTICES[e.notice]) : codecNotice;
  err.hidden = !(e.state === S.FAILED && e.error) && !notice;
  // A refusal for DRM has a fixed text. A failure on a page with EME adds that the stream may be protected.
  const failed = e.protected ? t("drmRefused") : e.error + (e.drmMaybe ? " " + t("drmMaybeFailed") : "");
  err.textContent = resumable ? t("keptResumable", e.kept!.done, e.kept!.total, bytes(e.kept!.bytes)) : e.state === S.FAILED ? failed : notice;
  err.classList.toggle("notice", !!notice);

  const show = (action: string, on: boolean) => { el.querySelector<HTMLElement>(`[data-action="${action}"]`)!.hidden = !on; };
  const finished = [S.COMPLETED, S.STOPPED].includes(e.state);
  const saving = e.progress?.phase === "mux" || e.progress?.phase === "save";
  // A protected item keeps its Download button, also after the refusal: the click shows the reason (no silent block).
  show("start", e.startable && ([S.IDLE, S.FETCHING, S.COMPLETED, S.STOPPED].includes(e.state) || (e.protected && e.state === S.FAILED)));
  show("resume", e.state === S.PAUSED);
  // A live audio recording has no pause: a pause would leave a gap in the stream.
  show("pause", (e.state === S.STARTED || e.state === S.INITIALIZING) && !saving && e.type !== FileTypes.AUDIO_LIVE);
  show("stop", e.live && [S.STARTED, S.PAUSED].includes(e.state) && !saving);
  show("cancel", ACTIVE.has(e.state));
  show("retry", e.state === S.FAILED && e.startable && !e.protected);
  el.querySelector('[data-action="retry"] span')!.textContent = t(resumable ? "resume" : "retry");
  // Firefox for Android: maybe no downloads.show (docs/ANDROID.md).
  show("show", finished && e.downloadId !== undefined && e.downloadId !== null && has("downloads.show"));
  show("rename", !saving && !finished);
  show("preview", canPreview(e));
  if (!canPreview(e))
    closePreview(e.id);
  const start = el.querySelector<HTMLButtonElement>('[data-action="start"]')!;
  start.disabled = e.state === S.FETCHING;
  start.classList.toggle("primary", !finished);
  start.querySelector("span")!.textContent = finished ? t("downloadAgain") : t("download");
  start.title = "";

  drawProgress(el, e);
}

// ---- preview -------------------------------------------------------------------------------------------------------

/** Streams and plain video/audio files, not DRM. */
function canPreview(e: Entry): boolean {
  return e.fetched && e.startable && !e.drmCertain && !e.protected && e.state !== S.FETCHING && ["stream", "file"].includes(kindOf(e).category);
}

function previewParts(id: number) {
  const el = element(id);
  return el && {
    box: el.querySelector<HTMLElement>(".preview")!, video: el.querySelector<HTMLVideoElement>(".preview-video")!,
    msg: el.querySelector<HTMLElement>(".preview-msg")!, button: el.querySelector<HTMLElement>('[data-action="preview"]')!
  };
}

function openPreview(id: number) {
  const p = previewParts(id);
  if (!p)
    return;
  previews.set(id, "");
  p.box.hidden = false;
  p.video.hidden = true;
  p.msg.textContent = t("previewLoading");
  p.button.setAttribute("aria-expanded", "true");
  send("preview", { downloadId: id });
}

/** Stops a running preview, or frees the Blob of a shown one. */
function closePreview(id: number) {
  const url = previews.get(id);
  if (url === undefined)
    return;
  previews.delete(id);
  if (url)
    URL.revokeObjectURL(url);
  else if (port)
    send("previewStop", { downloadId: id });
  const p = previewParts(id);
  if (!p)
    return;
  p.video.onerror = null;
  p.video.pause();
  p.video.removeAttribute("src");
  p.video.load();
  p.video.hidden = true;
  p.msg.textContent = "";
  p.box.hidden = true;
  p.button.setAttribute("aria-expanded", "false");
}

const PREVIEW_ERRORS: Record<string, string> = { drm: "previewDrm", large: "previewLarge", format: "previewFormat" };

function previewDone(d: { downloadId: number, ok: boolean, data?: string, code?: string, message?: string }) {
  // Closed while the engine worked on it.
  if (previews.get(d.downloadId) !== "")
    return;
  const p = previewParts(d.downloadId);
  if (!p)
    return;
  if (!d.ok || !d.data) {
    previews.delete(d.downloadId);
    p.msg.textContent = PREVIEW_ERRORS[d.code ?? ""] ? t(PREVIEW_ERRORS[d.code!]) : t("previewFailed", d.message ?? "");
    return;
  }
  const raw = atob(d.data);
  const bytes = new Uint8Array(raw.length);
  for (let i = 0; i < raw.length; i++)
    bytes[i] = raw.charCodeAt(i);
  const url = URL.createObjectURL(new Blob([bytes], { type: "video/mp4" }));
  previews.set(d.downloadId, url);
  p.msg.textContent = "";
  p.video.onerror = () => { p.msg.textContent = t("previewUnsupported"); p.video.hidden = true; };
  p.video.src = url;
  p.video.hidden = false;
}

function drawProgress(el: HTMLElement, e: Entry) {
  const p = e.progress ?? {};
  const area = el.querySelector<HTMLElement>(".progress-area")!;
  const bar = el.querySelector<HTMLProgressElement>("progress")!;
  const text = el.querySelector<HTMLElement>(".progress-text")!;
  area.hidden = !ACTIVE.has(e.state);
  if (area.hidden)
    return;
  const size = Number.isFinite(p.size) && p.size > 0 ? p.size : null;
  const done = bytes(p.doneBytes ?? 0);
  const of = size !== null ? t("ofSize", (p.sizeExact ? "" : "~") + bytes(size)) : "";
  let line: string;
  let value: number | null = Number.isFinite(p.percent) ? p.percent : null;
  if (e.state === S.QUEUED) {
    line = t("queuedHint");
    value = 0;
  } else if (p.phase === "mux") {
    value = Number.isFinite(p.muxPercent) ? p.muxPercent : null;
    line = t("writingFile") + (value !== null ? " " + Math.round(value * 100) + "%" : "");
  } else if (p.phase === "save") {
    // Without a downloads API the user must tap the link on the save page (docs/ANDROID.md).
    line = t(has("downloads") ? "savingFile" : "savingFileTab");
    value = null;
  } else if (e.state === S.PAUSED) {
    line = [t("statePaused"), done + (of ? " " + of : "")].join(" · ");
  } else if (e.live && Number.isFinite(p.doneSeconds)) {
    line = [t("recorded", clock(p.doneSeconds)), done, p.speed > 0 ? bytes(p.speed) + "/s" : ""].filter(Boolean).join(" · ");
    value = null;
  } else {
    const pct = value !== null ? Math.floor(value * 100) + "%" : "";
    line = [pct, done + (of ? " " + of : ""), p.speed > 0 ? bytes(p.speed) + "/s" : "", Number.isFinite(p.eta) && p.eta !== null && p.speed > 0 ? t("timeLeft", clock(p.eta)) : ""]
      .filter(Boolean).join(" · ");
  }
  if (value === null)
    bar.removeAttribute("value");   // indeterminate
  else
    bar.value = Math.max(0, Math.min(1, value));
  text.textContent = line;
}

function inView(e: Entry): boolean {
  if (view === "tab")
    return e.tabId === activeTabId;
  if (view === "downloads")
    return e.state !== S.IDLE && e.state !== S.FETCHING;
  return true;
}

function visible(e: Entry): boolean {
  return inView(e) && (!e.hidden || showHidden);
}

function refreshView() {
  const counts: Record<View, number> = { tab: 0, all: 0, downloads: 0, history: history.length };
  let hiddenHere = 0;
  for (const e of entries.values()) {
    if (e.hidden && view !== "history" && inView(e))
      hiddenHere++;
    if (e.hidden && !showHidden)
      continue;
    counts.all++;
    if (e.tabId === activeTabId) counts.tab++;
    if (e.state !== S.IDLE && e.state !== S.FETCHING) counts.downloads++;
  }
  for (const b of document.querySelectorAll<HTMLElement>(".views [role=tab]")) {
    const v = b.dataset.view as View;
    b.setAttribute("aria-selected", String(v === view));
    b.tabIndex = v === view ? 0 : -1;
    b.querySelector(".count")!.textContent = counts[v] ? String(counts[v]) : "";
  }
  const hiddenBar = document.querySelector<HTMLElement>("#hiddenBar")!;
  hiddenBar.hidden = hiddenHere === 0;
  const toggle = document.querySelector<HTMLElement>("#showHidden")!;
  toggle.setAttribute("aria-pressed", String(showHidden));
  toggle.querySelector(".label")!.textContent = t(showHidden ? "hideHiddenItems" : "showHiddenItems", hiddenHere);
  const inHistory = view === "history";
  panel.hidden = inHistory;
  historyPanel.hidden = !inHistory;
  document.querySelector<HTMLElement>("#clearButton")!.hidden = inHistory;
  document.querySelector<HTMLElement>("#clearHistory")!.hidden = !inHistory || history.length === 0;
  if (inHistory) {
    drawListing(0);
    const empty = document.querySelector<HTMLElement>("#empty")!;
    empty.hidden = history.length > 0;
    empty.textContent = keepHistory ? t("emptyHistory") : t("historyOff");
    document.querySelector<HTMLElement>("#downloadAll")!.hidden = true;
    return;
  }
  drawListing(counts.tab);
  panel.setAttribute("aria-labelledby", "view-" + view);
  let shown = 0, idle = 0;
  for (const el of panel.querySelectorAll<HTMLElement>(".entry")) {
    const e = entries.get(Number(el.dataset.id));
    const on = !!e && visible(e);
    el.hidden = !on;
    if (on) {
      shown++;
      if (e!.state === S.IDLE && e!.startable && !e!.protected) idle++;
    }
  }
  const empty = document.querySelector<HTMLElement>("#empty")!;
  empty.hidden = shown > 0;
  empty.textContent = view === "tab" ? (siteOff ? t("emptySiteOff", siteName()) : t("emptyTab")) : view === "downloads" ? t("emptyDownloads") : t("emptyAll");
  document.querySelector<HTMLElement>("#downloadAll")!.hidden = idle < 2;
  drawBatch(shown, idle);
}

// ---- videos on this page (list pages) ---------------------------------------------------------------------------------

/**
 * Shown in the tab view when the page links to video pages and the tab has no item yet (or after the user used the list).
 * Open at first when the tab has nothing, else closed. Nothing is read from the linked pages until a click.
 */
function drawListing(tabItems: number) {
  const box = document.querySelector<HTMLDetailsElement>("#listing")!;
  const used = listed.some(e => e.status !== "idle");
  const on = view === "tab" && listed.length > 0 && (tabItems === 0 || used);
  box.hidden = !on;
  if (!on)
    return;
  if (!listingOpened && tabItems === 0) {
    box.open = true;
    listingOpened = true;
  }
  document.querySelector("#listingCount")!.textContent = "(" + listed.length + ")";
  const open = listed.filter(e => e.status === "idle" || e.status === "error").length;
  document.querySelector<HTMLElement>("#listingAll")!.hidden = open === 0;
  const dl = document.querySelector<HTMLButtonElement>("#listingAllDl")!;
  dl.hidden = open === 0;
  dl.querySelector(".label")!.textContent = t("listingFindDownload", open);
  const started = document.querySelector<HTMLElement>("#listingStarted")!;
  started.hidden = listedStarted === undefined;
  started.textContent = listedStarted === undefined ? "" : t("listingDownloading", listedStarted);
  const list = document.querySelector<HTMLElement>("#listingList")!;
  const rows = new Map([...list.children].map(li => [(li as HTMLElement).dataset.url!, li as HTMLElement]));
  list.replaceChildren(...listed.map(e => {
    const li = rows.get(e.url) ?? listRow(e);
    drawListRow(li, e);
    return li;
  }));
}

function listRow(e: ListEntry): HTMLElement {
  const li = document.createElement("li");
  li.dataset.url = e.url;
  const title = document.createElement("span");
  title.className = "ltitle";
  const a = document.createElement("a");
  a.href = e.url;
  a.target = "_blank";
  a.rel = "noopener noreferrer";
  a.title = t("listingOpen") + ": " + e.url;
  title.append(a);
  const button = document.createElement("button");
  button.type = "button";
  button.className = "btn";
  button.dataset.act = "find";
  button.addEventListener("click", () => send("listingResolve", { tabId: activeTabId, urls: [e.url] }));
  const status = document.createElement("span");
  status.className = "lstatus";
  status.setAttribute("role", "status");
  li.append(title, button, status);
  return li;
}

function drawListRow(li: HTMLElement, e: ListEntry) {
  li.dataset.status = e.status;
  li.querySelector("a")!.textContent = e.title || e.url;
  const button = li.querySelector<HTMLButtonElement>("button")!;
  button.hidden = e.status === "resolving" || e.status === "found" || e.status === "none";
  button.textContent = t(e.status === "error" ? "listingRetry" : "listingFind");
  li.querySelector<HTMLElement>(".lstatus")!.textContent = e.status === "resolving" ? t("listingResolving")
    : e.status === "found" ? t("listingFound", e.count ?? 0) : e.status === "none" ? t("listingNone")
    : e.status === "error" ? t("listingError", e.error ?? "") : "";
}

/** The batch bar: select all, download or remove the selected items, and "download all videos on this page". */
function drawBatch(shown: number, idle: number) {
  const bar = document.querySelector<HTMLElement>("#batchBar")!;
  bar.hidden = view === "history" || shown < 2;
  const shownPicked = [...picked].filter(id => { const e = entries.get(id); return !!e && visible(e); });
  document.querySelector("#batchCount")!.textContent = shownPicked.length ? t("selectedCount", shownPicked.length) : "";
  document.querySelector<HTMLButtonElement>("#downloadSelected")!.disabled = !shownPicked.some(id => startable(entries.get(id)!));
  document.querySelector<HTMLButtonElement>("#removeSelected")!.disabled = !shownPicked.some(id => !ACTIVE.has(entries.get(id)!.state));
  const all = document.querySelector<HTMLInputElement>("#selectAll")!;
  all.checked = shown > 0 && shownPicked.length === shown;
  all.indeterminate = shownPicked.length > 0 && shownPicked.length < shown;
  const page = document.querySelector<HTMLElement>("#downloadPage")!;
  page.hidden = idle < 2;
  page.querySelector(".label")!.textContent = t(view === "tab" ? "downloadPage" : "downloadAllCount", idle);
}

/** Starts the items, oldest first. The engine queues them (maxDownloads). */
function startAll(list: Entry[]) {
  for (const e of list.sort((x, y) => x.id - y.id))
    send("start", { downloadId: e.id });
}

function setView(v: View, picked = true) {
  view = v;
  viewPicked ||= picked;
  userPicked ||= picked;
  refreshView();
}

/** At open: this tab if it has items, else all items. A view that the user selected stays. */
function defaultView() {
  // Only for the first list: a rule change sends the list again, and the view must stay.
  if (viewPicked)
    return;
  viewPicked = true;
  const inTab = [...entries.values()].some(e => e.tabId === activeTabId);
  setView(inTab || entries.size === 0 || listed.length > 0 ? "tab" : "all", false);
}

// ---- history -------------------------------------------------------------------------------------------------------

const HISTORY_TAG: Record<HistoryEntry["state"], [string, string]> = {
  completed: ["tag-done", "stateCompleted"], failed: ["tag-failed", "stateFailed"], cancelled: ["tag-cancelled", "stateCancelled"]
};

/** Draws the history list again. It has at most HISTORY_MAX entries, so this is fast. */
function drawHistory() {
  historyPanel.replaceChildren(...history.map(h => {
    const el = historyTemplate.content.firstElementChild!.cloneNode(true) as HTMLElement;
    el.dataset.hid = h.id;
    el.dataset.state = h.state.toUpperCase();
    localize(el);
    el.querySelector(".type")!.className = "type fas " + kindOf(h).icon;
    const name = el.querySelector<HTMLElement>(".name")!;
    name.textContent = h.fileNames?.join(", ") || h.fileName || h.title;
    name.title = [h.title, ...(h.fileNames ?? [])].join("\n");
    const [cls, key] = HISTORY_TAG[h.state] ?? HISTORY_TAG.failed;
    const tag = document.createElement("span");
    tag.className = "tag " + cls;
    tag.textContent = t(key);
    el.querySelector(".tags")!.replaceChildren(tag);
    const meta = el.querySelector<HTMLElement>(".meta")!;
    meta.textContent = [host(h.page || h.url), h.size !== null && h.size !== undefined ? bytes(h.size) : "", new Date(h.date).toLocaleString()].filter(Boolean).join(" · ");
    meta.title = h.url;
    const err = el.querySelector<HTMLElement>(".error")!;
    err.hidden = !h.error;
    err.textContent = h.error;
    const saved = h.state === "completed" && h.downloadId !== undefined && h.downloadId !== null;
    // Chromium needs the extra "downloads.open" permission for this. We do not ask for it (PERMISSIONS.md).
    el.querySelector<HTMLElement>('[data-action="open-file"]')!.hidden = !saved || !!import.meta.env.CHROME || !has("downloads.open");
    el.querySelector<HTMLElement>('[data-action="show"]')!.hidden = !saved || !has("downloads.show");
    el.querySelector(".actions")!.addEventListener("click", ev => void onHistoryAction(h, (ev.target as HTMLElement).closest<HTMLElement>("[data-action]")?.dataset.action));
    return el;
  }));
  refreshView();
}

/** True when the browser still has the file of this download. */
async function fileExists(downloadId: number): Promise<boolean> {
  // Without search, the show or open call tells.
  if (!has("downloads.search"))
    return true;
  try {
    const [d] = await api("downloads.search")({ id: downloadId });
    return !!d && d.exists !== false && d.state === "complete";
  } catch {
    return false;
  }
}

async function onHistoryAction(h: HistoryEntry, action: string | undefined) {
  switch (action) {
    case "open-file": case "show":
      if (h.downloadId === undefined || !await fileExists(h.downloadId)) {
        notify(t("fileGone"));
        return;
      }
      try {
        await api(action === "show" ? "downloads.show" : "downloads.open")(h.downloadId);
      } catch {
        notify(t("fileGone"));
      }
      break;
    case "redownload":
      send("historyRedownload", { id: h.id });
      notify(t("redownloadStarted"));
      break;
    case "copy":
      try {
        await navigator.clipboard.writeText(h.url);
        notify(t("urlCopied"));
      } catch {
        notify(t("copyFailed"));
      }
      break;
    case "remove":
      send("historyRemove", { id: h.id });
      history = history.filter(x => x.id !== h.id);
      drawHistory();
      break;
  }
}

// ---- commands ------------------------------------------------------------------------------------------------------

function send(type: string, data: any = {}) {
  port.postMessage({ type, data });
}

function notify(text: string) {
  const el = document.querySelector<HTMLElement>("#notify")!;
  el.textContent = text;
  el.classList.add("show");
  clearTimeout((notify as any).timer);
  (notify as any).timer = setTimeout(() => el.classList.remove("show"), 2000);
}

function wire(el: HTMLElement) {
  const id = () => Number(el.dataset.id);
  const entry = () => entries.get(id())!;
  el.querySelector<HTMLInputElement>(".pick")!.addEventListener("change", ev => {
    if ((ev.target as HTMLInputElement).checked)
      picked.add(id());
    else
      picked.delete(id());
    refreshView();
  });
  el.querySelector(".actions")!.addEventListener("click", async ev => {
    const button = (ev.target as HTMLElement).closest<HTMLElement>("[data-action]");
    if (!button)
      return;
    const e = entry();
    switch (button.dataset.action) {
      case "start": case "retry": case "resume": send("start", { downloadId: e.id }); break;
      case "pause": send("pause", { downloadId: e.id }); break;
      case "stop": send("stop", { downloadId: e.id }); break;
      case "cancel": send("cancel", { downloadId: e.id }); break;
      case "remove": send("remove", { downloadId: e.id }); removeEntry(e.id); break;
      case "rename": startRename(el); break;
      case "preview":
        if (previews.has(e.id))
          closePreview(e.id);
        else
          openPreview(e.id);
        break;
      case "copy":
        try {
          await navigator.clipboard.writeText(e.url);
          notify(t("urlCopied"));
        } catch {
          notify(t("copyFailed"));
        }
        break;
      case "open": await browser.tabs.create({ url: e.url }); break;
      case "show":
        if (e.downloadId !== undefined)
          Promise.resolve().then(() => api("downloads.show")(e.downloadId)).catch(() => notify(t("fileGone")));
        break;
    }
  });
  const onSelect = () => send("qualitySelect", {
    downloadId: id(),
    videoTrack: el.querySelector<HTMLSelectElement>(".q-video")!.value,
    audioTrack: el.querySelector<HTMLSelectElement>(".q-audio")!.value,
    subtitle: el.querySelector<HTMLSelectElement>(".q-subs")!.value,
    format: el.querySelector<HTMLSelectElement>(".q-format")!.value,
    audioOnly: el.querySelector<HTMLInputElement>(".q-audio-only input")!.checked,
    // A disabled choice (muxed source) does not change the stored choice.
    separate: el.querySelector<HTMLSelectElement>(".q-av")!.disabled ? undefined : el.querySelector<HTMLSelectElement>(".q-av")!.value === "separate"
  });
  for (const s of el.querySelectorAll("select, .q-audio-only input"))
    s.addEventListener("change", onSelect);
  el.querySelector(".name")!.addEventListener("dblclick", () => startRename(el));
  const form = el.querySelector<HTMLFormElement>(".rename")!;
  form.addEventListener("submit", ev => {
    ev.preventDefault();
    const value = form.querySelector<HTMLInputElement>(".name-input")!.value.trim();
    if (value)
      send("rename", { downloadId: id(), fileName: value + (form.dataset.ext ?? "") });
    endRename(el);
  });
  form.querySelector(".rename-cancel")!.addEventListener("click", () => endRename(el));
  form.addEventListener("keydown", ev => { if (ev.key === "Escape") { ev.preventDefault(); ev.stopPropagation(); endRename(el); } });
}

/** Edits the name without its extension. The output format sets the extension. */
function startRename(el: HTMLElement) {
  const e = entries.get(Number(el.dataset.id));
  if (!e)
    return;
  const form = el.querySelector<HTMLFormElement>(".rename")!;
  const input = form.querySelector<HTMLInputElement>(".name-input")!;
  const ext = e.fileName.match(/\.[A-Za-z0-9]{1,5}$/)?.[0] ?? "";
  form.dataset.ext = ext;
  input.value = ext ? e.fileName.slice(0, -ext.length) : e.fileName;
  form.hidden = false;
  el.querySelector<HTMLElement>(".name")!.hidden = true;
  input.focus();
  input.select();
}

function endRename(el: HTMLElement) {
  el.querySelector<HTMLFormElement>(".rename")!.hidden = true;
  el.querySelector<HTMLElement>(".name")!.hidden = false;
  el.querySelector<HTMLElement>('[data-action="rename"]')?.focus();
}

function removeEntry(id: number) {
  closePreview(id);
  entries.delete(id);
  picked.delete(id);
  element(id)?.remove();
  refreshView();
}

// ---- signals from the background -------------------------------------------------------------------------------------

function onSignal(signal: any) {
  const d = signal.data;
  switch (signal.type) {
    case "list":
      for (const e of d as Entry[])
        upsert(e);
      for (const id of [...entries.keys()])
        if (!(d as Entry[]).some(e => e.id === id))
          removeEntry(id);
      defaultView();
      break;
    case "entryAdded":
      upsert(d.entry);
      break;
    case "entryUpdated":
      if (entries.has(d.downloadId))
        upsert(d.entry);
      break;
    case "entryRemoved":
      removeEntry(d.downloadId);
      break;
    case "urlsAdded":
      urlsAdded(d);
      break;
    case "listing":
      if (d.tabId === activeTabId) {
        listed = d.entries;
        listedStarted = typeof d.started === "number" ? d.started : undefined;
        // A list page: show this tab, where the list of videos is, unless the user chose a view.
        if (!userPicked && view !== "tab" && listed.length && ![...entries.values()].some(e => e.tabId === activeTabId))
          view = "tab";
        refreshView();
      }
      break;
    case "preview":
      previewDone(d);
      break;
    case "progressChanged": {
      const e = entries.get(d.downloadId);
      const el = element(d.downloadId);
      if (e && el) {
        e.progress = d.progress;
        drawProgress(el, e);
        // The phase sets which buttons apply (no pause while the MP4 is written).
        if ((el.dataset.phase ?? "") !== (d.progress.phase ?? "")) {
          el.dataset.phase = d.progress.phase ?? "";
          draw(el, e);
        }
      }
      break;
    }
  }
}

// ---- start -----------------------------------------------------------------------------------------------------------

async function main() {
  // Test builds: the tests can remove APIs (caps.ts). Then draw again.
  await loadCaps(() => { for (const e of entries.values()) upsert(e); drawHistory(); });
  localize();
  try {
    applyTheme(String((await browser.storage.local.get("theme")).theme ?? ""));
  } catch { }

  // ?tab=<id> shows the items of that tab. Tests open the popup as a page, where the active tab is the popup.
  const param = Number(new URLSearchParams(location.search).get("tab"));
  if (Number.isInteger(param) && param > 0)
    activeTabId = param;
  else
    activeTabId = (await browser.tabs.query({ currentWindow: true, active: true }))[0]?.id;

  const tabs = [...document.querySelectorAll<HTMLElement>(".views [role=tab]")];
  for (const b of tabs) {
    b.addEventListener("click", () => setView(b.dataset.view as View));
    b.addEventListener("keydown", ev => {
      const i = tabs.indexOf(b);
      const next = ev.key === "ArrowRight" ? tabs[(i + 1) % tabs.length] : ev.key === "ArrowLeft" ? tabs[(i + tabs.length - 1) % tabs.length] : null;
      if (next) {
        ev.preventDefault();
        next.focus();
        setView(next.dataset.view as View);
      }
    });
  }
  wireSiteAccess();
  document.querySelector("#clearButton")!.addEventListener("click", () => {
    // Items that show and do not run: found, finished and failed items.
    for (const e of [...entries.values()])
      if (visible(e) && !ACTIVE.has(e.state)) {
        send("remove", { downloadId: e.id });
        removeEntry(e.id);
      }
  });
  const startShownIdle = () => startAll([...entries.values()].filter(e => visible(e) && e.state === S.IDLE && e.startable && !e.protected));
  document.querySelector("#downloadAll")!.addEventListener("click", startShownIdle);
  document.querySelector("#downloadPage")!.addEventListener("click", startShownIdle);
  document.querySelector("#selectAll")!.addEventListener("change", ev => {
    const on = (ev.target as HTMLInputElement).checked;
    for (const e of entries.values())
      if (visible(e)) {
        if (on) picked.add(e.id); else picked.delete(e.id);
        const box = element(e.id)?.querySelector<HTMLInputElement>(".pick");
        if (box) box.checked = on;
      }
    refreshView();
  });
  document.querySelector("#downloadSelected")!.addEventListener("click", () => {
    startAll([...picked].map(id => entries.get(id)!).filter(e => e && visible(e) && startable(e)));
    clearPicked();
  });
  document.querySelector("#removeSelected")!.addEventListener("click", () => {
    for (const id of [...picked]) {
      const e = entries.get(id);
      if (e && visible(e) && !ACTIVE.has(e.state)) {
        send("remove", { downloadId: id });
        removeEntry(id);
      }
    }
    clearPicked();
  });
  wireAddUrls();
  document.querySelector("#listingAll")!.addEventListener("click", () => send("listingResolve", { tabId: activeTabId, urls: [] }));
  document.querySelector("#listingAllDl")!.addEventListener("click", () => send("listingResolve", { tabId: activeTabId, urls: [], download: true }));
  document.querySelector("#showHidden")!.addEventListener("click", () => {
    showHidden = !showHidden;
    refreshView();
  });
  await wireBlockSite();
  document.querySelector("#clearHistory")!.addEventListener("click", () => {
    send("historyClear");
    history = [];
    drawHistory();
  });
  document.querySelector("#optionsButton")!.addEventListener("click", () => browser.runtime.openOptionsPage());

  try {
    showThumbs = (await browser.storage.local.get("thumbnails")).thumbnails !== false;
  } catch { }
  // A closed popup keeps no Blob. The background stops the previews of a closed port.
  addEventListener("pagehide", () => { for (const id of [...previews.keys()]) closePreview(id); });
  try {
    keepHistory = (await browser.storage.local.get("keepHistory")).keepHistory !== false;
    history = await loadHistory();
  } catch { }
  browser.storage.onChanged.addListener((changes: any, area: string) => {
    if (area !== "local")
      return;
    if (changes.keepHistory)
      keepHistory = changes.keepHistory.newValue !== false;
    if (changes.thumbnails) {
      showThumbs = changes.thumbnails.newValue !== false;
      for (const e of entries.values())
        upsert(e);
    }
    if (changes[HISTORY_KEY] || changes.keepHistory) {
      history = Array.isArray(changes[HISTORY_KEY]?.newValue) ? changes[HISTORY_KEY].newValue : changes[HISTORY_KEY] ? [] : history;
      drawHistory();
    }
  });
  drawHistory();
  connect();
}

// ---- detection off on a site (hiderules.ts) ------------------------------------------------------------------------

function siteName(): string {
  try { return normDomain(new URL(tabUrl!).hostname) ?? ""; } catch { return ""; }
}

function drawBlockSite() {
  const b = document.querySelector<HTMLButtonElement>("#blockSite")!;
  const name = siteName();
  b.hidden = !name || !/^https?:/i.test(tabUrl ?? "");
  b.setAttribute("aria-pressed", String(siteOff));
  b.title = t(siteOff ? "siteOn" : "siteOff", name);
  b.setAttribute("aria-label", b.title);
  b.querySelector("i")!.className = "fas " + (siteOff ? "fa-eye" : "fa-eye-slash");
  refreshView();
}

/** The button switches detection off or on for the site of the active tab. The background applies the change. */
async function wireBlockSite() {
  try { tabUrl = activeTabId !== undefined ? (await browser.tabs.get(activeTabId)).url : undefined; } catch { }
  const update = async () => {
    siteOff = isBlocked(await loadRules(), tabUrl);
    drawBlockSite();
  };
  document.querySelector("#blockSite")!.addEventListener("click", async () => {
    const rules = await loadRules();
    const name = siteName();
    if (!name)
      return;
    // On again: remove each entry that covers this host (also a parent domain).
    rules.blocked = siteOff ? rules.blocked.filter(d => !isBlocked({ ...rules, blocked: [d] }, tabUrl)) : [...rules.blocked, name];
    await saveRules(rules);
    notify(t(siteOff ? "siteOnDone" : "siteOffDone", name));
  });
  browser.storage.onChanged.addListener((changes: any, area: string) => { if (area === "local" && changes[RULES_KEY]) void update(); });
  await update().catch(() => { });
}

function clearPicked() {
  picked.clear();
  for (const box of panel.querySelectorAll<HTMLInputElement>(".pick"))
    box.checked = false;
  refreshView();
}

// ---- download from URL -------------------------------------------------------------------------------------------------

const addForm = () => document.querySelector<HTMLFormElement>("#addUrls")!;

/** http and https only. The background checks this again. */
function webUrl(text: string): boolean {
  try {
    return ["http:", "https:"].includes(new URL(text).protocol);
  } catch {
    return false;
  }
}

function showAddResult(text: string, bad: boolean) {
  const r = document.querySelector<HTMLElement>("#addUrlResult")!;
  r.textContent = text;
  r.classList.toggle("bad", bad);
}

function wireAddUrls() {
  const button = document.querySelector<HTMLElement>("#addUrlButton")!;
  const toggle = (open: boolean) => {
    addForm().hidden = !open;
    button.setAttribute("aria-expanded", String(open));
    if (open)
      document.querySelector<HTMLTextAreaElement>("#urlList")!.focus();
  };
  button.addEventListener("click", () => toggle(addForm().hidden));
  document.querySelector("#addUrlCancel")!.addEventListener("click", () => toggle(false));
  addForm().addEventListener("keydown", ev => { if (ev.key === "Escape") { ev.preventDefault(); toggle(false); button.focus(); } });
  addForm().addEventListener("submit", ev => {
    ev.preventDefault();
    const lines = document.querySelector<HTMLTextAreaElement>("#urlList")!.value.split(/\r?\n/).map(l => l.trim()).filter(Boolean);
    const referer = document.querySelector<HTMLInputElement>("#urlReferer")!.value.trim();
    const bad = lines.filter(l => !webUrl(l));
    if (lines.length === 0) {
      showAddResult(t("addUrlNone"), true);
      return;
    }
    if (referer && !webUrl(referer)) {
      showAddResult(t("addUrlBadReferer"), true);
      return;
    }
    if (bad.length > 0) {
      showAddResult(t("addUrlBad", bad.join("\n")), true);
      return;
    }
    showAddResult(t("addUrlChecking"), false);
    send("addUrls", { urls: lines, referer });
  });
}

function urlsAdded(r: { added: string[], refused: string[], unknown: string[] }) {
  const parts: string[] = [];
  if (r.added.length)
    parts.push(t("addUrlAdded", r.added.length));
  if (r.refused.length)
    parts.push(t("addUrlBad", r.refused.join("\n")));
  if (r.unknown.length)
    parts.push(t("addUrlUnknown", r.unknown.join("\n")));
  showAddResult(parts.join("\n"), r.added.length === 0);
  if (r.added.length) {
    document.querySelector<HTMLTextAreaElement>("#urlList")!.value = r.unknown.join("\n");
    // Pasted items belong to no tab.
    setView("all");
  }
}

// ---- access to websites ----------------------------------------------------------------------------------------
// Firefox MV3 can start without the host permission, and the user can withdraw it at any time.
// Then the background sees no requests. The banner asks for the grant. The click is the user action that the request needs.

const ALL_SITES = { origins: ["<all_urls>"] };

async function showSiteAccess() {
  let granted = true;
  const bar = document.querySelector<HTMLElement>("#siteAccess")!;
  try {
    granted = await browser.permissions.contains(ALL_SITES);
    bar.dataset.granted = String(granted);
  } catch (e) {
    // No permissions API (an old or unusual browser): do not show a button that cannot work.
    bar.dataset.error = String(e);
  }
  bar.hidden = granted;
}

function wireSiteAccess() {
  document.querySelector("#siteAccessGrant")!.addEventListener("click", () => {
    // No await before the call: the request needs the user action.
    browser.permissions.request(ALL_SITES).then(ok => {
      document.querySelector("#siteAccessResult")!.textContent = ok ? t("siteAccessReload") : t("siteAccessDenied");
      void showSiteAccess();
    }, () => { document.querySelector("#siteAccessResult")!.textContent = t("siteAccessDenied"); });
  });
  try {
    browser.permissions.onAdded.addListener(() => void showSiteAccess());
    browser.permissions.onRemoved.addListener(() => void showSiteAccess());
  } catch { }
  void showSiteAccess();
}

/** A new service worker closes the old port. Connect again. The background then sends the full list. */
function connect() {
  port = browser.runtime.connect({ name: "popup" });
  port.onMessage.addListener(onSignal);
  if (activeTabId !== undefined)
    send("listingGet", { tabId: activeTabId });
  port.onDisconnect.addListener(() => setTimeout(connect, 200));
}

void main();
