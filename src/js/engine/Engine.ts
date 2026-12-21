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

import { Downloadable } from "../Downloadable";
import type { CaptionsSpec } from "../../sites";
import { FileTypes } from "../FileTypes";
import { DownloadStates } from "../DownloadStates";
import { Log, LogType, safeFilename } from "../common";
import { listScratch, pruneScratch, removeFiles, removeScratch, scratchFiles } from "../loaders/Scratch";
import { setOutput } from "../output";
import { FileLoader } from "../loaders/file";
import { radioLimits } from "../loaders/radio";
import { makePreview, PreviewError, toBase64 } from "../loaders/preview";
import { EngineHost, hooks } from "./hooks";
import type { ActiveRecord, HistoryEntry, KeptState } from "../history";

declare const __STREAMDL_TEST__: boolean;

/** A response that the background detection marks as downloadable. */
export interface DetectedReq {
  id: string;
  source: string;
  referer: string | undefined;
  tabId: number;
  tabTitle?: string;
  fileType: FileTypes;
  /** How it was found: "media"/"xhr"/"other" (request type), "dom" (media element), "inline" or "api". */
  via?: string;
  /** Total size from the response headers, if known. */
  size?: number;
  /** Other URLs of the same file (the URL before a redirect). */
  aliases?: string[];
  /** Files with the same key in one tab are one item with qualities (site rule or the <source> list of one element). */
  groupKey?: string;
  /** Name of the quality in a group. */
  label?: string;
  /** Preferred audio languages: the page language, then the browser language. */
  langs?: string[];
  /** The site rule gives a captions API for the page (see SiteRule.captions). */
  captions?: CaptionsSpec;
}

/** A listed item, as `exportTabs` stores it. */
export interface TabRecord {
  req: DetectedReq;
  /** Later detections of the same group (qualities of one media element). */
  joined?: DetectedReq[];
  thumb?: string;
  thumbRank?: number;
  /** The user's choices: only when the user changed the tracks. */
  user?: { fileName: string, video: number, audio: number, subtitle: number, format?: string, audioOnly?: boolean, separate?: boolean };
}

/** What the engine knows of the pages (not of the downloads that run: ActiveRecord). Stored in storage.session. */
export interface TabsState {
  items: TabRecord[];
  /** Tab id and time of the MediaSource and EME marks. */
  mse: [number, number][];
  drm: [number, number][];
}

/** These states use one of the `maxDownloads` slots. */
const ACTIVE = new Set([DownloadStates.INITIALIZING, DownloadStates.STARTED]);
/** These states have data that a new engine cannot get back. Engine.persist stores them. */
const RUNNING = new Set([DownloadStates.INITIALIZING, DownloadStates.STARTED, DownloadStates.PAUSED, DownloadStates.QUEUED]);
export const INTERRUPTED_ERROR = "Interrupted: the download engine stopped (browser or extension restart). Retry to download again.";
/** State names (ActiveRecord.state) of a download that ran, not paused. */
const RUNNING_NAMES = new Set(["INITIALIZING", "STARTED", "QUEUED"]);
const INTERRUPTED_LIVE = "Interrupted: the download engine stopped during a live recording. Retry records it again.";
const DAY_MS = 86_400_000;
const FILE_TYPES = new Set([FileTypes.VIDEO_FILE, FileTypes.AUDIO_FILE]);
const STREAM_TYPES = new Set([FileTypes.VIDEO_M3U8_REMOTE, FileTypes.VIDEO_M3U8_INLINE, FileTypes.VIDEO_DASH_XML, FileTypes.VIDEO_DASH_JSON]);
/** Smaller media files are tracking pixels, ad beacons, UI sounds or probes (settings: minFileSize). */
export const MIN_FILE_SIZE = 64 * 1024;
/** Players change the query with history.replaceState while they load. Items this new stay after such a change. */
export const SPA_GRACE_MS = 2000;
/** A thumbnail can come before its item (the size check runs). It waits this long, at most THUMB_WAIT_COUNT per tab. */
const THUMB_WAIT_MS = 60_000;
const THUMB_WAIT_COUNT = 8;
/** Rank of a thumbnail source: a poster of the element first, then a frame of it, then og:image of the page. */
const THUMB_RANK: Record<string, number> = { poster: 2, frame: 1, page: 0 };

/** Removes query and fragment. Players sign URLs again, but the path identifies the resource. */
function norm(url: string): string {
  try {
    const u = new URL(url);
    return u.origin + u.pathname;
  } catch {
    return url;
  }
}

/** File name of a URL. Mirrors and the URL before a redirect keep it. */
function fileBase(url: string): string {
  try {
    return decodeURIComponent(new URL(url).pathname.split("/").pop() ?? "").toLowerCase();
  } catch {
    return url;
  }
}

function errStr(e: unknown): string {
  return e instanceof Error ? `${e.name}: ${e.message}\n${e.stack ?? ""}` : String(e);
}

/** Owns all Downloadables and their commands. It does not depend on where it runs (see EngineHost). */
export class Engine {
  Downloadables: Downloadable[] = [];
  /** Playlists and segments of a listed item (url -> item id). They must not show as items again. */
  private claimed = new Map<string, number>();
  /** Tabs that play through MediaSource (blob: src). Files that scripts fetch there are segments. */
  private mseTabs = new Map<number, number>();
  /** Tabs that use EME (MediaKeys attached). Their streams are marked as possibly DRM-protected. */
  private drmTabs = new Map<number, number>();
  private queue: Promise<unknown> = Promise.resolve();
  /** Thumbnails that wait for their item (tab -> list). Memory only. */
  private thumbsWaiting = new Map<number, { urls: string[], data: string, kind: string, at: number }[]>();
  /** Running previews: token -> abort and item id. */
  private previews = new Map<string, { stop: AbortController, id: number }>();
  /** Resolves when the downloads of an earlier engine are in the list. Commands wait for it. */
  readonly ready: Promise<void>;

