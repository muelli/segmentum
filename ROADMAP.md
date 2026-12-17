# Roadmap

Goal: a free (AGPL) stand-in for Video DownloadHelper, Chromium first. Each step ends with a case in `tests/test_streamdl.py`
that passes unattended; a step is not done before that.

## 1. Big downloads (do first: it can make a download fail today)
- Stream the output to disk instead of holding the whole video in a Blob (about 1 GB for a 35 min 720p lecture).
  Options: File System Access API from the offscreen document, or fragmented MP4 written in chunks; decide with a spike.
- Test: a generated 1-2 GB fixture is out of budget, so assert peak memory of the offscreen document stays flat on a
  few hundred MB of synthetic segments.

## 2. DASH (`.mpd`)
- [x] `VIDEO_DASH_XML` loader (`loaders/mpd.ts`): SegmentTemplate/SegmentTimeline/SegmentList/SegmentBase/BaseURL, multiple
  Periods, video and audio adaptation sets as tracks, same quality/audio choice as HLS; ContentProtection marked, not
  downloaded. Fixtures (ffmpeg `-f dash`) in `tests/test_streamdl.py` (dash*), `tests/test_firefox.py --fmt dash|dashsb`. (2026-12-04)
- [ ] Check the existing Vimeo JSON-DASH loader with a fixture too (currently untested).
- [x] DASH subtitles: text AdaptationSets offered as subtitles (WebVTT file/segments, TTML file/segments, `stpp`);
  other formats listed as not supported (start fails with the reason). Tests: `tests/test_streamdl.py` (dashsubs). (2026-12-05)
- [x] DASH live (`type="dynamic"`): MPD read again, new segments appended (SegmentTimeline, SegmentTemplate `@duration`
  from `availabilityStartTime`), until static, Stop, 60 s without a segment, or 4 h. Tests: dashlive (timeline, number,
  user stop). (2026-12-05)
- [x] DASH `wvtt` (WebVTT in MP4): samples (`vttc`) read from the fragments, a cue split at a fragment boundary joined;
  into MP4 (tx3g) and MKV. Tests: dashsubs (segments `it`, one file `pt`, MKV). The fixtures are written by the test
  script (ffmpeg cannot write `wvtt` in MP4). Not checked on a real site yet (Shaka demo Angel One). (2026-12-09)
- [x] Subtitles of live streams: HLS WebVTT rendition (sliding window) and DASH text sets (WebVTT, wvtt, TTML) of a
  dynamic MPD. The subtitle playlist is read with the video playlist and each segment is kept at once, as the window
  drops it; cue times move by the start of the recording; MP4 (tx3g) and MKV. Tests: `tests/test_streamdl.py
  --only-live-subs` (livesubs: ENDLIST in MP4 and MKV, user stop; dashlive subs: WebVTT and wvtt). (2026-12-13)
- [x] Live audio (web radio): endless HTTP audio (`audio/mpeg`, `audio/aac`, `audio/ogg`; `icy-*` headers, or no length, no
  range and no validator) as item kind `AUDIO_LIVE`, recorded until Stop, 4 h or 30 s without audio; ICY metadata removed;
  saved as sent (.mp3, .aac, .ogg, .opus); retry on connect failure. Tests: `tests/test_streamdl.py --only-radio`,
  `tests/test_firefox.py --fmt radio`. (2026-12-17)
- [ ] Live subtitles: one more subtitle read after Stop, and the subtitle playlist that ends later than the video.
- [x] WebM DASH: SegmentTemplate (EBML init segment before each piece) and SegmentBase with the Matroska Cues as index
  (ranges per cluster); VP9/AV1/Opus into MP4 or MKV, VP8/Vorbis default to MKV with a note in the popup; no
  re-encoding. Tests: dashwebm, dashwebmsb, dashvp8, dashav1; `tests/test_firefox.py --fmt dashwebm`. (2026-12-09)
- [ ] `.webm` as output container (MKV is written for WebM codecs).
- [x] Default audio track by the page language, then the browser language (HLS and DASH); among the matches the
  selected track, its group, then DEFAULT=YES / `Role` main. Tests: `tests/test_streamdl.py --only-sites`. (2026-12-07)

## 3. HLS completeness
- [x] Live and event playlists (poll until ENDLIST or stop, 4 h cap), `EXT-X-DISCONTINUITY`. (2026-12-04)
- [x] `EXT-X-MEDIA` subtitle renditions offered as `.vtt` (segmented WebVTT merged, X-TIMESTAMP-MAP applied). (2026-12-04)
- [x] Subtitles embedded into the MP4 as a tx3g text track (mediabunny 1.66.3 writes only `wvtt`, which ffmpeg/mpv do
  not read); `.vtt` side file only as fallback. Tests: hlssubs (unchunked), dashsubs (chunked). (2026-12-05)
