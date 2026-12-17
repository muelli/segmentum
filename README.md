<p align="center">
  <img src="./public/icons/icon.svg" alt="" width="96">
</p>

# Segmentum

A browser extension that finds the videos and streams a web page plays and saves them as files: HLS (`.m3u8`), DASH
(`.mpd`) and plain video/audio files, remuxed to MP4 or MKV, or saved as audio only. Free software (AGPL-3.0-or-later), no tracking, no remote
code, and nothing that touches DRM.

This is a fork of [StreamDL by Hari Saksena (Antiquete)](https://gitlab.com/Antiquete/streamdl) (GPL-3.0-or-later),
extended into a free alternative to Video DownloadHelper. Firefox (MV2) is the release target on addons.mozilla.org;
a Chromium (MV3) build and a Firefox MV3 build (event page) exist and are tested the same way.

Homepage, repository and issue tracker: https://github.com/muelli/segmentum

## Origin

Segmentum is a fork of StreamDL by Hari Saksena (Antiquete), <https://gitlab.com/Antiquete/streamdl>, which is
GPL-3.0-or-later. The name and the logo of StreamDL are not used here. The upstream copyright and licence notices stay
in the files that come from it.

## Features

| Area | What works |
|---|---|
| HLS | master playlists as one item with qualities and audio tracks; MPEG-TS and fMP4 (`EXT-X-MAP`); separate audio renditions; `EXT-X-BYTERANGE`; `EXT-X-DISCONTINUITY`; ID3-tagged AAC/MP3 segments |
| HLS AES-128 | `METHOD=AES-128` where the key is an ordinary URL in the playlist (explicit IV or from the sequence number), decrypted while downloading |
| HLS live | live/event playlists recorded from the live edge (3 segments back, as a player does; option: from the start of the time-shift window) until the stream ends, you press Stop, or 4 h |
| Subtitles | embedded as a text track: in the MP4 as tx3g (VLC, mpv, ffmpeg, QuickTime), in the MKV as S_TEXT/UTF8; from HLS WebVTT renditions (timestamps aligned), DASH WebVTT (file, segments or in MP4 as `wvtt`), TTML (file or segments) and TTML in MP4 (`stpp`), PeerTube caption files from its API; also in live recordings (HLS and DASH); a `.vtt` next to the video only when embedding fails |
| DASH | SegmentTemplate (`$Number$`/`$Time$`/`$Bandwidth$`), SegmentTimeline, SegmentList, SegmentBase (`sidx`, or the Cues of WebM), BaseURL, multiple Periods, separate audio; WebM (VP8/VP9/AV1, Opus/Vorbis) copied into MP4 or MKV (MKV by default for VP8 and Vorbis) |
| DASH live | `type="dynamic"` MPDs (SegmentTimeline or SegmentTemplate `@duration`) recorded from the live edge (option: from the start of the time-shift window) until the MPD becomes static, you press Stop, no segment comes for 60 s, or 4 h |
| Live audio | endless HTTP audio (web radio: Icecast, Shoutcast) is one item, "Live audio", that is recorded until you press Stop, 4 h, or 30 s without audio; found by `icy-*` headers, or by an audio type with no length, no range and no validator; ICY metadata removed (the first stream title goes into the file name, the station name comes from `icy-name`); saved as sent: `.mp3`, `.aac`, `.ogg`, `.opus`, no re-encoding; no pause |
| Files | MP4/WebM/MKV/MOV, MP3/M4A/AAC/OGG/Opus/FLAC/WAV; size from the server; tiny files (< 64 KiB) ignored |
| Detection | network requests plus `<video>`/`<audio>`/`<source>` in all frames (also added later), media links, single-page-app navigation (a player that only rewrites the query keeps its items); per-tab list with badge; names from `og:title` / page title; the `<source>` list of one video is one item with a quality for each file; one file seen as a link and as a redirected request is listed once; default audio track in the page language, else the browser language |
| Site rules | declarative rules in `src/sites.ts` (no code, never fetched): title, Referer, URL patterns to list or ignore, derivative files of one video as qualities, more links on list pages. Shipped for Wikimedia Commons, archive.org, media.ccc.de, PeerTube; how to add one: [docs/SITERULES.md](docs/SITERULES.md) |
| Hide and block | "do not detect on this site" (eye button in the popup; list in the options): no items, no badge, no requests there; hide rules by text, wildcard or regular expression with an optional size, a shipped ads/trackers list, each rule can be switched off; hidden items can be shown in the popup; rules export/import as JSON |
| Download from URL | paste one or more `.m3u8`, `.mpd` or media file addresses (http/https only), with an optional Referer; the same quality, audio and subtitle choices as a found item |
| Output | streams as MP4 (default) or MKV (Matroska: any codec, for example VP9/AV1/Opus/Vorbis), set in the options and for each item; audio only: AAC as `.m4a`, MP3 as `.mp3`, other codecs as `.mka` (a separate audio track is downloaded alone, without the video); separate video and audio tracks merged into one file (default) or kept separate as two files, `<name>.video.<ext>` and `<name>.audio.<ext>` (option and for each item); always a remux (no re-encoding) in bounded memory: temporary files in the extension's private storage, remuxed in pieces; plain files keep their format |
| List pages | the popup lists the links of a page that look like video pages (same site; thumbnail, `/watch` or `/video/` path, site rule patterns; at most 200). A click on "Find video" or "Find all videos" reads those pages (2 at a time) and adds the media that they contain as items; a page without media in its text opens in a background tab (at most 1 at a time, closed after at most 15 s). "Find and download all (N)" also starts the downloads of what it finds (the limit of parallel downloads applies). Nothing is read before the click |
| Popup | this tab / all / downloads; a type badge before each name (`HLS`, `DASH`, `LIVE` for live audio, or the container of a plain file: `MP4`, `WEBM`, `MP3` ...; `FILE` when unknown; tooltip with the description) next to the DRM and LIVE tags; quality, audio and subtitle choice; output format, audio only, "Merge into one file" or "Keep separate" (disabled when sound and picture are in one track) (the name shows the final extension); progress in bytes and time with speed and time left; pause, resume, cancel, remove, retry with the error cause; rename; copy/open URL; select items and download or remove the selected ones; "download all videos on this page" (only the links that the page shows, no crawling); clear; light/dark; English, German |
| Thumbnails, preview | a small picture left of each title: the `<video poster>`, `og:image` or `twitter:image` only when the page already loaded it (read from the browser cache, no new request), else one frame of the playing video (also from MSE players); a black, one-colour or transparent picture is never used, then there is no thumbnail; in memory only, option "Show thumbnails". "Preview" in the popup: the first segment of the chosen quality (DASH: init and first segment, a file: its first 2 MB), remuxed to an MP4 of at most 10 s and 8 MB in memory, plays muted in the popup; AES-128 decrypted; no preview for DRM |
| Toolbar, menu, keys | badge with the number of items; option "quick download": a click on the toolbar button downloads the only item of the tab with the default choices (more items: the list opens); context menu on pages, videos, audio and links: "Download this video with Segmentum" (an unknown link goes the "Download from URL" way), "Download all videos on this page", "Open Segmentum list" (also on the toolbar button), can be switched off; keyboard shortcuts (table below) |
| Options | folder inside the download folder, ask where to save, file name template (`{title}` `{name}` `{host}` `{date}`), output format (MP4/MKV), separate video and audio tracks (merge or keep separate), parallel downloads, connections per download, live recordings from the window start, minimum size, media links on/off, toolbar click, context menu on/off, theme |
| DRM | **never circumvented.** Certain: the manifest shows protection (DASH ContentProtection, HLS SAMPLE-AES / FairPlay / Widevine / PlayReady key formats): the track has the tag "DRM" with a tooltip, nothing is fetched, and the Download button stays usable: the click shows "Protected by DRM, cannot be downloaded". A guess: the page uses EME (MediaKeys or an `encrypted` event) but the manifest shows no protection: the stream of a page with EME (HLS or DASH, not plain files) has the soft tag "may be DRM", and the download is tried. When it fails, the error says that the page uses DRM, so the stream may be protected. The guess is per tab (a blob player hides which manifest it plays), so it can mark a clear stream |
| Privacy | no data collection, no telemetry, no requests except to the media servers of the page (see [PRIVACY.md](PRIVACY.md)) |

### Keyboard shortcuts

| Keys | Action |
|---|---|
| Alt+Shift+S | the same as a click on the toolbar button (list, or quick download) |
| Alt+Shift+L | open the list (also with quick download on) |
| Alt+Shift+D | download the first item of the tab |
| Alt+Shift+P | download all items of the tab |

Alt+Shift keys because Firefox and Chromium use few of them. To change them: Firefox `about:addons`, the gear button,
"Manage Extension Shortcuts"; Chromium `chrome://extensions/shortcuts`. The options page lists the current keys and
has a button for these settings.

## Limitations

- Peak memory is bounded but not small (Firefox: about +450-650 MB for a 300 MB download, independent of length).
- A download interrupted by a browser or extension restart continues with "Resume" from its kept segments (plain
  files: from the kept bytes, if the server still has the same file). A live recording, or a playlist that changed in
  the meantime, starts again.
- Live audio (web radio) has no pause and no resume. A restart of the browser or the extension ends the recording, and
  the audio so far is lost. A station that allows few listeners can refuse the short probe that reads its name. The first
  stream title names the file, also when the recording runs over many songs. An HTTP audio file with no length, no range and
  no validator is taken for a radio stream.
- HLS closed captions (CEA-608/708) are in the video data. They are listed as not supported, not extracted. HLS
  low-latency parts are not used; live A+V streams are not aligned by program date time.
- Live subtitles (HLS WebVTT rendition, DASH text set): only the chosen track is recorded, and it is read each time the
  playlist is read. The cues of the last seconds before you press Stop can be missing, and so can those of a subtitle
  playlist that ends after the video playlist. A subtitle segment that is gone from the server before it is read is
  skipped. HLS cue times need `X-TIMESTAMP-MAP`, else they count from the stream start.
- Embedded subtitles keep text and timing only (no styles or positions). Browsers do not show MP4 text tracks.
- Audio only from a stream that has sound and picture in the same segments (muxed HLS, plain MP4) downloads all
  of it and removes the video while remuxing. Plain files are saved in their own format (MKV applies to streams).
- Sites that build their streams in script (JSON player configs, `data:` URLs) are only found when the player
  requests a playlist or file over the network.
- "Download all videos on this page" uses only media links that the page itself shows. List pages that link to
  video pages (channels, playlists, search results) get a section "Videos on this page" in the popup. Segmentum reads
  a linked page only when you click "Find video", "Find all videos" or "Find and download all" (2 at a time, same
  site). A page that has no media in its text is opened in a background tab (it runs its scripts for at most 15 s,
  then the tab closes; option "Open list page links in a background tab when needed"). Players that start only on
  a click still give "nothing found": open the page and play the video there.
- Firefox for Android (142 and later) is prepared but not yet tried on a phone: no context menu and no keyboard
  shortcuts there (the browser has none for add-ons), the list opens as a page of the screen width, and, because
  Firefox for Android has no downloads API, each finished file is saved through a "Save file" page (one tap).
  API audit, the checks done without a phone and the manual phone checklist: [docs/ANDROID.md](docs/ANDROID.md).

## Install

- Firefox: from addons.mozilla.org once published (link follows after the first release), or load `.output/firefox-mv2/manifest.json`
  as a temporary add-on in `about:debugging`.
- Chromium: load `.output/chrome-mv3` as an unpacked extension (`chrome://extensions`, developer mode).
- Firefox MV3 (event page, not on AMO): load `.output/firefox-mv3/manifest.json` as a temporary add-on. Firefox stops
  its background page when it is idle; the list of found media and the running downloads survive that (a download
  continues by itself). If Firefox shows "Access your data for all websites" as off (about:addons > Permissions), the
  popup has a button to allow it; reload the open pages after that.

## Build

```bash
corepack enable
pnpm install --frozen-lockfile
pnpm zip            # Firefox: .output/firefox-mv2, segmentum-<version>-firefox.zip, segmentum-<version>-sources.zip
pnpm build:chrome   # Chromium: .output/chrome-mv3
pnpm zip:firefox-mv3  # Firefox MV3: .output/firefox-mv3, segmentum-<version>-firefox-mv3.zip
```

Node.js 22 and pnpm 10 (pinned in `package.json`). Details, reproducibility check and the AMO source upload:
[BUILD.md](BUILD.md). `pnpm dev` starts a Firefox with the extension and live reload (`.wxt/wxt.log` gets the logs).

## Tests

The tests are in `tests/` (`uv` scripts; need ffmpeg/ffprobe). They generate HLS/DASH fixtures, serve them from local
servers (media on a different origin that checks the Referer), drive the extension and check every output with
`ffprobe` and a full decode. They need a test build: only it has the control API `globalThis.__streamdl`
(`STREAMDL_TEST=1`, see [BUILD.md](BUILD.md)); release builds do not.
The release scripts have tests that need only Node.js: `pnpm test:node`.

Releases are made by a git tag. [docs/RELEASING.md](docs/RELEASING.md) has the steps and [docs/SIGNING.md](docs/SIGNING.md)
shows how to check the signature of a release.

```bash
./build-chrome.sh && tests/test_streamdl.py                    # Chromium (Playwright), all scenarios
tests/test_firefox.py --fmt ts --segments 6                    # Firefox (geckodriver); makes the Firefox test build first
tests/test_firefox.py --fmt control --segments 20              # Firefox: pause/resume/cancel/remove, popup, options
tests/test_streamdl.py --only-output                           # Chromium: only the output formats (MKV, audio only)
tests/test_streamdl.py --only-sites                            # Chromium: site rules, groups, language, live edge, URL paste, batch
tests/test_streamdl.py --only-rules                            # Chromium: hide rules, sites without detection, import/export
tests/test_streamdl.py --only-actions                          # Chromium: quick download, context menu, shortcuts
tests/test_streamdl.py --only-preview                          # Chromium: thumbnails and preview
tests/test_streamdl.py --only-separate                         # Chromium: video and audio kept separate (two files)
tests/test_streamdl.py --only-live-subs                        # Chromium: live HLS and DASH with subtitles (MP4, MKV, Stop)
tests/test_streamdl.py --only-radio                            # Chromium: endless audio (web radio, ICY metadata, AAC, Ogg), Stop, retry, stall, limit
tests/test_firefox.py --fmt radio                              # Firefox: endless audio recorded until Stop
tests/test_streamdl.py --only-mobile                           # Chromium: phone layout (360 px, touch), Android API guards
tests/test_firefox.py --fmt av --output mkv                    # Firefox: MKV (also --output audio: audio only, --output separate: two files)
```

`tests/isolated.sh <command>` runs a test in a transient systemd unit that stops all browser and driver processes at
the end. `test_firefox.py` takes geckodriver from `$GECKODRIVER`, else from `PATH`, else `/snap/bin/geckodriver`.

GitHub Actions runs the build checks and these tests on every push and pull request (see "CI" in
[BUILD.md](BUILD.md)).

`tests/test_realsites.py` checks the Chromium test build on about 12 real public sites and test streams (Wikimedia
Commons, archive.org, media.ccc.de, PeerTube, Vimeo, hls.js, video.js, dash.js, Shaka, Plyr, live HLS and DASH). It
needs the network, so CI does not run it. One page and one short download (lowest quality, at most 60 MB, live 20 s)
for each site: `tests/isolated.sh tests/test_realsites.py [--site NAME[,NAME]]`, `--list` shows the names. The last
results and the gaps to Video DownloadHelper are in [docs/REALSITES.md](docs/REALSITES.md).

`test_firefox.py --fmt` also takes `fmp4`, `av`, `dash`, `dashsb`, `aes`, `detect`. What each scenario covers is in
[PORTING.md](PORTING.md); open work in [ROADMAP.md](ROADMAP.md).

## Permissions

`webRequest`, `<all_urls>`, `downloads`, `storage`, `contextMenus`; why each one is needed: [PERMISSIONS.md](PERMISSIONS.md).

## License

Segmentum as a whole is distributed under the **GNU Affero General Public License, version 3 or later**
([COPYING](COPYING)). Files from the original StreamDL keep Hari Saksena's copyright and their GNU GPL v3-or-later
notice (text in [LICENSES/GPL-3.0-or-later.txt](LICENSES/GPL-3.0-or-later.txt)); our modifications to them and our
own files are AGPL-3.0-or-later. Combining GPLv3 and AGPLv3 code is permitted by section 13 of both licences. Each
file states its licence with an `SPDX-License-Identifier` line.

Third-party packages in the build (mediabunny under MPL-2.0, m3u8-parser under Apache-2.0, Font Awesome Free fonts
under OFL-1.1, others MIT/BSD): [LICENSES/THIRD-PARTY.md](LICENSES/THIRD-PARTY.md); the full texts are shipped in the
extension as `THIRD-PARTY-NOTICES.txt`.

## Credits

- **Hari Saksena (Antiquete)** wrote StreamDL, on which this is based: detection, loaders, the download/segment
  worker design and the original UI. The upstream icon is no longer used. Upstream: <https://gitlab.com/Antiquete/streamdl>.
- Video DownloadHelper served as the model for the feature set and user experience. No Video DownloadHelper code is
  included; code from the former CC0-licensed Video DownloadHelper repository may be reused in the future, with a
  provenance note in the file.
- [mediabunny](https://mediabunny.dev) (MPL-2.0) does the demuxing and MP4 muxing; [m3u8-parser](https://github.com/videojs/m3u8-parser)
  (Apache-2.0) parses HLS playlists; icons in the popup from [Font Awesome Free](https://fontawesome.com).
