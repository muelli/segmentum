/**
 * Copyright (C) 2020 Hari Saksena <hari.mail@protonmail.ch>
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

import { EventEmitter } from "eventemitter3";
import WorkerModule from "./SegmentWorker?worker";
import { Log, LogType, errorText, safeFetch, safeFilename } from "../common";
import { hooks } from "../engine/hooks";
import { concatSource, newScratch, removeScratch, scratchDir, scratchFiles } from "./Scratch";
import type { KeptState, KeptTrack } from "../history";
import { mergeWebVtt } from "./webvtt";
import { TextTrack, fragmentedTextTrack, parseVttCues, topBoxes, trailingTextTrack } from "./mp4text";
import { DEFAULT_TEMPLATE, fileNameFrom } from "../filename";
import { ALL_FORMATS, Conversion, Input, Mp4OutputFormat, Output, StreamTarget } from "mediabunny";
import { type CaptionsSpec, jsonGet, jsonPath } from "../../sites";
import { type OutputChoice, type OutputPart, type PieceSink, initOutput, partName, planOutput, splitAv, withExt } from "../output";

export interface Segment {
  url: string,
  range?: {
    start: number,
    end: number
  },
  /** Set when a worker gets the segment. It names the file in the scratch directory. */
  id?: number,
  alotted: boolean,
  /** The segment is complete in its scratch file (or in `inline`). */
  done?: boolean,
  /** Bytes known before download, for example an init segment. */
  inline?: Uint8Array<ArrayBufferLike>,
  persistent?: boolean,
  /** Seconds (HLS EXTINF, DASH), only for media segments. The chunked remux groups segments by time. */
  duration?: number,
  /** The timeline can restart here (later DASH Period, HLS EXT-X-DISCONTINUITY). The remux starts a new piece. */
  discontinuity?: boolean,
  /** AES-128-CBC (HLS EXT-X-KEY METHOD=AES-128): key URL and IV. The worker decrypts during the write. */
  key?: { uri: string, iv: Uint8Array },
  /** HLS media sequence number, for the live playlist refresh. */
  seq?: number,
  /** Bytes received for this segment until now (progress), and its size when complete. */
  got?: number,
  bytes?: number,
  /** Size of the scratch file of a complete segment (after decryption or ID3 removal). */
  fileBytes?: number,
  /** Bytes of the scratch file from an earlier engine. The worker continues after them. */
  resumeAt?: number,
  /** Failed fetches of this segment in the current download. The loader tries again a few times. */
  attempts?: number,
  /** DASH: presentation time (seconds) of a media segment. The live refresh finds gaps with it. */
  time?: number,
  /** Subtitle segment without its own time map: seconds to add to its cue times (start of its DASH Period). */
  offset?: number
};

export interface Track {
  name: string,
  segments: Segment[],
  /** Bits per second from the playlist (HLS AVERAGE-BANDWIDTH/BANDWIDTH, DASH @bandwidth), for an early size estimate. */
  bandwidth?: number,
  /** Language tag of a subtitle or audio track (HLS LANGUAGE, DASH @lang). */
  lang?: string,
  /** Audio: the playlist marks it as default (HLS DEFAULT=YES, DASH Role main). */
  isDefault?: boolean,
  /** Audio: HLS rendition group. */
  group?: string,
  /** Codec string of a DASH representation (@codecs). */
  codecs?: string,
  /** A subtitle track that cannot be converted. The start fails with this text. */
  unsupported?: string
}

/** Identity of a subtitle segment in `subtitleData`. */
function subtitleKey(s: Segment): string {
  return s.url + (s.range ? "@" + s.range.start + "-" + s.range.end : "");
}

/** The subtitle of the current save. `vtt(origin)` gives WebVTT on the timeline of the output video. */
interface PendingSubtitle {
  vtt: (origin: number) => string,
  name: string,
  lang: string,
  /** The subtitle went into the MP4. Else it is saved as a .vtt file next to the video. */
  embedded: boolean
}

/** Progress data for the popup. Times in seconds, sizes in bytes. NaN (null in JSON) means unknown. */
export interface Progress {
  percent: number;
  /** Exact size of a plain file from its headers (-1 unknown). 0 for streams (see `size`). */
  totalBytes: number;
  /** Best size estimate: exact for files, else from completed segments (bytes per media second) or announced bandwidth. */
  size: number;
  sizeExact: boolean;
  doneBytes: number;
  doneSegments: number;
  totalSegments: number;
  /** Media time downloaded and in total (video track). NaN when the playlist has no durations. */
  doneSeconds: number;
  totalSeconds: number;
  /** Bytes per second in the last few seconds, and the time left at that speed. */
  speed: number;
  avgSpeed: number;
  eta: number;
  timeElapsed: number;
  startTime: number;
  /** "download" (fetch), "mux" (write the MP4), "save" (the browser writes the file), else "". */
  phase: string;
  /** Part of the remux that is done (chunked remux). NaN when not known. */
  muxPercent: number;
  segmentsStatus: string[];
}

/** A cancel or remove stopped the download. This is not an error to report. */
class Cancelled extends Error {
  constructor() { super("cancelled"); this.name = "AbortError"; }
}

interface MUX {
  videoTracks: Track[],
  audioTracks: Track[]
}

const PROGRESS_UPDATE_INTERVAL = 500;
/** The loader fetches a failed segment again this many times (after 1 s, 2 s). Then the download fails. */
const SEGMENT_RETRIES = 2;
/** Time window for the speed measurement (ms). */
const SPEED_WINDOW = 5000;
/** Chunk size for writes of the output to the scratch file. This sets the memory used for the write. */
const WRITE_CHUNK = 4 << 20;
/** Video segments in each remux piece of a long download (see muxChunked). */
const CHUNK_SEGMENTS = 8;

export enum ProgressMode {
  BYTES = 0,
  ITEMS = 1
};

/** A live recording starts this many media segments before the live edge (HLS: 3 target durations). */
export const LIVE_EDGE_SEGMENTS = 3;

/** Reads the setting "record live streams from the start of the window". */
export async function liveFromStart(): Promise<boolean> {
  try {
    return !!(await hooks.host.getSettings()).liveFromStart;
  } catch {
    return false;
  }
}

export class Loader {
  emitter: EventEmitter<string | symbol, any>;
  progressMode: ProgressMode;
  progressTimer: any;
  progress: Progress;
  /** Why the last download failed (the popup shows it). "" if it did not fail. */
  error = "";
  /** Browser download id of the saved file (downloads.show). */
  downloadId?: number;
  muxTracks: MUX;
  videoTrackSelected: number;
  audioTrackSelected: number;
  referer: string;
  fileName: string;
  /** The name from the URL, before the page title is in the file name (set by fetch). */
  urlName?: string;
  paused: boolean;
  fetched: boolean;
  ext?: string;
  /** Always remux the segments into an MP4. HLS MPEG-TS/ADTS/fMP4 segments are not an MP4. */
  remux = false;
  /** Container and audio only (output.ts). `outputChosen`: the user set the container, so the default does not apply. */
  output: OutputChoice = { container: "mp4", audioOnly: false, separate: false };
  outputChosen = false;
  /** The user set "merge" or "keep separate", so the default does not apply. */
  separateChosen = false;
  /** Names of the files of the last save. The first one has `downloadId`. */
  savedNames?: string[];
  /** Extension of the name that the loader found (output.ts keeps it for plain files). */
  nativeExt?: string;
  /** Audio only from a stream with sound in the video: the remux discards the video. */
  private dropVideo = false;
  /** The video file of a split save: the remux discards the audio in the video. */
  private dropAudio = false;
  /** Part of the mux progress that the current output file uses (a split save writes two). */
  private muxSpan: [number, number] = [0, 1];
  protected saving = false;
  /** The active save (remux and hand-over), so that a cancel can wait for it to stop. */
  protected saveRun?: Promise<void>;
  /** Cancelled or removed. Work stops at the next check and reports nothing more. */
  protected aborted = false;
  /** (time, doneBytes) samples for the speed. */
  private samples: [number, number][] = [];
  /** The browser has the output. */
  protected finished = false;
  /** Scratch directory (OPFS) of the current download: segment files and output. */
  protected scratch?: string;
  private segmentIds = 0;
  private lastProgressEmit = 0;
  private byId = new Map<number, Segment>();
  workers: { worker: Worker, active: boolean, ack?: () => void }[];