  constructor(host: EngineHost) {
    hooks.host = host;
    this.ready = this.recover().catch(e => Log(LogType.ERROR, "#ENGINE", "recovery failed: " + errStr(e)));
  }

  /** Makes an item. State changes update the queue, the stored state and the history. */
  private makeItem(id: number, source: string, tabId: number, type: FileTypes, referer: string | undefined): Downloadable {
    let last: DownloadStates | undefined;
    const d: Downloadable = new Downloadable(id, source, tabId, type, referer, (type, data) => {
      hooks.host.emit({ type, data });
      if (type !== "entryUpdated")
        return;
      const state: DownloadStates = data.entry.state;
      // A download ended or paused, so a queued download can start.
      if (!ACTIVE.has(state))
        this.schedulePump();
      if (state === last)
        return;
      last = state;
      this.persist();
      if (state === DownloadStates.COMPLETED || state === DownloadStates.STOPPED)
        this.record(d, "completed");
      else if (state === DownloadStates.FAILED)
        this.record(d, "failed");
    });
    d.loader.emitter.on("kept", () => this.persist(200));
    return d;
  }

  /**
   * The previous engine (offscreen document or background page) stopped while downloads ran.
   * Each download comes back as a FAILED item. If its scratch data is kept, Retry continues it (Engine.start).
   * Scratch of other items, and data over the age or size limit, is removed. No history entry yet: it comes at the end.
   */
  private async recover() {
    const list = await hooks.host.loadActive();
    let days = 7, maxMB = 2048;
    try {
      const st = await hooks.host.getSettings();
      days = st.keepPartialDays ?? days;
      maxMB = st.keepPartialMB ?? maxMB;
    } catch { }
    const now = Date.now();
    const keep = list.filter(r => r.kept && now - r.kept.at < days * DAY_MS).sort((a, b) => b.kept!.at - a.kept!.at).map(r => r.kept!.scratch);
    const files = await pruneScratch(keep, maxMB * 1024 * 1024);
    for (const rec of list) {
      let d: Downloadable;
      try {
        d = this.makeItem(this.Downloadables.length, rec.source, rec.tabId, rec.type, rec.referer);
      } catch (e) {
        Log(LogType.ERROR, "#ENGINE", "could not recover " + rec.source + ": " + errStr(e));
        continue;
      }
      d.via = rec.via ?? "";
      d.tabTitle = rec.tabTitle;
      d.needsFetch = true;
      d.interrupted = true;
      d.restore = { fileName: rec.fileName, selected: rec.selected };
      d.loader.fileName = rec.fileName || d.loader.fileName;
      // It ran (not paused) when the engine stopped: an event page wake-up continues it (autoResume).
      d.autoResume = !rec.live && (rec.auto === true || RUNNING_NAMES.has(rec.state));
      const f = rec.kept && files.get(rec.kept.scratch);
      if (rec.kept && f)
        this.setKept(d, rec.kept, f);
      else
        d.loader.error = rec.live ? INTERRUPTED_LIVE : INTERRUPTED_ERROR;
      this.Downloadables.push(d);
      d.announced = true;
      d.state = DownloadStates.FAILED;
      // After the FAILED state: the history gets the run when it ends, not now.
      d.startedAt = rec.startedAt ?? now;
      hooks.host.emit({ type: "entryAdded", data: { downloadId: d.id, entry: d.serialize() } });
      Log(LogType.WARN, "#" + d.id, "RECOVERED as interrupted (was " + rec.state + (d.kept ? ", can continue" : "") + "): " + rec.source);
    }
    this.persist();
  }

  /**
   * Notes the kept data of an interrupted item, with the counts of the files that are still there.
   * Other files (segments in flight, remux pieces) are of no use, so they go.
   */
  private setKept(d: Downloadable, k: KeptState, files: Map<string, number>) {
    let done = 0, total = 0, bytes = 0;
    const used = new Set<string>();
    for (const t of k.tracks) {
      total += t.count;
      for (const [, id, size] of t.done)
        if (files.get(id + ".seg") === size) {
          done++;
          bytes += size;
          used.add(id + ".seg");
        }
    }
    if (k.file) {
      bytes += files.get(k.file.id + ".seg") ?? 0;
      used.add(k.file.id + ".seg");
    }
    void removeFiles(k.scratch, [...files.keys()].filter(f => !used.has(f)));
    d.kept = { ...k, bytes };
    d.keptCount = { done, total };
    d.loader.error = `Interrupted, can resume (${done} of ${total} segments, ${(bytes / 1e6).toFixed(1)} MB kept)`;
  }

  /** Deletes the kept data of an item. Its next start is from zero. */
  private async dropKept(d: Downloadable) {
    const k = d.kept;
    if (!k)
      return;
    d.kept = d.keptCount = undefined;
    if (d.state === DownloadStates.FAILED && d.interrupted)
      d.loader.error = INTERRUPTED_ERROR;
    d.update();
    await removeScratch(k.scratch);
  }

