/**
 * Copyright (C) 2026 Tobias Mueller
 *
 * This file is part of Segmentum.
 *
 * SPDX-License-Identifier: AGPL-3.0-or-later
 *
 * Segmentum is free software: you can redistribute it and/or modify it under the terms of the GNU Affero
 * General Public License as published by the Free Software Foundation, either version 3 of the License,
 * or (at your option) any later version. See COPYING.
 *
 * @format
 */

import { HttpError, Log, LogType, errorText, safeFetch, safeFilename } from "../common";
import { hooks } from "../engine/hooks";
import { Loader, ProgressMode } from "./Loader";
import { newScratch, scratchDir } from "./Scratch";

/**
 * Endless HTTP audio (Icecast, Shoutcast, web radio): the server sends audio with no end, so there is no size and no
 * range. The recording runs until the user stops it. The bytes go to a scratch file in chunks, so memory stays small.
 * The file is saved as the server sent it (MP3, AAC, Ogg, Opus), without re-encoding.
 */

/** A recording stops after `maxMs`. The user can stop it earlier. It also ends when no audio comes for `stallMs`. Tests change them. */
export const radioLimits = { maxMs: 4 * 3600 * 1000, stallMs: 30_000 };
/** A connection that fails is tried again this many times (after 1 s, 2 s, 3 s) before the recording fails or ends. */
const CONNECT_RETRIES = 3;
/** Audio is written in pieces of about this size (or once a second). */
const FLUSH_BYTES = 64 * 1024;

/** File extension for the Content-Type of a radio stream. */
export function radioExt(contentType: string): string {
  const t = contentType.toLowerCase();
  if (/opus/.test(t))
    return "opus";
  if (/ogg/.test(t))
    return "ogg";
  if (/flac/.test(t))
    return "flac";
  if (/aac/.test(t))
    return "aac";
  return "mp3";
}

/** The extension from the first bytes of the stream: an Ogg stream with Opus, and ADTS (AAC) that a server calls MP3. */
export function sniffExt(first: Uint8Array, ext: string): string {
  const has = (s: string, at: number) => s.split("").every((c, i) => first[at + i] === c.charCodeAt(0));
  if (has("OggS", 0))
    return first.length >= 36 && has("OpusHead", 28) ? "opus" : ext === "opus" ? "opus" : "ogg";
  if (ext === "mp3" && first[0] === 0xFF && (first[1] === 0xF1 || first[1] === 0xF9))
    return "aac";
  return ext;
}

/**
 * Removes the metadata blocks of an ICY stream (request header Icy-MetaData: 1). After each `interval` audio bytes
 * comes one length byte (times 16) and that many bytes of text such as StreamTitle='Artist - Song';.
 */
export class IcyReader {
  private left: number;
  private inMeta = false;
  private need = 0;
  private meta: Uint8Array[] = [];

  constructor(private interval: number) {
    this.left = interval;
  }

  /** Splits a chunk of the response into audio pieces and the stream titles of the metadata blocks in it. */
  push(chunk: Uint8Array): { audio: Uint8Array[], titles: string[] } {
    const audio: Uint8Array[] = [], titles: string[] = [];
    let i = 0;
    while (i < chunk.length) {
      if (!this.inMeta && this.left > 0) {
        const n = Math.min(this.left, chunk.length - i);
        audio.push(chunk.subarray(i, i + n));
        i += n;
        this.left -= n;
      } else if (!this.inMeta) {
        const n = chunk[i++] * 16;
        if (n === 0)
          this.left = this.interval;
        else {
          this.inMeta = true;
          this.need = n;
          this.meta = [];
        }
      } else {
        const n = Math.min(this.need, chunk.length - i);
        this.meta.push(chunk.slice(i, i + n));
        i += n;
        this.need -= n;
        if (this.need === 0) {
          this.inMeta = false;
          this.left = this.interval;
          const title = streamTitle(this.meta);
          if (title)
            titles.push(title);
        }
      }
    }
    return { audio, titles };
  }
}

/** The StreamTitle of a metadata block ("" when it has none). */
export function streamTitle(parts: Uint8Array[]): string {
  const size = parts.reduce((n, p) => n + p.length, 0);
  const all = new Uint8Array(size);
  let at = 0;
  for (const p of parts) {
    all.set(p, at);
    at += p.length;
  }
  const text = new TextDecoder().decode(all).replace(/\0+$/, "");
  return /StreamTitle='(.*?)'(?:;|$)/s.exec(text)?.[1].trim() ?? "";
}

