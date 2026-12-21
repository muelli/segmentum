# AMO listing (addons.mozilla.org)

The listing text is data in `store/amo-metadata.json`. It is the only copy: change the text there and nowhere else.
The release job reads it, adds the release notes (from `CHANGELOG.md`, part "Release notes (for AMO)") and the privacy
policy (`PRIVACY.md`), and gives it to `web-ext sign --amo-metadata`. See [docs/RELEASING.md](../docs/RELEASING.md).

| Field in the file | Content |
|---|---|
| `name`, `summary`, `description` | English (`en-US`) and German (`de`). Name 50, summary 250 characters at most |
| `categories`, `tags` | Download Management; Photos, Music & Videos; tag `download` (AMO accepts only tags from its own fixed list; the API refused the other ten we tried) |
| `homepage`, `support_url` | the repository and its issue tracker |
| `version.custom_license` | AGPL-3.0-or-later (AMO has no ready-made AGPL entry, so the text names the licence and links to it) |
| `version.approval_notes` | notes for the AMO reviewers (build steps, permissions, test stream) |
| `requires_payment`, `is_experimental` | `false`, `false` |
| `version.release_notes`, `privacy_policy` | not in the file: added from `CHANGELOG.md` and `PRIVACY.md` by `scripts/amo-metadata.mjs` |

Check the file: `node scripts/amo-metadata.mjs --check` (CI and `pnpm release-check` run it). Show the final JSON of a
version: `node scripts/amo-metadata.mjs v0.1.2`.

## What AMO does with it

- The first submission of a new add-on creates the listing. `web-ext sign --channel=listed` needs the metadata for that
  first version. Later versions only add a version; the listing text then stays as it is on AMO.
- To change the listing text of an add-on that exists, edit it on the AMO developer hub, or use the AMO API.
  `--amo-metadata` is used for new versions (release notes, notes for the reviewers) and for the first submission.
- AMO may not take `privacy_policy` and `support_url` from the create request (the documented create fields do not list
  them). If the listing misses them after the first submission, paste the text of `PRIVACY.md` and the support URL on the
  developer hub once.

## Left to do by hand

- Screenshots: upload the files below on the developer hub (the API does not take them through web-ext).
- Firefox for Android: tick only after the phone checklist in `docs/ANDROID.md` passed.
- The Mozilla account steps: developer agreement, the API key (see `docs/RELEASING.md`).
- Check that the test stream named in `version.approval_notes` is still online before a release.

## Screenshots

In `store/screenshots/` (PNG, 1280x800). The Chromium test makes the scenes against local fixtures. It uses neutral host
names (`videos.example.test`, `cdn.example.test`) and page titles, so the file names are clean. The script
`scripts/store-screenshots.py` adds the background and the caption. Steps (run in the repository, after
`./build-chrome.sh`):

1. `STREAMDL_SHOTS=$HOME/.cache/segmentum-shots tests/isolated.sh uv run tests/test_streamdl.py --only-shots`
2. `scripts/store-screenshots.py $HOME/.cache/segmentum-shots` (needs Pillow)
3. Look at each PNG. Check the logo, the HLS/DASH/MP4 badges, the file names and that no text is cut.

The test mode makes the big fixture (about 300 MB, deleted at exit) for the download in progress. The popup is the same
HTML/CSS in Firefox. The scenes need no other fixture.

| File | Caption (EN) | Caption (DE) |
|---|---|---|
| `1-popup-streams.png` | Found streams: choose quality and audio. DRM is marked. | Gefundene Streams: Qualität und Ton wählen. DRM wird markiert. |
| `2-popup-progress.png` | A download with speed and time left | Ein Download mit Geschwindigkeit und Restzeit |
| `3-popup-dark.png` | Dark mode follows your system | Das dunkle Design folgt dem System |
| `4-popup-error.png` | A clear error message and a Retry button | Eine klare Fehlermeldung und „Wiederholen“ |
| `5-options.png` | Options: folder, file name, output format | Einstellungen: Ordner, Dateiname, Ausgabeformat |
