# Changelog

This fork restarts versioning at 0.1 (new add-on id; upstream StreamDL by Hari Saksena was at 1.3.1 when it was
forked). Dates are release-preparation dates.

## 0.1.2 (2026-12-21)

### Added
- Live audio: web radio and other endless HTTP audio streams (Icecast, Shoutcast). The server sends `audio/mpeg`,
  `audio/aac` or `audio/ogg` with no end. Segmentum lists such a stream as "Live audio" with a LIVE tag and records it until
  you press Stop. It also stops after 4 hours, or when no audio comes for 30 seconds. There is no Pause. A failed
  connection is tried again 3 times. If the connection is lost after some audio came, the audio so far is saved.
- Detection: an audio response with `icy-*` headers, or with no `Content-Length`, no range support and no `ETag` or
  `Last-Modified`. A plain audio file (it has a length or a validator) stays a normal file download.
- The audio goes to a temporary file in small pieces, so memory stays small for a long recording. ICY metadata blocks are
  removed (`icy-metaint`). The file name has the station name (`icy-name`) or the page title, and the first stream title.
- The file is saved as the server sent it, without re-encoding: `.mp3`, `.aac`, `.ogg` or `.opus`.
- No new permission.

### Fixed
- Firefox for Android: the save page now opens in front, and it tells you to press and hold the button when a tap does not save the file.

### Release notes (for AMO "Release notes")

New: live audio. Web radio and other endless audio streams (Icecast, Shoutcast) are listed as "Live audio" and recorded until you press Stop, then saved as .mp3, .aac, .ogg or .opus without re-encoding. Firefox for Android: the save page opens in front and has a hint for press and hold.

## 0.1.1 (2026-12-17)

First release of the fork. The tag 0.1.0 was made on the same day, but it never reached AMO, and its release was withdrawn.
GitHub does not allow the name of a tag of a deleted release to be used again, so this is 0.1.1. Licence: AGPL-3.0-or-later for the whole (upstream parts stay GPL-3.0-or-later).

### Release notes (for AMO "Release notes")

First release of Segmentum, a fork of StreamDL. Downloads HLS (.m3u8) and DASH (.mpd) streams and plain video/audio files from
web pages and saves them as MP4 or MKV, or as audio only (.m4a, .mp3, .mka), also long videos, without holding them
in memory. Picks quality, audio track and subtitles (embedded in the file); AES-128 encrypted HLS (key in the playlist) and live recording (HLS and DASH)
supported. Download history is kept on your device, and downloads interrupted by a restart continue where they stopped. Each item shows its type (HLS, DASH or file), a thumbnail and the title of the page as file name. On list pages, one button finds and downloads all videos. DRM-protected streams are only marked, never downloaded. No data collection, no remote requests besides
the media you download.

### Release automation
- A tag `v<version>` builds, checks, signs and publishes: the GitHub Release has the Firefox, Firefox MV3, Chromium and
  sources zips, `SHA256SUMS` and the signature `SHA256SUMS.sig`; its text is this CHANGELOG section. Submission to AMO
  is optional. One secret, `SEGMENTUM_SEED`, gives the signing key and the key for the encrypted AMO credentials. The
  AMO listing text is data in `store/amo-metadata.json`. See docs/RELEASING.md and docs/SIGNING.md.

### Renamed
- The project is now called Segmentum (before: Libre StreamDL). New repository address
  https://github.com/muelli/segmentum, new add-on id `segmentum@muelli.github.io`, new zip names (`segmentum-<version>-*.zip`),
  new icon (the upstream logo is no longer used). The rules export file is now `segmentum-rules.json`; files exported
  earlier still import. Origin: a fork of StreamDL by Hari Saksena (Antiquete), GPL-3.0-or-later.

### Added
- DASH (`.mpd`): SegmentTemplate (`$Number$`, `$Time$`, `$Bandwidth$`), SegmentTimeline, SegmentList, SegmentBase
  (`sidx`), BaseURL, multiple Periods; separate audio; ContentProtection marked "DRM" and refused. Subtitles from text
  AdaptationSets (WebVTT file or segments, WebVTT in MP4 `wvtt`, TTML file or segments, `stpp`). WebM representations
  (VP8, VP9, AV1 with Opus or Vorbis) with a SegmentTemplate or a SegmentBase whose index is the Matroska Cues. Live MPDs (`type="dynamic"`) recorded
  until the MPD becomes static, Stop, 60 s without a new segment, or 4 h.