/** Opens the stream. The caller reads the body or aborts. */
function openStream(url: string, referer: string, signal: AbortSignal): Promise<Response> {
  return safeFetch(url, referer, { signal, headers: { "Icy-MetaData": "1" } });
}

function pause(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise(resolve => {
    const t = setTimeout(resolve, ms);
    signal.addEventListener("abort", () => { clearTimeout(t); resolve(); }, { once: true });
  });
}

/** Why a recording ended: the user stopped it, a limit applied, or the server ended it. */
type EndReason = "" | "user" | "limit" | "stall" | "server" | "cancel";

export class RadioLoader extends Loader {
  private ctl?: AbortController;
  private run?: Promise<void>;
  private endReason: EndReason = "";
  private writable?: FileSystemWritableFileStream;
  private handle?: FileSystemFileHandle;
  private pending: Uint8Array[] = [];
  private pendingBytes = 0;
  private lastFlush = 0;
  private lastData = 0;
  private bytes = 0;
  private recStart = 0;
  private timer?: ReturnType<typeof setInterval>;
  private speedSamples: [number, number][] = [];
  /** The station name from icy-name, and the first stream title of the recording. */
  private station = "";
  private firstTitle = "";
  /** The file name when the recording began. A name that the user typed later stays. */
  private nameAtStart = "";
  private audioExt: string;
  private sniffed = false;

  constructor(source: string, referer: string | undefined, ext?: string) {
    super(source, referer, ext);
    this.audioExt = ext ?? "mp3";
    this.nativeExt = this.audioExt;
    this.progressMode = ProgressMode.BYTES;
    this.addVideoTrack("Live audio [LIVE]");
    this.addAudioTrack("Auto");
    let name = "";
    try {
      name = decodeURIComponent(new URL(source).pathname.split("/").pop() ?? "").replace(/\.[A-Za-z0-9]{2,4}$/, "") || new URL(source).hostname;
    } catch { }
    this.fileName = (name || "radio") + "." + this.audioExt;
  }

  requestUrls(): string[] {
    return [this.sourceUrl];
  }

  /** Reads the headers (type, station name). The connection closes at once, because a server may count its listeners. */
  async fetch(tabTitle?: string) {
    const ctl = new AbortController();
    try {
      const res = await openStream(this.sourceUrl, this.referer, ctl.signal);
      this.takeHeaders(res);
    } catch (e: any) {
      Log(LogType.TRACE, "#radio", "headers of " + this.sourceUrl + " not read: " + (e?.message ?? e));
    } finally {
      ctl.abort();
    }
    this.progress.totalBytes = -1;
    this.fileName = (this.station ? safeFilename(this.station.replace(/\.[A-Za-z0-9]{1,5}$/, "")) : this.fileName.replace(/\.[A-Za-z0-9]{1,5}$/, "")) + "." + this.audioExt;
    await super.fetch(tabTitle);
  }

  /** Type and name from the response headers. Throws when the response is not audio. */
  private takeHeaders(res: Response) {
    const type = res.headers.get("Content-Type") ?? "";
    if (/^(text|application\/(xhtml|json))|mpegurl|scpls|xml/i.test(type))
      throw new Error("not an audio stream: the server sends " + type);
    this.station = res.headers.get("icy-name")?.trim() || this.station;
    if (type)
      this.audioExt = radioExt(type);
    this.nativeExt = this.audioExt;
  }

  isOpen(): boolean {
    return this.run !== undefined && !this.finished && !this.aborted;
  }

  /** Pause is not offered. The popup has no button, and a pause would leave a gap in a live stream. */
  pause() { }

  resume() {
    void this.start();
  }

  async start() {
    if (this.run)
      return;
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
    this.speedSamples = [];
    this.endReason = "";
    this.bytes = 0;
    this.pending = [];
    this.pendingBytes = 0;
    this.firstTitle = "";
    this.sniffed = false;
    this.progress.speed = this.progress.avgSpeed = 0;
    this.ctl = new AbortController();
    try {
      this.scratch = await newScratch();
      await hooks.host.setReferer([this.sourceUrl], this.referer);
      const dir = await scratchDir(this.scratch);
      this.handle = await dir.getFileHandle("radio", { create: true });
      this.writable = await this.handle!.createWritable();
    } catch (e: any) {
      Log(LogType.ERROR, "#radio", "start failed: " + (e?.message ?? e));
      await this.dropWritable();
      this.interruptDownload("Could not start: " + errorText(e));
      return;
    }
    if (this.aborted)
      return;
    this.recStart = this.lastData = this.lastFlush = Date.now();
    this.timer = setInterval(() => this.tick(), 1000);
    this.run = this.record();
    this.saveRun = this.run;
  }

