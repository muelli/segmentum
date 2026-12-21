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

/** Detection of endless audio (a radio stream) from response headers. The service worker uses it, so it imports nothing. */

/** Audio types that a radio stream sends. Playlists (mpegurl, scpls) are not in it. */
const RADIO_TYPES = /^audio\/(mpeg|mp3|mpeg3|x-mpeg|aac|aacp|aac\+|x-aac|ogg|x-ogg|opus|flac|x-flac)\b/i;
const ICY_HEADERS = ["icy-name", "icy-metaint", "icy-br", "icy-genre", "icy-pub", "icy-description", "icy-url", "icy-notice1"];

/**
 * True when the response is endless audio: an audio type, and either `icy-*` headers (a radio server) or no
 * Content-Length, no range support and no file validators (a static file has at least one of them).
 * `header` gives a response header by lower case name.
 */
export function isEndlessAudio(header: (name: string) => string | null | undefined, status: number): boolean {
  if (status !== 200 || header("content-range") || !RADIO_TYPES.test(header("content-type")?.trim() ?? ""))
    return false;
  if (ICY_HEADERS.some(n => header(n) !== null && header(n) !== undefined))
    return true;
  return !header("content-length") && !/bytes/i.test(header("accept-ranges") ?? "") && !header("etag") && !header("last-modified");
}