  private persistChain: Promise<unknown> = Promise.resolve();
  private persistTimer?: ReturnType<typeof setTimeout>;
  /**
   * Stores the running and interrupted downloads. One write for a group of changes, in sequence.
   * `delay`: a complete segment waits a little, so a fast download does not write for each segment.
   */
  private persist(delay = 0) {
    this.persistTimer ??= setTimeout(() => {
      this.persistTimer = undefined;
      const list: ActiveRecord[] = this.Downloadables.filter(d => d && d.announced && (RUNNING.has(d.state) || d.interrupted)).map(d => ({
        source: d.source, type: d.type, referer: d.referer, tabId: d.tabId, tabTitle: d.tabTitle,
        fileName: d.restore?.fileName ?? d.loader.fileName,
        selected: d.restore?.selected ?? {
          video: d.loader.videoTrackSelected, audio: d.loader.audioTrackSelected, subtitle: d.loader.subtitleSelected,
          format: d.loader.output.container, audioOnly: d.loader.output.audioOnly, separate: d.loader.output.separate
        },
        via: d.via, state: d.interrupted ? "INTERRUPTED" : DownloadStates[d.state],
        startedAt: d.startedAt, live: d.loader.isLive() || undefined,
        auto: (d.interrupted && d.autoResume) || undefined,
        kept: d.kept ?? d.loader.keptState()
      }));
      this.persistChain = this.persistChain.then(() => hooks.host.saveActive(list))
        .catch(e => Log(LogType.WARN, "#ENGINE", "could not store the running downloads: " + errStr(e)));
    }, delay);
  }

  /** Adds the end of a download to the history. Only downloads that ran, one entry for each run. */
  private record(d: Downloadable, state: HistoryEntry["state"]) {
    if (d.startedAt === undefined)
      return;
    d.startedAt = undefined;
    const e = d.serialize();
    const entry: HistoryEntry = {
      id: Date.now().toString(36) + "-" + d.id + "-" + Math.random().toString(36).slice(2, 6),
      title: d.tabTitle || d.loader.fileName, url: d.source, page: d.referer, date: Date.now(),
      size: state === "completed" ? e.size : null, fileName: d.loader.fileName, state,
      ...(state === "completed" && (d.loader.savedNames?.length ?? 0) > 1 && { fileNames: d.loader.savedNames }),
      error: state === "failed" ? d.loader.error : "", downloadId: state === "completed" ? d.loader.downloadId : undefined,
      type: d.type, selected: e.selected
    };
    hooks.host.addHistory(entry).catch(err => Log(LogType.WARN, "#" + d.id, "could not add to the history: " + errStr(err)));
  }

  /** Gets the playlist data of an item that has none (recovered, or from the history). False when this fails. */
  private async prepare(d: Downloadable): Promise<boolean> {
    d.needsFetch = false;
    d.loader.error = "";
    d.state = DownloadStates.FETCHING;
    try {
      await hooks.host.setReferer([d.source], d.referer);
    } catch (e) {
      Log(LogType.WARN, "#" + d.id, "could not set the Referer for " + d.source + ": " + errStr(e));
    }
    await d.start0(d.tabTitle);
    if (d.state === DownloadStates.FAILED) {
      d.needsFetch = true;
      return false;
    }
    const r = d.restore;
    d.restore = undefined;
    if (r?.fileName)
      d.loader.fileName = r.fileName;
    if (r?.selected)
      this.select(d.id, r.selected.video, r.selected.audio, r.selected.subtitle, r.selected.format, r.selected.audioOnly, r.selected.separate);
    const key = norm(d.source);
    for (const u of d.loader.claimedUrls())
      if (norm(u) !== key && !this.claimed.has(norm(u)))
        this.claimed.set(norm(u), d.id);
    d.update();
    return true;
  }

  /** Downloads a history entry again. It uses a listed item with the same URL that does not run. */
  private async redownload(h: HistoryEntry): Promise<number> {
    const key = norm(h.url);
    let d = this.Downloadables.find(x => x && x.announced && norm(x.source) === key && !RUNNING.has(x.state) && x.state !== DownloadStates.FETCHING);
    if (!d) {
      d = this.makeItem(this.Downloadables.length, h.url, -1, h.type, h.page);
      d.via = "history";
      d.tabTitle = h.title;
      d.needsFetch = true;
      d.restore = { fileName: h.fileName, selected: h.selected };
      d.loader.fileName = h.fileName || d.loader.fileName;
      this.Downloadables.push(d);
      d.announced = true;
      hooks.host.emit({ type: "entryAdded", data: { downloadId: d.id, entry: d.serialize() } });
      Log(LogType.SUCCESS, "#" + d.id, "LISTING (from the history) " + h.url);
      // A new item is in state FETCHING. start() does not prepare such an item.
      if (!await this.prepare(d))
        return d.id;
    }
    await this.start(d);
    return d.id;
  }

  /** Processes one detection at a time, so a master playlist claims its variants before they arrive. */
  detected(req: DetectedReq): Promise<void> {
    const run = this.queue.then(() => this.add(req)).catch(e => Log(LogType.ERROR, req.id, "detected() threw: " + errStr(e)));
    this.queue = run;
    return run;
  }

  private async minFileSize(): Promise<number> {
    try {
      const v = Number((await hooks.host.getSettings() as any).minFileSize);
      return Number.isFinite(v) && v >= 0 ? v : MIN_FILE_SIZE;
    } catch {
      return MIN_FILE_SIZE;
    }
  }

  /** The item of tab `tabId` that has the URL key `key` (its URL, a URL before a redirect, or a quality). */
  private listed(tabId: number, keys: string[]): Downloadable | undefined {
    return this.Downloadables.find(d => d && d.tabId == tabId && keys.some(k => norm(d.source) == k || d.aliases.has(k)));
  }