  /** Once a second: the time limit, the stall timeout, and the progress. */
  private tick() {
    const now = Date.now();
    if (!this.endReason && now - this.recStart >= radioLimits.maxMs) {
      Log(LogType.WARN, "#radio", "recording limit reached (" + radioLimits.maxMs / 1000 + " s), stopping");
      this.endReason = "limit";
      this.ctl?.abort();
    } else if (!this.endReason && now - this.lastData >= radioLimits.stallMs) {
      Log(LogType.WARN, "#radio", "no audio for " + radioLimits.stallMs / 1000 + " s, stopping");
      this.endReason = "stall";
      this.ctl?.abort();
    }
    void this.flush().catch(() => { });
    this.updateProgress(true);
  }

  /** Connects (with retries), reads until the end, then saves. */
  private async record() {
    let failures = 0;
    let first = true;
    try {
      while (!this.endReason) {
        let res: Response;
        try {
          this.lastData = Date.now();
          res = await openStream(this.sourceUrl, this.referer, this.ctl!.signal);
          this.takeHeaders(res);
          if (!res.body)
            throw new Error("the response has no body");
        } catch (e: any) {
          if (this.endReason)
            break;
          // A refusal that no retry changes (not found, forbidden, not audio) fails at once.
          const final = e instanceof HttpError && [400, 401, 403, 404, 410].includes(e.status) || /^not an audio/.test(e?.message ?? "");
          if (final || ++failures > CONNECT_RETRIES) {
            if (this.bytes > 0) {
              Log(LogType.WARN, "#radio", "connection lost: " + (e?.message ?? e) + ", the audio so far is saved");
              this.endReason = "server";
              break;
            }
            throw new Error("Could not connect: " + errorText(e));
          }
          Log(LogType.WARN, "#radio", `connect failed (${e?.message ?? e}), retry ${failures} of ${CONNECT_RETRIES}`);
          await pause(1000 * failures, this.ctl!.signal);
          continue;
        }
        if (first) {
          first = false;
          this.nameAtStart = this.fileName;
        }
        this.emit("started");
        const metaint = parseInt(res.headers.get("icy-metaint") ?? "", 10);
        const icy = metaint > 0 ? new IcyReader(metaint) : undefined;
        const reader = res.body!.getReader();
        try {
          for (;;) {
            const { done, value } = await reader.read();
            if (done) {
              this.endReason ||= "server";
              break;
            }
            this.lastData = Date.now();
            failures = 0;
            const { audio, titles } = icy ? icy.push(value) : { audio: [value], titles: [] };
            if (titles.length && !this.firstTitle) {
              this.firstTitle = titles[0];
              Log(LogType.TRACE, "#radio", "stream title: " + this.firstTitle);
            }
            for (const piece of audio)
              await this.take(piece);
          }
        } catch (e: any) {
          if (this.endReason)
            break;
          if (++failures > CONNECT_RETRIES) {
            Log(LogType.WARN, "#radio", "stream lost: " + (e?.message ?? e) + ", the audio so far is saved");
            this.endReason = "server";
            break;
          }
          Log(LogType.WARN, "#radio", `stream interrupted (${e?.message ?? e}), reconnect ${failures} of ${CONNECT_RETRIES}`);
          await pause(1000 * failures, this.ctl!.signal);
        } finally {
          reader.cancel().catch(() => { });
        }
      }
      await this.finish();
    } catch (e: any) {
      if (this.aborted)
        return;
      Log(LogType.ERROR, "#radio", "recording failed: " + (e?.message ?? e));
      await this.dropWritable();
      this.interruptDownload(/QuotaExceeded/i.test(e?.name + e?.message) ? "Not enough storage for the recording (" + errorText(e) + ")" : errorText(e));
    } finally {
      this.stopTimer();
      this.run = undefined;
    }
  }

  /** Collects audio and writes it in pieces. */
  private async take(piece: Uint8Array) {
    if (piece.length === 0)
      return;
    if (!this.sniffed) {
      this.sniffed = true;
      this.audioExt = sniffExt(piece, this.audioExt);
    }
    this.pending.push(piece);
    this.pendingBytes += piece.length;
    this.bytes += piece.length;
    if (this.pendingBytes >= FLUSH_BYTES || Date.now() - this.lastFlush >= 1000)
      await this.flush();
  }