- HLS: master playlists grouped into one item with qualities and audio renditions; fMP4 (`EXT-X-MAP`); AES-128 with
  the key URL from the playlist (explicit IV or from the sequence number); `EXT-X-BYTERANGE`; `EXT-X-DISCONTINUITY`;
  subtitle renditions; live/event playlists recorded until ENDLIST, Stop or 4 h. SAMPLE-AES and
  FairPlay/Widevine/PlayReady key formats are marked "DRM" and refused.
- WebM streams are not re-encoded. VP9, AV1 and Opus go into MP4 or MKV. VP8 and Vorbis play in few MP4 players, so
  MKV is the default container for them (the popup says why); a chosen MP4 stays MP4, with a note.
- HLS closed captions (CEA-608/708, `EXT-X-MEDIA TYPE=CLOSED-CAPTIONS`) are listed as "[not supported]": they are
  inside the video data and are not extracted. PeerTube: the captions that its API lists
  (`/api/v1/videos/<id>/captions`, WebVTT files) are offered as subtitles (site rule field `captions`).
- Subtitles of live recordings (HLS WebVTT rendition, DASH text sets of a dynamic MPD): the selected track is read at each
  refresh and its cues are put on the timeline of the recording, once each, also after the window has slid. They go into
  the MP4 (tx3g) or MKV like the subtitles of a normal stream.
- Subtitles embedded in the MP4 as a tx3g text track (plays in VLC, mpv, ffmpeg, QuickTime); a `.vtt` next to the
  video only when embedding fails.
- Output format MP4 or MKV (option "Output format of streams", and for each item in the popup). MKV holds codecs that
  MP4 cannot (for example VP9 with Opus) and subtitles as S_TEXT/UTF8. "Audio only" for each item: AAC as `.m4a`,
  MP3 as `.mp3`, other codecs as `.mka`; a separate audio track is downloaded without the video, a muxed stream is
  downloaded whole and the video is removed. Popup and history show the final file name. Plain files keep their
  format. No re-encoding in any case.
- Separate video and audio tracks (HLS audio renditions, DASH AdaptationSets): "Merge into one file" (default) or
  "Keep separate" (option "Separate video and audio tracks", and for each item in the popup). Keep separate saves
  `<name>.video.<ext>` (video only, subtitles embedded) and `<name>.audio.m4a` (or `.mp3`, `.mka`), one after the
  other, so memory stays bounded. One download with two files: progress, pause, cancel, retry and the history entry
  (both names) treat it as one. Disabled when sound and picture are in one track.
- Always remuxed (mediabunny), in pieces of 8 segments with temporary files in OPFS, so memory stays bounded
  for long videos (tested 40 x 10 s 720p and more, Chromium and Firefox).
- Detection in the page: `<video>`/`<audio>`/`<source>` (also in iframes and inserted later), media links, SPA
  navigation, per-tab list with badge count, file names from `og:title`; MSE/blob players: segments hidden;
  EME pages marked "DRM"; files under 64 KiB ignored.
- Popup rewritten: views "This tab" / "All" / "Downloads", progress in bytes and time (size estimate, speed, time
  left), pause/resume/cancel/remove, errors with cause and Retry, rename, copy/open URL, download all, clear,
  quality/audio/subtitle pickers, light/dark, English and German.
- Options page: folder inside the download folder, ask where to save, file name template, parallel downloads,
  connections per download, minimum size, media links on/off, theme.
- Download queue (default 3 at a time); failed segments retried twice.
- Download history (popup view "History": show file, open (Firefox), download again, remove, clear; at most 200
  entries, stored only in the browser, option to switch it off).
- Restart recovery: downloads cut by a browser, extension or engine restart show as "Interrupted, can resume (N of M
  segments, X MB kept)" instead of vanishing; "Resume" continues from the kept segments (HLS and DASH on demand) or,
  for a plain file, with a Range request from the kept bytes when the server has the same file (`ETag` or
  `Last-Modified`). A changed playlist or a live recording starts again, and the item tells why. A segment whose kept
  file has the wrong size is fetched again. The history gets one entry when the download ends. A Chromium
  service-worker restart does not disturb running downloads.
- Kept partial downloads: kept for 7 days and up to 2 GB in total (options, the oldest go first), shown on the
  options page with a button to delete them; cancel or remove deletes them at once.
- Per-site rules (`src/sites.ts`, data only, shipped, never fetched; format in docs/SITERULES.md): title from a
  selector or meta tag, Referer (page, origin, none), URL patterns to list or ignore, derivative files of one video
  as qualities of one item, more links on list pages. Rules for Wikimedia Commons, archive.org, media.ccc.de and
  PeerTube.