- [x] AES-128 with `EXT-X-KEY` only where the key is an ordinary URL in the playlist; SAMPLE-AES/DRM key formats marked and
  refused, nothing DRM-related. `EXT-X-BYTERANGE`/`EXT-X-MAP` byte ranges, audio-group naming/defaults, quality names.
  Fixtures in `tests/test_streamdl.py` (aes, aesiv, sampleaes, brts, brfmp4, disc, hlssubs, live), `tests/test_firefox.py --fmt aes`. (2026-12-04)
- [x] Progress in bytes/time, not only segment counts (size estimate, speed, time left, media time). (2026-12-04)
- [ ] Live A+V alignment by `EXT-X-PROGRAM-DATE-TIME`; LL-HLS.
- [x] Live recording (HLS and DASH) from the live edge (3 segments back); option "from the start of the time-shift
  window". Tests: `--only-sites` (dvre/dvrs, HLS and DASH). (2026-12-07)
- [x] CEA-608/708 closed captions (`EXT-X-MEDIA TYPE=CLOSED-CAPTIONS`) listed as "[not supported]" with the reason.
  Extraction needs a decoder for the SEI data in the video (H.264/H.265 NAL parsing and the 608 control codes);
  not done. (2026-12-09)
- [x] PeerTube captions from the API (`/api/v1/videos/<id>/captions`, WebVTT files) as subtitles, by the site rule
  field `captions`. Test: peertube page in `tests/test_streamdl.py`. (2026-12-09)

## 4. Detection beyond network requests
- [x] Content script in all frames: `<video>`/`<audio>` src/currentSrc and `<source>` (also preload="none", inserted
  later, in iframes), reported with the frame as Referer. Blob/MSE players: the blob is never listed, script-fetched
  files of such a page are treated as segments and hidden. Direct media files also by extension (octet-stream), size from
  Content-Length/Content-Range, files under 64 KiB dropped (`minFileSize`), one item per resource and tab. List per tab:
  badge count, cleared on navigation (items not downloaded), popup opens on the current tab's items. File names from
  og:title, else the tab title. EME (MediaKeys attached) marks the page's streams "DRM" (marked only).
  `content-m3u8` uses the sending tab (was: the active tab). Tests: `tests/test_streamdl.py` (det_*), `tests/test_firefox.py --fmt detect`. (2026-12-04)
- [x] SPA navigations (pushState) clear and refresh the tab's list; `<a href>` links to media files. (2026-12-04)
- [ ] Inline manifests beyond a VOD `#EXTM3U` in the page source (JSON player configs, data: URLs).
- [x] Per-site rules (`src/sites.ts`, declarative, docs/SITERULES.md): Referer, URL patterns, title, derivative groups,
  list pages. Rules for Commons, archive.org, media.ccc.de, PeerTube. (2026-12-07)
- [x] A page that rewrites its query (replaceState) keeps its items while the same media element plays the same
  source (content script answers the background). (2026-12-07)
- [x] One file found twice (page link and redirected request) is one item; derivatives of one video (`<source>`
  list, site rule groups) are qualities of one item. (2026-12-07)
- [x] Real-site check `tests/test_realsites.py` (network, not in CI), results in docs/REALSITES.md. (2026-12-07)

## 5. Usability
- [x] Parallel downloads (queue with a limit), file-name templates, folder inside the download folder / ask where to save
  (options page). (2026-12-04)
- [x] Popup: per-tab list, chosen quality/audio/subtitles in the item, size/duration, DRM/LIVE tags, errors with the cause
  and Retry, rename, copy/open URL, download all, clear; pause/resume/cancel/remove tested on the OPFS path (scratch
  removed, no request left running). Light/dark from the system, en/de strings. Tests: `tests/test_streamdl.py` (control,
  errors, popup, options, spa), `tests/test_firefox.py --fmt control`. (2026-12-04)
- [x] "Download from URL" (popup, http/https only, optional Referer), batch selection (download/remove selected),
  "download all videos on this page" from the page's own links. Tests: `--only-sites`. (2026-12-07)
- [x] Hide and block rules (Video DownloadHelper parity): sites without detection (popup button, options list), hide
  rules (text, wildcard, regex with a safety check, size), shipped ads/trackers list, "show hidden" in the popup,
  JSON export/import with a strict check. Tests: `tests/test_streamdl.py --only-rules`, `tests/test_firefox.py --fmt detect`. (2026-12-07)