  /** Adds a file to the item of its group as one more quality. False when there is no such item. */
  private joinGroup(req: DetectedReq, keys: string[]): boolean {
    const g = this.Downloadables.find(d => d && d.tabId === req.tabId && d.groupKey === req.groupKey && d.type === req.fileType
      && this.inactive(d) && !d.interrupted && d.loader instanceof FileLoader);
    if (!g)
      return false;
    const loader = g.loader as FileLoader;
    const base = fileBase(req.source);
    keys.forEach(k => g.aliases.add(k));
    g.joined.push(req);
    if (loader.variantUrls().some(u => fileBase(u) === base)) {
      Log(LogType.TRACE, req.id, "SKIP (same file as a quality of #" + g.id + ") " + req.source);
      return true;
    }
    const i = loader.addVariant(req.source, req.label ?? "", g.label ?? "");
    Log(LogType.SUCCESS, req.id, `GROUP: quality "${loader.getVideoStreamNames()[i]}" of #${g.id} (${req.groupKey}) ${req.source}`);
    g.update();
    return true;
  }

  private async add(req: DetectedReq) {
    const key = norm(req.source);
    const keys = [key, ...(req.aliases ?? []).map(norm).filter(a => a !== key)];
    // One item for each resource and tab. Segments and variants of a listed item never show as items.
    if (keys.some(k => this.claimed.has(k)) || this.listed(req.tabId, keys)) {
      Log(LogType.TRACE, req.id, "SKIP (already listed in this tab or part of a listed playlist)");
      return;
    }
    const isFile = FILE_TYPES.has(req.fileType);
    if (isFile && req.via == "xhr" && this.mseTabs.has(req.tabId)) {
      Log(LogType.TRACE, req.id, "SKIP (file fetched by script on a MediaSource page: a segment) " + req.source);
      return;
    }
    if (isFile && req.groupKey && this.joinGroup(req, keys))
      return;
    const minSize = isFile ? await this.minFileSize() : 0;
    if (isFile && req.size !== undefined && req.size >= 0 && req.size < minSize) {
      Log(LogType.TRACE, req.id, `SKIP (small file, ${req.size} < ${minSize} bytes) ` + req.source);
      return;
    }
    const id = this.Downloadables.length;
    let d: Downloadable;
    try {
      d = this.makeItem(id, req.source, req.tabId, req.fileType, req.referer);
    } catch (e) {
      Log(LogType.ERROR, req.id, "Downloadable constructor threw for " + req.source + ": " + errStr(e));
      return;
    }
    d.via = req.via ?? "";
    d.req = req;
    d.drmPage = STREAM_TYPES.has(req.fileType) && this.drmTabs.has(req.tabId);
    d.groupKey = req.groupKey;
    d.label = req.label;
    d.langs = req.langs;
    d.captions = req.captions;
    keys.slice(1).forEach(k => d.aliases.add(k));
    try {
      await hooks.host.setReferer([req.source], req.referer);
    } catch (e) {
      Log(LogType.WARN, req.id, "could not set the Referer for " + req.source + ": " + errStr(e));
    }
    if (isFile && req.size === undefined) {
      // Size unknown (found in the page, or no Content-Length): check it first, so tiny files never show.
      this.Downloadables.push(d);   // keeps the id, but does not show the item yet
      await d.start0(req.tabTitle);
      const size = d.loader.progress.totalBytes;
      if (d.state == DownloadStates.FAILED || (size >= 0 && size < minSize)) {
        Log(LogType.TRACE, req.id, d.state == DownloadStates.FAILED ? "SKIP (not reachable) " + req.source : `SKIP (small file, ${size} < ${minSize} bytes) ` + req.source);
        d.destroy();
        delete this.Downloadables[id];
        return;
      }
      // A link that redirects to a file that is already listed (archive.org, media.ccc.de mirrors).
      if (this.redirectKnown(d)) {
        d.destroy();
        delete this.Downloadables[id];
        return;
      }
      this.waitingThumbs(d);
      d.announced = true;
      hooks.host.emit({ type: "entryAdded", data: { downloadId: id, entry: d.serialize() } });
      Log(LogType.SUCCESS, req.id, "LISTING", { source: req.source, type: req.fileType, via: req.via, size });
      return;
    }
    this.Downloadables.push(d);
    this.waitingThumbs(d);
    d.announced = true;
    hooks.host.emit({ type: "entryAdded", data: { downloadId: id, entry: d.serialize() } });
    Log(LogType.SUCCESS, req.id, "LISTING", req.fileType !== FileTypes.VIDEO_M3U8_INLINE && { source: req.source, type: req.fileType, via: req.via });
    await d.start0(req.tabTitle);
    if (isFile)
      this.redirectKnown(d);
    // Do not claim its own URL. The same playlist in another tab is an item of that tab.
    for (const u of d.loader.claimedUrls())
      if (norm(u) !== key && !this.claimed.has(norm(u)))
        this.claimed.set(norm(u), id);
  }

  /** Notes the URL after redirects of a file. True when another item of the tab has that URL already. */
  private redirectKnown(d: Downloadable): boolean {
    const final = d.loader instanceof FileLoader && d.loader.finalUrl ? norm(d.loader.finalUrl) : "";
    if (!final || final === norm(d.source))
      return false;
    const other = this.Downloadables.find(x => x && x !== d && x.announced && x.tabId === d.tabId && (norm(x.source) === final || x.aliases.has(final)));
    if (other) {
      other.aliases.add(norm(d.source));
      Log(LogType.TRACE, "#" + d.id, `SKIP (redirects to #${other.id}, the same file) ${d.source}`);
      return true;
    }
    d.aliases.add(final);
    return false;
  }