  private flushing: Promise<void> = Promise.resolve();
  /** Writes the collected audio. Writes run one after the other. */
  private flush(): Promise<void> {
    if (this.pendingBytes === 0 || !this.writable)
      return this.flushing;
    const data = new Uint8Array(this.pendingBytes);
    let at = 0;
    for (const p of this.pending) {
      data.set(p, at);
      at += p.length;
    }
    this.pending = [];
    this.pendingBytes = 0;
    this.lastFlush = Date.now();
    const w = this.writable;
    return this.flushing = this.flushing.then(() => w.write(data));
  }

  private stopTimer() {
    if (this.timer !== undefined)
      clearInterval(this.timer);
    this.timer = undefined;
  }

  /** Closes the scratch file without keeping its data. */
  private async dropWritable() {
    const w = this.writable;
    this.writable = undefined;
    this.pending = [];
    this.pendingBytes = 0;
    await w?.abort().catch(() => { });
  }

  /** The recording ended: closes the file and gives it to the browser. */
  private async finish() {
    this.stopTimer();
    if (this.endReason === "cancel" || this.aborted) {
      await this.dropWritable();
      return;
    }
    this.saving = true;
    try {
      await this.flush();
      const w = this.writable;
      this.writable = undefined;
      await w?.close();
      if (this.bytes === 0)
        throw new Error("The stream sent no audio.");
      const file = await this.handle!.getFile();
      const name = this.finalName();
      this.fileName = name;
      this.progress.size = file.size;
      this.progress.sizeExact = true;
      this.progress.percent = 1;
      this.progress.eta = 0;
      this.setPhase("save");
      const url = URL.createObjectURL(file);
      try {
        this.downloadId = await hooks.host.saveBlob(url, name);
      } finally {
        URL.revokeObjectURL(url);
      }
      this.savedNames = [name];
      this.progress.phase = "";
      this.finished = true;
      this.emit("progress", this.publicProgress());
      await this.release();
      this.emit(this.endReason === "user" ? "stopped" : "completed");
    } finally {
      this.saving = false;
    }
  }

  /** The name with the extension that the data shows, and the first stream title when the user did not rename the item. */
  private finalName(): string {
    let base = this.fileName.replace(/\.[A-Za-z0-9]{1,5}$/, "");
    if (this.fileName === this.nameAtStart && this.firstTitle)
      base += "_" + this.firstTitle.replace(/[<>:"/\\|?*\x00-\x1F]/g, "").replace(/\s+/g, "_");
    return safeFilename(base + "." + this.audioExt);
  }

  /** The user ends the recording. The audio until now is saved. */
  stop() {
    if (this.saving || !this.run || this.endReason)
      return;
    this.endReason = "user";
    this.ctl?.abort();
  }

  async cancel() {
    this.endReason = "cancel";
    this.ctl?.abort();
    this.stopTimer();
    await super.cancel();
    this.run = undefined;
  }

  discard() {
    this.endReason = "cancel";
    this.ctl?.abort();
    this.stopTimer();
    super.discard();
  }

  interruptDownload(reason?: string) {
    this.endReason ||= "cancel";
    this.ctl?.abort();
    this.stopTimer();
    super.interruptDownload(reason);
  }

  /** Recorded time, bytes and speed. A live recording has no size and no percent. */
  computeProgress() {
    const p = this.progress;
    if (this.finished)
      return;
    const now = Date.now();
    p.doneBytes = this.bytes;
    p.totalBytes = -1;
    p.size = NaN;
    p.sizeExact = false;
    p.percent = NaN;
    p.totalSeconds = NaN;
    p.eta = NaN;
    p.doneSegments = p.totalSegments = 0;
    p.segmentsStatus = [];
    if (p.phase !== "download" || !this.run) {
      p.doneSeconds = this.run ? p.doneSeconds : NaN;
      return;
    }
    p.doneSeconds = (now - this.recStart) / 1000;
    p.timeElapsed = p.doneSeconds;
    this.speedSamples.push([now, this.bytes]);
    while (this.speedSamples.length > 2 && now - this.speedSamples[1][0] >= 5000)
      this.speedSamples.shift();
    const [t0, b0] = this.speedSamples[0];
    if (now - t0 >= 400)
      p.speed = Math.max(0, (this.bytes - b0) / ((now - t0) / 1000));
    p.avgSpeed = p.speed;
  }

  /** A new engine cannot continue a live recording. */
  async restoreKept(): Promise<string> {
    return "live";
  }
}