- [x] Toolbar button, context menu, keyboard shortcuts (Video DownloadHelper parity): option "quick download" (one
  item: a click downloads it), context menu "Download this video" / "Download all videos on this page" / "Open
  Segmentum list" (setting to hide it, new permission `contextMenus`), shortcuts Alt+Shift+S/L/D/P. A notification
  when a download completes is out of scope (no `notifications` permission). Tests: `tests/test_streamdl.py
  --only-actions`, `tests/test_firefox.py --fmt control`. (2026-12-08)
- [x] Thumbnails and preview (Video DownloadHelper parity): poster or `og:image` only from the browser cache, else a
  frame of the playing video, in memory only, option "Show thumbnails"; "Preview" plays the first segment of the
  chosen quality (MP4 of at most 10 s, 8 MB) inline. No new permission, no request except to the media servers.
  Tests: `tests/test_streamdl.py --only-preview`, `tests/test_firefox.py --fmt control|detect`. (2026-12-08)
- [x] List pages that link to video pages: the popup section "Videos on this page" (links from the page: thumbnails,
  video paths, site rule field `links`; at most 200). A click on "Find video" or "Find all videos" reads the linked pages
  (2 at a time, same site, browser cookies), finds media in their text and adds items named by the page title. Status for
  each entry; "nothing found" for pages that need scripts. Nothing is fetched before the click. Tests:
  `tests/test_streamdl.py --only-listing`, `tests/test_firefox.py --fmt detect`. (2026-12-15)
- [x] List pages follow-up (2026-12-16): a page with no media in its text opens in a background tab (`tabs.create`,
  `active: false`, no permission; 1 at a time; closed 1.5 s after its first media, 4 s after load when it shows none, or
  after 15 s). The normal detection reports its media; they become items of the list page's tab (via "listing"), named by
  the title of the page. Option "Open list page links in a background tab when needed". "Find and download all (N)"
  starts the downloads of what it found; the limit of parallel downloads applies (also fixed a race of the limit). Tests:
  `tests/test_streamdl.py --only-listing`, `tests/test_firefox.py --fmt detect`. Firefox for Android: the same call;
  not tried on a phone (docs/ANDROID.md, check 13). A player that starts only on a click is not found.
- [x] DRM without a silent block (2026-12-16): the certain case (manifest ContentProtection, SAMPLE-AES, Widevine,
  PlayReady, FairPlay key formats) keeps the tag "DRM", fetches nothing, and the Download button stays usable: the click
  shows "Protected by DRM, cannot be downloaded". The guess (EME on the page, manifest clear) is the soft tag "may be
  DRM", the download is tried, and a failure says that the page uses DRM. Decided: the guess marks the streams (HLS,
  DASH) of the tab that has MediaKeys or an `encrypted` event, not plain files; a blob/MSE player hides which manifest it
  plays, so it cannot be narrowed per stream. Not decided: whether a stream is really encrypted before a download
  (init data `tenc`/`pssh` is not read). Tests: full `tests/test_streamdl.py` (dashdrm, sampleaes, det drm, drmfail),
  `--only-preview`. Out of scope stays: anything that works around DRM.
- [x] File names on YouTube (single-page apps): title chain site rule, JSON-LD, `meta name=title`, `og:title`,
  `twitter:title`, tab title (`src/pagetitle.ts`), site name and "(3) " removed, site-name-only titles never used, stale
  meta values after a navigation skipped, late titles renamed to waiting items (not user-renamed ones). Tests:
  `tests/test_streamdl.py --only-sites` (yt1 to yt4). (2026-12-16)
- [x] Black thumbnails (YouTube): a frame is checked by sampled pixels (one colour or nearly black: rejected, a transparent
  picture is drawn on white), taken from a presented frame of a visible page and tried again up to 24 times; poster, then
  `og:image`, then `twitter:image`; none rather than black. Tests: `tests/test_streamdl.py --only-preview` (MSE player,
  MSE player with 2.5 s of black first, transparent and empty placeholder posters). (2026-12-16)
- [x] Type badge in the popup (HLS, DASH, container of a plain file, tooltip; Video DownloadHelper shows FMT/HLS). The
  badge is the extension of the URL in upper case, as it tells two similar items apart better than FILE. Tests:
  `tests/test_streamdl.py --only-preview` (badge), `--only-sites` (site rule items). (2026-12-16)
- [x] History that survives restarts (storage.local, at most 200, popup view "History" with show/open/download
  again/remove/clear, option "keep history"). Tests: `tests/test_streamdl.py` (history). (2026-12-05)