  remove(id: number) {
    const d = this.Downloadables[id];
    if (!d)
      return;
    if (RUNNING.has(d.state) || d.interrupted)
      this.record(d, "cancelled");
    void this.dropKept(d);
    this.stopPreviews(id);
    d.destroy();
    delete this.Downloadables[id];
    for (const [u, owner] of this.claimed)
      if (owner === id)
        this.claimed.delete(u);
    hooks.host.emit({ type: "entryRemoved", data: { downloadId: id, tabId: d.tabId } });
    this.persist();
  }

  /** Stops a download and deletes its data (back to IDLE). */
  private async cancel(d: Downloadable) {
    if (RUNNING.has(d.state) || d.interrupted)
      this.record(d, "cancelled");
    await this.dropKept(d);
    d.interrupted = false;
    d.autoResume = false;
    await d.cancelDownload();
    this.persist();
  }

  private inactive(d: Downloadable): boolean {
    return [DownloadStates.FETCHING, DownloadStates.IDLE, DownloadStates.FAILED].includes(d.state);
  }

  /**
   * The tab loaded a new page. Forgets its page state and removes its items that were not downloaded.
   * `spa`: only the URL changed (pushState/replaceState). Then items of the last SPA_GRACE_MS stay,
   * but not the sources of media elements that the old page removed (`gone`).
   * `before`: start time of the change. What came at or after it is of the new page and stays.
   */
  private clearTab(tabId: number, spa = false, gone: string[] = [], before = Infinity) {
    if ((this.mseTabs.get(tabId) ?? -Infinity) < before)
      this.mseTabs.delete(tabId);
    if ((this.drmTabs.get(tabId) ?? -Infinity) < before)
      this.drmTabs.delete(tabId);
    const thumbs = (this.thumbsWaiting.get(tabId) ?? []).filter(w => w.at >= before);
    if (thumbs.length)
      this.thumbsWaiting.set(tabId, thumbs);
    else
      this.thumbsWaiting.delete(tabId);
    for (const d of this.Downloadables)
      if (d && d.tabId === tabId && this.inactive(d) && !d.interrupted) {
        if (d.foundAt >= before) {
          Log(LogType.TRACE, "#" + d.id, "KEEP (found after the page change started) " + d.source);
          continue;
        }
        if (spa && Date.now() - d.foundAt < SPA_GRACE_MS && !gone.some(u => norm(u) === norm(d.source) || d.aliases.has(norm(u)))) {
          Log(LogType.TRACE, "#" + d.id, "KEEP (found just before the URL change) " + d.source);
          continue;
        }
        Log(LogType.TRACE, "#" + d.id, "REMOVE (tab navigated) " + d.source);
        this.remove(d.id);
      }
  }

  /** The site rule of the page is known now. Items of the tab that came first get its captions API. */
  private async captions(tabId: number, spec: CaptionsSpec) {
    for (const d of this.Downloadables)
      if (d && d.tabId === tabId && !d.captions && STREAM_TYPES.has(d.type) && !d.restore && this.inactive(d)) {
        d.captions = spec;
        // Not fetched yet: start0 adds them after the fetch.
        if (d.loader.fetched) {
          await d.loader.addCaptions(spec);
          d.update();
        }
      }
  }

  /** The page language is known now. Items of the tab that the user did not change get the audio track in it. */
  private langs(tabId: number, langs: string[]) {
    for (const d of this.Downloadables)
      if (d && d.tabId === tabId && !d.userSelected && this.inactive(d)) {
        d.langs = langs;
        if (d.loader.fetched && !d.restore) {
          d.loader.preferLanguage(langs);
          d.update();
        }
      }
  }

  /** The page plays a MediaSource (blob:) stream. Files that scripts of this tab fetch are its segments. */
  private mse(tabId: number) {
    this.mseTabs.set(tabId, Date.now());
    for (const d of this.Downloadables)
      if (d && d.tabId === tabId && d.via == "xhr" && FILE_TYPES.has(d.type) && this.inactive(d)) {
        Log(LogType.TRACE, "#" + d.id, "REMOVE (segment of a MediaSource player) " + d.source);
        this.remove(d.id);
      }
  }

  /** The page attached MediaKeys (EME). Marks its streams. Nothing is decrypted or bypassed. */
  private drm(tabId: number) {
    this.drmTabs.set(tabId, Date.now());
    for (const d of this.Downloadables)
      if (d && d.tabId === tabId && STREAM_TYPES.has(d.type) && !d.drmPage) {
        d.drmPage = true;
        d.update();
      }
  }

  /**
   * A thumbnail from the page. `urls`: the sources of its media element. None: a blob (MediaSource) element,
   * whose stream items get it, or og:image (kind "page"), which all items of the tab get. A higher rank replaces.
   */
  private thumb(tabId: number, urls: string[], data: string, kind: string) {
    const keys = urls.map(norm);
    for (const d of this.Downloadables)
      if (d && d.tabId === tabId && this.setThumb(d, keys, data, kind))
        d.update();
    const now = Date.now();
    const list = (this.thumbsWaiting.get(tabId) ?? []).filter(w => now - w.at < THUMB_WAIT_MS);
    list.push({ urls: keys, data, kind, at: now });
    this.thumbsWaiting.set(tabId, list.slice(-THUMB_WAIT_COUNT));
  }

  /** A new page title for the items of a tab that wait and that the user did not rename. */
  private async retitle(tabId: number, title: string, sources?: string[]) {
    let changed = false;
    for (const d of this.Downloadables)
      // The title of the tab is not the title of an item that came from another page (via "listing"), unless that page is meant.
      if (d && d.tabId === tabId && d.announced && (sources ? sources.some(u => norm(u) === norm(d.source)) : !d.via.startsWith("listing")) && await d.retitle(title))
        changed = true;
    if (changed)
      this.persist();
  }

