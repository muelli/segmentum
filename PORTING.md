# Porting notes: Segmentum as a free alternative to Video DownloadHelper (Chromium MV3)

Base: Segmentum (GPL-3.0-or-later). Clean-room work; nothing taken from Video DownloadHelper. No DRM handling was
added or extended (the `ENC1_*` / abysscdn rules are untouched).

## What changed

- **`background.ts` crashed on every request** (missing `import { Log }`), so nothing was detected in Chromium. Fixed.
- **Engine moved out of the service worker.** MV3 service workers have no `Worker` and no Blob URLs. The download
  engine (`src/js/engine/Engine.ts`, loaders, `SegmentWorker`, mediabunny) now runs in an offscreen document
  (`src/js/entrypoints/offscreen`). The service worker only detects responses, forwards them, relays popup <-> engine
  and does what only it can: `chrome.downloads`, `declarativeNetRequest`, tab titles. State survives service-worker
  restarts because it lives in the offscreen document. On Firefox the same `Engine` runs inside the background page
  (`import.meta.env.CHROME` selects the path); `wxt build -b firefox` compiles, but the Firefox path is **not tested**.
- **"Failed to fetch" cause**: Chromium rejects a cross-origin `fetch(..., {referrer})`, and the extension's own
  requests carried no Referer/Origin, so CDNs that check them answered 403. Now `declarativeNetRequest` session rules
  set Referer and Origin for the extension's own requests to the media host (`setReferer` in `background.ts`).
  Chromium also hides `Referer` from `webRequest` unless `extraHeaders` is requested (it was always `undefined`);
  fixed, with the tab URL as fallback.
- **HLS grouping** (`loaders/m3u8.ts`): one item per master playlist. Video layers are the qualities (default: best);
  audio comes from `EXT-X-MEDIA` renditions and from audio-only `STREAM-INF` layers (CODECS without video, or
  `.aac`-like segments), plus a trailing "None". Variant playlists, segments and `EXT-X-MAP` init files are claimed
  by the item and no longer listed (`Engine.claimed`; detections are processed one at a time so a master claims its
  variants first). The extension's own requests are ignored by the detector. `EXT-X-MAP` (fMP4) is supported.
- **Output**: HLS is always remuxed to MP4 with mediabunny (video + chosen audio track, `fastStart: in-memory`);
  before, a lone `.ts` stream was saved as a `.ts` named `.mp4`. A download is COMPLETED only once the browser has
  finished writing the file.
- `siterules.ts`: the `.m3u8` URL rule never matched (`\\.` in a regex literal); fixed, and anchored to the path.
- HLS audio segments (`.aac`/`.mp3`) start with an ID3 timestamp tag each; concatenated, the demuxer stopped after the
  first segment (audio 6 s of 2082 s on the real lecture). The tags are stripped before remuxing; the test fixtures carry them too.
- Fixed popup: audio track list was not refreshed after fetch; `downloadCompleted` fell through to `downloadFailed`.
- Plain files take their name from the URL when there is no Content-Disposition.
- Trace log is always on (`globalThis.__streamdlLogs`, ring buffer); control API `globalThis.__streamdl` (api 2, async,
  see the end of `background.ts`) is reachable with Playwright `worker.evaluate`.

## Build and test

```bash
./build-chrome.sh                 # pnpm via corepack (pinned to 10), builds .output/chrome-mv3
tests/test_streamdl.py               # uv script: fixtures with ffmpeg, local servers, Chromium headless=new, asserts, exit status
tests/test_streamdl.py --headed      # same with a visible window
```
`test_streamdl.py` needs ffmpeg/ffprobe and the Playwright Chromium; it uses a throw-away profile (so no stale cached
service worker; `probe_streamdl.py` deletes `<profile>/Service Worker` for that reason). Fixtures (~1.2 MB) are cached in
`tests/.fixtures`. No Xvfb needed (`xvfb-run` is not installed here).

What the harness asserts: page and media on different origins, media origin answers 403 unless the page is the Referer;
akamai-like master (video-only `.ts` layer + audio-only ADTS `.aac` layer), standard fMP4 master with two qualities +
`EXT-X-MEDIA` audio, the same master under a second name, a plain MP4, a WebVTT file. Exactly five items are listed;
qualities/audio tracks and defaults; popup shows them; a download is started by a click in the popup and the others via
the API; each output is checked with `ffprobe` (streams, height, duration, A/V start offset) and
`ffmpeg -v error -f null -`; quality selection (low quality gives 90p); no ERROR line in the trace; no 403 at the media origin.

## Big downloads (checkpoint, ROADMAP step 1 not finished)

- Segments are written to a scratch folder in OPFS by `SegmentWorker` (ID3 stripped while writing); remux reads them
  through a mediabunny `CustomSource` and writes the MP4 in chunks to OPFS; the finished file goes to `chrome.downloads`
  via a blob URL of the OPFS `File`. Scratch is deleted after completion/stop/failure/remove and stale scratch at start.
- Measured on a ~280 MB, 40-segment 720p fixture (anon memory of the Chromium tree): old code +1412 MB, now +240-260 MB.
  **Still not flat**: growth is about 0.5 per output byte at larger sizes; cause not isolated (extension renderer, partly
  live memory). The harness prints this and reports it as KNOWN; `--strict-memory` makes it fail (target: < 40% of output).
- Behaviour changes: the MP4's index (`moov`) is now at the end (`fastStart: false`); pause/resume no longer duplicates a
  segment; "stop" reports stopped even if nothing was saved.
- Not tested: pause/resume/remove on the new path; Firefox at runtime (OPFS + sync access handle in a background-page
  Worker, StreamTarget onto an OPFS writable, downloading an OPFS File). The Firefox build compiles.
- Next: fetch-only spike (large fetches in a worker, with and without writes) to split download from remux memory.

## Licensing

Relicensed to AGPL-3.0-or-later on 2026-12-05 (Segmentum is GPL-3.0-or-later; GPLv3/AGPLv3 section 13 allows the
combination). `COPYING` is the AGPLv3 text, `LICENSES/` holds GPL-3.0, AGPL-3.0, MPL-2.0 and THIRD-PARTY.md. Files we
wrote: AGPL header + `SPDX-License-Identifier: AGPL-3.0-or-later`. Upstream files we modified: Hari Saksena's (or
"cognizance") copyright and GPL notice kept verbatim, our copyright line added, `GPL-3.0-or-later AND AGPL-3.0-or-later`
and a note that our modifications are AGPL and the whole is conveyed under the AGPL. Unmodified upstream
(`FileTypes.ts`): `GPL-3.0-or-later`.
Code from the former free (CC0) Video DownloadHelper repository may be reused with a provenance comment; nothing has been taken so far.

## Still missing compared to a full VDH replacement