  /**
   * Subtitle tracks (HLS renditions, DASH text sets). The selected one goes into the MP4 as a tx3g text track.
   * If that is not possible, it is saved as one .vtt next to the video. -1: none selected.
   */
  subtitleTracks: Track[] = [];
  subtitleSelected = -1;
  private subtitle?: PendingSubtitle;
  /** Subtitle segments read during a live recording. Key: `subtitleKey`. */
  protected subtitleData = new Map<string, Uint8Array>();
  /** The selected subtitle belongs to a live recording: cues before the video start are cut, a lost segment is skipped. */
  protected subtitleLive = false;
  /** Live: media time (seconds) of the start of the presentation, for subtitle times that count from there (DASH: the PTO). */
  protected subtitleBase = 0;
  /** Input timestamp (seconds) that is 0 in the output video. Subtitle times move by this value. */
  protected videoOrigin = 0;

  get videoTrack(): Track { return this.muxTracks.videoTracks[this.videoTrackSelected] }
  get audioTrack(): Track { return this.muxTracks.audioTracks[this.audioTrackSelected] }

  /** The URL where the item was found (file name template: {host}). */
  sourceUrl: string;

  constructor(source: string, referer: string | undefined, ext?: string) {
    this.emitter = new EventEmitter();
    this.sourceUrl = source;

    this.progressMode = ProgressMode.BYTES;
    this.progressTimer;
    this.progress = {
      percent: 0,
      totalBytes: 0,
      size: NaN,
      sizeExact: false,
      doneBytes: 0,
      doneSegments: 0,
      totalSegments: 0,
      doneSeconds: NaN,
      totalSeconds: NaN,
      speed: 0,
      eta: NaN,
      timeElapsed: 0,
      avgSpeed: 0,
      startTime: 0,
      phase: "",
      muxPercent: NaN,
      segmentsStatus: []
    };

    this.muxTracks = {
      videoTracks: [],
      audioTracks: []
    };
    this.videoTrackSelected = 0;
    this.audioTrackSelected = 0;
    this.referer = referer || "";
    this.fileName = "stream.mp4";
    this.paused = false;
    this.fetched = false;
    this.ext = ext;

    this.workers = [];
  }

  /** Creates the fetch workers at first use. The thread count comes from the host settings. */
  private workersReady?: Promise<void>;
  private ensureWorkers(): Promise<void> {
    return this.workersReady ??= (async () => {
      const settings = await hooks.host.getSettings();
      const threads = Math.max(1, Number(settings.threads) || 4);

      for (let i = 0; i < threads; i++)
        this.workers.push({
          worker: new WorkerModule(), active: false
        });
      this.workers.forEach(worker => {
        worker.worker.onmessage = (e) => {
          switch (e.data.message) {
            case "complete": {
              // The segment is in its file. Its id names the file.
              worker.active = false;
              const segment = this.byId.get(e.data.index);
              if (segment) {
                segment.done = true;
                segment.bytes = segment.got = e.data.data?.raw ?? segment.got;
                segment.fileBytes = e.data.data?.size;
                this.keptAt = Date.now();
                // The file is closed, so the stored state can count the segment.
                this.emit("kept");
                this.startWorkers();
              }
              break;
            }
            case "progress": {
              const segment = this.byId.get(e.data.index);
              if (segment)
                segment.got = e.data.data.segmentDone;   // bytes of this segment until now (a restart counts from 0 again)
              this.updateProgress();
              break;
            }
            case "interrupt":
              worker.active = false;
              this.segmentFailed(this.byId.get(e.data.index), String(e.data.data?.error ?? "unknown error"), e.data.data?.url);
              break;
            case "cleared":
              worker.ack?.();
              worker.ack = undefined;
              break;
          }
        }
      });
    })();
  }

  emit(event: string, args?: any) {
    this.emitter.emit(event, args);
  }

  async fetch(tabTitle?: string) {
    let template = DEFAULT_TEMPLATE;
    let settings: any = {};
    try {
      settings = await hooks.host.getSettings();
      template = String(settings.filenameTemplate || DEFAULT_TEMPLATE);
    } catch { }
    // The name from the URL stays: a better page title can come later (retitle).
    this.urlName ??= this.fileName;
    this.fileName = fileNameFrom(template, this.fileName, tabTitle, this.referer || this.sourceUrl);
    initOutput(this, settings.outputFormat, settings.avOutput);
    this.emit("fetched");
  }

  updateSize() {
    if (this.progressMode == 0) {
      this.computeProgress();
      this.emit("size", { size: this.progress.totalBytes, progressMode: this.progressMode });
    }
    else if (this.progressMode == 1) {
      this.progress.segmentsStatus = new Array(this.muxTracks.videoTracks[this.videoTrackSelected].segments.length + (this.audioTrack?.segments.length ?? 0));
      this.computeProgress();

      this.emit("size", { size: this.progress.segmentsStatus.length, progressMode: this.progressMode });
    }
  }

  async start() {
    this.progress.startTime = Date.now();
    this.progress.timeElapsed = 0;
    this.progress.phase = "download";
    this.progress.muxPercent = NaN;
    this.paused = false;
    this.finished = false;
    this.aborted = false;
    this.error = "";
    this.downloadId = undefined;
    this.savedNames = undefined;
    this.samples = [];
    this.resetSegments();
    this.progress.speed = this.progress.avgSpeed = 0;
    this.computeProgress();   // from zero, so a new download after a finished one shows at once

    const sub = this.subtitleTracks[this.subtitleSelected];
    if (sub?.unsupported) {
      Log(LogType.WARN, "#loader", "subtitle not supported: " + sub.unsupported);
      this.interruptDownload(`Subtitle "${sub.name}": ${sub.unsupported} Choose another subtitle or none.`);
      return;
    }
    try {
      await this.ensureWorkers();
      this.scratch ??= await newScratch();
      await hooks.host.setReferer(this.requestUrls(), this.referer);
    } catch (e: any) {
      Log(LogType.ERROR, "#loader", "start failed: " + (e?.message ?? e));
      this.interruptDownload("Could not start: " + errorText(e));
      return;
    }
    if (this.aborted)
      return;
    this.computeProgress();
    this.startWorkers();
  }

  /** All URLs that this loader fetches, to prepare the Referer for them. */
  requestUrls(): string[] {
    const urls: string[] = [];
    for (const t of [...this.muxTracks.videoTracks, ...this.muxTracks.audioTracks])
      for (const seg of t.segments)
        for (const u of [seg.url, seg.key?.uri])
          if (u?.startsWith("http"))
            urls.push(u);
    for (const t of this.subtitleTracks)
      for (const seg of t.segments)
        if (seg.url.startsWith("http"))
          urls.push(seg.url);
    return [...new Set(urls)];
  }

  /** URLs of this item that must not show as separate downloads. */
  claimedUrls(): string[] {
    return this.requestUrls();
  }

  /** The tracks that the download fetches. Audio only with a separate audio track does not fetch the video. */
  fetchTracks(): Track[] {
    return this.output.audioOnly && this.audioTrack?.segments.length ? [this.audioTrack] : [this.videoTrack, this.audioTrack];
  }