  private setThumb(d: Downloadable, keys: string[], data: string, kind: string): boolean {
    const rank = THUMB_RANK[kind] ?? 0;
    const fits = keys.length > 0 ? keys.some(k => norm(d.source) === k || d.aliases.has(k)) : kind === "page" || STREAM_TYPES.has(d.type);
    if (!fits || rank <= d.thumbRank)
      return false;
    d.thumb = data;
    d.thumbRank = rank;
    return true;
  }

  /** A new item gets the thumbnails that came before it. */
  private waitingThumbs(d: Downloadable) {
    const now = Date.now();
    for (const w of this.thumbsWaiting.get(d.tabId) ?? [])
      if (now - w.at < THUMB_WAIT_MS)
        this.setThumb(d, w.urls, w.data, w.kind);
  }

  /** The user switched thumbnails off: forget all of them. */
  private clearThumbs() {
    this.thumbsWaiting.clear();
    for (const d of this.Downloadables)
      if (d?.thumb) {
        d.thumb = undefined;
        d.thumbRank = -1;
        d.update();
      }
  }

  /**
   * A short MP4 of the selected quality for the popup (loaders/preview.ts), as base64.
   * `token` names the request: the popup stops it with previewStop, and a closed popup stops all of its previews.
   */
  private async preview(d: Downloadable, token: string, maxBytes?: number): Promise<any> {
    const names = d.loader.getVideoStreamNames();
    if (names[d.loader.videoTrackSelected]?.includes("[DRM]") || d.loader.getAudioStreamNames()[d.loader.audioTrackSelected]?.includes("[DRM]"))
      return { ok: false, code: "drm", message: "DRM-protected: no preview" };
    if (!d.loader.fetched || d.type === FileTypes.ENC1_REF || d.type === FileTypes.ENC1_SOURCE)
      return { ok: false, code: "none", message: "nothing to preview" };
    this.previews.get(token)?.stop.abort();
    const stop = new AbortController();
    this.previews.set(token, { stop, id: d.id });
    try {
      const bytes = await makePreview(d.loader, stop.signal, maxBytes);
      Log(LogType.TRACE, "#" + d.id, "PREVIEW " + bytes.length + " bytes");
      return { ok: true, size: bytes.length, data: toBase64(bytes) };
    } catch (e: any) {
      if (stop.signal.aborted)
        return { ok: false, code: "stopped", message: "stopped" };
      Log(LogType.WARN, "#" + d.id, "preview failed: " + errStr(e));
      return { ok: false, code: e instanceof PreviewError ? e.code : "failed", message: String(e?.message ?? e) };
    } finally {
      if (this.previews.get(token)?.stop === stop)
        this.previews.delete(token);
    }
  }

  private stopPreviews(id: number) {
    for (const [token, p] of this.previews)
      if (p.id === id) {
        p.stop.abort();
        this.previews.delete(token);
      }
  }

  /**
   * The items that a new event page needs again: what was found, but does not run (running and interrupted items
   * come back by `recover`). With the tabs that play MediaSource or EME, and the user's choices for each item.
   */
  exportTabs(): TabsState {
    const items: TabRecord[] = [];
    for (const d of this.Downloadables) {
      if (!d || !d.announced || !d.req || RUNNING.has(d.state) || d.interrupted)
        continue;
      const l = d.loader;
      items.push({
        req: d.req, joined: d.joined.length ? d.joined : undefined,
        thumb: d.thumb, thumbRank: d.thumb ? d.thumbRank : undefined,
        user: d.userSelected && l.fetched ? {
          fileName: l.fileName, video: l.videoTrackSelected, audio: l.audioTrackSelected, subtitle: l.subtitleSelected,
          format: l.output.container, audioOnly: l.output.audioOnly, separate: l.output.separate
        } : undefined
      });
    }
    return { items, mse: [...this.mseTabs], drm: [...this.drmTabs] };
  }

  /**
   * Lists the items of `exportTabs` again, for the tabs that still exist. The playlists are read again.
   * A running download of the old engine is an item already (`recover`): its detection is skipped as a duplicate.
   */
  async importTabs(s: TabsState, tabs: number[]): Promise<number> {
    const live = new Set(tabs);
    for (const [tab, at] of s.mse ?? [])
      if (live.has(tab)) this.mseTabs.set(tab, at);
    for (const [tab, at] of s.drm ?? [])
      if (live.has(tab)) this.drmTabs.set(tab, at);
    let n = 0;
    for (const rec of s.items ?? []) {
      if (rec.req.tabId >= 0 && !live.has(rec.req.tabId))
        continue;
      await this.detected(rec.req);
      const keys = [norm(rec.req.source), ...(rec.req.aliases ?? []).map(norm)];
      const d = this.listed(rec.req.tabId, keys);
      if (!d)
        continue;
      n++;
      for (const j of rec.joined ?? [])
        await this.detected(j);
      if (rec.thumb) {
        d.thumb = rec.thumb;
        d.thumbRank = rec.thumbRank ?? 0;
      }
      const u = rec.user;
      if (u && d.loader.fetched && !d.interrupted) {
        d.userSelected = true;
        this.select(d.id, u.video, u.audio, u.subtitle, u.format, u.audioOnly, u.separate);
        d.loader.fileName = u.fileName || d.loader.fileName;
      }
      d.update();
    }
    return n;
  }

