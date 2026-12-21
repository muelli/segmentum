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

import { M3U8Loader } from "./loaders/m3u8";
import { FileLoader } from "./loaders/file";
import { FileTypes } from "./FileTypes";
import { DownloadStates } from "./DownloadStates";
import { Loader } from "./loaders/Loader";
import { M3U8ELoader } from "./loaders/m3u8e";
import { JSONDASH } from "./loaders/jsondash";
import { MPDLoader } from "./loaders/mpd";
import { RadioLoader, radioExt } from "./loaders/radio";
import { Log, LogType, errorText } from "./common";
import { outputInfo, outputNames } from "./output";
import { DEFAULT_TEMPLATE, fileNameFrom } from "./filename";
import { hooks } from "./engine/hooks";
import type { KeptState } from "./history";
import type { CaptionsSpec } from "../sites";
import type { DetectedReq } from "./engine/Engine";

function extOf(url: string, known: string[]): string | undefined {
  try {
    const e = new URL(url).pathname.match(/\.([A-Za-z0-9]{2,4})$/)?.[1]?.toLowerCase();
    return e && known.includes(e) ? e : undefined;
  } catch {
    return undefined;
  }
}

export class Downloadable {
  id: number;
  source: string;
  tabId: number;
  type: FileTypes;
  loader: Loader;
  /** How the item was found (see DetectedReq.via). */
  via = "";
  /** The page uses EME. The stream is possibly DRM-protected. We only mark it. */
  drmPage = false;
  /** True when the list shows the item. The item stays hidden while its size check runs. */
  announced = false;
  /** Group of derivative files (see DetectedReq.groupKey), the quality name of the first file, and audio languages. */
  groupKey?: string;
  label?: string;
  langs?: string[];
  /** Captions API of the page (site rule). Its WebVTT files become subtitles once the item is read. */
  captions?: CaptionsSpec;
  /** The user chose the tracks. The page language does not change them any more. */
  userSelected = false;
  /** The user typed a name: the page title never changes it. */
  userNamed = false;
  /** Other URL keys of this item (before a redirect, qualities). The engine lists them only once. */
  aliases = new Set<string>();
  /** Time of detection (ms). */
  foundAt = Date.now();
  referer: string;
  /** Page title at detection. The file name template uses it. */
  tabTitle?: string;
  /** Start time of the current download. Not set when no download ran since the last history entry. */
  startedAt?: number;
  /** An earlier engine ran this download and stopped. */
  interrupted = false;
  /** Scratch data of the interrupted download. The next start continues it. Undefined: it starts from zero. */
  kept?: KeptState;
  /** Complete segments of `kept` that are in the scratch directory, and their total. */
  keptCount?: { done: number, total: number };
  /** Why the last start did not continue the kept data: "changed", "live" or "gone" (the popup translates it). */
  notice?: string;
  /** The loader has no playlist data yet (recovered or from the history). Engine.prepare gets it. */
  needsFetch = false;
  /** Small JPEG data URL from the page (poster or video frame), and its rank (Engine.thumb). Memory only. */
  thumb?: string;
  thumbRank = -1;
  /** The detection that made the item, and the later ones that joined its group. A new event page replays them (Engine.exportTabs). */
  req?: DetectedReq;
  joined: DetectedReq[] = [];
  /** The engine that stopped had this download running. A wake-up of the event page continues it (Engine.autoResume). */
  autoResume = false;
  /** File name and tracks to set again after Engine.prepare gets the playlist data. */
  restore?: { fileName: string, selected?: { video: number, audio: number, subtitle: number, format?: string, audioOnly?: boolean, separate?: boolean } };

  private _state: any;
  private _signalSender: (signalType: string, signalData: any) => void;

  constructor(id: number, source: string, tabId: number, type: FileTypes, referer: string | undefined, signalSender: (signalType: string, signalData: any) => void) {
    this.id = id;
    this.source = source;
    this.tabId = tabId;
    this.type = type;
    this.referer = referer ?? "";
    this._signalSender = signalSender;

    let ext = "";
    switch (this.type) {
      case FileTypes.VIDEO_M3U8_REMOTE:
        this.loader = new M3U8Loader(this.source, referer);
        break;
      case FileTypes.VIDEO_M3U8_INLINE:
        this.loader = new M3U8ELoader(this.source, referer);
        break;
      case FileTypes.VIDEO_FILE:
        ext = extOf(source, ["mp4", "webm", "mkv", "mov", "m4v", "ogv"]) ?? "mp4";
        this.loader = new FileLoader(this.source, referer, ext);
        break;
      case FileTypes.AUDIO_FILE:
        ext = extOf(source, ["mp3", "m4a", "aac", "ogg", "oga", "opus", "flac", "wav", "weba"]) ?? "mp3";
        this.loader = new FileLoader(this.source, referer, ext);
        break;
      case FileTypes.AUDIO_LIVE:
        this.loader = new RadioLoader(this.source, referer, "mp3");
        break;
      case FileTypes.SUB_VTT:
        ext = "vtt";
        this.loader = new FileLoader(this.source, referer, ext);
        break;
      case FileTypes.SUB_SRT:
        ext = "srt";
        this.loader = new FileLoader(this.source, referer, ext);
        break;
      case FileTypes.SUB_TTML:
        ext = "ttml";
        this.loader = new FileLoader(this.source, referer, ext);
        break;
      case FileTypes.VIDEO_DASH_XML:
        this.loader = new MPDLoader(this.source, referer);
        break;
      case FileTypes.VIDEO_DASH_JSON:
        this.loader = new JSONDASH(this.source, referer);
        break;
      default:
        this.loader = new Loader(this.source, referer);
        break;
    }

    this.state = DownloadStates.FETCHING;
    this.wire();
  }