  startWorkers() {
    if (this.paused || !this.scratch)
      return;

    // Give the segments without a worker to the free workers: video first, then audio.
    const pending = this.fetchTracks().flatMap(t => t?.segments ?? []).filter(s => !s.alotted);
    for (const source of pending) {
      const worker = this.workers.find(w => !w.active);
      if (!worker)
        break;
      // A part file of an earlier engine keeps its id (restoreKept).
      source.id ??= ++this.segmentIds;
      this.byId.set(source.id, source);
      worker.worker.postMessage({
        message: "start",
        index: source.id,
        url: source.url,
        referer: this.referer,
        range: source.range,
        dir: this.scratch,
        file: source.id + ".seg",
        // Each HLS audio segment has an ID3 timestamp tag. The worker drops it. Plain files keep their tags.
        strip: this.remux && /\.(aac|mp3)(\?|#|$)/i.test(source.url),
        key: source.key,
        offset: source.resumeAt
      });
      source.resumeAt = undefined;
      source.alotted = true;
      worker.active = true;
      this.emit("started");
    }

    this.updateProgress();

    // Save the output when all segments of the selected tracks are complete.
    const complete = (t: Track) => !t || t.segments.every(s => s.done || s.inline !== undefined);
    if (!this.saving && !this.finished && !this.aborted && !this.isOpen() && this.fetchTracks().every(complete)) {
      this.saving = true;
      this.saveRun = this.save().then(async () => {
        this.finished = true;
        // The browser has the file, so the scratch files are not necessary now.
        await this.release();

        this.emit("completed");
      }).catch((e: any) => {
        if (this.aborted)
          return;   // cancelled or removed: that caller cleans up
        // On Firefox, DOMExceptions have an empty stack. The name and message tell what occurred.
        Log(LogType.ERROR, "#loader", "save failed: " + [e?.name, e?.message, e?.stack].filter(Boolean).join(" | ") || String(e));
        this.interruptDownload(/QuotaExceeded/i.test(e?.name + e?.message) ? "Not enough storage for the temporary files (" + errorText(e) + ")"
          : "Saving failed: " + errorText(e));
      }).finally(() => { this.saving = false; });
    }
  }

  /** A worker failed on a segment. Fetch it again a few times, then fail the download. */
  private segmentFailed(segment: Segment | undefined, error: string, url?: string) {
    if (this.paused || this.aborted || !this.scratch)
      return;
    if (segment && (segment.attempts ?? 0) < SEGMENT_RETRIES) {
      segment.attempts = (segment.attempts ?? 0) + 1;
      Log(LogType.WARN, "#loader", `segment failed (${error}), retry ${segment.attempts} of ${SEGMENT_RETRIES}: ${url}`);
      if (segment.id !== undefined)
        this.byId.delete(segment.id);
      segment.alotted = false;
      segment.got = 0;
      segment.id = undefined;
      segment.resumeAt = undefined;
      setTimeout(() => this.startWorkers(), 1000 * segment.attempts);
      this.startWorkers();   // other segments continue
      return;
    }
    Log(LogType.ERROR, "#loader", "segment failed: " + url + ": " + error);
    this.interruptDownload((segment ? this.segmentLabel(segment) + " failed: " : "Download failed: ") + error + (url ? " (" + url + ")" : ""));
  }

  /** "Segment 3 of 40" or "Audio segment 2 of 20". "Download" for a plain file. */
  private segmentLabel(segment: Segment): string {
    for (const [track, kind] of [[this.videoTrack, "Segment"], [this.audioTrack, "Audio segment"]] as const) {
      const i = track?.segments.indexOf(segment) ?? -1;
      if (i >= 0)
        return track.segments.length === 1 && kind === "Segment" ? "Download" : `${kind} ${i + 1} of ${track.segments.length}`;
    }
    return "A segment";
  }

  /** More segments can come (a live playlist is recorded), so it is not complete. */
  isOpen(): boolean {
    return false;
  }

  /** restoreKept set up the download. The next start continues it as after a pause. */
  restored = false;
  /** Time of the last complete segment. The cleanup of kept data removes the oldest first. */
  private keptAt = 0;

  /** Scratch directory of the current download, if any. */
  get scratchName(): string | undefined {
    return this.scratch;
  }

  /** A live stream: a new engine cannot continue it. */
  isLive(): boolean {
    return this.isOpen() || !!this.getVideoStreamNames()[this.videoTrackSelected]?.includes("[LIVE]");
  }

  /** Plain files: the part file and the validators (file.ts). */
  protected keptFile(): KeptState["file"] {
    return undefined;
  }

  /** Plain files: true when the server still has the same file (file.ts). */
  protected sameFile(_k: NonNullable<KeptState["file"]>): boolean {
    return false;
  }

  /** The state that a new engine needs to continue this download. Undefined when there is nothing to keep. */
  keptState(): KeptState | undefined {
    if (!this.scratch || this.finished || this.aborted || this.isLive())
      return undefined;
    let bytes = 0;
    const tracks: KeptTrack[] = this.fetchTracks().map(t => {
      const done: KeptTrack["done"] = [];
      (t?.segments ?? []).forEach((s, i) => {
        if (s.done && s.id !== undefined && s.fileBytes !== undefined) {
          done.push([i, s.id, s.fileBytes, s.bytes ?? s.fileBytes]);
          bytes += s.fileBytes;
        }
      });
      return { count: t?.segments.length ?? 0, sig: trackSig(t), done };
    });
    const file = this.keptFile();
    if (file)
      bytes += this.videoTrack.segments[0].got ?? 0;
    return { scratch: this.scratch, at: this.keptAt || Date.now(), tracks, file, bytes };
  }

  /**
   * Sets up a download from the scratch data of an earlier engine, as a paused download: resume() continues it.
   * Complete segments whose file has the stored size stay. Others are fetched again.
   * Returns "" when this is done, else why the download must start from zero ("live", "changed", "gone").
   */
  async restoreKept(k: KeptState): Promise<string> {
    if (this.isLive())
      return "live";
    const tracks = this.fetchTracks();
    if (tracks.length !== k.tracks.length || tracks.some((t, i) => (t?.segments.length ?? 0) !== k.tracks[i].count || trackSig(t) !== k.tracks[i].sig))
      return "changed";
    const files = await scratchFiles(k.scratch);
    if (!files)
      return "gone";
    this.resetSegments();
    this.byId.clear();
    let kept = 0, missing = 0;
    tracks.forEach((t, ti) => {
      for (const [i, id, size, raw] of k.tracks[ti].done) {
        const s = t?.segments[i];
        if (!s)
          continue;
        if (files.get(id + ".seg") !== size) {
          missing++;
          continue;
        }
        Object.assign(s, { done: true, alotted: true, id, fileBytes: size, bytes: raw, got: raw });
        this.byId.set(id, s);
        kept++;
      }
    });
    const part = k.file && this.videoTrack.segments[0];
    const partBytes = k.file ? files.get(k.file.id + ".seg") ?? 0 : 0;
    if (k.file && part && !part.done && !part.range && partBytes > 0 && this.sameFile(k.file))
      Object.assign(part, { id: k.file.id, resumeAt: partBytes, got: partBytes });
    else if (k.file)
      Log(LogType.TRACE, "#loader", "plain file: the server has another file or no validator, it starts again");
    Log(LogType.TRACE, "#loader", `continue: ${kept} segments kept, ${missing} fetched again (size differs)` + (part?.resumeAt ? `, file continues at ${partBytes} bytes` : ""));
    // New files must not get the name of a kept file.
    this.segmentIds = Math.max(this.segmentIds, ...[...files.keys()].map(f => parseInt(f, 10)).filter(n => Number.isFinite(n)));
    try {
      await this.ensureWorkers();
      await hooks.host.setReferer(this.requestUrls(), this.referer);
    } catch (e: any) {
      Log(LogType.WARN, "#loader", "continue: setup failed: " + (e?.message ?? e));
      return "gone";
    }
    this.scratch = k.scratch;
    this.paused = true;
    this.restored = true;
    this.finished = this.aborted = false;
    this.error = "";
    this.downloadId = undefined;
    this.savedNames = undefined;
    this.samples = [];
    this.progress.phase = "download";
    this.progress.muxPercent = NaN;
    this.progress.timeElapsed = 0;
    this.computeProgress();
    return "";
  }

  /** Stops the workers and aborts their requests. Data that they wrote stays. */
  private halt() {
    this.workers.forEach(worker => worker.worker.postMessage({
      message: "pause"
    }));
    this.paused = true;
    this.samples = [];
    this.progress.speed = this.progress.avgSpeed = 0;
    this.progress.eta = NaN;
  }

  pause() {
    // The remux runs independently, so there is nothing to pause.
    if (this.saving || this.finished)
      return;
    this.halt();
    this.emit("progress", this.publicProgress());
    this.emit("paused");
  }

  stop() {
    // Pause workers, save the complete part, then delete the scratch files.
    if (this.saving)
      return;   // already saving everything
    this.halt();
    this.saving = true;
    this.saveRun = this.save()
      .catch((e: any) => {
        if (this.aborted)
          return;
        Log(LogType.WARN, "#loader", "stop: nothing saved: " + (e?.message ?? e));
        this.error = "Stopped: nothing saved (" + (e?.message ?? e) + ")";
      })
      .finally(async () => {
        this.saving = false;
        if (this.aborted)
          return;
        this.finished = true;
        await this.release();
        this.emit("stopped");
      });
  }

  resume() {
    this.restored = false;
    this.progress.startTime = Date.now();
    this.samples = [];
    this.paused = false;
    this.workers.forEach(worker => worker.worker.postMessage({
      message: "resume"
    }));
    this.emit("started");
    // Workers that were idle at pause (or finished their segment since) get new segments.
    this.startWorkers();
  }

  interruptDownload(reason?: string) {
    this.halt();
    this.error = reason || this.error || "Download failed";
    this.progress.phase = "";
    void this.release();
    this.emit("error", this.error);
  }

  /**
   * Stops the download and deletes its files. The item goes back to its state before the start.
   * Active requests stop, and an active remux stops at its next step. Resolves when the scratch files are gone.
   */
  async cancel() {
    this.aborted = true;
    this.halt();
    await this.saveRun?.catch(() => { });
    await this.release();
    this.progress.phase = "";
    this.progress.doneBytes = 0;
    this.progress.percent = 0;
    this.error = "";
    this.computeProgress();
    this.emit("cancelled");
  }

  /** The item is removed from the list. Stops it and deletes its files on disk. */
  discard() {
    this.aborted = true;
    this.halt();
    void (async () => {
      await this.saveRun?.catch(() => { });
      await this.release();
      for (const w of this.workers)
        w.worker.terminate();
      this.workers = [];
    })();
  }

  private checkAborted() {
    if (this.aborted)
      throw new Cancelled();
  }

  /** Forgets the segment status of the last download. */
  private resetSegments() {
    for (const t of [...this.muxTracks.videoTracks, ...this.muxTracks.audioTracks])
      for (const s of t.segments) {
        s.got = 0;
        s.bytes = undefined;
        s.fileBytes = undefined;
        s.resumeAt = undefined;
        s.attempts = 0;
        if (!s.persistent) {
          s.alotted = false;
          s.done = false;
          s.id = undefined;
        }
      }
  }

  /** Forgets the segments and deletes the scratch directory. The workers close their files first. */
  async release() {
    const name = this.scratch;
    this.scratch = undefined;
    this.restored = false;
    this.byId.clear();
    this.resetSegments();

    await Promise.all(this.workers.map(worker => new Promise<void>(resolve => {
      const timer = setTimeout(resolve, 5000);
      worker.ack = () => { clearTimeout(timer); resolve(); };
      worker.active = false;
      worker.worker.postMessage({
        message: "clear"
      });
    })));
    if (name)
      await removeScratch(name);
  }

  /** The segments of a track in sequence, as parts of one file: segment files or known bytes. */
  private async partsOf(track: Track): Promise<Blob[]> {
    const parts: Blob[] = [];
    const dir = this.scratch ? await scratchDir(this.scratch) : undefined;
    for (const s of track.segments) {
      let part: Blob | undefined;
      if (s.inline !== undefined)
        part = new Blob([s.inline as BlobPart]);
      else if (s.done && s.id !== undefined && dir)
      {
        const file: Blob = await (await dir.getFileHandle(s.id + ".seg")).getFile();
        this.fileOf.set(file, s.id + ".seg");
        part = file;
      }
      if (!part)
        continue;
      parts.push(part);
      if (s.duration !== undefined)
        this.durationOf.set(part, s.duration);
      if (s.discontinuity)
        this.breaks.add(part);
    }
    return parts;
  }
  /** Segment Blobs where the timeline can restart (Segment.discontinuity). */
  private breaks = new WeakSet<Blob>();
  /** Scratch file name of each segment Blob from partsOf. The chunked remux deletes files that it no longer needs. */
  private fileOf = new WeakMap<Blob, string>();
  /** Playlist duration of each segment Blob from partsOf, if known. */
  private durationOf = new WeakMap<Blob, number>();

  private streamTarget(writable: FileSystemWritableFileStream): StreamTarget {
    // Writes are awaited one at a time (highWaterMark 1), so unwritten chunks do not collect in memory.
    return new StreamTarget(new WritableStream<any>({
      write: (chunk) => writable.write(chunk),
      close: () => writable.close(),
      abort: (reason) => writable.abort(reason)
    }, { highWaterMark: 1 }), { chunked: true, chunkSize: WRITE_CHUNK });
  }

  /** An fMP4 or WebM init segment (ftyp/moov or the EBML header first) goes before each piece of its track. It is not remuxed alone. */
  private async isInit(part: Blob): Promise<boolean> {
    if (part.size < 8 || this.durationOf.has(part))   // a media segment (it has a duration), also when it is a full file
      return false;
    const b = new Uint8Array(await part.slice(0, 8).arrayBuffer());
    const type = String.fromCharCode(...b.subarray(4));
    return type === "ftyp" || type === "moov" || (b[0] === 0x1A && b[1] === 0x45 && b[2] === 0xDF && b[3] === 0xA3);
  }

  /**
   * The media segments of a track. Each has its init segment (if any), its start in seconds (NaN: unknown),
   * a flag for a timeline restart, and its period (the number of restarts before it).
   */
  private async unitsOf(parts: Blob[]) {
    const units: { part: Blob, init?: Blob, start: number, brk: boolean, period: number }[] = [];
    let init: Blob | undefined;
    let t = 0;
    let period = 0;
    for (const part of parts) {
      if (await this.isInit(part)) {
        init = part;
        continue;
      }
      const brk = units.length > 0 && this.breaks.has(part);
      if (brk)
        period++;
      units.push({ part, init, start: t, brk, period });
      t += this.durationOf.get(part) ?? NaN;
    }
    return units;
  }

  /** One piece of a track: its segments, and before each run of them, its init segment (fMP4). */
  private pieceSource(units: { part: Blob, init?: Blob }[]) {
    const blobs: Blob[] = [];
    let init: Blob | undefined;
    for (const u of units) {
      if (u.init && u.init !== init)
        blobs.push(u.init);
      init = u.init;
      blobs.push(u.part);
    }
    return concatSource(blobs);
  }

  /**
   * Remuxes a long download piece by piece, so memory is released after each piece.
   * A piece has CHUNK_SEGMENTS video segments. Separate audio segments of the same time span go into it.
   * The time span comes from playlist durations, else from the share of the segment count.
   * Each piece has its own Input(s) and one Output (a fragmented MP4 in a temporary file).
   * The join uses the header of the first piece (ftyp+moov, with all tracks) and the moof/mdat of each piece.
   * The moof sequence numbers are renumbered. fMP4 tracks get their init segment before each piece.
   *
   * Timeline: Conversion starts each output at the first input timestamp. For one timeline across pieces,
   * each track is trimmed from its origin (the input timestamp that is 0 in the output).
   * If a piece starts before the end of the last piece of the track, the timeline continues instead.
   * This occurs at a timestamp restart, and with ADTS audio, which starts at 0 in each piece.
   * As in the unchunked remux, video and audio each start at 0.
   *
   * A discontinuity segment (a later DASH Period) always starts a new piece, with the audio of that period.
   * The timeline of each track continues exactly where it ended, independent of the new timestamps.
   */
  private async muxChunked(videoParts: Blob[], audioParts: Blob[] | null, writable: FileSystemWritableFileStream, sink?: PieceSink) {
    const dir = await scratchDir(this.scratch!);
    const video = await this.unitsOf(videoParts);
    const audio = audioParts ? await this.unitsOf(audioParts) : [];
    const timed = video.every(u => !isNaN(u.start)) && audio.every(u => !isNaN(u.start));
    // For each track (video, audio): input timestamp that is 0 in the output, and output length until now.
    const origin = [0, 0];
    const elapsed = [0, 0];
    let seq = 1;
    let a = 0;   // next audio unit
    const pieces = Math.max(1, Math.ceil(video.length / CHUNK_SEGMENTS));
    for (let i = 0, k = 0; i < video.length; k++) {
      this.checkAborted();
      this.setPhase("mux", this.muxSpan[0] + (this.muxSpan[1] - this.muxSpan[0]) * Math.min(1, k / pieces));
      let end = Math.min(i + CHUNK_SEGMENTS, video.length);
      for (let j = i + 1; j < end; j++)
        if (video[j].brk) {
          end = j;
          break;
        }
      const v = video.slice(i, end);
      const period = video[i].period;
      const brk = k > 0 && video[i].brk;
      i = end;
      let aEnd = audio.length;
      if (end < video.length) {
        if (video[end].period !== period) {
          aEnd = a;
          while (aEnd < audio.length && audio[aEnd].period <= period)
            aEnd++;
        } else if (timed) {
          aEnd = a;
          while (aEnd < audio.length && audio[aEnd].period <= period && audio[aEnd].start < video[end].start)
            aEnd++;
        } else
          aEnd = Math.round(end * audio.length / video.length);
      }
      const au = audio.slice(a, aEnd);
      a = aEnd;

      const name = "chunk-" + k + ".mp4";
      const handle = await dir.getFileHandle(name, { create: true });
      {
        const w: FileSystemWritableFileStream = await handle.createWritable();
        const output = new Output({ format: sink?.format() ?? new Mp4OutputFormat({ fastStart: "fragmented" }), target: this.streamTarget(w) });
        const inputs: Input[] = [];
        try {
          // Video first (or the single input). Track ids follow the sequence of addition,
          // and each piece must use the ids of the moov of the first piece.
          const jobs: { input: Input, track: number, options: any }[] = [];
          const vInput = new Input({ formats: ALL_FORMATS, source: this.pieceSource(v) });
          inputs.push(vInput);
          jobs.push({ input: vInput, track: 0, options: audioParts || this.dropAudio ? { audio: { discard: true } } : this.dropVideo ? { video: { discard: true } } : {} });
          if (audioParts && au.length > 0) {
            const aInput = new Input({ formats: ALL_FORMATS, source: this.pieceSource(au) });
            inputs.push(aInput);
            jobs.push({ input: aInput, track: 1, options: { video: { discard: true } } });
          }
          // With two inputs, each input uses the timing of its track (the video input can have discarded audio).
          // A single input uses its full timing, as Conversion does.
          const tracksOf = async (job: { input: Input, track: number }) => {
            if (!audioParts && !this.dropVideo && !this.dropAudio)
              return undefined;
            const track = job.track === 0 && !this.dropVideo ? await job.input.getPrimaryVideoTrack() : await job.input.getPrimaryAudioTrack();
            return track ? [track] : undefined;
          };
          const conversions: Conversion[] = [];
          for (const job of jobs) {
            const t = job.track;
            const first = await job.input.getFirstTimestamp(await tracksOf(job));
            if (k === 0) {
              origin[t] = first;
              if (t === 0)
                this.videoOrigin = first;
            }
            else if (brk || first - origin[t] < elapsed[t] - 1)
              origin[t] = first - elapsed[t];
            const conversion = await Conversion.init({
              // A format without timestamps (MP3) continues each piece directly. A start before `first` makes mediabunny re-encode.
              input: job.input, output, trim: { start: output.format.supportsTimestampedMediaData ? origin[t] : first }, composable: jobs.length > 1, ...job.options
            });
            if (!conversion.isValid)
              throw new Error("remux: nothing to convert");
            conversions.push(conversion);
          }
          if (conversions.length > 1) {
            await output.start();
            await Promise.all(conversions.map(c => c.execute()));
            // Composable conversions do not finalize. finalize() also closes the writable.
            await output.finalize();
          } else
            await conversions[0].execute();
          for (const job of jobs)
            elapsed[job.track] = (await job.input.computeDuration(await tracksOf(job))) - origin[job.track];
        } finally {
          for (const input of inputs)
            input.dispose();   // releases the demuxer caches, else the data of each piece stays in memory
        }
      }
      this.checkAborted();
      if (sink)
        await sink.append(await handle.getFile(), k === 0);
      else
        seq = await this.appendFragments(await handle.getFile(), writable, k === 0, seq);
      await dir.removeEntry(name);
      // The piece is joined, so its segment files are not necessary now. The next pieces still need init segments.
      // Thus disk use (OPFS quota, mainly on Firefox) is the remaining segments plus the output.
      for (const u of [...v, ...au]) {
        const file = this.fileOf.get(u.part);
        if (file)
          await dir.removeEntry(file).catch(() => { });
      }
    }
    if (sink)
      await sink.finish(Math.max(...elapsed));
    else
      await writable.close();
  }

  /** Appends a fragmented MP4 to `writable`, with its header when `first`, without mfra. moof numbers continue from `seq`. */
  private async appendFragments(file: Blob, writable: FileSystemWritableFileStream, first: boolean, seq: number): Promise<number> {
    let pos = 0;
    while (pos < file.size) {
      const head = new DataView(await file.slice(pos, pos + 16).arrayBuffer());
      let size = head.getUint32(0);
      const type = String.fromCharCode(head.getUint8(4), head.getUint8(5), head.getUint8(6), head.getUint8(7));
      if (size === 1)
        size = Number(head.getBigUint64(8));
      else if (size === 0)
        size = file.size - pos;
      if (type === "moof") {
        // moof > mfhd > sequence_number (at offset 8 + 8 + 4)
        const bytes = new Uint8Array(await file.slice(pos, pos + size).arrayBuffer());
        new DataView(bytes.buffer).setUint32(20, seq++);
        await writable.write(bytes);
      } else if (first && type === "moov" && this.subtitle) {
        const bytes = new Uint8Array(await file.slice(pos, pos + size).arrayBuffer());
        const text = this.textTrack();
        let embedded: ReturnType<typeof fragmentedTextTrack> | undefined;
        try {
          embedded = text && fragmentedTextTrack(bytes, text, seq);
        } catch (e: any) {
          Log(LogType.WARN, "#mux", "subtitle not embedded, saved as .vtt: " + (e?.message ?? e));
        }
        await writable.write(embedded?.moov ?? bytes);
        if (embedded) {
          // The subtitle fragment comes first, so a player has all cues before the media.
          await writable.write(embedded.fragment);
          seq++;
          this.subtitle.embedded = true;
        }
      } else if (type === "mdat" || (first && (type === "ftyp" || type === "moov"))) {
        for (let o = 0; o < size; o += WRITE_CHUNK, this.checkAborted())
          await writable.write(new Uint8Array(await file.slice(pos + o, pos + Math.min(o + WRITE_CHUNK, size)).arrayBuffer()));
      }
      pos += size;
    }
    return seq;
  }

  /** Remuxes one or two inputs (separate video and audio) into one MP4 in `writable`. */
  async MUX(videoParts: Blob[], audioParts: Blob[] | null, writable: FileSystemWritableFileStream, sink?: PieceSink) {
    // Other formats than MP4 always use the pieces: their sinks join pieces.
    if (sink || videoParts.length > CHUNK_SEGMENTS || [...videoParts, ...(audioParts ?? [])].some(p => this.breaks.has(p)))
      return this.muxChunked(videoParts, audioParts, writable, sink);

    const output = new Output({
      format: new Mp4OutputFormat({ fastStart: false }),   // moov at the end: 'reserve' needs maximumPacketCount, which Conversion does not supply
      target: this.streamTarget(writable)
    });

    if (audioParts) {
      const videoInput = new Input({ formats: ALL_FORMATS, source: concatSource(videoParts) });
      const audioInput = new Input({ formats: ALL_FORMATS, source: concatSource(audioParts) });
      const vt = await videoInput.getPrimaryVideoTrack();
      this.videoOrigin = await videoInput.getFirstTimestamp(vt ? [vt] : undefined);
      const videoConversion = await Conversion.init({
        input: videoInput, output: output, composable: true, audio: { discard: true }
      });
      const audioConversion = await Conversion.init({
        input: audioInput, output: output, composable: true, video: { discard: true }
      });
      Log(LogType.TRACE, "#mux", "video+audio, discarded: " + JSON.stringify([...videoConversion.discardedTracks, ...audioConversion.discardedTracks].map(t => t.reason)));
      await output.start();
      await Promise.all([videoConversion.execute(), audioConversion.execute()]);
      // Composable conversions do not finalize. finalize() also closes the writable.
      await output.finalize();
    } else {
      const input = new Input({ formats: ALL_FORMATS, source: concatSource(videoParts) });
      this.videoOrigin = await input.getFirstTimestamp();
      // Audio only starts at the first audio packet. A negative start (AAC priming) makes mediabunny re-encode, else.
      const audio = this.part === "audio" ? await input.getPrimaryAudioTrack() : null;
      const conversion = await Conversion.init({
        input, output, ...(audio && { trim: { start: await input.getFirstTimestamp([audio]) } }), ...(this.dropVideo && { video: { discard: true } }),
        ...(this.dropAudio && { audio: { discard: true } })
      });
      Log(LogType.TRACE, "#mux", "single input, discarded: " + JSON.stringify(conversion.discardedTracks.map(t => t.reason)));
      if (!conversion.isValid)
        throw new Error("remux: nothing to convert");
      await conversion.execute();
    }
  }

  /** Copies the parts in sequence into `writable` (no remux). */
  private async copyParts(parts: Blob[], writable: FileSystemWritableFileStream) {
    let at = 0;
    for (const p of parts) {
      for (let o = 0; o < p.size; o += WRITE_CHUNK) {
        this.checkAborted();
        const data = new Uint8Array(await p.slice(o, Math.min(o + WRITE_CHUNK, p.size)).arrayBuffer());
        await writable.write({ type: "write", position: at + o, data });
      }
      at += p.size;
    }
    await writable.close();
  }

  async save() {
    // Write the file to the scratch directory, then give the browser a URL for it.
    if (!this.scratch)
      throw new Error("nothing downloaded");
    this.computeProgress();   // the final counts (progress is computed only a few times each second)
    // One file after the other, so memory and disk use stay as for one file.
    const parts: OutputPart[] = splitAv(this) ? ["video", "audio"] : [this.output.audioOnly ? "audio" : "all"];
    const names: string[] = [];
    let size = 0;
    for (const [i, part] of parts.entries()) {
      this.muxSpan = [i / parts.length, (i + 1) / parts.length];
      this.setPhase("mux", parts.length > 1 ? this.muxSpan[0] : NaN);
      const out = await this.writeOutput(part, parts.length > 1);
      // The browser downloads. This resolves when the file is on disk.
      const file = await out.handle.getFile();
      size += file.size;
      if (i === parts.length - 1) {
        this.progress.size = size;
        this.progress.sizeExact = true;
        this.progress.percent = 1;
        this.progress.eta = 0;
      }
      this.setPhase("save");
      const blobURL = URL.createObjectURL(file);
      try {
        const id = await hooks.host.saveBlob(blobURL, out.name);
        if (i === 0)
          this.downloadId = id;
      } finally {
        URL.revokeObjectURL(blobURL);
      }
      names.push(out.name);
      if (this.subtitle && !this.subtitle.embedded)
        await this.saveSidecar(this.subtitle, out.remux ? this.videoOrigin : 0, out.name);
      this.subtitle = undefined;
      // The browser has the file, so the scratch copy is not necessary for the next file.
      await (await scratchDir(this.scratch!)).removeEntry(out.handle.name).catch(() => { });
    }
    this.savedNames = names;
    this.progress.phase = "";
    this.emit("progress", this.publicProgress());
  }

  /** What the current output file holds (save, MUX). */
  private part: OutputPart = "all";

  /** Remuxes or copies one output file into the scratch directory. `split`: one of two files (video, audio). */
  private async writeOutput(part: OutputPart, split: boolean): Promise<{ handle: FileSystemFileHandle, name: string, remux: boolean }> {
    this.part = part;
    const hasAudio = this.audioTrack && this.audioTrack.segments.length > 0;
    // Audio from a separate audio track: it is the only input. Else audio only discards the video.
    const separate = part === "audio" && hasAudio;
    this.dropVideo = part === "audio" && !hasAudio;
    this.dropAudio = part === "video";
    const videoParts = await this.partsOf(separate ? this.audioTrack : this.videoTrack);
    const audioParts = hasAudio && part === "all" ? await this.partsOf(this.audioTrack) : [];
    // A single file stopped early has no complete part. An empty or cut file is of no use.
    if (videoParts.length === 0 && audioParts.length === 0)
      throw new Error("no part is complete yet");
    const dir = await scratchDir(this.scratch!);
    const outHandle = await dir.getFileHandle("output-" + part, { create: true });
    const writable: FileSystemWritableFileStream = await outHandle.createWritable();
    this.subtitle = part === "audio" ? undefined : await this.prepareSubtitle();
    const remux = this.remux || audioParts.length > 0 || part !== "all";
    let name = this.fileName;
    let sink: PieceSink | undefined;
    try {
      if (remux) {
        const plan = await planOutput(this, videoParts, writable, () => this.textTrack(), part);
        sink = plan.sink;
        name = split ? partName(this.fileName, part, plan.ext) : this.fileName = withExt(this.fileName, plan.ext);
        await this.MUX(videoParts, audioParts.length > 0 ? audioParts : null, writable, sink);
        if (sink?.embedded && this.subtitle)
          this.subtitle.embedded = true;
      } else
        await this.copyParts(videoParts, writable);
    } catch (e) {
      await writable.abort().catch(() => { });
      throw e;
    }
    this.checkAborted();
    if (remux && !sink && this.subtitle && !this.subtitle.embedded)
      await this.embedTrailing(outHandle);
    this.checkAborted();
    return { handle: outHandle, name, remux };
  }

  /** Reports a step of the save (remux, hand-over to the browser). */
  protected setPhase(phase: string, muxPercent = NaN) {
    this.progress.phase = phase;
    this.progress.muxPercent = muxPercent;
    this.progress.speed = this.progress.avgSpeed = 0;
    this.progress.eta = NaN;
    this.emit("progress", this.publicProgress());
  }

  /**
   * Fetches the selected subtitle before the remux. The cues go into the MP4.
   * A failure does not stop the download: the video is saved without subtitles.
   */
  private async prepareSubtitle(): Promise<PendingSubtitle | undefined> {
    const track = this.subtitleTracks[this.subtitleSelected];
    if (!track || track.segments.length === 0)
      return undefined;
    try {
      return { vtt: await this.fetchSubtitle(track), name: track.name, lang: track.lang ?? "", embedded: false };
    } catch (e: any) {
      Log(LogType.WARN, "#loader", "subtitle " + track.name + " failed, video saved without it: " + (e?.message ?? e));
      return undefined;
    }
  }

  /**
   * Fetches the segments of a subtitle track, one after the other.
   * Returns a function that merges them into WebVTT on the video timeline (input timestamp `origin` is 0).
   */
  protected async fetchSubtitle(track: Track): Promise<(origin: number) => string> {
    const texts: string[] = [];
    const used: Segment[] = [];
    for (const s of track.segments)
      try {
        texts.push(new TextDecoder().decode(await this.subtitleBytes(s)));
        used.push(s);
      } catch (e: any) {
        // A live segment can be gone from the server. The other cues stay.
        if (!this.subtitleLive)
          throw e;
        Log(LogType.WARN, "#loader", "live subtitle segment lost: " + s.url + ": " + (e?.message ?? e));
      }
    // A live recording starts in the middle of the stream. Cue times without a time map count from the stream start.
    return origin => mergeWebVtt(texts, origin, used.map(s => (s.offset ?? 0) - this.liveShift(origin)), !this.subtitleLive);
  }

  /** Seconds that a live recording starts after the start of the stream, as subtitle times see it. 0 otherwise. */
  protected liveShift(origin: number): number {
    return this.subtitleLive ? origin - this.subtitleBase : 0;
  }

  /** Bytes of a subtitle segment: kept from the live recording, else fetched now. */
  protected async subtitleBytes(s: Segment): Promise<Uint8Array> {
    const known = this.subtitleData.get(subtitleKey(s));
    if (known)
      return known;
    const res = await safeFetch(s.url, this.referer, s.range ? { headers: { Range: `bytes=${s.range.start}-${s.range.end}` } } : undefined);
    return new Uint8Array(await res.arrayBuffer());
  }

  /**
   * Live: reads subtitle segments at once and keeps them. A live playlist drops them after some time.
   * A failure is logged. The save tries it again.
   */
  protected async prefetchSubtitle(segments: Segment[]) {
    await hooks.host.setReferer(segments.map(s => s.url).filter(u => u.startsWith("http")), this.referer);
    for (const s of segments) {
      const key = subtitleKey(s);
      if (this.subtitleData.has(key))
        continue;
      try {
        this.subtitleData.set(key, await this.subtitleBytes(s));
      } catch (e: any) {
        Log(LogType.WARN, "#loader", "live subtitle segment failed: " + s.url + ": " + (e?.message ?? e));
      }
    }
  }

  /**
   * Adds the subtitles that a site lists in a JSON API (site rule `captions`): one WebVTT file for each entry.
   * A language that the item already has stays as it is. A failure only means: no extra subtitles.
   */
  async addCaptions(spec: CaptionsSpec) {
    try {
      await hooks.host.setReferer([spec.api], this.referer);
      const json = await (await safeFetch(spec.api, this.referer)).json();
      const have = new Set(this.subtitleTracks.map(t => (t.lang ?? "").split("-")[0].toLowerCase()).filter(Boolean));
      const list = jsonGet(json, spec.list);
      for (const c of Array.isArray(list) ? list : []) {
        const file = jsonPath(c, spec.url);
        const lang = jsonPath(c, spec.lang);
        if (!file || have.has(lang.split("-")[0].toLowerCase()))
          continue;
        this.subtitleTracks.push({ name: jsonPath(c, spec.label) || lang || "Subtitles", lang, segments: [{ url: new URL(file, spec.api).href, alotted: false }] });
      }
    } catch (e: any) {
      Log(LogType.TRACE, "#loader", "no captions from " + spec.api + ": " + (e?.message ?? e));
    }
  }

  /** The cues of the current subtitle on the output timeline. Undefined when it has no cues. */
  private textTrack(): TextTrack | undefined {
    const s = this.subtitle;
    if (!s)
      return undefined;
    const cues = parseVttCues(s.vtt(this.videoOrigin));
    if (cues.length === 0)
      Log(LogType.WARN, "#mux", "subtitle " + s.name + " has no cues: not embedded");
    return cues.length > 0 ? { cues, lang: s.lang, name: s.name } : undefined;
  }

  /**
   * Adds the subtitle to an MP4 whose moov is the last box (the unchunked remux).
   * The moov is replaced by an mdat with the cues and a new moov, so the media data does not move.
   */
  private async embedTrailing(handle: FileSystemFileHandle) {
    try {
      const file = await handle.getFile();
      const last = (await topBoxes(file)).at(-1);
      if (last?.type !== "moov")
        throw new Error("the moov is not at the end");
      const text = this.textTrack();
      if (!text)
        return;
      const tail = trailingTextTrack(new Uint8Array(await file.slice(last.start).arrayBuffer()), last.start, text);
      const w: FileSystemWritableFileStream = await (handle as any).createWritable({ keepExistingData: true });
      await w.write({ type: "write", position: last.start, data: tail });
      await w.truncate(last.start + tail.length);
      await w.close();
      this.subtitle!.embedded = true;
    } catch (e: any) {
      Log(LogType.WARN, "#mux", "subtitle not embedded, saved as .vtt: " + (e?.message ?? e));
    }
  }

  /** Saves the subtitle as <video name>.<track name>.vtt next to the video file `video`. */
  private async saveSidecar(sub: PendingSubtitle, origin: number, video: string) {
    const tag = safeFilename(sub.name.replace(/\s+/g, "_")).replace(/\.+$/, "") || "sub";
    const name = video.replace(/\.[^.\/]*$/, "") + "." + tag + ".vtt";
    const vtt = sub.vtt(origin);
    if (parseVttCues(vtt).length === 0)
      return;
    const url = URL.createObjectURL(new Blob([vtt], { type: "text/vtt" }));
    try {
      await hooks.host.saveBlob(url, name);
    } finally {
      URL.revokeObjectURL(url);
    }
  }

  /** Progress after worker messages. Sent a few times each second, because one message for each chunk is too many. */
  updateProgress(force = false) {
    if (this.paused && !force)
      return;
    const now = Date.now();
    if (!force && now - this.lastProgressEmit < PROGRESS_UPDATE_INTERVAL)
      return;
    this.lastProgressEmit = now;
    this.computeProgress();
    this.emit("progress", this.publicProgress());
  }

  /**
   * Sizes, percentages, speed and time left from the segments of the selected tracks.
   * The size of a stream is estimated from bytes per media second of the completed segments.
   * Without durations, the estimate is per segment. Before the first segment, it uses the announced bandwidth.
   */
  computeProgress() {
    const p = this.progress;
    if (this.finished)
      return;
    let doneBytes = 0, doneSegments = 0, totalSegments = 0, size = 0, sizeKnown = true;
    let doneSeconds = NaN, totalSeconds = NaN;
    const status: string[] = [];
    const tracks = this.fetchTracks();
    for (const track of tracks) {
      if (!track || track.segments.length === 0)
        continue;
      // Weights: media seconds when the playlist has durations (init segments: 0), else 1 for each segment.
      const timed = track.segments.some(s => s.duration !== undefined);
      let wDone = 0, wAll = 0, bDone = 0, got = 0;
      for (const s of track.segments) {
        const w = timed ? (s.duration ?? 0) : 1;
        const complete = !!s.done || s.inline !== undefined;
        wAll += w;
        if (complete) {
          wDone += w;
          bDone += s.bytes ?? s.got ?? 0;
          doneSegments++;
        }
        got += s.got ?? 0;
        totalSegments++;
        status.push(complete ? "complete" : s.alotted ? "processing" : "");
      }
      doneBytes += got;
      if (track === tracks[0] && timed) {
        doneSeconds = wDone;
        totalSeconds = wAll;
      }
      let estimate = NaN;
      if (wDone > 0 && bDone > 0)
        estimate = bDone / wDone * wAll;
      else if (track.bandwidth && timed && wAll > 0)
        estimate = track.bandwidth / 8 * wAll;
      if (isNaN(estimate)) {
        if (track === tracks[0])
          sizeKnown = false;
        estimate = 0;   // audio: counted after its first segment (the variant bandwidth includes its audio)
      }
      size += Math.max(estimate, got);
    }
    const exact = this.progressMode == ProgressMode.BYTES && p.totalBytes > 0;
    if (exact)
      size = p.totalBytes;
    p.doneBytes = doneBytes;
    p.doneSegments = doneSegments;
    p.totalSegments = totalSegments;
    p.doneSeconds = doneSeconds;
    p.totalSeconds = totalSeconds;
    p.segmentsStatus = status;
    p.size = exact || sizeKnown ? size : NaN;
    p.sizeExact = exact;
    const open = this.isOpen();
    if (open)
      p.percent = NaN;   // a live recording has no end to measure against
    else if (p.size > 0)
      p.percent = Math.min(doneBytes / p.size, doneSegments === totalSegments ? 1 : 0.999);
    else
      p.percent = totalSegments > 0 ? doneSegments / totalSegments : 0;

    // Speed in the last few seconds, and the time left at that speed.
    const now = Date.now();
    if (!this.paused && p.phase === "download") {
      this.samples.push([now, doneBytes]);
      while (this.samples.length > 2 && now - this.samples[1][0] >= SPEED_WINDOW)
        this.samples.shift();
      const [t0, b0] = this.samples[0];
      if (now - t0 >= 400)
        p.speed = Math.max(0, (doneBytes - b0) / ((now - t0) / 1000));
      p.timeElapsed += (now - (p.startTime || now)) / 1000;
      p.startTime = now;
    }
    p.avgSpeed = p.speed;
    p.eta = !open && p.speed > 0 && p.size > 0 ? Math.max(0, (p.size - doneBytes) / p.speed) : NaN;
  }

  /** The progress for the popup (without the per-segment list). */
  publicProgress() {
    const { segmentsStatus, ...rest } = this.progress;
    return rest;
  }

  addVideoTrack(name: string) {
    this.muxTracks.videoTracks.push({
      name: name,
      segments: []
    });

    return this.muxTracks.videoTracks.length - 1;
  }
  addAudioTrack(name: string) {
    this.muxTracks.audioTracks.push({
      name: name,
      segments: []
    });

    return this.muxTracks.audioTracks.length - 1;
  }

  addVideoTrackSegment(trackId: number, segment: Segment) {
    if (trackId >= this.muxTracks.videoTracks.length) {
      Log(LogType.ERROR, trackId.toString(), "Tried to access uninitialized stream.");
      return;
    }

    this.muxTracks.videoTracks[trackId].segments.push(segment);
  }
  addAudioTrackSegment(trackId: number, segment: Segment) {
    if (trackId >= this.muxTracks.audioTracks.length) {
      Log(LogType.ERROR, trackId.toString(), "Tried to access uninitialized stream.");
      return;
    }

    this.muxTracks.audioTracks[trackId].segments.push(segment);
  }

  getVideoStreamNames() {
    return this.muxTracks.videoTracks.map(s => s.name);
  }
  getAudioStreamNames() {
    return this.muxTracks.audioTracks.map(s => s.name);
  }
  getSubtitleNames() {
    return this.subtitleTracks.map(s => s.name);
  }

  /** The selected video track changed. Plain files with derivatives change their file here. */
  trackChanged() { }

  /**
   * Selects the audio track in the first language of `langs` that a track has (page language, then browser language).
   * Among the matches: the selected track, then the track in its group, then the default track.
   * No match, or sound in the video: the selection stays.
   */
  preferLanguage(langs: (string | undefined)[]) {
    const tracks = this.muxTracks.audioTracks;
    const current = tracks[this.audioTrackSelected];
    if (!current || current.segments.length === 0)
      return;
    for (const want of langs.map(primaryLang).filter(Boolean)) {
      const hits = tracks.map((t, i) => ({ t, i })).filter(x => x.t.segments.length > 0 && !x.t.name.includes("[DRM]") && primaryLang(x.t.lang) === want);
      if (hits.length === 0)
        continue;
      if (hits.some(x => x.i === this.audioTrackSelected))
        return;
      const pick = hits.find(x => x.t.group !== undefined && x.t.group === current.group && x.t.isDefault)
        ?? hits.find(x => x.t.group !== undefined && x.t.group === current.group) ?? hits.find(x => x.t.isDefault) ?? hits[0];
      Log(LogType.TRACE, "#loader", `audio language ${want}: ${pick.t.name} (was ${current.name})`);
      this.audioTrackSelected = pick.i;
      return;
    }
  }
}

/** Hash (FNV-1a) of the segment list of a track. Query strings are left out: sites sign URLs again. */
function trackSig(t: Track | undefined): string {
  let h = 0x811c9dc5;
  for (const s of t?.segments ?? []) {
    let u = s.inline !== undefined ? "inline:" + s.inline.length : s.url.replace(/[?#].*$/, "");
    u += "|" + (s.range ? s.range.start + "-" + s.range.end : "") + "|" + (s.seq ?? "") + "|" + (s.key?.uri.replace(/[?#].*$/, "") ?? "") + "\n";
    for (let i = 0; i < u.length; i++)
      h = Math.imul(h ^ u.charCodeAt(i), 0x01000193) >>> 0;
  }
  return h.toString(16);
}

/** ISO 639-2 codes that playlists use, as ISO 639-1. */
const LANG3: Record<string, string> = {
  eng: "en", deu: "de", ger: "de", fra: "fr", fre: "fr", spa: "es", ita: "it", por: "pt", nld: "nl", dut: "nl",
  rus: "ru", jpn: "ja", zho: "zh", chi: "zh", pol: "pl", swe: "sv", dan: "da", nor: "no", fin: "fi", ces: "cs",
  cze: "cs", tur: "tr", ara: "ar", kor: "ko", hin: "hi", ukr: "uk", hun: "hu", ell: "el", gre: "el"
};

/** Primary language subtag ("en-US" and "eng" give "en"). "" for none or "und". */
export function primaryLang(tag: string | undefined): string {
  const p = (tag ?? "").trim().toLowerCase().split(/[-_]/)[0];
  if (!p || p === "und" || p === "mul" || p === "zxx")
    return "";
  return LANG3[p] ?? p;
}