- Derivatives as qualities: the `<source>` list of one `<video>` is one item (each source a quality, the size follows
  the choice); a file seen as a link and as a redirected request (archive.org, media.ccc.de mirrors) is listed once.
- Default audio track in the page language, then the browser language (was: the first track).
- Firefox for Android readiness (docs/ANDROID.md): APIs that Android lacks (context menu, shortcuts, windows,
  downloads) are checked before use, never by user agent; their settings and buttons hide. Without the downloads
  API a "Save file" page saves each file with one tap. Phone layout for the popup and the options (full width,
  44 px touch targets, no horizontal scrolling). Not yet tried on a phone.
- "Open" in the history no longer shows on Firefox: `downloads.open` needs a permission that we do not ask for,
  so the button never worked there.
- Live recordings (HLS and DASH) start at the live edge, 3 segments back; option "Record live streams from the start
  of the time-shift window".
- "Download from URL" in the popup: one or more `.m3u8`, `.mpd` or media addresses (http/https only), optional
  Referer.
- Batch: select items and download or remove the selected ones; "Download all videos on this page" from the links
  that the page shows.
- Sites without detection (eye button in the popup, list in the options): no items, no badge and no requests on
  these sites. Hide rules (text, wildcard or regular expression, optional size, each can be switched off) and a
  shipped "ads and trackers" list; hidden items show with "Show hidden items (N)". Export and import of the rules
  as JSON (strict check, unsafe regular expressions refused).
- Toolbar button, context menu and keyboard shortcuts: option "quick download" (a click downloads the only item of
  the tab with the default choices, else the list opens); context menu "Download this video with StreamDL" (on
  videos, audio and links; an unknown link goes the "Download from URL" way), "Download all videos on this page",
  "Open StreamDL list" (also on the toolbar button), can be switched off; shortcuts Alt+Shift+S (toolbar button),
  Alt+Shift+L (list), Alt+Shift+D (first item), Alt+Shift+P (all items), listed in the options page.
- Thumbnails and preview (Video DownloadHelper parity): a 64x36 picture left of each title, from the video poster
  or `og:image` only when the page already loaded it (read from the browser cache, never fetched again), else one
  frame of the playing video; JPEG of at most 20 KB, in memory only (not in the history), option "Show thumbnails".
  "Preview" button: the first segment of the chosen quality (DASH: init and first segment; a file: its first 2 MB)
  remuxed to an MP4 of at most 10 s and 8 MB in memory, plays muted inline; AES-128 decrypted; no preview for DRM;
  a codec that the browser cannot play shows a message. Closing the popup stops the requests.
- DRM is shown in two ways. Certain (the manifest shows protection): tag "DRM" with a tooltip, the Download button stays
  enabled, and a click refuses with "Protected by DRM, cannot be downloaded" (nothing is fetched). A guess (only the
  page uses EME, the manifest shows no protection): the soft tag "may be DRM"; the download is tried, and a failure adds
  that the page uses DRM. Before, the Download button of a protected item was grey and said "Protected". Nothing works
  around DRM.
- Type badge before the name of each popup item, as Video DownloadHelper shows `FMT`/`HLS`: `HLS` (m3u8), `DASH` (mpd), or
  the container of a plain file from the extension of its URL (`MP4`, `WEBM`, `MP3`, `M4A` ...; `FILE` when there is
  none). A tooltip says how the media is delivered. Also for items from site rules. The DRM and LIVE tags stay.
- List pages (channel, playlist, search, gallery): when a page links to video pages, the popup shows a section "Videos on
  this page". The links come from the page itself: the same site, with a thumbnail, a typical video path (`/watch`,
  `/video/`, `/v/`, `?v=`) or a pattern of a site rule (rule field `links`), at most 200. Nothing is fetched until you
  click "Find video" (one entry) or "Find all videos". Then StreamDL reads the page of the link, 2 at a time, with the
  cookies of the browser, and looks for media in its text (`og:video`, `<video>`, `<audio>`, `<source>`, JSON-LD
  `contentUrl`, rule patterns, media URLs in the page text). What it finds becomes items of the tab, named by the title
  of the video page. Each entry shows its status: reading, found N, nothing found (open the page and play the video),
  error with Retry. A page with no media in its text is opened in a background tab (`tabs.create`, not active, one at a
  time, closed 1.5 s after its first media, 4 s after its load when it shows none, or after 15 s); the normal
  detection finds its media and they become items of the list page's tab (the tab of the user is not touched). Option
  "Open list page links in a background tab when needed" (default on). The button "Find and download all (N)" does the
  same and then starts the downloads of the new items (the limit of parallel downloads applies). No new permission. Tests: `tests/test_streamdl.py --only-listing`, `tests/test_firefox.py --fmt detect`.