  /** Connects the loader events to the item. */
  private wire() {
    this.loader.emitter.on("fetched", this.onFetched.bind(this));
    this.loader.emitter.on("started", this.onStarted.bind(this));
    this.loader.emitter.on("completed", this.onCompleted.bind(this));
    this.loader.emitter.on("error", this.onError.bind(this));
    this.loader.emitter.on("progress", this.onProgress.bind(this));
    this.loader.emitter.on("size", this.onSize.bind(this));
    this.loader.emitter.on("paused", this.onPaused.bind(this));
    this.loader.emitter.on("stopped", this.onStopped.bind(this));
    this.loader.emitter.on("cancelled", () => { this.state = DownloadStates.IDLE; });
  }

  /** Gets the download data (playlists, sizes). It does not reject. A failure sets the state to FAILED. */
  async start0(tabTitle?: string) {
    this.tabTitle = tabTitle;
    try {
      await this.loader.fetch(tabTitle);
      // The server sends endless audio: a radio stream is recorded, not downloaded as a file.
      if (this.loader instanceof FileLoader && this.loader.endless) {
        Log(LogType.SUCCESS, "#" + this.id, "LIVE AUDIO (no size, no range): " + this.source);
        this.type = FileTypes.AUDIO_LIVE;
        this.loader = new RadioLoader(this.source, this.referer, radioExt(this.loader.contentType));
        this.wire();
        await this.loader.fetch(tabTitle);
      }
      // A better title came while the data was loading.
      if (this.tabTitle !== tabTitle)
        await this.nameFromTitle();
      if (this.captions && !this.restore) {
        await this.loader.addCaptions(this.captions);
        this.update();   // the item is listed already: show the new subtitles
      }
      if (this.langs?.length && !this.restore)
        this.loader.preferLanguage(this.langs);
    } catch (e: any) {
      // A hidden item is a size check of a page link. A failure there is not an error.
      Log(this.announced ? LogType.ERROR : LogType.TRACE, "#" + this.id, "fetch of " + this.source + " failed: " + (e?.message ?? e));
      this.loader.error = "Could not read " + (this.loader.progressMode == 1 ? "the playlist" : "the file") + ": " + errorText(e);
      this.state = DownloadStates.FAILED;
    }
  }

  /**
   * A new page title (the page sets it late, or a single-page app changes it). The file name follows it while the item
   * waits and the user did not rename it. Returns true when the name changed.
   */
  async retitle(title: string | undefined): Promise<boolean> {
    if ((this.tabTitle ?? "") === (title ?? ""))
      return false;
    this.tabTitle = title;
    return this.nameFromTitle();
  }

  private async nameFromTitle(): Promise<boolean> {
    const urlName = this.loader.urlName;
    // No name from the URL yet: the first fetch is still running and uses the new title when it ends (start0).
    if (!urlName || this.userNamed || ![DownloadStates.IDLE, DownloadStates.FETCHING].includes(this.state))
      return false;
    let template = DEFAULT_TEMPLATE;
    try {
      template = String((await hooks.host.getSettings()).filenameTemplate || DEFAULT_TEMPLATE);
    } catch { }
    const ext = this.loader.fileName.match(/\.[A-Za-z0-9]{1,5}$/)?.[0] ?? "";
    const name = fileNameFrom(template, urlName, this.tabTitle, this.loader.referer || this.loader.sourceUrl).replace(/\.[A-Za-z0-9]{1,5}$/, "") + ext;
    if (name === this.loader.fileName)
      return false;
    this.loader.fileName = name;
    this.update();
    return true;
  }

  get state() {
    if (typeof this._state == "undefined") {
      this._state = DownloadStates.FETCHING;
    }
    return this._state;
  }