  /**
   * An event page woke up: downloads that ran when the earlier page stopped continue from their kept data.
   * Items that were paused, and items without kept data (they would start from zero), wait for the user.
   */
  async autoResume(run = true): Promise<number> {
    let n = 0;
    for (const d of this.Downloadables) {
      if (!d || !d.interrupted || !d.autoResume)
        continue;
      // The browser started: the user decides. Forget the mark.
      if (!run) {
        d.autoResume = false;
        continue;
      }
      Log(LogType.WARN, "#" + d.id, "RESUME at wake-up" + (d.kept ? "" : " (no kept data, from zero)") + ": " + d.source);
      try {
        await this.start(d);
        n++;
      } catch (e) {
        Log(LogType.ERROR, "#" + d.id, "resume at wake-up failed: " + errStr(e));
      }
      // One try. If it fails, the item stays interrupted and the user decides.
      d.autoResume = false;
    }
    this.persist();
    return n;
  }

  /** For the keepalive of the event page: items that work now (including the playlist reads) and items that wait for a wake-up. */
  busy(): { running: number, pending: number, previews: number } {
    const items = this.Downloadables.filter(Boolean);
    return {
      // A paused download waits for the user and its data is kept: a stop of the page costs nothing.
      running: items.filter(d => (RUNNING.has(d.state) && d.state !== DownloadStates.PAUSED) || d.state === DownloadStates.FETCHING).length,
      pending: items.filter(d => d.interrupted && d.autoResume).length,
      previews: this.previews.size
    };
  }

  /** Runs after the detections in the queue, so a page change does not race its own items. */
  private queued(f: () => void): Promise<void> {
    const run = this.queue.then(f).catch(e => Log(LogType.ERROR, "#ENGINE", "queued op threw: " + errStr(e)));
    this.queue = run;
    return run;
  }

  private item(id: number): Downloadable {
    const d = this.Downloadables[id];
    if (!d)
      throw new Error("no such item: " + id);
    return d;
  }

  private async maxDownloads(): Promise<number> {
    try {
      return Math.max(1, Number((await hooks.host.getSettings()).maxDownloads) || 3);
    } catch {
      return 3;
    }
  }

  private activeCount(): number {
    return this.Downloadables.filter(d => d && ACTIVE.has(d.state)).length;
  }

  /** Starts or resumes a download. Queues it when `maxDownloads` downloads run. */
  private async start(d: Downloadable) {
    if (d.needsFetch && d.state !== DownloadStates.FETCHING && !await this.prepare(d))
      return;
    if (ACTIVE.has(d.state) || d.state == DownloadStates.FETCHING || d.state == DownloadStates.QUEUED)
      return;
    if (d.kept && !await this.restoreKept(d))
      return;
    // The limit is read first: the check and the start have no await between them (several starts in a row must not all pass).
    const max = await this.maxDownloads();
    if (d.state != DownloadStates.PAUSED && this.activeCount() >= max) {
      Log(LogType.TRACE, "#" + d.id, "QUEUED (maximum number of downloads running)");
      d.queue();
      return;
    }
    d.startDownload();
  }

  /**
   * Gives the kept data of an interrupted item to its loader, which continues it as after a pause.
   * A changed playlist, a live stream or missing data: the download starts from zero, and `notice` tells why.
   * False when the item changed state in the meantime.
   */
  private async restoreKept(d: Downloadable): Promise<boolean> {
    const k = d.kept!;
    d.kept = d.keptCount = undefined;
    d.notice = undefined;
    const why = await d.loader.restoreKept(k);
    if (why) {
      d.notice = why;
      Log(LogType.WARN, "#" + d.id, "cannot continue (" + why + "): the download starts from zero");
      await removeScratch(k.scratch);
    }
    return d.state !== DownloadStates.FETCHING && !ACTIVE.has(d.state) && d.state !== DownloadStates.QUEUED;
  }

  /** Options page: deletes the kept data of all interrupted downloads. Returns the number of items. */
  private async clearKept(): Promise<number> {
    const items = this.Downloadables.filter(d => d?.kept);
    for (const d of items)
      await this.dropKept(d);
    this.persist();
    return items.length;
  }

  private pumpTimer?: ReturnType<typeof setTimeout>;
  private schedulePump() {
    this.pumpTimer ??= setTimeout(() => { this.pumpTimer = undefined; void this.pump(); }, 0);
  }

  /** Starts queued downloads (oldest first) while slots are free. */
  private async pump() {
    const max = await this.maxDownloads();
    for (const d of this.Downloadables)
      if (d && d.state == DownloadStates.QUEUED && this.activeCount() < max)
        d.startDownload();
  }

  private rename(d: Downloadable, fileName: string) {
    const old = d.loader.fileName;
    const ext = old.match(/\.[A-Za-z0-9]{1,5}$/)?.[0] ?? "";
    let name = safeFilename(String(fileName ?? "").trim());
    if (!name)
      return;
    if (ext && !name.toLowerCase().endsWith(ext.toLowerCase()))
      name += ext;
    d.loader.fileName = name;
    d.userNamed = true;
    if (d.restore)
      d.restore.fileName = name;
    d.update();
    this.persist();
  }

  /** `format` ("mp4", "mkv"), `audioOnly` and `separate`: output choice (output.ts). Undefined keeps the current value. */
  select(id: number, videoTrack: number, audioTrack: number, subtitle?: number, format?: string, audioOnly?: boolean, separate?: boolean) {
    const loader = this.item(id).loader;
    if (subtitle !== undefined && subtitle !== null && !isNaN(Number(subtitle)))
      loader.subtitleSelected = Math.max(-1, Math.min(Number(subtitle), loader.subtitleTracks.length - 1));
    loader.videoTrackSelected = Math.max(0, Math.min(Number(videoTrack), loader.muxTracks.videoTracks.length - 1));
    loader.audioTrackSelected = Math.max(0, Math.min(Number(audioTrack), loader.muxTracks.audioTracks.length - 1));
    loader.trackChanged();
    // The extension follows the tracks too (audio only: the codec of the selected audio).
    setOutput(loader, format, audioOnly, separate);
    // The names of the last save are no longer the names of the next one.
    loader.savedNames = undefined;
    loader.updateSize();
    this.persist();
  }