- Vimeo JSON-DASH (loader exists, untested here); DASH `wvtt` subtitles and subtitles of live streams.
- A plain `.vtt` file found on its own is saved as is (no pairing with a video).
- Page-embedded stream sniffing beyond the `content-m3u8` inline playlist (per-site rules: see "Site rules" below).
- Whole file is assembled in memory (a long video means a big Blob); no streaming to disk.
- Only the default tab-title-based file names; no templates. Referer rules are per media host and persist until the
  browser session ends; custom headers (Cookies other than the browser's, Authorization) are not replayed.
- Firefox path untested; service-worker restart (state lives in the offscreen document, but it was not exercised);
  the real lecture page was downloaded once by hand with `probe_streamdl.py --hold 330 --try-download 0 <url>`: 720p,
  2082.78 s video and audio, decodes without errors, sound present at 60/1000/2000 s (lip-sync and playback not checked by ear).

## Big downloads: where the memory goes (fetch-only spike, 2026-12-04)
Measured with `tests/spike_fetch_memory.py` and `tests/spike_extension_memory.py` (private anonymous memory per Chromium process type).
- Fetching and writing segments is cheap: in a plain Chromium, 900 MB fetched and discarded grows the renderer by 33 MB,
  300 MB written to OPFS from a Worker by 22-30 MB. In the extension the whole fetch phase (300 MB, 4 in flight) costs 10-56 MB.
- Playwright inflates what it watches: a Playwright-driven page grows ~0.8 per fetched byte even when it only fetches and discards
  (CDP network tracking). Earlier harness numbers summed all processes and mislabelled them (helpers rewrite argv into one string,
  so `--type=` has to be searched in the whole command line); `test_streamdl.py` now reports per process type and ignores the browser process.
- The growth is in the remux. With the output sink replaced by a discarding one it is the same (+289 MB); reading the segment files
  alone is +90 MB; demuxing only (mediabunny `EncodedPacketSink.packets()` over the segments, nothing written) is +246 MB, with our
  `concatSource` or with mediabunny's own `BlobSource` on a `Blob` of the parts. So mediabunny 1.55.7's MPEG-TS demuxer holds about
  the whole input while it iterates (0.9 per byte); 722 MB output peaked at 660 MB in the offscreen renderer and fell back to 94 MB
  when the conversion ended, so it is retention, not lazy garbage collection.
- Not yet measured: fMP4/CMAF input (most non-Akamai HLS), audio-only TS. Cause inside mediabunny not found.
- Options: find and fix the retention in mediabunny (upstream), remux per segment where the format allows, or write raw `.ts` when
  the input is large (no memory, plays everywhere), or test the fMP4 path first: it may not be affected.

## Firefox runtime (first run, 2026-12-04; Firefox 161, `tests/test_firefox.py`)
Selenium + geckodriver load `.output/firefox-mv2` as a temporary add-on (test-only copy with a fixed add-on id and a bridge:
page postMessage -> content script -> second background script -> `globalThis.__streamdl`; Marionette cannot open moz-extension pages).
- Works: detection, listing, 4 parallel fetches into OPFS from Workers spawned by the background page (sync access handles),
  mediabunny remux through `StreamTarget` onto an OPFS writable, download of a blob URL made from an OPFS file.
  40 x 10 s 720p TS (275 MB) and fMP4 (278 MB): complete in 38 s / 11 s, ffprobe reads them, `ffmpeg -f null` decodes with no errors.
- Fixed on the way: `saveBlob` used `chrome.downloads.download`, which returns undefined in Firefox (callback API); now `browser.downloads`.
  The merged log showed every line twice because the engine shares the page with the background (deduplicated).
- NOT fine: memory. The content process hosting the background page peaks at about +1960 MB (TS) / +1466 MB (fMP4) for a 275 MB output,
  7x. Firefox would not survive a 1 GB download. Cause not isolated; same bisect as for Chromium is needed (fetch only, read only,
  demux only), plus whether it is garbage-collection lag (a forced GC or a longer run would show it).

### Firefox memory bisect (2026-12-04, 40 segments, 300 MB, peak growth of the add-on's content process; `tests/test_firefox.py --spike MODE`, temporary switches since removed)
| mode | growth |
|---|---|
| fetch + OPFS write only | +201 MB |
| + read all segment files | +201 MB |
| + demux only (`EncodedPacketSink`, our source) | +420 MB |
| + demux only (mediabunny `BlobSource`) | +487 MB |
| full remux, output sink discarded | +1975 MB |
| full remux, real output | +1845 MB |
- Linear in size: 68 MB output +538 MB, 141 MB +1096 MB, 275 MB +1845..1975 MB (7-8x). An 80-segment (550 MB) run did not finish on this
  machine (15 GB RAM, nearly all in use); do not scale up here.
- So in Firefox the Conversion/Output half of the remux costs ~1.4 GB on top of the demux (Chromium: the whole remux ~ the demux, +250..310 MB).
  Not the sink, not the demuxer alone, not our source. Candidates: packet data copied and freed late (SpiderMonkey counts ArrayBuffer
  memory late, so garbage may simply not be collected under no pressure), or mediabunny's muxer holding sample data.
- Next: a mediabunny-free path for the common case (per-segment fMP4 -> concatenation needs no remux; TS -> own minimal TS demux or raw .ts),
  or process the input in pieces with a fresh Input/Output per chunk to bound what any one holds.

## Chunked remux (bounded memory)

`Loader.muxChunked` (single-input HLS, more than 8 segments): every 8 segments get their own `Input`/`Output`
(fragmented MP4 in a temp OPFS file, `input.dispose()` afterwards); the pieces are joined (first piece's
ftyp+moov, every piece's moof/mdat with renumbered mfhd sequence numbers; mfra dropped). `Conversion` rebases
each output to its input's first timestamp, so each piece is converted with `trim: { start: origin }` to keep
one timeline (a piece starting before the previous end continues the timeline instead). Segment files are
deleted as their piece is joined. The result is a fragmented MP4 (ffprobe/ffmpeg read it, duration and A/V
start are right; players that need a classic moov at the start may not like it: not checked beyond ffmpeg).
Audio+video (two inputs) is chunked the same way, see below.

| | before | after |
|---|---|---|
| Chromium raw (no CDP), 541 MB output | renderer peak ~660 MB (0.9x) | +257 MB; 40 segments gives the same peak (bounded) |
| Firefox 281 MB output | +1845 MB | +497 MB |
| Firefox 574 MB output | not runnable | +581 MB, valid file, 0 decode errors |

Firefox: without deleting segment files as they are consumed, 80 segments (600 MB) + output (560 MB) ended
in `QuotaExceededError` at save time (OPFS quota, about 1.1 GB total on this machine). `unlimitedStorage` did not
lift it in the Selenium temporary install (not kept). Deleting consumed segments fixed the 80-segment case.

### Audio+video (two inputs) chunked

`muxChunked` also takes separate audio. Pieces are 8 video segments; the audio segments of the same time span
(EXTINF durations, now kept on each segment by `m3u8.ts`; share of the count when durations are unknown) go into
the same piece, so differing segment counts are fine. Per piece: a fresh `Input` per track, one fragmented `Output`,
two composable `Conversion`s (video first, so track ids match the first piece's moov, which has both tracks), both
`Input`s disposed. Each track keeps its own timeline: `trim.start` = that track's origin, timed by the track it
contributes (`getFirstTimestamp([track])`, `computeDuration([track])`), so discarded audio in a muxed video input
does not shift it. ADTS audio (ID3 stripped by the worker) starts at 0 in every piece; the restart rule
(piece starts before the track's end) continues the timeline. Video and audio each start at 0, as in the unchunked
remux. fMP4 init segments (part starting with ftyp/moov) are put in front of every piece of their track and are not
deleted until the end; this also applies to single-input fMP4.

Fixtures: `test_streamdl.py` scenario `bigav` (master: video-only .ts layer 40 x 10 s, ADTS+ID3 audio layer
20 x 20 s); `test_firefox.py --fmt av` (same layout, `--segments N`).

| peak anon growth (MB) | before (unchunked A+V) | after (chunked A+V) |
|---|---|---|
| Chromium (Playwright), bigav 40 seg, ~283 MB output: renderer | +212 | +230 |
| Firefox, `--fmt av --segments 40`, ~287 MB output: tab process | +1603 | +452 |
| Firefox, `--fmt av --segments 20`, 145 MB output: tab process | - | +654 |
| Firefox, `--fmt ts --segments 40` (single input, regression) | - | +633 |
| Firefox, `--fmt fmp4 --segments 40` (single input, init per piece) | - | +597 |

All outputs: ffprobe 1 video + 1 AAC stream, A/V start 0/0, durations 400.0/400.03 s (av), 0 decode errors.
Chromium stays at a flat ~200-230 MB renderer growth for either 40-segment case (with or without chunking);
Firefox drops from ~5.5x the output to a level that does not grow with the output (20 vs 40 segments).

## DASH (`.mpd`, ROADMAP step 2, 2026-12-04)

`loaders/mpd.ts` (`MPDLoader`, `FileTypes.VIDEO_DASH_XML`; detected by `dash+xml` content type or a `.mpd` path served as
generic XML/octet-stream/plain). Parsed with `DOMParser` (offscreen document / Firefox background page). One item per MPD;
video representations are the qualities (best bandwidth first and preselected), audio representations of separate
AdaptationSets the audio tracks (Role main first), plus "None". Output always remuxed to MP4 through the OPFS spool and
`muxChunked` (more than 8 video segments, or any Period break), so memory is bounded as for HLS.

| Feature | State |
|---|---|
| SegmentTemplate `$RepresentationID$` `$Number$` `$Time$` `$Bandwidth$`, `%0Nd`, `$$` | works (tested: `$Number%05d$`, `$Time$`, `$Bandwidth$`) |
| SegmentTemplate `@duration` (count from Period duration, last segment shortened, `endNumber`) | works (tested) |
| SegmentTimeline (`t`, `d`, `r`, `r=-1` up to next `t`/Period end) | works (tested `r`; `r=-1` not tested) |
| SegmentList (Initialization sourceURL/range, SegmentURL media/mediaRange, `@duration` or SegmentTimeline) | works (tested media; mediaRange not tested) |
| SegmentBase `indexRange` (sidx fetched at listing time, split into byte-range segments; Initialization range) | works (tested); hierarchical sidx refused |
| BaseURL only (no segment info): one whole file per track | implemented, not tested |
| BaseURL MPD > Period > AdaptationSet > Representation, relative, nested | works (tested MPD+AdaptationSet, Period) |
| Inheritance of segment info from AdaptationSet/Period | implemented, not tested (ffmpeg puts it on the Representation) |
| Multiple Periods (concatenated; tracks matched by id, else height/bandwidth/lang) | works (tested: 2 Periods, timestamps restart, continuous output) |
| Init segments (fMP4), separate audio AdaptationSet, per-segment durations | works (tested) |
| Audio-only MPD (audio offered as the "video" track) | implemented, not tested |
| ContentProtection (DRM): track names get " [DRM]", start refuses (WARN, FAILED "Protected by DRM, cannot be downloaded"; the popup button stays usable) | works (tested); nothing circumvented |
| Subtitles (text AdaptationSets) | offered as subtitles, embedded into the MP4 (see "Subtitles in the MP4"); trick-play/image sets skipped (TRACE log) |
| Live (`type="dynamic"`) | recorded (see "DASH subtitles and live") |
| xlink Periods, `Location`, multiple BaseURL (CDN failover), `$SubNumber$` | not supported (first BaseURL used) |

Loader changes shared with HLS:
- `Segment.discontinuity` (first media segment of a later Period): `muxChunked` starts a new piece there, puts the
  audio of the same Period into it, and continues each track's timeline exactly where it ended (timestamps of the new
  Period do not matter). `MUX` takes the chunked path whenever such a break exists.
- A part with a duration is a media segment, never an init segment (a whole-file MP4 as one segment starts with ftyp).
- Segment worker failures are now logged (`segment failed: <url>: <error>`), before they were silent.
- `partsOf` no longer attaches a duration to the previous part when a segment is missing (only matters on stop).

Fixture notes: ffmpeg 8 `-f dash` with `$Time$` names the first audio segment by its negative priming timestamp
(`chunk-1--1024.m4s`) while the MPD says `t="0"`; the test renames it. ffmpeg does not write SegmentBase; the test
writes a single-file `-global_sidx 1` output and rewrites its SegmentList into `SegmentBase indexRange`. ffmpeg's
SegmentList/SegmentTemplate `@duration` is nominal (audio has one more, short segment than the MPD implies); the loader
follows the MPD, so up to one audio frame block at the end may be missing for such MPDs (within the test tolerance).

## HLS completeness (ROADMAP step 3, 2026-12-04)

| Feature | State |
|---|---|
| AES-128 (`EXT-X-KEY METHOD=AES-128`, key URL): IV explicit or from the media sequence number, key rotation (key per segment), encrypted `EXT-X-MAP` | works (tested: IV from sequence starting at 5, explicit IV, key in another directory behind the Referer check; Firefox `--fmt aes`); rotation and encrypted MAP implemented, not tested |
| SAMPLE-AES, SAMPLE-AES-CTR, FairPlay/Widevine/PlayReady key formats | tracks marked " [DRM]", start refused (WARN, FAILED); nothing circumvented (tested: SAMPLE-AES) |
| `EXT-X-BYTERANGE`, `EXT-X-MAP` with `BYTERANGE` | works (tested: `-hls_flags single_file` .ts and fMP4); a server that ignores Range is handled (whole response cut to the range), not tested |
| `EXT-X-DISCONTINUITY` | `Segment.discontinuity` as for DASH Periods: new remux piece, each track's timeline continues (tested: two encodes, timestamps restart, continuous output, 200 frames) |
| Subtitle renditions (`EXT-X-MEDIA TYPE=SUBTITLES`, segmented WebVTT) | offered as a third list in the popup ("No subtitles" default) and as `qualities.subtitles` / `select(id, v, a, subtitle)` in the API; the chosen one is fetched before the remux, merged (X-TIMESTAMP-MAP applied relative to the output video's first timestamp, cues repeated across segments kept once) and embedded into the MP4 (2026-12-05; before: a `<video name>.<rendition>.vtt` side file). Tested (cue times within 0.1 s) |
| Audio groups (`EXT-X-MEDIA TYPE=AUDIO`) | renditions de-duplicated by URI; same NAME in several groups gets ` [group]`; language appended when the name does not contain it; default audio = DEFAULT=YES of the chosen quality's group, else the group's first |
| Live/event playlists (no `EXT-X-ENDLIST`) | listed with " [LIVE]"; a download records: the chosen playlists are read again every target duration (1-10 s), new segments appended by media sequence number, until `EXT-X-ENDLIST`, Stop (saves what is complete), or 4 h of media. Segments that left the window before a refresh are logged (WARN) and the gap is treated as a discontinuity. Tested: sliding window of 3, 6 x 1 s, all 6 recorded, continuous |
| Quality names | `<height>p[fps if > 30] <bandwidth k/M> [codec family if mixed] [HDR range]`, best first (height, then bandwidth); best unprotected preselected |
| Progress in bytes/time | not done (still segment counts) |

AES-128 is decrypted in the segment worker as the bytes arrive (`loaders/aes.ts`, table-driven AES, one reused output buffer,
last block held back for the PKCS#7 padding); nothing beyond the chunk in flight is buffered and a pause/resume continues the
CBC chain. A first version used WebCrypto (one-shot `decrypt` per chunk with an appended padding block): correct, but in Firefox
the per-chunk buffers were collected late and memory grew with the download (40 x 10 s 720p: tab +948 MB vs +670 MB for the same
stream unencrypted). With `aes.ts`: +635 MB (same as unencrypted, i.e. bounded as before). JS AES runs at ~60 MB/s per worker (node).

Live limits: separate video and audio playlists are refreshed independently from where each stood when the download started;
no alignment by `EXT-X-PROGRAM-DATE-TIME`, so a live A+V pair can start out of sync by up to a segment. Pause keeps refreshing
(segments are listed, fetched after resume). LL-HLS parts, `EXT-X-SKIP` delta updates and blocking reloads are not used.

## Subtitles in the MP4 (2026-12-05)

mediabunny 1.55.7 has subtitle tracks (`TextSubtitleSource`, `Output.addSubtitleTrack`), but writes them only as WebVTT
in MP4 (`wvtt`); ffprobe 8 shows such a track as `data`/`unknown` and ffmpeg, mpv and ffmpeg-based players cannot read
it (checked). So `loaders/mp4text.ts` writes a 3GPP timed text track (`tx3g`, ffmpeg `mov_text`) into the finished MP4:
- Cues: the merged WebVTT is parsed, tags removed (tx3g has no inline markup), and the timeline is cut at every cue
  boundary (overlapping cues share a sample, gaps are empty samples). Timescale 1000, sample entry with the default
  style of ffmpeg's `mov_text` encoder, handler `sbtl`, `nmhd`, language from HLS `LANGUAGE` / DASH `@lang` (ISO 639-2/T).
- Unchunked remux (moov at the end): the moov is cut off and replaced by an mdat with the samples and a new moov with
  one more trak (`next_track_ID` raised). The media data does not move.
- Chunked remux (fragmented): the moov of the first piece gets the trak and a `trex`; one moof/mdat with all samples
  (`tfdt` 0, `default-base-is-moof`) follows the moov directly, so a player has all cues before the media. Fragment
  sequence numbers continue after it.
- Fallback: when embedding fails (or the output is not remuxed), the WebVTT is saved as `<video name>.<track>.vtt` as
  before (WARN in the trace). A subtitle download failure does not fail the download (WARN, saved without it).
- Checked: ffprobe shows `mov_text`, language tag; `ffmpeg -map 0:s:0 -f webvtt` gives the cues back (tests compare
  text and times, within 0.1 s); `ffmpeg -f null` decodes without errors. Browsers do not render MP4 text tracks.

## DASH subtitles and live (2026-12-05)

| Feature | State |
|---|---|
| Text AdaptationSets (`contentType="text"`, `text/vtt`, `application/ttml+xml`, codecs `stpp`/`wvtt`) | offered as subtitles: name from Label, else `@lang`; the format is added when two have the same name. Cue times are relative to the Period start (Period start added; `stpp`: `presentationTimeOffset` removed) |
| WebVTT: one file (BaseURL) or segments (SegmentTemplate/List) | works (tested: file; `$Number$` segments with a cue repeated in two segments, kept once) |
| TTML: one file or segments as plain XML | works (tested: clock times, ticks with `ttp:tickRate`, `s` offsets, `dur`, `<span>`). Text and timing only: `<p>` is a cue, `<br/>` a line break; styles, regions, sequential (`seq`) timing ignored |
| TTML in MP4 (`stpp`): TTML documents read from the mdat boxes | works (tested with hand-made segments: init without samples, two media segments, a cue repeated in both) |
| WebVTT in MP4 (`wvtt`), unknown formats | listed with " [not supported]"; the start fails with "Subtitle "...": WebVTT in MP4 segments (wvtt) is not supported yet. Choose another subtitle or none." (tested) |
| Live (`type="dynamic"`): SegmentTimeline (`$Number$` with moving `startNumber`, or `$Time$`) | works (tested: window of 3, 1 s segments, video + audio, 6 recorded until `type="static"`, continuous, 150 frames) |
| Live: SegmentTemplate `@duration` without a timeline | the complete segments from `availabilityStartTime` and the local clock; starts at most 30 s (or `timeShiftBufferDepth`) behind the edge (tested: same layout, 6 segments) |
| Live: SegmentTimeline `r=-1` | ends at the live edge (not tested) |
| Live: user Stop | saves what is complete (tested: never-ending MPD stopped after 4.5 s, file valid, scratch removed) |
| Live: end conditions | MPD becomes static; Stop; no new segment for 60 s; 5 MPD failures in a row; 4 h of media |
| Live: new Periods, `Location` | a new Period continues the track by representation id (else nearest size) and restarts the timeline (discontinuity); `Location` is used for refreshes (not tested) |
| Live: subtitles | not offered (text sets of a dynamic MPD are skipped) |

Live details: the listing shows the window at fetch time; the start reads the MPD again and takes the current window
(old segments may be gone from the server by then). Refreshes run every `minimumUpdatePeriod` (else the segment
duration), 1-10 s; new segments are recognised by URL and byte range. A segment that left the window before a refresh
is logged (WARN) and the gap becomes a discontinuity. Segments go to OPFS as for VOD, the output is remuxed in pieces at
the end (memory bounded, disk grows with the recording). Video and audio each start at 0 (no alignment by presentation
time, as for HLS live). Loader changes: `Segment.time` (DASH presentation time), `Segment.offset` (subtitle cue shift),
`Track.lang`, `Track.unsupported`, `fetchSubtitle` is overridable, `mergeWebVtt` takes per-segment shifts.

Fixtures (`tests/test_streamdl.py`): `dashsubs` (ffmpeg `-f dash` 10 x 1 s, so the chunked remux; text sets added to the
MPD: `subs_en.vtt`, `sub_de_$Number$.vtt`, `subs_fr.ttml`, `stpp_$Number$.m4s`, a `wvtt` set without files);
`dashlive` (ffmpeg `-f dash` with SegmentTimeline; the media server builds `live.mpd`, `num.mpd` and `stop.mpd` from it
with a clock, as for the HLS live fixture).

## Detection beyond network requests (ROADMAP step 4, 2026-12-04)

No new permission. The content script needs the existing `<all_urls>` host permission only (`all_frames`, `document_idle`,
read-only: it injects no page script and changes nothing in the page); the badge uses `browser_action`/`action`, which
needs no permission; navigation is seen through the `main_frame` requests `webRequest` already observes (no `webNavigation`).

| Feature | State |
|---|---|
| `<video>`/`<audio>` with http(s) `src`/`currentSrc`, `<source>` children, preload="none" (never requested) | works (tested Chromium + Firefox: plain, `<source>`) |
| Elements inserted/changed later (MutationObserver on `src` and added media nodes, capture-phase `loadstart`/`loadedmetadata`/`play`) | works (tested: inserted after 0.8 s) |
| Iframes (`all_frames`; items belong to the top tab, Referer = the frame's URL) | works (tested, and downloaded) |
| DOM and network report the same file: listed once (one item per resource and tab) | works (tested: `<source>` with preload) |
| Audio files (`audio/*`, or `.mp3/.m4a/.ogg/.opus/.flac/...` with a generic content type); fallback extension from the URL | works (tested: mp3 played by a detached `<audio>`) |
| Blob/MediaSource players: blob never listed; the tab is marked MSE and files fetched by script (`xmlhttprequest`) there are segments: hidden, also if they were listed before the MSE report | works (tested: master m3u8 + `.mp4` fragment, only the master listed) |
| Small files: under 64 KiB (storage key `minFileSize`) dropped; size from Content-Range total or Content-Length; DOM finds without a known size are HEAD-checked before they are shown | works (tested: autoplayed and fetched 1-frame mp4s, nothing listed) |
| Per-tab list: badge count per tab; a new `main_frame` request clears the tab's items that are not downloading/downloaded and its MSE/EME state; popup selects "Active tab" when the current tab has items | works (tested: badge per page, navigation in one tab drops the previous page's item; Firefox runs all pages in one tab) |
| File name from `og:title` (or `twitter:title`), else the tab title | works (tested) |
| EME: MediaKeys attached to a media element (polled 60 s) or an `encrypted` event marks the HLS and DASH streams of the page `drmMaybe` (popup tag "may be DRM", the download is tried); nothing circumvented by this (manifest-declared protection still refuses as before) | works (tested with ClearKey `setMediaKeys`) |
| Inline VOD playlist (`content-m3u8`) | now tagged with the sending tab and frame URL (was the active tab); not tested |
| Tab closed | items stay listed (downloads may run on); only the tab's page state is dropped |
| SPA navigations (`history.pushState`), `<a href=*.mp4>` links, JSON player configs | not detected |

Engine: `claimed` is now url -> item id and is released when the item is removed (it used to keep blocking a removed master's
variants). Remove emits `entryRemoved`; `drmChanged` marks an item. Firefox: the extension's own requests are recognised by
`originUrl` (Chromium: `initiator`); before, in Firefox they reached the detector.

Network detection fixes found on the way (Firefox): a playlist the page fetched a second time came from the HTTP cache /
a 304 revalidation and was never detected: `onBeforeSendHeaders` does not fire for cache hits, and a 304 carries no
Content-Type, which made `detectFiletype` give up before the URL rules. Requests are now tracked from `onBeforeRequest`
(Referer filled in by `onBeforeSendHeaders` when it fires, else the tab URL), responses handled by whichever of
`onHeadersReceived`/`onResponseStarted` comes first, and URL rules apply without a Content-Type.

## Usability (ROADMAP step 5, 2026-12-04)

No new permission: "Show file" is `downloads.show` (`downloads`), "open" is `tabs.create` (none), SPA navigation is seen
through `tabs.onUpdated` (`tabs`), the clipboard is written from the popup on a click (user activation, no
`clipboardWrite`), settings are in `storage.local` (`storage`). The ko-fi image the old popup loaded from the web is gone
(a remote request every time the popup opened).

| Feature | State |
|---|---|
| Progress in bytes and time: bytes done, size (exact for files; streams: estimated per track from bytes per media second of the segments done, before that from the playlist's AVERAGE-BANDWIDTH/BANDWIDTH or DASH `@bandwidth`), speed over the last 5 s, time left, media time done/total, phase (download, writing MP4 with piece count, saving) | works (tested Chromium + Firefox: estimate within 10 % of the real size once a segment is in, speed/ETA known, percent never goes back, exact size after saving) |
| Pause / resume on the OPFS path | works (tested both, throttled 300 MB / 140 MB fixture): requests are aborted (`AbortController`, also before the response headers arrived; before, a request still waiting for headers ran on), nothing is transferred while paused, resume continues cut segments with a Range request (bytes sent = size), output complete and decodes. Fixed: resume never handed out new segments when the workers were idle at the pause (the download hung). Pause is ignored while the MP4 is written |
| Cancel (new): abort, delete the scratch files, back to IDLE | works (tested both: IDLE, scratch empty, no request running 1 s later, nothing saved); also during the remux (Chromium tested: stops at the next piece) |
| Remove during a download | works (tested both: gone, scratch empty, no request running); a remux in progress is stopped first, workers terminated |
| Stop and save (live recordings) | button only for live items; unchanged otherwise (no test of its own: the live test ends by ENDLIST) |
| Segment errors | a failed segment is fetched again twice (after 1 s, 2 s; WARN), then the download fails with a message: "Segment 3 of 40 failed: HTTP 404 Not Found (url)"; also "Could not read the playlist: ...", "The chosen track is DRM-protected ...", "Not enough storage for the temporary files", "not saved: the save dialog was cancelled". Shown in the item with a Retry button. Tested Chromium (404 x 3 -> FAILED, message, retry -> COMPLETED; every segment failing once -> COMPLETED) |
| Queue: at most `maxDownloads` (default 3) downloads run, more are QUEUED (new state 8) and start in order | works (tested Chromium with 1) |
| Popup rewritten: views "This tab" (default when the tab has items) / "All" / "Downloads" with counts, newest first; per item name, host, kind, size (~estimate), duration, tags DRM/LIVE/state, quality/audio/subtitle pickers (hidden when there is no choice, locked while downloading), progress line, error, buttons Download/Resume/Pause/Stop and save/Cancel/Retry/Show file, rename, copy URL, open URL in a new tab, remove; toolbar: download all (2+ idle items shown), clear (shown items that are not running), settings | works (tested Chromium: views, arrow keys, per-tab list, DRM tag on an EME page and on the protected MPD with start disabled, quality picker reaches the engine, rename (extension kept, Escape cancels) and the saved name, copy (notice; clipboard read not allowed headless), open in a new tab, download all, clear, labels on every control); Firefox (popup framed by the test page): list, rename, start, completed state, clear |
| Page-derived text in the popup | was inserted as HTML (a page title with markup ran in the extension page); now always `textContent` |
| Options page (`options.html`, opens in a tab): folder inside the download folder, ask where to save (`saveAs`), file name template (`{title}` `{name}` `{host}` `{date}`, default `{title}_{name}` = old names) with example, downloads at a time, connections per download (was the +/- in the popup), minimum media size (KiB), list linked media files, theme; stored on change, restore defaults | works (tested Chromium: stored, template applied to a new item, saved into the folder, min size hides a file, queue with 1, defaults restored; Firefox: defaults shown, a change stored). `saveAs` not tested (needs a dialog) |
| Light/dark follows the system (`prefers-color-scheme`), override in the options | works (tested Chromium: computed background differs) |
| i18n: `browser.i18n`, `_locales/en` and `de` (all popup/options strings) | works (en tested; de has every key; German UI not driven by a test) |
| SPA navigation (`history.pushState`): `tabs.onUpdated` with a URL no `main_frame` request explains clears the tab's items that were not downloaded; the content script reports the page again 1 s after it sees the new URL; fragment-only changes are ignored | works (tested Chromium + Firefox) |
| `<a href="....mp4|mp3|m3u8|mpd|...">` links (top frame, at most 30 per page, setting `links`, default on); files are HEAD-checked like other DOM finds | works (tested Chromium + Firefox) |
| `list()` only returns items that are shown (a file whose size is still being checked is not) | changed |
| Not done | "Show file" for the subtitle file; German UI in a test; screen-reader pass beyond labels (history and restart recovery: see the next section) |

## History, restart recovery, test API only in test builds (ROADMAP step 5, 2026-12-05)

| Feature | State |
|---|---|
| Download history in `storage.local` (`history.ts`, key `history`, newest first, at most 200): title, URL, page, date, size, file name, state completed/failed/cancelled, error, browser download id, type, chosen tracks. The engine records the end of each started download (`Engine.record`); the background is the only writer (`addHistory`/`removeHistory`/`clearHistory`, serialized); the popup reads storage and follows `storage.onChanged` | works (tested Chromium: entries for completed, cancelled and failed downloads with all fields, nothing for items never started, still there after a browser restart; Firefox: completed and cancelled entries, popup view with Open and Show file) |
| Popup view "History": state tag, host, size, date, error; Show file (`downloads.show`, file checked with `downloads.search`), Open (`downloads.open`, Firefox only: Chromium needs the extra `downloads.open` permission), Download again (a new item with tab -1 that fetches the playlist again, keeps the file name and tracks), copy URL, remove one, clear all | works (tested Chromium: list, order, buttons, labels, remove one, download again -> COMPLETED with the stored name and Referer, clear) |
| Option "Keep a download history" (default on); off deletes the stored history (background `storage.onChanged`) and stops new entries | works (tested Chromium) |
| Service worker restart (Chromium MV3): the engine in the offscreen document keeps running. The popup port connects again; DNR session rule ids are read back from `getSessionRules` (a new worker started at id 1 and collided); host calls from the engine are sent again when the worker stopped before it answered (`saveBlob` finds its earlier download by blob URL, so a file is never saved twice) | works (tested Chromium: worker stopped with CDP `Target.closeTarget` mid-download, download goes on and completes, file decodes, open popup shows the end, a new download after a restart while idle completes) |
| Engine restart (offscreen document closed, extension reload, browser restart; Firefox background page restart): the engine stores the running downloads (`activeDownloads`: URL, type, page, tab, title, file name, tracks, state) on each state change. A new engine (`Engine.recover`, commands wait for it) lists each one as FAILED "Interrupted: ..." with Retry, no history entry until the download ends. Since 2026-12-08 Retry is "Resume" and continues from the kept data (next section). Interrupted items stay through further restarts until retried or removed and are not removed by a navigation of their tab | works (tested Chromium: `chrome.offscreen.closeDocument()` mid-download -> FAILED Interrupted, scratch empty, no request left, popup shows reason and Retry, second restart keeps it without a second history entry, Retry -> COMPLETED; browser closed mid-download and started again with the same profile -> FAILED Interrupted, Retry -> COMPLETED). Firefox recovery not driven by a test |
| Test control API (`globalThis.__streamdl`) only in test builds: `STREAMDL_TEST=1` (`build-chrome.sh`, `build-chrome.sh firefox` -> `.output-test/firefox-mv2`, which `tests/test_firefox.py` builds) sets the Vite constant `__STREAMDL_TEST__`; release builds drop the code. `pnpm release-check` fails if `.output/firefox-mv2` or `.output/chrome-mv3` has it | works (release build: 0 matches; test build: present; release-check fails on a test build) |
| `tests/test_firefox.py`: geckodriver from `$GECKODRIVER`, `PATH`, then `/snap/bin/geckodriver`; CI sets `GECKODRIVER` (no sudo symlink) | changed |

## Output formats: MKV and audio only (2026-12-07)

New code is in `src/js/output.ts`; the loader only calls it (`initOutput`, `planOutput`, a `sink` for `muxChunked`).

| Feature | State |
|---|---|
| Option "Output format of streams" (`settings.outputFormat`, `mp4` default, `mkv`), per item in the popup (`select.q-format`, engine op `output`, stored with the item and in `activeDownloads`). The file name follows it (`withExt`), also the template example on the options page | works (tested Chromium: option applied to new items, popup override, history shows the final name, for example `.m4a`) |
| MKV, unchunked: mediabunny `MkvOutputFormat`. Chunked (8 segments a piece): each piece is a Matroska file; `MkvJoiner` writes one EBML header, Segment, SeekHead, Info (Duration patched at the end), Tracks (from piece 0) and copies the Clusters of each piece as they are (timestamps are already absolute, the trim start is the stream origin). Cues: one CuePoint per Cluster | works (HLS TS, DASH, bigav 40 + 20 segments; ffprobe `matroska,webm`, codecs, duration, seek near the end, decode without errors) |
| Subtitles in MKV: own TrackEntry `S_TEXT/UTF8` (language, name, not default); each cue is a Cluster with a BlockGroup (Block + BlockDuration), written in time order between the media Clusters. tx3g in MP4 is unchanged | works (ffprobe `subrip`, cues compared with the WebVTT within 0.1 s) |
| Codecs that MP4 cannot hold (VP9 + Opus fMP4 HLS) in MKV | works. ffmpeg 8 prints `Error parsing Opus packet header.` for every Opus track in Matroska/Ogg, also for files ffmpeg writes itself; the test ignores that line |
| Audio only, separate audio track (HLS rendition, DASH AdaptationSet): only the audio track is fetched (`fetchTracks`), no video request (checked in the request log). Name from the codec: AAC `.m4a` (MP4), MP3 `.mp3` (`Mp3OutputFormat`; the pieces are joined by `Mp3Joiner`, which drops the ID3 header and the Xing/Info frame of each piece; mediabunny 1.55.7 writes no packets with `xingHeader: false`), other codecs `.mka` | works (akamai/dashsubs `.m4a`, mp3hls `.mp3`, vp9opus `.mka`; ffprobe: one audio stream, no video) |
| Audio only, muxed source (HLS TS, plain MP4): everything is fetched, the video is discarded in the remux (`video: { discard: true }`). The popup tooltip says so (`audioOnlyMuxedHint`) | works (hlssubs, big 40 segments, plain.mp4 -> `.m4a`) |
| No re-encoding: mediabunny's Conversion re-encodes audio when the first timestamp is before the trim start (AAC priming gives a negative start), and for formats without timestamps (MP3) when it is after it. The trim start is the first audio timestamp for audio only and for MP3 | checked (codec in = codec out in every test) |
| Plain files: MKV does not apply; audio only applies to video files (remux, video dropped). Plain audio files are saved as before (ID3 is kept: segment workers strip ID3 only when remuxing) | works (plain mp3 byte-identical) |
| Memory (Chromium, peak growth): bigav 40 + 20 segments to MKV 164 MB for 286 MB output (MP4: 212 to 230 MB, see above); big 40 segments audio only (muxed, all fetched) 167 MB for 5.9 MB output. Firefox (`tests/test_firefox.py`, content process): `--fmt av` MP4 +353 MB, MKV +172 MB, audio only +22 MB; `--fmt dash --segments 12` MP4 +51 MB, MKV +63 MB, audio only +24 MB | bounded (same chunked path as MP4) |
| Not supported: MKV or audio only for live recordings is the same code path but not driven by a test; WebM output; choosing the audio codec (no re-encoding); audio only when the stream has no audio fails with "the stream has no audio track" | |

## Site rules, URL changes, live edge, download from URL, batch (2026-12-07)

No new permission. `tabs.sendMessage` (the same-media question) needs none; the "Download from URL" type check is a
`fetch` from the background under the existing `<all_urls>` host permission.

| Feature | State |
|---|---|
| Per-site rules in `src/sites.ts` (data: hosts, paths or a meta tag; referer page/origin/none; include and ignore patterns; title selector/meta with `strip`; group key and label; maxLinks). The content script finds the rule of the page (also by meta tag, for PeerTube on any host) and sends its id, title and the page language; the background applies ignore, Referer and group keys. Test rules (`TEST_SITES`) only in test builds. Format and how to add one: docs/SITERULES.md | works (tested Chromium: title, include, ignore (never requested), Referer origin only, rule groups, meta-tag rule, list page; shipped rules checked on real URLs offline with `__streamdl.siteRule`) |
| Derivatives as qualities: `FileLoader` has a video track for each file; the engine adds a file of the same group (rule key, or the `<source>` list of one element) to the item; the size and extension follow the choice (`trackChanged`); two files with the same name in one group are one file | works (tested: rule group 720p/360p, download of 360p; `<source>` group with names from `title`) |
| One file twice: the background keeps the first URL of a redirect chain (`original`; a 3xx response no longer deletes the tracked request); a file found in the page keeps its URL after the HEAD redirect (`finalUrl`); the engine lists each URL key once per tab (`aliases`) | works (tested: link + redirected `<video>`, redirecting link + direct request) |
| Audio language: `Loader.preferLanguage` with the page language (`<html lang>`), then the browser language; HLS rendition `LANGUAGE`, DASH `@lang` (ISO 639-2 codes mapped); the page language comes after the playlist, so the engine applies it to the items of the tab that the user did not change | works (tested: DASH de/en sets, HLS de (DEFAULT) / en renditions, page lang de, en, fr, none) |
| URL rewrite: on a URL change without a `main_frame` request the background asks the content script of the top frame whether a media element of the old URL is still in the page with the same source (snapshot each second while the URL is unchanged); yes keeps the items. Fallback: the 2 s grace | works (tested: `<video>` + playlist, `replaceState` after 3 s keeps both; same element with a new `src` + `pushState` is a new page) |
| Live edge: HLS reads the selected live playlists again at start and keeps the last 3 segments (`LIVE_EDGE_SEGMENTS`); DASH trims the first refresh the same way (the init segment stays). Setting `liveFromStart` (options page) keeps the whole window (DASH `@duration`: up to the time-shift depth) | works (tested: HLS and DASH, window of 8 + 2 new segments: 5 s at the edge, 10 s from the start) |
| Download from URL: popup form (`#addUrls`), one URL per line, optional Referer; popup and background accept only http/https; type by extension, else by Content-Type (HEAD, else a 1-byte range); items have tab -1, `via: "paste"`, the popup switches to "All" | works (tested: file/javascript/ftp/data/text refused, bad Referer refused, web page not added, HLS with qualities downloaded with the Referer, same URL twice is one item) |
| Batch: checkbox per item, select all, download selected, remove selected; "Download all videos on this page (N)" in the tab view | works (tested: two of three selected downloaded, third stays idle, remove selected; list page with 35 links (rule `maxLinks`), all 35 downloaded, no request besides the linked files) |
| Not done | list pages that link to video pages (crawling); a per-item "from the window start" choice (only the option); rules for sites without free test content |

## Hide rules and sites without detection (2026-12-07)

No new permission. Rules are in `storage.local` under `hideRules` (not with the history); `src/js/hiderules.ts`
checks them, the background applies them in one place (`annotate`, `enqueue`, `onContent`, `applyRules`).

| Feature | State |
|---|---|
| Site without detection: the eye button in the popup adds or removes the host of the tab (`www.` removed, subdomains covered); the options page lists the sites (add by name or URL, remove). Blocked: `enqueue` drops the item before the engine (no size check, no playlist read), `onContent` drops page reports, the content script sends nothing, the badge stays empty, found items of the tab are removed | works (tested Chromium: popup button, options list, det plain/links/dynamic with no item, no badge and no request to the media server, `localhost` page blocked by the content script; Firefox: det plain) |
| Hide rules: text (part of the URL), wildcard (`*`, `?`, whole URL, own matcher without RegExp), regular expression; optional size (hide only smaller files, the size can come later from the size check); each rule can be switched off. Hidden items stay in the list with `hidden` (the rule pattern): no badge count, not shown, "Show hidden items (N)" in the popup shows them with the tag "Hidden" | works (tested: glob, regex, case-insensitive text with a size, size equal to the file shows it again, switched-off rule, popup toggle; Firefox: glob) |
| Shipped "ads and trackers" list (`src/hidepreset.ts`, data): ad video hosts (doubleclick, 2mdn, googlesyndication, IMA SDK, Innovid, SpotX, SpringServe, Teads, adsrvr, Moat) and tracking pixel/beacon file names; each entry can be switched off | works (tested: pixels listed hidden with minimum size 0, shown after the pixel rule is switched off) |
| Export (downloads API, `segmentum-rules.json`, no ids) and import (`<input type=file>`): file at most 64 KiB, strict schema (unknown keys, types, sites, sizes, unknown shipped ids refused), at most 500 sites and 200 rules, patterns at most 200 characters, `safeRegex` refuses nested quantifiers, adjacent repetitions, back references and more than 8 repetitions; URLs are matched on their first 2048 characters. Import replaces the rules; a refused file changes nothing | works (tested: export content, good import, 13 bad files) |
| Persistence | works (tested: rules, a hide rule and a blocked site after a browser restart; history unchanged) |
| Not done | a rule per site (hide only on one page host); an "undo" for import; rule hit counts |

## Toolbar button, context menu, keyboard shortcuts (2026-12-08)

One new permission: `contextMenus` (PERMISSIONS.md; no install prompt in Firefox or Chromium). The code is in
`background.ts` ("toolbar button, context menu, keyboard shortcuts"). Native menus and keys cannot be clicked from
Playwright or Marionette: the tests call the same handlers through the test API (`menuClick`, `command`,
`actionClick`) and read what `contextMenus.create` accepted (`menus`), because the API has no getter.

| Feature | State |
|---|---|
| Option "A click on the toolbar button": opens the list (default) or quick download. Quick download: a tab with exactly one shown item (not hidden) that is IDLE, startable and not DRM gets the popup `""` for that tab (`setPopup` with `tabId`), so the click comes to `onClicked`, which starts the item with the default choices. Any other tab keeps the popup. The popup is set again on each badge refresh (add, remove, state or hidden change) | works (tested Chromium and Firefox: one item starts on a click and downloads, the popup comes back after the start; two items keep the popup and nothing starts; the option stays after a reload of the options page; quick off gives the popup back) |
| The list stays reachable with quick download: context menu "Open Segmentum list" (also on the toolbar button: context `browser_action` / `action`), shortcut Alt+Shift+L. `openPopup` is called before any `await` (Firefox opens a popup only in the handler of a user action); the tab gets its popup while the list is open and loses it again when the list closes (port disconnect). Without a user action or a focused window the list opens as a small window (`popup.html?tab=N`) | works (tested Chromium: the real popup opens, the quick tab gets its popup back when it closes). Firefox: not driven (Marionette has no user action, the window fallback is not checked) |
| Context menu (setting "Show Segmentum in the context menu", default on): "Download this video with Segmentum" on `<video>`, `<audio>` and links: the item of the tab with the element or link URL (engine op `find`, query and fragment ignored, also a URL before a redirect or a quality of a group); a `blob:` URL (MediaSource player) takes the first item of the tab; an unknown http(s) URL goes the "Download from URL" way with the page as Referer and starts; a link to a web page adds nothing. "Download all videos on this page": all shown ready items of the tab, oldest first. Menus are made again at each background start (`removeAll` first, because Chromium keeps them across service worker restarts) and when the setting changes. en and de titles | works (tested Chromium: three entries with their contexts, the element item, a listed link, an unknown link via the URL path with the Referer, a page link refused, download all; the setting removes and adds the entries. Firefox: entries with `browser_action`, download all, setting off/on) |
| Keyboard shortcuts (manifest `commands`): `_execute_browser_action` (Firefox MV2) / `_execute_action` (Chromium MV3) Alt+Shift+S, `open-list` Alt+Shift+L, `download-first` Alt+Shift+D, `download-all` Alt+Shift+P (Chromium allows 4 suggested keys). The options page lists the keys as the browser has them and opens the browser's shortcut settings (`commands.openShortcutSettings` on Firefox 137 and later, `chrome://extensions/shortcuts` on Chromium) | works (tested Chromium and Firefox: four commands with the default keys; `download-first`, `download-all` and `open-list` through the handler) |
| Not done | a notification when a download completes (no `notifications` permission, out of scope); a menu entry for each found item; the shortcut list in the options page is not checked in Firefox (the test shows the page in an iframe) |

## Thumbnails and preview (2026-12-08)

No new permission. Thumbnails: `content.ts` (posters, frame), `background.ts` (`onThumb`: JPEG data URL only, at
most 20 KB, not for sites without detection, option `thumbnails`), `Engine.thumb` (kept on the `Downloadable`, in
memory, a thumbnail that comes before its item waits up to 60 s). Preview: `src/js/loaders/preview.ts`, engine op
`preview`, popup port messages `preview` / `previewStop`.

| Feature | State |
|---|---|
| Poster or `og:image` as the thumbnail, only from the HTTP cache: `fetch` with `cache: "only-if-cached"` and `mode: "same-origin"` cannot make a request; a cross-origin poster is skipped (it would taint the canvas and needs a request) | works in Chromium (tested: same-origin poster, cross-origin poster skipped without a request). Firefox: the content script does not find the poster in the cache (NetworkError), so the frame is used; tested that no extra request is made |
| Frame of a playing `<video>` (160 px wide, JPEG at most 20 KB, once per video, a tainted canvas is skipped). A poster thumbnail stays before a frame | works (tested Chromium and Firefox) |
| Option "Show thumbnails" (default on): off clears all thumbnails and the content script stops | works (tested Chromium) |
| Thumbnails only in memory: not in `storage.local`, not in the history | works (tested Chromium) |
| Preview: HLS first segment (ts and fMP4 with its init), DASH init and first media segment, a file its first 2 MB (Range; a server without Range is cut at 2 MB); AES-128 decrypted; same Referer and cookies as a download; mediabunny remux to an MP4 of at most 10 s in memory; more than 8 MB is refused; DRM refused | works (tested Chromium: hls ts, hls fmp4, dash, aes, plain mp4 play in the popup from a Blob URL; size cap; DRM item has no button; Firefox: hls ts in the API and the plain file in the popup) |
| Closing the preview or the popup aborts the requests and the remux (port disconnect), the Blob URL is revoked; no scratch is written | works (tested Chromium with a throttled item: no request after close, no scratch; Firefox: nothing left running) |
| A codec that the browser cannot play: the `<video>` error shows "This browser cannot play this format. The download works all the same." | done, not tested automatically (no fixture with such a codec) |

## Video and audio kept separate (2026-12-08)

No new permission. `output.ts` (`OutputChoice.separate`, `splitAv`, `partName`, `outputNames`), `Loader.save`
(one output file after the other: `writeOutput("video")`, then `writeOutput("audio")`), setting `avOutput`
(`merge` default, `separate`), engine op `output` and `select` with `separate`, popup `select.q-av`.

| Feature | State |
|---|---|
| "Keep separate" with a separate audio track (HLS rendition or audio variant, DASH AdaptationSet): `<name>.video.<ext>` (the container choice, the audio in the video track is discarded with `audio: { discard: true }`) and `<name>.audio.<ext>` (the audio-only path: `.m4a`, `.mp3` or `.mka` from the codec). Both are remuxed only | works (tested Chromium: akamai TS + ADTS, MKV video file, std2 fMP4, dashsubs 10 x 1 s, bigav 40 + 20 segments; ffprobe: one video stream and no audio, one audio stream and no video, durations within 0.5 s, decode without errors. Firefox: `--fmt av` and `--fmt dash --segments 12` with `--output separate`) |
| Subtitles go into the video file (tx3g or S_TEXT/UTF8); a `.vtt` next to the video file only when embedding fails | works (dashsubs: cues in the video file, no subtitle in the audio file) |
| Bounded memory: the two files are written one after the other; each output file is deleted from the scratch directory after the browser has it, and segment files go after their piece as before | works (bigav peak growth 68 to 83 MB for 285 MB output; merged: 212 to 216 MB in the same run) |
| One download with two outputs: one progress (the remux percent covers both files), pause/resume/cancel/retry as before; the item and the history entry list both names (`fileNames`), `downloadId` is the video file ("show file") | works (tested Chromium: cancel mid-way leaves no scratch and no request, failure then retry saves both files, history and popup history show both names) |
| Option "Separate video and audio tracks" applies to new items; the popup choice overrides it for the item (stored with the item, in `activeDownloads` and the history) | works (tested Chromium) |
| Muxed source (one track with sound and picture, plain files): the choice is disabled with a tooltip and the save makes one file | works (tested Chromium: hlssubs) |
| Not done | splitting a muxed source into two files (it would need a second remux of the same data); audio only and keep separate together (audio only wins) |

## Resume after a restart from stored data (2026-12-08)

No new permission, no manifest change (Firefox stays MV2). `history.ts` (`ActiveRecord.kept`, `KeptState`),
`Loader.keptState` / `Loader.restoreKept`, `FileLoader.keptFile` / `sameFile`, `Engine.recover` / `Engine.restoreKept`
/ `Engine.clearKept`, `Scratch.pruneScratch`, worker message `start` with `offset`, settings `keepPartialDays` (7) and
`keepPartialMB` (2048), options "Kept partial downloads" with a delete button (runtime message `clearKept`).

| Feature | State |
|---|---|
| Stored state per running download (`activeDownloads`, written on each state change and 200 ms after a complete segment): the item (URL, page, tab, title, file name, tracks, output), `startedAt`, and `kept`: scratch folder, time, per fetched track the segment count, a hash of the segment list (URL without query, byte range, media sequence, key URL) and the complete segments as `[index, file id, file bytes, server bytes]` (file `<id>.seg`); a plain file adds its part file id, `ETag`, `Last-Modified` and size | works (tested Chromium) |
| Crash safety: a segment counts only after the worker closed its file and the state was written after that. On resume each kept file must have the stored size, else the segment is fetched again; new files get ids above all files in the folder | works (tested Chromium: a kept file cut to half by the test is not counted after the next engine start and is fetched again) |
| Engine start: `pruneScratch` keeps only the folders of stored downloads younger than `keepPartialDays`, newest first while the total stays at or below `keepPartialMB`; all other folders go. Items come back as FAILED "Interrupted, can resume (N of M segments, X MB kept)"; the popup shows it translated and labels Retry "Resume" | works (tested Chromium: offscreen closed, browser restarted; limit: the paused, older one of two kept downloads is removed) |
| Resume: the playlist is read again (`prepare`), the selection restored, then `restoreKept` marks the kept segments done, sets the scratch folder and leaves the loader paused; `startDownload` continues it on the in-session pause/resume path (`Loader.resume`). The queue limit applies | works (tested Chromium: the bytes sent after Resume equal the missing segments; ffprobe OK, same duration as an uninterrupted download) |
| Plain file: the worker continues the part file with `Range: bytes=<kept>-` when the server still has a strong `ETag` (or, without one, the same `Last-Modified`) and size; a 200 answer starts the file again | works (tested Chromium: one Range request from the kept byte count, only the rest sent, the saved file is byte-identical; a new `ETag`: no Range, full file) |
| Changed playlist (other segment count, URLs, media sequence) or live stream: starts from zero, the kept folder is deleted, the item shows why (`notice`) | works (tested Chromium: a playlist 5 segments shorter at Resume: all 35 fetched, popup notice) |
| History: no entry at the interruption; one entry when the run ends (completed, failed, or cancelled when the user cancels or removes the interrupted item) | works (tested Chromium) |
| Kept data on the options page ("Kept partial downloads: N (X MB)", "Delete kept partial downloads"); cancel and remove delete the kept folder | works (tested Chromium) |
| Service worker restart (Chromium): not an interruption; the engine in the offscreen document goes on | works (tested Chromium, unchanged) |
| Not done | partial segments of a stream are fetched again (only plain files continue inside the file); a remux that was running at the interruption starts again from the kept segments (segments that the remux had already joined and deleted are fetched again); no checksum, so a kept file of the right size with wrong bytes is not found; Firefox: a background page restart is not driven by a test |

Firefox MV3 (event page): see the next section.

## Firefox MV3 build: event page (2026-12-14)

`wxt build -b firefox --mv3` (`pnpm build:firefox-mv3`, `pnpm zip:firefox-mv3` -> `.output/firefox-mv3`,
`segmentum-<version>-firefox-mv3.zip`). The Firefox MV2 build stays the AMO release target. The MV3 build is an extra
target for the day when MV2 goes, and it is tested like the other two (`tests/test_firefox.py --mv3`). Same sources;
`import.meta.env.MANIFEST_VERSION` and `EVENT_PAGE` (`src/js/eventpage.ts`) select the differences.

Manifest: `action` instead of `browser_action`, `_execute_action`, no `persistent` (an event page), `host_permissions`
`<all_urls>`, and the one extra permission `alarms` (PERMISSIONS.md). The content script and the rest are as in MV2.

Where the engine runs. Chromium MV3 needs the offscreen document, because a service worker has no Workers and no Blob
URLs. Firefox MV3 has background *scripts* (an event page is a normal document), so the engine runs in it, as in MV2
(`localHost`). Firefox has no `chrome.offscreen`. A hidden extension page (a pinned tab or a small window) would show
to the user and the user could close it; the event page does the same work with no extra surface. The cost: Firefox can
stop the page, so state and downloads need the three measures below.

| Feature | State |
|---|---|
| State across stops: `Engine.exportTabs` (the detection of each listed item, grouped qualities, thumbnails, the user's quality choice and name, tabs with MediaSource/EME marks) plus the title/URL maps of the background go to `storage.session` (0.4 s after a change; `storage.local` with a clear at `runtime.onStartup` if a browser has no `storage.session`: not tested). The next page start lists them again (`Engine.importTabs`: the playlists are read again; items get new ids; tabs that are gone are skipped; a running download is not listed twice) | works (tested Firefox MV3: `--fmt suspend`) |
| Wake-up or browser start: a marker in `storage.session` is there when the page stopped while the browser ran. Then running downloads continue (below). Without it (browser start, extension reload) nothing is restored and interrupted downloads wait for Resume, as in MV2 | works (tested: marker removed before the stop) |
| Auto-resume: `Engine.recover` marks items that ran (not paused) with `autoResume` (also stored: `ActiveRecord.auto`, so a second stop before the first resume ends does not lose it); `Engine.autoResume` starts them through `start` (playlist read again, kept segments restored, `maxDownloads` applies). One try; if it fails the item stays interrupted for the user. Paused items stay | works (tested) |
| Keepalive: Firefox stops an event page after 30 s without events or extension API calls (`extensions.background.idle.timeout`). While the engine has a running item, a playlist read or a preview, a 10 s timer calls `runtime.getPlatformInfo` (an API call resets the idle timer). Open ports, running fetches and Workers do not keep the page. The engine's own writes (`storage.local`, after each segment) would also keep it, but a segment can take longer than the timeout | works (tested: a download with 7 s segments and a 4 s timeout; with the keepalive off, the page stops) |
| Alarm: while something runs or waits for a wake-up, the alarm `streamdl-wake` (every minute, `alarms` permission) is set. If the page stopped anyway (memory, crash of the page), the alarm starts it and the start continues the download. The alarm is removed when nothing is left | works (tested: with the keepalive off and no download, the alarm starts a stopped page after the test shortened it to 6 s; while a download runs the alarm is set and removed after the end; the listener is added in the first turn of the page, as Firefox needs for a wake-up). A wake-up by a timer that runs 60 s is not waited for in the test |
| No `runtime.onSuspend` handler: an extension API call there cancels the stop in Firefox (found in the test: a flush in `onSuspend` kept the page alive) | works |
| Host permission: in MV3 the user can withdraw it (about:addons). `permissions.contains` in the popup: without access a banner explains and a button calls `permissions.request({origins: ["<all_urls>"]})` (needs the click). Before the grant the background runs, sees no requests, and the popup shows the banner above an empty list; after the grant the open pages must be reloaded (no content script there yet), and the banner says so | works (tested) |
| Permission flow in automation | tested: after `permissions.remove` the popup (opened as a tab by the browser UI code, because `browser.permissions` is not there in an iframe of a web page) shows the banner; the button opens the browser's permission prompt (`addon-webext-permissions`), the test accepts it as the user would, and detection works again on a new page. Not tested: detection while the grant is missing (a temporary add-on keeps its request listener and content script after `permissions.remove`, so the result of the test would say nothing about a real install). Manual check: install the MV3 build, in about:addons > Permissions switch "Access your data for all websites" off, open a video page (nothing is listed), open the popup (banner), click the button, accept, reload the page |
| Stop in tests | `Extension.terminateBackground` (the call behind "Terminate background script" in about:debugging) through the marionette chrome context (`MOZ_REMOTE_ALLOW_SYSTEM_ACCESS=1`; with `disableResetIdleForTest`), and the pref `extensions.background.idle.timeout` (4 s) for natural stops. While a download runs, the cancelled requests give events and Firefox starts the page again at once: the test only looks at the new page, never at the moment between | works |
| Not done | a download that is saving (the Blob URL goes to the browser's download manager) when the page stops: the save call is made again and the downloads API finds the earlier one (`saveBlob`), but the Blob URL of the old page is gone, so the item comes back as interrupted and continues from the kept segments; items found only while the page was stopped are found as usual; quality choices of items that run are the stored ones; thumbnails waiting for their item (up to 60 s) are lost; `storage.session` limit is 10 MB (a page with hundreds of items with thumbnails could hit it: then the write fails and is logged) |

## Live audio: web radio (2026-12-17)

Endless HTTP audio has no size and no range, so it is not a file and not a playlist. Segmentum records it until the user stops it.

| Part | What it does |
|---|---|
| Detection | `src/js/endless.ts`: an audio type (mpeg, aac, aacp, ogg, opus, flac) with `icy-*` headers, or with no `Content-Length`, no `Accept-Ranges: bytes`, no `ETag` and no `Last-Modified`. The service worker upgrades `AUDIO_FILE` to `AUDIO_LIVE`. A `<audio>` element or a pasted URL goes through the HEAD request of the file loader (if HEAD is refused with 400, 405 or 501, a GET gives the headers and is closed): `Downloadable.start0` then replaces the file loader. |
| Loader | `src/js/loaders/radio.ts`. It asks with `Icy-MetaData: 1`, reads the body in chunks and writes about 64 kB at a time to one OPFS scratch file (`createWritable`), so memory stays small. `IcyReader` removes the metadata blocks. |
| Lifecycle | as live HLS and DASH: Stop saves the audio so far, a limit of 4 h and a stall timeout of 30 s end the recording and save it, Cancel deletes it. The connect is tried again 3 times (1 s, 2 s, 3 s); a refusal such as 404 fails at once. A connection that breaks after some audio is opened again, then the audio so far is saved. No pause. |
| File | no re-encoding. The extension comes from the Content-Type; the first bytes decide Opus in Ogg (`OpusHead`) and ADTS that a server calls MP3. The name has the station (`icy-name`) or the page title, and the first `StreamTitle` when the user did not rename the item. |
| Tests | `tests/test_streamdl.py --only-radio` (Icecast-like server: ICY metadata, MP3, AAC, Ogg Opus and Vorbis; the file must be the looped source from its start, byte for byte; HEAD refused, 503 retry, stall, limit, cancel, fast stream with a memory check), `tests/test_firefox.py --fmt radio`. The time limit and the stall timeout can be changed in test builds (`radioLimits`). |