- [x] Recovery after a service-worker or engine restart: the worker restart does not touch the engine (popup port,
  DNR rule ids, host calls sent again); an engine restart lists running downloads as FAILED "Interrupted" with Retry,
  stale scratch removed. Tests: `tests/test_streamdl.py` (recovery: worker killed with CDP, offscreen document
  closed, browser restarted). (2026-12-05)
- [x] Resume after a restart from stored data: the stored state has the complete segments (index, file, size) and
  the scratch folder; a new engine keeps that folder and lists the item as "Interrupted, can resume"; Resume reads the
  playlist again, checks the kept files and continues on the pause/resume path. Plain files continue with Range when
  `ETag`/`Last-Modified` match. Changed playlist or live: starts again with a notice. Kept data: 7 days, 2 GB, options
  page shows and deletes it. Tests: `tests/test_streamdl.py --quick --only-new` (recovery sections). (2026-12-08)
- [x] Output formats: MKV (option and per item; any codec, subtitles as S_TEXT/UTF8) and "audio only" per item (.m4a,
  .mp3, .mka; a separate audio track is fetched without the video), remux only, same bounded memory. Tests:
  `tests/test_streamdl.py --only-output`, `tests/test_firefox.py --output mkv|audio`. (2026-12-07)
- [x] Merge options (Video DownloadHelper parity): separate video and audio tracks "Merge into one file" (default) or
  "Keep separate" (two files, `<name>.video.<ext>` and `<name>.audio.<ext>`), option and per item, disabled for
  muxed sources; one download with two outputs (history lists both, "show file" shows the video). Tests:
  `tests/test_streamdl.py --only-separate`, `tests/test_firefox.py --fmt av|dash --output separate`. (2026-12-08)

## 6. Other browsers and release
- [x] Firefox build tested with the same harness (`tests/test_firefox.py`, geckodriver; fmts ts/fmp4/av/dash/dashsb/aes/detect/control). (2026-12-04)
- [x] AMO readiness (2026-12-05): relicensed AGPL-3.0-or-later (upstream files keep their GPL-3.0-or-later notice, SPDX
  line in every file, `LICENSES/`, `public/THIRD-PARTY-NOTICES.txt` shipped), manifest (gecko id placeholder,
  `strict_min_version` 140 / Android 142, PNG icons, `tabs` permission dropped, unminified build), PERMISSIONS.md,
  PRIVACY.md, BUILD.md with a verified reproducible build (`scripts/verify-reproducible.sh`), CHANGELOG.md (0.1.0),
  README, `store/AMO.md` + screenshots, `web-ext lint` 0/0/0, `pnpm release-check`.
- [ ] Maintainer: choose add-on id, name/slug, homepage/support links (placeholders in `wxt.config.ts`, `package.json`,
  `store/AMO.md`, PRIVACY.md); then upload to AMO (steps in `store/AMO.md`).
- [ ] Chrome Web Store packaging (`pnpm zip:chrome`): listing, privacy form; Chromium manifest still carries Firefox keys
  (harmless warnings).
- [x] Firefox MV3 (event page) build (2026-12-14): `pnpm zip:firefox-mv3`; the engine runs in the event page; items in
  `storage.session`, auto-resume of downloads that ran, keepalive (API call every 10 s while a download runs), alarm
  as a safety net, popup banner for the host permission; `tests/test_firefox.py --mv3` with `--fmt ts`, `control`,
  `detect`, `dash`, `suspend` (stops the page with `Extension.terminateBackground` and by idle timeout). Details:
  PORTING.md "Firefox MV3 build". Not an AMO target: the release stays MV2 until Mozilla ends MV2.
- [ ] Firefox MV3: press the permission button on a real profile (the grant prompt cannot be answered by geckodriver):
  manual check in PORTING.md. A CI job for the MV3 build runs (`e2e-firefox-mv3`, may fail without failing the run).
- [x] Test control API only in test builds (`STREAMDL_TEST=1`), checked by `pnpm release-check`. (2026-12-05)
- [x] Firefox for Android readiness without a phone (docs/ANDROID.md): API audit against MDN browser-compat-data,
  feature checks (`src/js/caps.ts`) for contextMenus, commands, windows, downloads (`downloads.show/open/search`),
  "Save file" page when there is no downloads API, phone layout (360 px, 44 px targets). Tests:
  `tests/test_streamdl.py --only-mobile` (APIs removed by a test switch), `tests/test_firefox.py --fmt control`. (2026-12-08)
- [ ] Firefox for Android on a phone: the manual checklist in docs/ANDROID.md (install, detect, quick download,
  layout, save to Downloads, memory on a low-RAM phone); then tick "Firefox for Android" on AMO.

## Out of scope
- Anything that works around DRM or content protection.