  waitFor(id: number, stateName: string, timeoutMs = 30000): Promise<any> {
    return new Promise((resolve, reject) => {
      const t0 = Date.now();
      const tick = () => {
        const d = this.Downloadables[id];
        if (d && (DownloadStates as any)[d.state] === stateName)
          return resolve(d.serialize());
        if (Date.now() - t0 > timeoutMs)
          return reject(new Error(`timeout waiting for ${stateName}; state is ${d ? (DownloadStates as any)[d.state] : "missing"}`));
        setTimeout(tick, 100);
      };
      tick();
    });
  }

  private async cutScratch(name: string, file: string, bytes: number) {
    if (!__STREAMDL_TEST__)
      throw new Error("test builds only");
    const dir = await (await (await navigator.storage.getDirectory()).getDirectoryHandle("streamdl")).getDirectoryHandle(name);
    const w = await (await dir.getFileHandle(file)).createWritable({ keepExistingData: true });
    await w.truncate(bytes);
    await w.close();
  }

  /** One entry point for popup commands and the test/control API. */
  async handle(cmd: any): Promise<any> {
    await this.ready;
    const id = cmd.id !== undefined ? Number(cmd.id) : undefined;
    switch (cmd.op) {
      case "detected": await this.detected(cmd.req); return;
      case "start": return this.start(this.item(id!));
      case "pause": this.item(id!).pauseDownload(); return;
      case "stop": this.item(id!).stopDownload(); return;
      case "cancel": return this.cancel(this.item(id!));
      case "redownload": return this.redownload(cmd.entry);
      case "remove": this.remove(id!); return;
      case "clearTab": return this.queued(() => this.clearTab(Number(cmd.tabId), !!cmd.spa, (cmd.gone ?? []).map(String),
        cmd.before === undefined ? Infinity : Number(cmd.before)));
      case "mse": return this.queued(() => this.mse(Number(cmd.tabId)));
      case "captions": return this.queued(() => this.captions(Number(cmd.tabId), cmd.captions as CaptionsSpec));
      case "langs": return this.queued(() => this.langs(Number(cmd.tabId), (cmd.langs ?? []).map(String)));
      case "drm": return this.queued(() => this.drm(Number(cmd.tabId)));
      case "exportTabs": return this.exportTabs();
      case "importTabs": return this.importTabs(cmd.state, cmd.tabs ?? []);
      case "autoResume": return this.autoResume(cmd.run !== false);
      case "busy": return this.busy();
      case "tabs": return { mse: [...this.mseTabs.keys()], drm: [...this.drmTabs.keys()] };
      case "thumb": return this.queued(() => this.thumb(Number(cmd.tabId), (cmd.urls ?? []).map(String), String(cmd.data), String(cmd.kind)));
      case "retitle": return this.queued(() => this.retitle(Number(cmd.tabId), String(cmd.title), Array.isArray(cmd.sources) ? cmd.sources.map(String) : undefined));
      case "clearThumbs": return this.queued(() => this.clearThumbs());
      case "preview": {
        const r = await this.preview(this.item(id!), String(cmd.token ?? id), Number(cmd.maxBytes) || undefined);
        // The test API wants the result, not 8 MB of data.
        return cmd.noData ? { ...r, data: undefined } : r;
      }
      case "previewStop": {
        const p = this.previews.get(String(cmd.token));
        p?.stop.abort();
        this.previews.delete(String(cmd.token));
        return;
      }
      case "previews": return this.previews.size;
      case "rename": this.rename(this.item(id!), cmd.fileName); return;
      case "select":
        this.item(id!).userSelected = true;
        this.select(id!, cmd.video, cmd.audio, cmd.subtitle, cmd.format, cmd.audioOnly, cmd.separate);
        return;
      case "output": {
        const l = this.item(id!).loader;
        this.select(id!, l.videoTrackSelected, l.audioTrackSelected, undefined, cmd.format, cmd.audioOnly, cmd.separate);
        return;
      }
      case "dump":
        for (const d of this.Downloadables)
          if (d?.announced)
            hooks.host.emit({ type: "entryAdded", data: { downloadId: d.id, entry: d.serialize() } });
        return;
      case "list": return this.Downloadables.filter(d => d?.announced).map(d => d.serialize());
      case "get": return this.Downloadables[id!]?.serialize() ?? null;
      // The context menu gives only the URL of the element or link.
      case "find": return this.listed(Number(cmd.tabId), [norm(String(cmd.url))])?.id ?? null;
      case "waitFor": return this.waitFor(id!, cmd.state, cmd.timeoutMs);
      case "logs": return ((globalThis as any).__streamdlLogs ?? []).slice(-(cmd.n ?? 200));
      case "clearLogs": ((globalThis as any).__streamdlLogs ?? []).length = 0; return;
      case "scratch": return listScratch();
      case "clearKept": return this.clearKept();
      // Tests: the time limit and the stall timeout of live audio recordings (milliseconds).
      case "radioLimits":
        if (!__STREAMDL_TEST__)
          throw new Error("test builds only");
        Object.assign(radioLimits, cmd.limits);
        return { ...radioLimits };
      // Tests: the files of a scratch directory, and a cut file (a crash during a write).
      case "scratchFiles": return Object.fromEntries((await scratchFiles(String(cmd.name))) ?? []);
      case "scratchCut": return this.cutScratch(String(cmd.name), String(cmd.file), Number(cmd.bytes));
      default: throw new Error("unknown engine command: " + cmd.op);
    }
  }
}
