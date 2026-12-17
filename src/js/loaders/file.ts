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

import { HttpError, Log, LogType, safeFetch } from "../common";
import { Loader } from "./Loader";
import type { KeptState } from "../history";
import { isEndlessAudio } from "../endless";

/** Extension of a URL path, lower case, or "". */
function extOf(url: string): string {
  try {
    return new URL(url).pathname.match(/\.([A-Za-z0-9]{2,4})$/)?.[1]?.toLowerCase() ?? "";
  } catch {
    return "";
  }
}

/**
 * A plain file. Derivatives of one video (other sizes or formats) are more video tracks of one segment each.
 * The selected track is the file that the download gets.
 */
export class FileLoader extends Loader {
  /** Size in bytes of each track (-1: unknown). */
  private sizes: number[] = [];
  /** URL after redirects (HEAD). The engine uses it to find the same file twice. */
  finalUrl = "";
  /** Validators from the HEAD request. A part file continues only when they did not change. */
  private etag = "";
  private lastModified = "";
  /** Content-Type of the server, and whether it sends endless audio (a radio stream: the item becomes a live recording). */
  contentType = "";
  endless = false;

  constructor(source: string, referer: string | undefined, ext?: string) {
    super(source, referer, ext);

    // A single file is one track with one segment.
    this.addVideoTrackSegment(this.addVideoTrack("File"),
      {
        url: source,
        alotted: false
      }
    );
    this.addAudioTrack("Auto");
  }

  /** URLs of all derivatives. */
  variantUrls(): string[] {
    return this.muxTracks.videoTracks.map(t => t.segments[0].url);
  }

  /** Adds a derivative as a video track. Its size comes later from a HEAD request. */
  addVariant(url: string, label: string, firstLabel: string) {
    if (this.muxTracks.videoTracks.length === 1 && this.muxTracks.videoTracks[0].name === "File")
      this.muxTracks.videoTracks[0].name = firstLabel;
    const names = this.getVideoStreamNames();
    let name = label || "File";
    for (let n = 2; names.includes(name); n++)
      name = (label || "File") + " (" + n + ")";
    const id = this.addVideoTrack(name);
    this.addVideoTrackSegment(id, { url, alotted: false });
    this.sizes[id] = -1;
    safeFetch(url, this.referer, { method: "HEAD" }).then(r => {
      const len = r.headers.get("Content-Length");
      this.sizes[id] = len !== null && /^\d+$/.test(len) ? Number(len) : -1;
      if (this.videoTrackSelected === id)
        this.trackChanged();
    }).catch(e => Log(LogType.TRACE, "#file", "size of " + url + " unknown: " + (e?.message ?? e)));
    return id;
  }

  /** The selected file changed: its size and its extension apply. */
  trackChanged() {
    this.progress.totalBytes = this.sizes[this.videoTrackSelected] ?? -1;
    const ext = extOf(this.videoTrack.segments[0].url);
    if (ext && ext !== this.nativeExt) {
      this.nativeExt = ext;
      this.fileName = this.fileName.replace(/\.[A-Za-z0-9]{1,5}$/, "") + "." + ext;
    }
    this.updateSize();
  }

  protected keptFile(): KeptState["file"] {
    const s = this.videoTrack.segments[0];
    if (s.done || s.id === undefined || (!this.etag && !this.lastModified))
      return undefined;
    return { id: s.id, etag: this.etag, lastModified: this.lastModified, size: this.progress.totalBytes };
  }

  /** Weak ETags (W/) do not promise the same bytes, so only a strong ETag or Last-Modified counts. */
  protected sameFile(k: NonNullable<KeptState["file"]>): boolean {
    const strong = (e: string) => e && !e.startsWith("W/") ? e : "";
    if (k.size !== this.progress.totalBytes || k.size <= 0)
      return false;
    if (strong(k.etag) || strong(this.etag))
      return strong(k.etag) === strong(this.etag);
    return !!k.lastModified && k.lastModified === this.lastModified;
  }

  /** HEAD request. A radio server may refuse HEAD: then a GET gives the headers, and the body is not read. */
  private async head(url: string): Promise<Response> {
    try {
      return await safeFetch(url, this.referer, { method: "HEAD" });
    } catch (e: any) {
      if (!(e instanceof HttpError) || ![400, 405, 501].includes(e.status))
        throw e;
      const ctl = new AbortController();
      try {
        return await safeFetch(url, this.referer, { signal: ctl.signal });
      } finally {
        ctl.abort();
      }
    }
  }

  async fetch(tabTitle?: string) {
    try {
      const response = await this.head(this.videoTrack.segments[0].url);
      // Wiki pages have names like "File:Clip.webm". Such a link is a web page, not media.
      const type = response.headers.get("Content-Type") ?? "";
      if (/^(text\/html|application\/xhtml)/i.test(type))
        throw new Error("not a media file: the server sends a web page (" + type + ")");
      this.contentType = type;
      this.endless = isEndlessAudio(n => response.headers.get(n), response.status);
      if (this.endless)
        return;   // Downloadable.start0 replaces this loader
      this.finalUrl = response.url || "";
      this.etag = response.headers.get("ETag") ?? "";
      this.lastModified = response.headers.get("Last-Modified") ?? "";

      if (response.headers.has("Content-Length"))
        this.progress.totalBytes = Number(response.headers.get("Content-Length"));
      else
        this.progress.totalBytes = -1;
      this.sizes[this.videoTrackSelected] = this.progress.totalBytes;
      this.updateSize();

      const contentDisposition = response.headers.get("Content-Disposition")?.match(/[A-Za-z0-9._+-]+\.[A-Za-z0-9]{2,5}/g)?.pop() || null;
      if (contentDisposition)
        this.fileName = contentDisposition;
      else
        this.fileName = decodeURIComponent(new URL(this.videoTrack.segments[0].url).pathname.split("/").pop() ?? "")
          .match(/^[^/]+\.[A-Za-z0-9]{2,5}$/)?.[0] || "video." + (this.ext ?? "mp4");

      await super.fetch(tabTitle);
    } catch (error: any) {
      console.error("Error fetching size:", error.message);
      throw error;
    }
  }
}