  set state(state) {
    this._state = state;
    this.update();
  }

  /** Tells the popup to draw the item again, because any field can be changed. */
  update() {
    if (!this.announced)
      return;
    this._signalSender("entryUpdated", {
      downloadId: this.id,
      entry: this.serialize()
    });
  }

  onFetched() {
    this.loader.fetched = true;
    this.state = DownloadStates.IDLE;
  }
  onStarted() {
    if (this.state != DownloadStates.STARTED)
      this.state = DownloadStates.STARTED;
  }
  onCompleted() {
    this.state = DownloadStates.COMPLETED;
  }
  onError() {
    this.state = DownloadStates.FAILED;
  }
  onProgress(progress: any) {
    this._signalSender("progressChanged", {
      downloadId: this.id,
      progress: progress,
    });
  }
  onSize() {
    this.update();
  }
  onPaused() {
    this.state = DownloadStates.PAUSED;
  }
  onStopped() {
    this.state = DownloadStates.STOPPED;
  }

  startDownload() {
    let state = this.state;

    this.state = DownloadStates.INITIALIZING;
    this.interrupted = false;

    // Kept data of an earlier engine continues on the path of an in-session pause.
    if (state == DownloadStates.PAUSED || this.loader.restored) {
      this.loader.resume();
    } else {
      this.startedAt = Date.now();
      this.loader.start();
    }
  }

  pauseDownload() {
    if (this.state == DownloadStates.STARTED || this.state == DownloadStates.INITIALIZING)
      this.loader.pause();
  }

  /** Waits for a free slot in the Engine queue. */
  queue() {
    this.loader.error = "";
    this.interrupted = false;
    this.state = DownloadStates.QUEUED;
  }

  /** Stops the download and deletes the downloaded data. The state goes back to IDLE. */
  async cancelDownload() {
    if (this.state == DownloadStates.QUEUED && !this.loader.restored) {
      this.state = DownloadStates.IDLE;
      return;
    }
    await this.loader.cancel();
  }

  stopDownload() {
    this.loader.stop();
  }

  serialize() {
    const video = this.loader.getVideoStreamNames();
    const drmTracks = video.some((n: string) => n.includes("[DRM]")) || this.loader.getAudioStreamNames().some((n: string) => n.includes("[DRM]"));
    const p = this.loader.publicProgress();
    return {
      id: this.id,
      type: this.type,
      url: this.source,
      fileName: this.loader.fileName,
      /** The files that the save makes (or made): two when video and audio are kept separate. */
      fileNames: this.loader.savedNames ?? outputNames(this.loader),
      progress: p,
      progressMode: this.loader.progressMode,
      state: this.state,
      tabId: this.tabId,
      via: this.via,
      /** Any DRM sign: a protected track (certain, the manifest says it) or a page with EME (a guess). */
      drm: this.drmPage || drmTracks,
      /** The manifest shows protection on a track: Segmentum refuses to download it. */
      drmCertain: drmTracks,
      /** Only the page uses EME and the manifest shows no protection: a guess. The download is tried. */
      drmMaybe: this.drmPage && !drmTracks,
      /** The selected tracks have DRM, so the item cannot start. */
      protected: [video[this.loader.videoTrackSelected], this.loader.getAudioStreamNames()[this.loader.audioTrackSelected]].some(n => n?.includes("[DRM]")),
      live: video.some((n: string) => n.includes("[LIVE]")),
      startable: this.type !== FileTypes.ENC1_SOURCE && this.type !== FileTypes.ENC1_REF,
      fetched: this.loader.fetched,
      error: this.loader.error,
      /** Interrupted with kept data: complete segments, all segments, bytes kept. Retry continues it. */
      kept: this.kept && this.keptCount ? { ...this.keptCount, bytes: this.kept.bytes } : null,
      notice: this.notice ?? "",
      downloadId: this.loader.downloadId,
      thumb: this.thumb ?? null,
      /** Size in bytes (estimated or exact), null when unknown. Duration is in seconds. */
      size: Number.isFinite(p.size) ? p.size : (this.loader.progress.totalBytes > 0 ? this.loader.progress.totalBytes : null),
      sizeExact: p.sizeExact,
      duration: Number.isFinite(p.totalSeconds) ? p.totalSeconds : null,
      qualities: { video, audio: this.loader.getAudioStreamNames(), subtitles: this.loader.getSubtitleNames() },
      output: outputInfo(this.loader),
      selected: {
        video: this.loader.videoTrackSelected, audio: this.loader.audioTrackSelected, subtitle: this.loader.subtitleSelected,
        format: this.loader.output.container, audioOnly: this.loader.output.audioOnly, separate: this.loader.output.separate
      }
    };
  }

  destroy() {
    this.loader.discard();
  }
}