- Chromium (MV3) build with an offscreen document (not published on AMO).
- Firefox MV3 build (`pnpm zip:firefox-mv3`, `.output/firefox-mv3`; the AMO release stays MV2): the background is an
  event page that Firefox stops when it is idle. The engine runs in the event page (Workers and Blob URLs work there,
  Firefox has no offscreen document). The found items, tab titles and page URLs are kept in `storage.session` and
  listed again at the next start of the page. A running download is not lost when the page stops: a keepalive (an
  extension API call every 10 s while a download runs) prevents the stop, and an alarm (`alarms` permission, MV3 build
  only) starts the page again if it stopped anyway; the start continues downloads that ran (not paused) from their kept
  segments without a click. After a restart of the browser they still wait for Resume. Host access is a permission that
  the user can withdraw in MV3: the popup shows a banner with a button to allow it.
- The test control API (`globalThis.__streamdl`) is only in test builds (`STREAMDL_TEST=1`); `pnpm release-check`
  fails on a build that has it.

### Fixed (compared with upstream 1.3.1)
- Background crashed on every request in Chromium (missing import); `.m3u8` URL rule never matched.
- HLS audio with ID3 tags stopped after the first segment; a lone `.ts` stream was saved as `.ts` named `.mp4`.
- Page titles were inserted into the popup as HTML; now always text.
- Playlists served from the HTTP cache / 304 were not detected in Firefox.
- Pause/resume duplicated a segment or hung; a request waiting for headers kept running after pause.
- A player that rewrites its URL (`replaceState`) after it loaded the playlist lost its item (video.js demo); the
  item now stays while the same media element plays the same source.
- A redirect response deleted the tracked request, so the URL before the redirect was lost.
- Items on YouTube were named "YouTube_index.mp4": the tab title was only the site name when the player asked for its
  manifest. The name of a video now comes from the site rule, JSON-LD, `meta name=title`, `og:title`, `twitter:title` or
  the tab title, with a counter "(3) " and the site name (`og:site_name` or the host, " - YouTube") removed. A title that
  is only the site name is never used (then the name from the URL stays). A title that a single-page app has not updated
  yet (it still has the value from before the navigation) is skipped. When the title changes or comes late, items that
  wait get the new name, unless you renamed them.
- Thumbnails were often black (reported on YouTube): one frame was taken once, at the first time update, and a black or
  not yet painted frame stayed; a transparent 1x1 placeholder as poster or `og:image` became a black JPEG. Now a
  picture of one colour or nearly black is rejected (sampled pixels, a transparent picture is drawn on white), a frame is
  taken from a presented video frame (`requestVideoFrameCallback`) of a visible page and tried again on later
  time updates (at most 24 times), and `twitter:image` follows `og:image`. No thumbnail is better than a black one.
- Several downloads started in a row (the popup "Download all", "Find and download all") could all start although the
  limit of parallel downloads was lower: the limit was checked before it was read. It is read first now.
- The top row of the popup (tabs and icons) was cut off on the right with two-digit counts or German labels. The icons
  now move to a second row when the row is too long.

### Changed
- Licence AGPL-3.0-or-later (upstream files keep their GPL-3.0-or-later notices, see COPYING and LICENSES/).
- Permissions: `tabs` removed (see PERMISSIONS.md). Requests: `webRequest`, `downloads`, `storage`, `contextMenus`, `<all_urls>`.
- Manifest: own add-on id (placeholder until chosen), `strict_min_version` 140, PNG icons 16-128.
- No remote content: the ko-fi image the old popup loaded on every open is gone.
- Code shipped unminified; third-party licence texts shipped in `THIRD-PARTY-NOTICES.txt`.
- mediabunny 1.66.3 (was 1.55.7): bug fixes in the demuxers and muxers; no change to our code needed. Pinned: 1.66.4 and 1.66.5 write audio from MPEG-TS with a timestamp gap with a wrong composition offset (test "big", seconds of audio shift).

### Known limitations
- Memory: bounded but not small (Firefox: about +450-650 MB peak for a 300 MB download).
- No history across browser restarts; no recovery if Chromium's service worker is restarted mid-download.
- DASH subtitles and live DASH not supported; subtitles are not embedded into the MP4.
- Firefox for Android not tested.
