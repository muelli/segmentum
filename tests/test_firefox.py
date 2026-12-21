#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = ["selenium>=4.25"]
# ///
"""Test the Firefox test build as a temporary add-on through geckodriver.

Without --ext it makes the test build first (`./build-chrome.sh firefox` -> .output-test/firefox-mv2, with the test
control API). Release builds (.output/firefox-mv2) do not have that API and cannot be tested here.
geckodriver: $GECKODRIVER, else geckodriver on PATH, else /snap/bin/geckodriver.
The profile is in this directory, because snap Firefox cannot read hidden folders.
"""
import argparse, http.server, json, os, re, shutil, socketserver, subprocess, sys, tempfile, threading, time

from selenium import webdriver
from selenium.webdriver.firefox.options import Options
from selenium.webdriver.firefox.service import Service

HERE = os.path.dirname(os.path.abspath(__file__))
ap = argparse.ArgumentParser()
ap.add_argument("--ext", default="", help="a test build (STREAMDL_TEST=1); default: build one into .output-test/firefox-mv2 (--mv3: firefox-mv3)")
ap.add_argument("--mv3", action="store_true", help="the Firefox MV3 build (event page) instead of MV2; also needed with --ext when it points to a firefox-mv3 build")
ap.add_argument("--segments", type=int, default=6)
ap.add_argument("--fmt", default="ts", choices=["ts", "aes", "fmp4", "av", "dash", "dashsb", "dashwebm", "detect", "radio", "control", "suspend"],
                help="ts/fmp4: one media playlist with muxed audio; aes: ts with every segment AES-128 encrypted (IV from the media "
                     "sequence number, starting at 3); av: master with a video-only .ts layer and an audio-only "
                     "ADTS layer (ID3-tagged, 20 s segments), remuxed from two inputs; dash: MPD with SegmentTemplate + "
                     "SegmentTimeline, separate video and audio AdaptationSets (320x180), a WebVTT text set (embedded as tx3g); dashsb: the same as one file per "
                     "representation with SegmentBase@indexRange (byte-range requests); dashwebm: WebM (VP9 + Opus) with SegmentTemplate + SegmentTimeline, "
                     "the init segment goes before each piece; detect: page-side detection pages (media "
                     "elements, iframe, MediaSource, tracking pixels, EME) opened one after another in one tab, list asserted per page; "
                     "radio: endless HTTP audio (Icecast style, ICY metadata): found from an <audio> element and from response headers, "
                     "recorded until Stop, the metadata removed, the name from icy-name and the stream title, AAC without metadata, a finite mp3 stays a file; "
                     "control: the ts fixture served throttled (/slow/), pause/resume/cancel/remove mid-download with scratch "
                     "cleanup and no request left running, progress fields, then the popup and options pages (in an iframe of "
                     "the test page) driving a small download, SPA navigation and <a href> links; "
                     "suspend (--mv3 only): the event page is stopped (Extension.terminateBackground) with items listed and a download running; "
                     "the items come back, the download continues without a click; keepalive, alarm, session marker, optional host permission")
ap.add_argument("--output", default="mp4", choices=["mp4", "mkv", "audio", "separate"],
                help="output of the download (ts/fmp4/av/dash/dashsb): mp4 (default), mkv (subtitle as a text track), audio (audio only, .m4a), "
                     "separate (av/dash: video and audio kept separate, <name>.video.mp4 and <name>.audio.m4a)")
ap.add_argument("--phase", default="", help="--fmt suspend: run only these parts (comma list: perm); default all")
ap.add_argument("--spike", default="", help="value of the temporary storage key `spike` (needs the SPIKE-TEMP build)")
ap.add_argument("--headed", action="store_true")
args = ap.parse_args()
SEG_S = 10
DASH_VTT = "WEBVTT\n\n00:00:01.000 --> 00:00:02.500\nHello\n\n00:00:03.000 --> 00:00:04.000\nFirefox\n"
UUID = "5b1a1e4e-0000-4000-8000-00000000d1d1"


def ff(*a):
    r = subprocess.run(["ffmpeg", "-v", "error", "-y", *a], capture_output=True, text=True)
    if r.returncode:
        sys.exit("ffmpeg failed: " + r.stderr)


# Snap Firefox cannot read hidden folders (this checkout can be in .claude/worktrees): TMPDIR first.
work = tempfile.mkdtemp(prefix="streamdl-ff-", dir=os.environ.get("TMPDIR") or HERE)
fx = os.path.join(work, "fx"); os.makedirs(fx)
dls = os.path.join(work, "downloads"); os.makedirs(dls)
base = os.path.join(fx, "base.ts")
ENTRY = {"av": "master.m3u8", "dash": "manifest.mpd", "dashsb": "manifest.mpd", "dashwebm": "manifest.mpd"}.get(args.fmt, "index.m3u8")
def make_det():
    det = os.path.join(fx, "det"); os.makedirs(det)
    ff("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100",
       "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "64k", "-t", "6", os.path.join(det, "a.mp4"))
    for n in ("b", "c", "d", "frag"):
        shutil.copy(os.path.join(det, "a.mp4"), os.path.join(det, n + ".mp4"))
    ff("-f", "lavfi", "-i", "sine=frequency=330:sample_rate=44100", "-t", "20", "-c:a", "libmp3lame", "-b:a", "128k", os.path.join(det, "e.mp3"))
    ff("-f", "lavfi", "-i", "color=c=black:size=16x16:rate=1", "-frames:v", "1", "-c:v", "libx264", "-pix_fmt", "yuv420p", os.path.join(det, "pixel.mp4"))
    shutil.copy(os.path.join(det, "pixel.mp4"), os.path.join(det, "pixel2.mp4"))
    ff("-f", "lavfi", "-i", "testsrc2=size=320x180", "-frames:v", "1", os.path.join(det, "poster.jpg"))
    os.makedirs(os.path.join(fx, "hls"))
    ff("-i", os.path.join(det, "a.mp4"), "-c", "copy", "-f", "hls", "-hls_time", "2", "-hls_playlist_type", "vod", os.path.join(fx, "hls", "index.m3u8"))


RADIO_SRC = {}


def make_radio():
    """Looped sources of the endless streams: whole MP3 frames, ADTS AAC (4 s each)."""
    r = os.path.join(fx, "radio"); os.makedirs(r)
    sine = ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100", "-t", "4"]
    ff(*sine, "-c:a", "libmp3lame", "-b:a", "64k", "-write_xing", "0", "-id3v2_version", "0", os.path.join(r, "src.mp3"))
    raw, at = open(os.path.join(r, "src.mp3"), "rb").read(), 0
    while at + 4 <= len(raw) and raw[at] == 0xFF and (raw[at + 1] & 0xE0) == 0xE0:   # 64 kbit/s, 44.1 kHz: 208 or 209 bytes
        n = 144 * 64000 // 44100 + ((raw[at + 2] >> 1) & 1)
        if at + n > len(raw):
            break
        at += n
    RADIO_SRC["mp3"] = raw[:at]
    ff(*sine, "-c:a", "aac", "-b:a", "64k", "-f", "adts", os.path.join(r, "src.aac"))
    RADIO_SRC["aac"] = open(os.path.join(r, "src.aac"), "rb").read()


def radio_expected(kind, size):
    src = RADIO_SRC[kind]
    return (src * (size // len(src) + 1))[:size]


if args.fmt in ("dash", "dashsb", "dashwebm"):
    src = os.path.join(work, "src.mp4")
    codecs = ["-c:v", "libvpx-vp9", "-b:v", "200k", "-deadline", "realtime", "-cpu-used", "8", "-g", "25", "-keyint_min", "25", "-pix_fmt", "yuv420p",
              "-c:a", "libopus", "-b:a", "48k"] if args.fmt == "dashwebm" else \
        ["-c:v", "libx264", "-preset", "veryfast", "-g", "25", "-keyint_min", "25", "-sc_threshold", "0", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "64k"]
    ff("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
       *codecs, "-t", str(args.segments * SEG_S), src + (".webm" if args.fmt == "dashwebm" else ""))
    if args.fmt == "dashwebm":
        src += ".webm"
    dash = ["-i", src, "-map", "0:v", "-map", "0:a", "-c", "copy", "-f", "dash", "-seg_duration", str(SEG_S),
            "-adaptation_sets", "id=0,streams=v id=1,streams=a"]
    if args.fmt == "dashwebm":
        ff(*dash, "-use_template", "1", "-use_timeline", "1", os.path.join(fx, "manifest.mpd"))
    elif args.fmt == "dash":
        ff(*dash, "-use_template", "1", "-use_timeline", "1", os.path.join(fx, "manifest.mpd"))
        # A WebVTT file as a text AdaptationSet. The test selects it: it must be in the MP4 (tx3g).
        open(os.path.join(fx, "subs.vtt"), "w").write(DASH_VTT)
        x = open(os.path.join(fx, "manifest.mpd")).read()
        open(os.path.join(fx, "manifest.mpd"), "w").write(x.replace("</Period>",
            '<AdaptationSet id="2" contentType="text" mimeType="text/vtt" lang="en"><Representation id="sub" bandwidth="256">'
            '<BaseURL>subs.vtt</BaseURL></Representation></AdaptationSet>\n</Period>'))
    else:
        ff(*dash, "-single_file", "1", "-global_sidx", "1", "-use_template", "0", "-use_timeline", "0", os.path.join(fx, "manifest.mpd"))
        x = open(os.path.join(fx, "manifest.mpd")).read()

        def segbase(m):
            data = open(os.path.join(fx, re.search(r"<BaseURL>([^<]+)</BaseURL>", m.group(0)).group(1)), "rb").read()
            p = 0
            while data[p + 4:p + 8] != b"sidx":
                p += int.from_bytes(data[p:p + 4], "big")
            n = int.from_bytes(data[p:p + 4], "big")
            return re.sub(r"<SegmentList.*?</SegmentList>", f'<SegmentBase indexRange="{p}-{p + n - 1}"><Initialization range="0-{p - 1}"/></SegmentBase>',
                          m.group(0), flags=re.S)
        open(os.path.join(fx, "manifest.mpd"), "w").write(re.sub(r"<Representation.*?</Representation>", segbase, x, flags=re.S))
    os.remove(src)
    open(os.path.join(fx, "base.ts"), "w").close()
elif args.fmt == "detect":
    make_det()
    open(base, "w").close()
elif args.fmt == "radio":
    make_radio()
    open(base, "w").close()
elif args.fmt == "av":
    ff("-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=25,noise=alls=40:allf=t",
       "-c:v", "libx264", "-preset", "ultrafast", "-b:v", "6M", "-maxrate", "6M", "-bufsize", "6M", "-g", "50", "-sc_threshold", "0",
       "-pix_fmt", "yuv420p", "-an", "-t", str(SEG_S), "-f", "mpegts", base)
    lines = ["#EXTM3U", "#EXT-X-VERSION:3", f"#EXT-X-TARGETDURATION:{SEG_S}", "#EXT-X-PLAYLIST-TYPE:VOD"]
    for i in range(args.segments):
        n = f"v{i:03d}.ts"
        ff("-i", base, "-c", "copy", "-output_ts_offset", str(i * SEG_S), "-f", "mpegts", os.path.join(fx, n))
        lines += [f"#EXTINF:{SEG_S}.000,", n]
    open(os.path.join(fx, "video.m3u8"), "w").write("\n".join(lines + ["#EXT-X-ENDLIST"]) + "\n")
    ff("-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100", "-t", str(args.segments * SEG_S), "-c:a", "aac", "-b:a", "128k",
       "-f", "segment", "-segment_time", "20", "-segment_format", "adts", "-segment_list", os.path.join(fx, "audio.m3u8"),
       "-segment_list_type", "m3u8", os.path.join(fx, "a%03d.aac"))
    priv = b"PRIV" + (53).to_bytes(4, "big") + b"\0\0" + b"com.apple.streaming.transportStreamTimestamp\0" + (0).to_bytes(8, "big")
    tag = b"ID3\x04\0\0" + bytes([0, 0, (len(priv) >> 7) & 0x7f, len(priv) & 0x7f]) + priv
    for f in sorted(os.listdir(fx)):
        if f.endswith(".aac"):
            data = open(os.path.join(fx, f), "rb").read()
            open(os.path.join(fx, f), "wb").write(tag + data)
    open(os.path.join(fx, "master.m3u8"), "w").write(
        '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=6000000,RESOLUTION=1280x720,CODECS="avc1.64001f"\nvideo.m3u8\n'
        '#EXT-X-STREAM-INF:BANDWIDTH=128000,CODECS="mp4a.40.2"\naudio.m3u8\n')
else:
    ff("-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=25,noise=alls=40:allf=t", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100",
       "-c:v", "libx264", "-preset", "ultrafast", "-b:v", "6M", "-maxrate", "6M", "-bufsize", "6M", "-g", "50", "-sc_threshold", "0",
       "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", "-t", str(SEG_S - 0.5), "-f", "mpegts", base)
    if args.fmt in ("ts", "aes", "control", "suspend"):
        lines = ["#EXTM3U", "#EXT-X-VERSION:3", f"#EXT-X-TARGETDURATION:{SEG_S}", "#EXT-X-PLAYLIST-TYPE:VOD"]
        key = bytes(range(16, 32))
        if args.fmt == "aes":
            open(os.path.join(fx, "key.bin"), "wb").write(key)
            lines += ["#EXT-X-MEDIA-SEQUENCE:3", '#EXT-X-KEY:METHOD=AES-128,URI="key.bin"']
        for i in range(args.segments):
            n = f"s{i:03d}.ts"
            ff("-i", base, "-c", "copy", "-output_ts_offset", str(i * SEG_S), "-f", "mpegts", os.path.join(fx, n))
            if args.fmt == "aes":
                plain = os.path.join(fx, n)
                enc = subprocess.run(["openssl", "aes-128-cbc", "-K", key.hex(), "-iv", f"{3 + i:032x}", "-in", plain],
                                     capture_output=True, check=True).stdout
                open(plain, "wb").write(enc)
            lines += [f"#EXTINF:{SEG_S}.000,", n]
        open(os.path.join(fx, "index.m3u8"), "w").write("\n".join(lines + ["#EXT-X-ENDLIST"]) + "\n")
    else:
        allts = os.path.join(work, "all.ts")
        with open(allts, "wb") as o:
            for i in range(args.segments):
                piece = os.path.join(work, "piece.ts")
                ff("-i", base, "-c", "copy", "-output_ts_offset", str(i * SEG_S), "-f", "mpegts", piece)
                o.write(open(piece, "rb").read())
        ff("-i", allts, "-c", "copy", "-bsf:a", "aac_adtstoasc", "-f", "hls", "-hls_time", str(SEG_S), "-hls_playlist_type", "vod",
           "-hls_segment_type", "fmp4", "-hls_fmp4_init_filename", "init.mp4", "-hls_segment_filename", os.path.join(fx, "s%03d.m4s"),
           os.path.join(fx, "index.m3u8"))
        os.remove(allts)
os.remove(base)
if args.fmt in ("control", "suspend"):
    make_det()


SLOW_RATE = 3_000_000
IDLE_MS = 4000
slow = {"active": 0, "bytes": 0, "requests": 0, "lock": threading.Lock()}
GOT: list[str] = []   # request paths, to check that audio only fetches no video


class H(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *a, **k):
        super().__init__(*a, directory=fx, **k)

    def log_message(self, *a):
        pass

    def do_HEAD(self):
        if self.path.startswith("/radio/"):
            return self.radio("HEAD")
        super().do_HEAD()

    def radio(self, method):
        """/radio/icy-mp3 (ICY metadata when asked, icy-name), /radio/plain-aac (no icy headers), /radio/finite.mp3 (a file with a length)."""
        name = self.path[len("/radio/"):].split("?")[0]
        if name == "finite.mp3":
            body = RADIO_SRC["mp3"] * 3
            self.send_response(200); self.send_header("Content-Type", "audio/mpeg"); self.send_header("Content-Length", str(len(body)))
            self.send_header("Accept-Ranges", "bytes"); self.send_header("ETag", '"radio-finite"'); self.end_headers()
            if method == "GET":
                self.wfile.write(body)
            return
        kind, ctype, metaint = ("mp3", "audio/mpeg", 8192) if name == "icy-mp3" else ("aac", "audio/aac", 0)
        icy = self.headers.get("Icy-MetaData") == "1" and metaint > 0
        self.send_response(200); self.send_header("Content-Type", ctype); self.send_header("Cache-Control", "no-cache")
        if name == "icy-mp3":
            self.send_header("icy-name", "Test Radio")
        if icy:
            self.send_header("icy-metaint", str(metaint))
        self.end_headers()
        if method == "HEAD":
            return
        src, pos, sent, k = RADIO_SRC[kind], 0, 0, 0
        with slow["lock"]:
            slow["active"] += 1
        try:
            while True:
                n = metaint if icy else 1000
                out = (src * 2)[pos:pos + n]
                pos = (pos + n) % len(src)
                if icy:
                    title = "Test Artist - Song One" if k == 0 else ""
                    text = f"StreamTitle='{title}';".encode() if title else b""
                    text += b"\0" * (-len(text) % 16)
                    out += bytes([len(text) // 16]) + text
                    k += 1
                for i in range(0, len(out), 1000):
                    self.wfile.write(out[i:i + 1000])
                    time.sleep(min(1000, len(out) - i) / (len(src) / 4.0))
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            with slow["lock"]:
                slow["active"] -= 1

    def do_GET(self):
        GOT.append(self.path)
        if self.path.startswith("/radio/"):
            return self.radio("GET")
        if self.path.startswith("/det.html") or self.path.startswith("/detframe.html"):
            k = re.search(r"[?&]k=(\w+)", self.path)
            b = ("<!doctype html><meta charset=utf-8>" + (DET_FRAME if self.path.startswith("/detframe") else DET_PAGES[k.group(1)])).encode()
            self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8"); self.send_header("Content-Length", str(len(b)))
            self.end_headers(); self.wfile.write(b)
            return
        if self.path.startswith("/page.html"):
            b = b"<!doctype html><title>t</title>"
            self.send_response(200); self.send_header("Content-Type", "text/html"); self.send_header("Content-Length", str(len(b)))
            self.end_headers(); self.wfile.write(b)
            return
        if self.path.startswith("/slow/"):
            return self.slow(self.path[5:])
        m = re.match(r"bytes=(\d+)-(\d*)$", self.headers.get("Range", ""))
        path = self.translate_path(self.path)
        if m and os.path.isfile(path):   # byte ranges (DASH SegmentBase)
            size = os.path.getsize(path)
            start, end = int(m.group(1)), min(int(m.group(2) or size - 1), size - 1)
            with open(path, "rb") as f:
                f.seek(start)
                body = f.read(end - start + 1)
            self.send_response(206); self.send_header("Content-Type", self.guess_type(path))
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}"); self.send_header("Content-Length", str(len(body)))
            self.end_headers(); self.wfile.write(body)
            return
        super().do_GET()

    def slow(self, rel):
        path = self.translate_path(rel)
        if not os.path.isfile(path):
            self.send_response(404); self.send_header("Content-Length", "0"); self.end_headers()
            return
        size = os.path.getsize(path)
        m = re.match(r"bytes=(\d+)-(\d*)$", self.headers.get("Range", ""))
        start, end = (int(m.group(1)), min(int(m.group(2) or size - 1), size - 1)) if m else (0, size - 1)
        self.send_response(206 if m else 200); self.send_header("Content-Type", self.guess_type(path))
        if m:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Content-Length", str(end - start + 1)); self.end_headers()
        with slow["lock"]:
            slow["active"] += 1; slow["requests"] += 1
        try:
            with open(path, "rb") as f:
                f.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = f.read(min(32768, left))
                    self.wfile.write(chunk)
                    left -= len(chunk)
                    with slow["lock"]:
                        slow["bytes"] += len(chunk)
                    time.sleep(len(chunk) / SLOW_RATE)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            with slow["lock"]:
                slow["active"] -= 1

    def guess_type(self, path):
        return {".m3u8": "application/vnd.apple.mpegurl", ".ts": "video/mp2t", ".aac": "audio/aac", ".m4s": "video/iso.segment", ".mp4": "video/mp4", ".mp3": "audio/mpeg", ".mpd": "application/dash+xml", ".webm": "video/webm"}.get(os.path.splitext(path)[1], "application/octet-stream")

    def end_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        # Images on real sites are cacheable. The poster thumbnail reads the HTTP cache only.
        if self.path.endswith(".jpg"):
            self.send_header("Cache-Control", "max-age=3600")
        super().end_headers()


# Same pages as test_streamdl.py, but on one origin.
DET_PAGES = {
    "plain": '<meta property="og:title" content="OG Plain Title"><title>det plain - Some Site</title>'
             '<video src="/det/a.mp4" preload="none"></video><script>document.title += " [done]"</script>',
    "source": '<title>det source</title><video controls preload="auto"><source src="/det/b.mp4" type="video/mp4"></video>'
              '<script>document.title += " [done]"</script>',
    "dynamic": '<title>det dynamic</title><script>setTimeout(() => { const v = document.createElement("video"); v.preload = "none"; '
               'v.src = "/det/c.mp4"; document.body.appendChild(v); document.title += " [done]"; }, 800)</script>',
    "iframe": '<title>det iframe</title><iframe src="/detframe.html"></iframe><script>document.title += " [done]"</script>',
    "audio": '<title>det audio</title><script>const a = document.createElement("audio"); a.preload = "auto"; '
             'a.src = "/det/e.mp3"; a.load(); a.addEventListener("loadedmetadata", () => document.title += " [done]");'
             'a.addEventListener("error", () => document.title += " [error audio]");</script>',
    "mse": '<title>det mse</title><video id=v></video><script>(async () => { try { const ms = new MediaSource(); v.src = URL.createObjectURL(ms);'
           ' await new Promise(r => setTimeout(r, 300));'
           ' const m = await (await fetch("/hls/index.m3u8")).text(); let n = 0; for (const l of m.split("\\n")) if (l && !l.startsWith("#") && n++ < 2) await (await fetch("/hls/" + l)).arrayBuffer();'
           ' await (await fetch("/det/frag.mp4")).arrayBuffer(); document.title += " [done]"; } catch (e) { document.title += " [error " + e + "]"; } })()</script>',
    "tracking": '<title>det tracking</title><video src="/det/pixel.mp4" autoplay muted playsinline></video><script>'
                'fetch("/det/pixel2.mp4").then(r => r.arrayBuffer()).then(() => setTimeout(() => document.title += " [done]", 500))</script>',
    "links": '<title>det links</title><a href="/det/b.mp4">video</a> <a href="/det/e.mp3">episode</a> <a href="/page.html">a page</a>'
             '<script>document.title += " [done]"</script>',
    "spa": '<title>det spa</title><video id=v src="/det/a.mp4" preload="none"></video><script>window.go = () => {'
           ' history.pushState({}, "", "/det.html?k=spa&page=2"); document.title = "det spa page 2"; v.remove();'
           ' const w = document.createElement("video"); w.preload = "none"; w.src = "/det/c.mp4"; document.body.appendChild(w); };'
           ' document.title += " [done]"</script>',
    "drm": '<title>det drm</title><video id=v></video><script>(async () => { try {'
           ' const acc = await navigator.requestMediaKeySystemAccess("org.w3.clearkey", [{initDataTypes: ["cenc"], videoCapabilities: [{contentType: \'video/mp4; codecs="avc1.42E01E"\'}]}]);'
           ' await v.setMediaKeys(await acc.createMediaKeys());'
           ' await (await fetch("/hls/index.m3u8")).text(); document.title += " [done]"; } catch (e) { document.title += " [error " + e + "]"; } })()</script>',
}
# Thumbnails: a poster from the HTTP cache (no new request), a frame of a playing video.
DET_PAGES["thumbs"] = ('<title>det thumbs</title><video poster="/det/poster.jpg" src="/det/a.mp4" preload="none"></video>'
                       '<video src="/det/b.mp4" autoplay muted loop playsinline></video><script>document.title += " [done]"</script>')
DET_PAGES["listing"] = ('<title>det listing</title><a href="/det.html?k=plain"><img alt="Plain video" src="data:image/gif;base64,R0lGODlhAQABAAAAACw="></a>'
                        '<a href="/det.html?k=mse"><img alt="Script video" src="data:image/gif;base64,R0lGODlhAQABAAAAACw="></a><script>document.title += " [done]"</script>')
DET_FRAME = '<title>frame</title><video src="/det/d.mp4" preload="none"></video>'
DET_PAGES["radio1"] = ('<title>det radio1</title><audio src="/radio/icy-mp3" preload="none"></audio><audio src="/radio/finite.mp3" preload="none"></audio>'
                       '<script>document.title += " [done]"</script>')
DET_PAGES["radio2"] = ('<title>det radio2</title><script>(async () => { const c = new AbortController(); await fetch("/radio/plain-aac", {signal: c.signal}); c.abort();'
                       ' document.title += " [done]"; })()</script>')
DET_EXPECT = [("plain", {"det/a.mp4"}), ("source", {"det/b.mp4"}), ("dynamic", {"det/c.mp4"}), ("iframe", {"det/d.mp4"}),
              ("audio", {"det/e.mp3"}), ("mse", {"hls/index.m3u8"}), ("tracking", set()), ("drm", {"hls/index.m3u8"})]


class S(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


srv = S(("127.0.0.1", 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
PORT = srv.server_address[1]


def descendants(root):
    kids = {}
    for d in os.listdir("/proc"):
        if d.isdigit():
            try:
                kids.setdefault(int(open(f"/proc/{d}/stat").read().rsplit(")", 1)[1].split()[1]), []).append(int(d))
            except OSError:
                pass
    out, todo = [root], [root]
    while todo:
        for c in kids.get(todo.pop(), []):
            out.append(c); todo.append(c)
    return out


def anon_pids(root):
    res = {}
    for p in descendants(root):
        try:
            cmd = open(f"/proc/{p}/cmdline", "rb").read()
            m = re.search(rb"-contentproc .*? (\w+)\s*$", cmd.replace(b"\0", b" ").strip()) if b"contentproc" in cmd else None
            k = (m.group(1).decode() if m else "main") if b"contentproc" in cmd else "main"
            for line in open(f"/proc/{p}/smaps_rollup"):
                if line.startswith("Anonymous:"):
                    res[p] = (k, int(line.split()[1]) / 1024)
                    break
        except OSError:
            pass
    return res


if args.fmt == "suspend" and not args.mv3:
    sys.exit("--fmt suspend needs --mv3 (it tests the event page)")
BUILD = "firefox-mv3" if args.mv3 else "firefox"
if not args.ext:
    if subprocess.run([os.path.join(HERE, "..", "build-chrome.sh"), BUILD], stdout=subprocess.DEVNULL).returncode:
        sys.exit("test build failed: ./build-chrome.sh " + BUILD)
    args.ext = os.path.join(HERE, "..", ".output-test", "firefox-mv3" if args.mv3 else "firefox-mv2")
if "__streamdl " not in open(os.path.join(args.ext, "background.js")).read():
    sys.exit(args.ext + " has no test control API (release build?). Build it with ./build-chrome.sh firefox")
GECKODRIVER = os.environ.get("GECKODRIVER") or shutil.which("geckodriver") or "/snap/bin/geckodriver"

# A fixed add-on id gives a known moz-extension uuid.
ext_copy = os.path.join(work, "ext")
shutil.copytree(args.ext, ext_copy)
mf = json.load(open(os.path.join(ext_copy, "manifest.json")))
mf.setdefault("browser_specific_settings", {}).setdefault("gecko", {})["id"] = "streamdl@test"
# Marionette cannot open moz-extension:// pages.
# Thus a content script relays page messages to a background script that sees __streamdl.
open(os.path.join(ext_copy, "testbridge.js"), "w").write("""
browser.runtime.onMessage.addListener((m) => {
  if (!m || !m.__streamdlTest) return;
  if (m.fn === '__set') return browser.storage.local.set(m.args[0]).then(() => ({ok: true}));
  return Promise.resolve().then(async () => { try { const a = globalThis.__streamdl; const v = typeof a[m.fn] === 'function' ? await a[m.fn](...m.args) : a[m.fn]; return {ok: v === undefined ? null : v}; } catch (e) { return {err: String(e && e.stack || e)}; } });
});
""")
open(os.path.join(ext_copy, "testcs.js"), "w").write("""
window.addEventListener('message', async (ev) => {
  const m = ev.data;
  if (ev.source !== window || !m || !m.streamdlTestCall) return;
  let r; try { r = await browser.runtime.sendMessage({__streamdlTest: true, fn: m.fn, args: m.args}); } catch (e) { r = {err: String(e)}; }
  window.postMessage({streamdlTestReply: m.streamdlTestCall, r: JSON.parse(JSON.stringify(r === undefined ? null : r))}, '*');
});
""")
mf["background"]["scripts"].append("testbridge.js")
mf["content_scripts"].append({"matches": ["http://127.0.0.1/*"], "js": ["testcs.js"], "run_at": "document_start"})
# Selenium drives the popup and options pages in an iframe.
WAR = ["popup.html", "options.html", "assets/*", "chunks/*", "icons/*", "_locales/*"]
mf["web_accessible_resources"] = [{"resources": WAR, "matches": ["http://127.0.0.1/*"]}] if mf["manifest_version"] == 3 else WAR
json.dump(mf, open(os.path.join(ext_copy, "manifest.json"), "w"))
args.ext = ext_copy
opts = Options()
if not args.headed:
    opts.add_argument("-headless")
opts.set_preference("browser.download.folderList", 2)
opts.set_preference("browser.download.dir", dls)
opts.set_preference("browser.download.useDownloadDir", True)
opts.set_preference("browser.helperApps.neverAsk.saveToDisk", "video/mp4,application/octet-stream")
opts.set_preference("extensions.webextensions.uuids", json.dumps({"streamdl@test": UUID}))
opts.set_preference("xpinstall.signatures.required", False)
if args.fmt == "suspend":
    # Firefox stops an idle event page after this time (default 30 s). Short, so that the test does not wait long.
    opts.set_preference("extensions.background.idle.timeout", IDLE_MS)
# The suspend test calls Extension.terminateBackground in the parent process (marionette chrome context). That needs system access.
# The profile goes below the work directory. In /tmp (often a small tmpfs) Firefox cuts its storage quota with the free space.
os.makedirs(os.path.join(work, "profiles"))
svc = Service(executable_path=GECKODRIVER, log_output=os.path.join(work, "gecko.log"), service_args=["--profile-root", os.path.join(work, "profiles")],
              env={**os.environ, **({"MOZ_REMOTE_ALLOW_SYSTEM_ACCESS": "1"} if args.fmt == "suspend" else {})})
drv = None
ok = True
try:
    drv = webdriver.Firefox(options=opts, service=svc)
    root = drv.service.process.pid   # Firefox processes are children of geckodriver.
    drv.install_addon(args.ext, temporary=True)  # noqa
    time.sleep(3)
    uuid = UUID
    print("extension uuid:", uuid)
    drv.get(f"http://127.0.0.1:{PORT}/page.html")
    drv.set_script_timeout(300)
    CALL = [0]

    def api(fn, *fargs):
        CALL[0] += 1
        return drv.execute_async_script("""const done = arguments[arguments.length - 1]; const id = arguments[0];
          const h = (ev) => { if (ev.data && ev.data.streamdlTestReply === id) { window.removeEventListener('message', h); done(ev.data.r); } };
          window.addEventListener('message', h); window.postMessage({streamdlTestCall: id, fn: arguments[1], args: arguments[2]}, '*');""", CALL[0], fn, list(fargs))

    r = api("api")
    print("control API:", r)
    if not r.get("ok"):
        sys.exit("no control API in the Firefox background page: " + str(r))
    if args.fmt == "detect":
        # All pages use one tab. Each navigation must remove the items of the previous page.
        fails = []

        def chk(cond, what, detail=""):
            print(("  ok    " if cond else "  FAIL  ") + what + (f"  [{detail}]" if detail and not cond else ""), flush=True)
            if not cond:
                fails.append(what)
        prev = None
        for key, expect in DET_EXPECT:
            drv.get(f"http://127.0.0.1:{PORT}/det.html?k={key}")
            t0 = time.time()
            while time.time() - t0 < 15 and "[" not in drv.title:
                time.sleep(0.2)
            chk("[done]" in drv.title, f"det {key}: page script ran", drv.title)
            tid = api("tabIdOf", "det.html?k=" + key).get("ok")
            pre = f"http://127.0.0.1:{PORT}/"
            items = lambda: {i["url"][len(pre):]: i for i in (api("list").get("ok") or []) if i["tabId"] == tid}
            t0 = time.time()
            while time.time() - t0 < 10 and set(items()) != expect:
                time.sleep(0.3)
            time.sleep(2.5)
            got = items()
            chk(set(got) == expect, f"det {key}: tab lists exactly {sorted(expect) or 'nothing'}", str(sorted(got)))
            if set(got) != expect:
                for l in (api("logs", 400).get("ok") or [])[-400:]:
                    if any(u in l for u in [*expect, "SKIP", "REMOVE", "DOM("]):
                        print("    [trace]", l[:300])
            badge = api("badge", tid).get("ok")
            chk(badge == (str(len(expect)) if expect else ""), f"det {key}: badge shows {len(expect) or 'nothing'}", repr(badge))
            if prev:
                chk(not (set(prev) - expect) & {i["url"][len(pre):] for i in (api("list").get("ok") or []) if i["tabId"] == tid},
                    f"det {key}: previous page's items dropped on navigation")
            prev = got
            if key == "plain" and "det/a.mp4" in got:
                chk(got["det/a.mp4"]["fileName"].startswith("OG_Plain_Title_"), "det plain: file name from og:title", got["det/a.mp4"]["fileName"])
            if key == "audio" and "det/e.mp3" in got:
                chk(got["det/e.mp3"]["type"] == "AUDIO_FILE", "det audio: AUDIO_FILE", got["det/e.mp3"]["type"])
            if key == "mse" and got:
                chk(not got.get("hls/index.m3u8", {}).get("drm"), "det mse: playlist not marked drm")
            if key == "drm" and got:
                chk(got.get("hls/index.m3u8", {}).get("drm") is True, "det drm: playlist of an EME page marked drm", str(got))
            if key == "iframe" and "det/d.mp4" in got:
                iid = got["det/d.mp4"]["id"]
                api("start", iid)
                r = api("waitFor", iid, "COMPLETED", 30000)
                chk("err" not in r, "det iframe: video found in the iframe downloads", str(r)[:200])
                time.sleep(1.5)
                files = [f for f in os.listdir(dls) if not f.endswith(".part")]
                dec = subprocess.run(["ffmpeg", "-v", "error", "-i", os.path.join(dls, files[0]), "-f", "null", "-"], capture_output=True, text=True) if files else None
                chk(len(files) == 1 and dec.returncode == 0 and not dec.stderr.strip(), "det iframe: saved file decodes", str(files))
                # A downloaded item stays after navigation.
                api("remove", iid)
                got.pop("det/d.mp4", None)
        # Thumbnails. Firefox: the poster of a <video> is not in a cache entry that the content script can read: no thumbnail, no request.
        posters0 = sum(1 for g in GOT if g.startswith("/det/poster.jpg"))
        drv.get(f"http://127.0.0.1:{PORT}/det.html?k=thumbs")
        t0 = time.time()
        while time.time() - t0 < 15 and "[" not in drv.title:
            time.sleep(0.2)
        ttab = api("tabIdOf", "det.html?k=thumbs").get("ok")
        pre = f"http://127.0.0.1:{PORT}/"
        thumbs = lambda: {i["url"][len(pre):]: i.get("thumb") for i in (api("list").get("ok") or []) if i["tabId"] == ttab}
        good = lambda t: isinstance(t, str) and t.startswith("data:image/jpeg;base64,") and len(t) <= 20 * 1024
        t0 = time.time()
        while time.time() - t0 < 15 and not good(thumbs().get("det/b.mp4")):
            time.sleep(0.3)
        time.sleep(3)   # the poster tries
        got = thumbs()
        chk(got.get("det/a.mp4") is None or good(got.get("det/a.mp4")), "thumbnail: poster only from the cache (or none)", str(got.get("det/a.mp4"))[:60])
        chk(good(got.get("det/b.mp4")), "thumbnail: frame of the playing video", str(got.get("det/b.mp4"))[:60])
        chk(sum(1 for g in GOT if g.startswith("/det/poster.jpg")) - posters0 == 1, "thumbnail: the poster was requested once (by the page)",
            str(sum(1 for g in GOT if g.startswith("/det/poster.jpg")) - posters0))
        # A list page: the links are read on request, a page is fetched only then, and the media of the linked page becomes an item.
        drv.get(f"http://127.0.0.1:{PORT}/det.html?k=listing")
        t0 = time.time()
        while time.time() - t0 < 15 and "[" not in drv.title:
            time.sleep(0.2)
        ltab = api("tabIdOf", "det.html?k=listing").get("ok")
        pre = f"http://127.0.0.1:{PORT}/"
        n0 = len(GOT)
        res = (api("listingFind", ltab).get("ok") or {})
        ents = {e["url"][len(pre):]: e for e in res.get("entries", [])}
        chk(set(ents) == {"det.html?k=plain", "det.html?k=mse"}, "listing: the two linked pages are the entries", str(sorted(ents)))
        # The mse page has no media in its text: it is loaded in a background tab (tabs.create active false), and its playlist is found.
        chk(ents.get("det.html?k=plain", {}).get("status") == "found" and ents.get("det.html?k=mse", {}).get("status") == "found",
            "listing: the page with a video is found, the page with a script is found in a background tab", str({k: v["status"] for k, v in ents.items()}))
        litems = {i["url"][len(pre):]: i for i in (api("list").get("ok") or []) if i["tabId"] == ltab}
        chk({"det/a.mp4", "hls/index.m3u8"} <= set(litems) and litems["det/a.mp4"]["fileName"].startswith("OG_Plain_Title_"), "listing: the items are in the list tab, one has the name of the video page",
            str({k: v["fileName"] for k, v in litems.items()}))
        chk(sorted(set(g for g in GOT[n0:] if g.startswith("/det.html"))) == ["/det.html?k=mse", "/det.html?k=plain"], "listing: only the two linked pages were read (the mse page also by the background tab)",
            str(GOT[n0:]))
        # Hide rules and sites without detection (src/js/hiderules.ts).
        pre = f"http://127.0.0.1:{PORT}/"

        def plain_items(rules, key):
            api("setRules", rules)
            time.sleep(0.8)
            # Another page each time: a reload of the same URL can report its media before the navigation clears the tab.
            drv.get(f"http://127.0.0.1:{PORT}/det.html?k={key}")
            t0 = time.time()
            while time.time() - t0 < 15 and "[" not in drv.title:
                time.sleep(0.2)
            tid = api("tabIdOf", "det.html?k=" + key).get("ok")
            listed = lambda: {i["url"][len(pre):]: i for i in (api("list").get("ok") or []) if i["tabId"] == tid}
            t0 = time.time()
            while time.time() - t0 < 8 and set(listed()) != {"plain": set(), "dynamic": {"det/c.mp4"}}[key]:
                time.sleep(0.3)
            time.sleep(2.5)
            return listed(), api("badge", tid).get("ok")
        got, badge = plain_items({"blocked": ["127.0.0.1"], "hide": [], "presetOff": []}, "plain")
        chk(not got and badge == "", "blocked site: det plain lists nothing, no badge", f"{sorted(got)} {badge!r}")
        got, badge = plain_items({"blocked": [], "hide": [{"type": "glob", "pattern": "*/det/c.*", "minSize": 0, "enabled": True}], "presetOff": []}, "dynamic")
        chk(set(got) == {"det/c.mp4"} and got["det/c.mp4"].get("hidden") == "*/det/c.*" and badge == "", "glob hide rule: det/c.mp4 listed hidden, no badge",
            f"{got} {badge!r} " + "\n".join(l[:200] for l in (api("logs", 400).get("ok") or [])[-15:]))
        api("setRules", {"blocked": [], "hide": [], "presetOff": []})
        errs = [l for l in (api("logs", 2000).get("ok") or []) if " - ERROR - " in l]
        chk(not errs, "no ERROR lines in the trace log", "\n".join(errs[:5]))
        print("RESULT:", "OK" if not fails else f"FAILED ({len(fails)}): " + "; ".join(fails))
        ok = not fails
        sys.exit(0 if ok else 1)
    if args.fmt == "radio":
        fails = []

        def chk(cond, what, detail=""):
            print(("  ok    " if cond else "  FAIL  ") + what + (f"  [{detail}]" if detail and not cond else ""), flush=True)
            if not cond:
                fails.append(what)
        pre = f"http://127.0.0.1:{PORT}/"

        def page(key, expect):
            drv.get(f"http://127.0.0.1:{PORT}/det.html?k={key}")
            t0 = time.time()
            while time.time() - t0 < 15 and "[" not in drv.title:
                time.sleep(0.2)
            tid = api("tabIdOf", "det.html?k=" + key).get("ok")
            items = lambda: {i["url"][len(pre):]: i for i in (api("list").get("ok") or []) if i["tabId"] == tid}
            t0 = time.time()
            while time.time() - t0 < 20 and not all(items().get(n, {}).get("state") == 1 for n in expect):
                time.sleep(0.3)
            time.sleep(1.0)
            return items()

        def saved(before):
            time.sleep(1.5)
            return sorted(f for f in os.listdir(dls) if not f.endswith(".part") and f not in before)

        def record(it, label, kind, ext, name_has, stop_after=3.5):
            before = set(os.listdir(dls))
            api("start", it["id"])
            r = api("waitFor", it["id"], "STARTED", 20000)
            chk("err" not in r, f"{label}: STARTED", str(r)[:200])
            time.sleep(stop_after)
            api("stop", it["id"])
            r = api("waitFor", it["id"], "STOPPED", 30000)
            chk("err" not in r, f"{label}: STOPPED after Stop", str(r)[:200])
            fs = saved(before)
            chk(len(fs) == 1 and fs[0].endswith("." + ext) and all(h in fs[0] for h in name_has), f"{label}: one file, name ends .{ext} and has {name_has}", str(fs))
            if len(fs) == 1:
                data = open(os.path.join(dls, fs[0]), "rb").read()
                chk(len(data) > 2000 and data == radio_expected(kind, len(data)), f"{label}: the file is the stream as sent (metadata removed)", f"{len(data)} bytes")
                chk(b"StreamTitle" not in data, f"{label}: no ICY text in the file")
            chk(wait_for(lambda: slow["active"] == 0, 8), f"{label}: the connection to the server is closed", str(slow["active"]))
            chk(wait_for(lambda: api("scratch").get("ok") == [], 8), f"{label}: scratch removed", str(api("scratch")))

        def wait_for(cond, timeout, step=0.3):
            t0 = time.time()
            while time.time() - t0 < timeout:
                if cond():
                    return True
                time.sleep(step)
            return cond()
        got = page("radio1", {"radio/icy-mp3", "radio/finite.mp3"})
        it, fin = got.get("radio/icy-mp3"), got.get("radio/finite.mp3")
        chk(bool(it) and it["type"] == "AUDIO_LIVE" and it["live"], "radio icy-mp3: live audio", str(it and (it["type"], it["live"])))
        chk(bool(fin) and fin["type"] == "AUDIO_FILE" and not fin["live"], "radio finite.mp3: stays a file", str(fin and fin["type"]))
        if it:
            chk("Test_Radio" in it["fileName"] and it["fileName"].endswith(".mp3"), "radio icy-mp3: name has the station and .mp3", it["fileName"])
            record(it, "radio icy-mp3", "mp3", "mp3", ["Test_Radio", "Test_Artist_-_Song_One"])
        got = page("radio2", {"radio/plain-aac"})
        aac = got.get("radio/plain-aac")
        chk(bool(aac) and aac["type"] == "AUDIO_LIVE" and aac["via"] == "xhr", "radio plain-aac: found from the response headers", str(aac and (aac["type"], aac["via"])))
        if aac:
            record(aac, "radio plain-aac", "aac", "aac", [])
        errs = [l for l in (api("logs", 3000).get("ok") or []) if " - ERROR - " in l]
        chk(not errs, "no ERROR lines in the trace log", "\n".join(errs[:5]))
        print("RESULT:", "OK" if not fails else f"FAILED ({len(fails)}): " + "; ".join(fails))
        sys.exit(0 if not fails else 1)
    if args.fmt == "control":
        fails = []

        def chk(cond, what, detail=""):
            print(("  ok    " if cond else "  FAIL  ") + what + (f"  [{detail}]" if detail and not cond else ""), flush=True)
            if not cond:
                fails.append(what + (f" [{detail}]" if detail else ""))
            return cond

        def ok_(r):
            return (r or {}).get("ok")

        def wait_for(cond, timeout, step=0.3):
            t1 = time.time()
            while time.time() - t1 < timeout:
                v = cond()
                if v:
                    return v
                time.sleep(step)
            return cond()

        def state(iid, name, timeout_ms=30000):
            return "err" not in api("waitFor", iid, name, timeout_ms)

        def scratch_empty():
            wait_for(lambda: ok_(api("scratch")) == [], 6)
            return ok_(api("scratch"))

        def quiet(label):
            time.sleep(1.0)
            b0, r0 = slow["bytes"], slow["requests"]
            time.sleep(2.0)
            chk(slow["active"] == 0 and slow["bytes"] == b0 and slow["requests"] == r0, f"{label}: no request left running, nothing transferred afterwards",
                f"active {slow['active']}, {slow['bytes'] - b0} bytes, {slow['requests'] - r0} requests in 2 s")

        def files():
            return sorted(f for f in os.listdir(dls) if not f.endswith(".part"))

        def trace(*keys, n=400):
            for l in (ok_(api("logs", n)) or [])[-n:]:
                if not keys or any(k in l for k in keys):
                    print("    [trace]", l[:300])

        total = sum(os.path.getsize(os.path.join(fx, f)) for f in os.listdir(fx) if f.endswith(".ts"))
        tid = ok_(api("tabIdOf", "page.html"))
        url = f"http://127.0.0.1:{PORT}/slow/index.m3u8"
        api("detect", url, "application/vnd.apple.mpegurl", tid, f"http://127.0.0.1:{PORT}/page.html")
        it = wait_for(lambda: next((i for i in ok_(api("list")) or [] if i["url"] == url and i["state"] == 1), None), 15)
        chk(it is not None, "control: throttled playlist listed")
        if it:
            iid = it["id"]
            chk(it["duration"] == args.segments * SEG_S and it["progress"]["totalSegments"] == args.segments, "control: duration and segment count known", f"{it['duration']}")
            api("start", iid)
            samples = []
            g = {}
            t1 = time.time()
            while time.time() - t1 < 90:
                g = ok_(api("get", iid)) or {}
                samples.append(g.get("progress", {}))
                if (g.get("progress", {}).get("percent") or 0) >= 0.3:
                    break
                time.sleep(0.3)
            p = g.get("progress", {})
            chk((p.get("percent") or 0) >= 0.3, "control: download running (30 %)", str(p.get("percent")))
            est = [x for x in samples if x.get("doneSegments", 0) >= 1 and x.get("size")]
            chk(bool(est) and all(abs(x["size"] - total) / total < 0.1 for x in est), "progress: size estimate within 10 % once a segment is in",
                f"real {total}, {[x.get('size') for x in est][:4]}")
            chk((p.get("speed") or 0) > 0 and p.get("eta") is not None and 0 < p["eta"] < 900, "progress: speed and time left known", f"{p.get('speed')} {p.get('eta')}")
            api("pause", iid)
            chk(state(iid, "PAUSED", 5000), "control: pause -> PAUSED")
            d0 = (ok_(api("get", iid)) or {})["progress"]["doneBytes"]
            quiet("pause")
            chk((ok_(api("get", iid)) or {})["progress"]["doneBytes"] == d0, "pause: no progress while paused")
            b0 = slow["bytes"]
            api("start", iid)
            ok = state(iid, "COMPLETED", 240000)
            chk(ok, "control: resume -> COMPLETED")
            sent_total = slow["bytes"]
            chk(sent_total < total * 1.03 + 2_000_000, "resume: continues with Range requests (bytes sent about the size)", f"{sent_total} for {total}")
            time.sleep(1.5)
            fs = files()
            chk(len(fs) == 1, "control: one file saved", str(fs))
            if fs:
                pth = os.path.join(dls, fs[0])
                info = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type", "-of", "json", pth],
                                                 capture_output=True, text=True).stdout or "{}")
                dec = subprocess.run(["ffmpeg", "-v", "error", "-i", pth, "-f", "null", "-"], capture_output=True, text=True)
                chk(abs(float(info.get("format", {}).get("duration", 0)) - args.segments * SEG_S) < 6 and not dec.stderr.strip()
                    and sorted(x["codec_type"] for x in info.get("streams", [])) == ["audio", "video"], "control: paused+resumed file is complete and decodes",
                    f"{info} {dec.stderr[:200]}")
                g = ok_(api("get", iid)) or {}
                chk(g.get("progress", {}).get("sizeExact") and g.get("size") == os.path.getsize(pth), "progress: exact size after saving", f"{g.get('size')}")
            chk(scratch_empty() == [], "pause/resume: scratch removed", str(ok_(api("scratch"))))
            api("start", iid)
            wait_for(lambda: ((ok_(api("get", iid)) or {}).get("progress", {}).get("percent") or 0) >= 0.2, 90)
            chk(ok_(api("scratch")) != [], "cancel: scratch exists while running")
            api("cancel", iid)
            chk(state(iid, "IDLE", 10000), "control: cancel -> IDLE")
            chk(scratch_empty() == [], "cancel: scratch removed", str(ok_(api("scratch"))))
            quiet("cancel")
            chk(len(files()) == 1, "cancel: nothing saved", str(files()))
            api("start", iid)
            wait_for(lambda: ((ok_(api("get", iid)) or {}).get("progress", {}).get("percent") or 0) >= 0.15, 90)
            api("remove", iid)
            chk(all(i["id"] != iid for i in ok_(api("list")) or []), "control: remove -> item gone")
            chk(scratch_empty() == [], "remove: scratch removed", str(ok_(api("scratch"))))
            quiet("remove")
            # Preview: the first segment only, in memory.
            api("detect", url, "application/vnd.apple.mpegurl", tid, f"http://127.0.0.1:{PORT}/page.html")
            it2 = wait_for(lambda: next((i for i in ok_(api("list")) or [] if i["url"] == url and i["state"] == 1), None), 15)
            if it2:
                b0 = slow["bytes"]
                r = ok_(api("preview", it2["id"])) or {}
                chk(r.get("ok") is True and 0 < r.get("size", 0) <= 8 << 20, "preview (Firefox): first segment as an MP4 in memory", str(r)[:200])
                chk(slow["bytes"] - b0 <= os.path.getsize(os.path.join(fx, "s000.ts")) + 65536, "preview (Firefox): only the first segment fetched",
                    str(slow["bytes"] - b0))
                chk(ok_(api("previews")) == 0 and scratch_empty() == [], "preview (Firefox): nothing left running, no scratch")
                quiet("preview")
                api("remove", it2["id"])

        drv.get(f"http://127.0.0.1:{PORT}/det.html?k=links")
        wait_for(lambda: "[" in drv.title, 15)
        ltab = ok_(api("tabIdOf", "det.html?k=links"))
        pre = f"http://127.0.0.1:{PORT}/"
        items = lambda: {i["url"][len(pre):]: i for i in (ok_(api("list")) or []) if i["tabId"] == ltab}
        wait_for(lambda: set(items()) == {"det/b.mp4", "det/e.mp3"}, 10)
        time.sleep(2)
        got = items()
        chk(set(got) == {"det/b.mp4", "det/e.mp3"}, "links: <a href> media files listed (not the page link)", str(sorted(got)))
        drv.execute_script("const f = document.createElement('iframe'); f.id = 'pp'; f.style = 'width:470px;height:600px';"
                           f"f.src = 'moz-extension://{UUID}/popup.html?tab={ltab}'; document.body.appendChild(f);")
        time.sleep(2.5)
        from selenium.webdriver.common.by import By
        try:
            drv.switch_to.frame(drv.find_element(By.ID, "pp"))
            shown = [e for e in drv.find_elements(By.CSS_SELECTOR, ".entry") if e.is_displayed()]
            chk(len(shown) == 2, "popup (Firefox): the tab's two items shown", str(len(shown)))
            b = got.get("det/b.mp4")
            if b:
                e = drv.find_element(By.CSS_SELECTOR, f'.entry[data-id="{b["id"]}"]')
                chk("Video file" in e.find_element(By.CSS_SELECTOR, ".meta").text, "popup (Firefox): meta line", e.find_element(By.CSS_SELECTOR, ".meta").text)
                e.find_element(By.CSS_SELECTOR, '[data-action="preview"]').click()
                pv = wait_for(lambda: drv.execute_script("const v = document.querySelector(`.entry[data-id='%d'] .preview-video`);"
                                                         " return v && v.readyState >= 2 && v.duration > 0 && v.src.startsWith('blob:') ? v.duration : 0" % b["id"]), 15)
                chk(bool(pv) and pv <= 10.5, "popup preview (Firefox): the start of the file plays (Blob URL, at most 10 s)",
                    f"{pv} {e.find_element(By.CSS_SELECTOR, '.preview-msg').text}")
                e.find_element(By.CSS_SELECTOR, '[data-action="preview"]').click()
                e.find_element(By.CSS_SELECTOR, '[data-action="rename"]').click()
                inp = e.find_element(By.CSS_SELECTOR, ".name-input")
                inp.clear()
                inp.send_keys("Firefox renamed")
                e.find_element(By.CSS_SELECTOR, '.rename button[type="submit"]').click()
                time.sleep(0.5)
                e.find_element(By.CSS_SELECTOR, '[data-action="start"]').click()
                drv.switch_to.default_content()
                chk(state(b["id"], "COMPLETED", 30000), "popup (Firefox): start from the popup -> COMPLETED")
                chk((ok_(api("get", b["id"])) or {}).get("fileName") == "Firefox renamed.mp4", "popup (Firefox): rename reached the engine")
                time.sleep(1.5)
                chk("Firefox renamed.mp4" in files(), "popup (Firefox): saved under the new name", str(files()))
                drv.switch_to.frame(drv.find_element(By.ID, "pp"))
                e = drv.find_element(By.CSS_SELECTOR, f'.entry[data-id="{b["id"]}"]')
                # An extension page in a frame of a web page has fewer APIs (no downloads). The buttons follow the APIs (caps.ts).
                fapi = drv.execute_script("return { show: typeof browser.downloads?.show === 'function', open: typeof browser.downloads?.open === 'function' }")
                print("  info  APIs in the popup frame:", fapi)
                chk(e.find_element(By.CSS_SELECTOR, ".tag-done").is_displayed() and e.find_element(By.CSS_SELECTOR, '[data-action="show"]').is_displayed() == fapi["show"],
                    "popup (Firefox): 'Completed', 'Show file' only with downloads.show")
                drv.find_element(By.ID, "clearButton").click()
                time.sleep(1)
                drv.switch_to.default_content()
                chk(items() == {}, "popup (Firefox): clear empties the tab's list", str(sorted(items())))
                hist = ok_(api("history")) or []
                chk(bool(hist) and hist[0]["state"] == "completed" and hist[0]["fileName"] == "Firefox renamed.mp4" and hist[0].get("downloadId") is not None,
                    "history (Firefox): completed download stored", str(hist[:1])[:200])
                chk(any(h["state"] == "cancelled" for h in hist), "history (Firefox): cancelled download stored")
                drv.switch_to.frame(drv.find_element(By.ID, "pp"))
                drv.find_element(By.ID, "view-history").click()
                time.sleep(0.5)
                rows = [r for r in drv.find_elements(By.CSS_SELECTOR, "#history .history-entry") if r.is_displayed()]
                chk(len(rows) == len(hist), "popup history (Firefox): every entry shown", f"{len(rows)} of {len(hist)}")
                if rows:
                    chk(rows[0].find_element(By.CSS_SELECTOR, '[data-action="open-file"]').is_displayed() == fapi["open"]
                        and rows[0].find_element(By.CSS_SELECTOR, '[data-action="show"]').is_displayed() == fapi["show"],
                        "popup history (Firefox): 'Open' and 'Show file' only with their APIs")
                drv.switch_to.default_content()
        except Exception as ex:
            chk(False, "popup (Firefox) in an iframe", repr(ex)[:300])
        finally:
            drv.switch_to.default_content()
        try:
            drv.execute_script(f"const f = document.createElement('iframe'); f.id = 'op'; f.style = 'width:700px;height:700px'; f.src = 'moz-extension://{UUID}/options.html'; document.body.appendChild(f);")
            time.sleep(2)
            drv.switch_to.frame(drv.find_element(By.ID, "op"))
            chk(drv.find_element(By.ID, "threads").get_attribute("value") == "4", "options (Firefox): defaults shown")
            # Not the folder: it hides without the downloads API (not in this frame).
            tpl = drv.find_element(By.ID, "filenameTemplate")
            tpl.clear()
            tpl.send_keys("{title}-ff")
            drv.find_element(By.ID, "threads").click()   # blur -> change
            time.sleep(0.8)
            drv.switch_to.default_content()
            cfg = ok_(api("settings")) or {}
            chk(cfg.get("filenameTemplate") == "{title}-ff", "options (Firefox): setting stored", str(cfg))
            api("__set", {"filenameTemplate": "{title}_{name}"})
        except Exception as ex:
            chk(False, "options (Firefox) in an iframe", repr(ex)[:300])
        finally:
            drv.switch_to.default_content()

        drv.get(f"http://127.0.0.1:{PORT}/det.html?k=spa")
        wait_for(lambda: "[" in drv.title, 15)
        stab = ok_(api("tabIdOf", "det.html?k=spa"))
        sitems = lambda: {i["url"][len(pre):] for i in (ok_(api("list")) or []) if i["tabId"] == stab}
        if not chk(wait_for(lambda: sitems() == {"det/a.mp4"}, 30), "spa (Firefox): first video listed", f"{sitems()} tab {stab}"):
            trace(n=150)
        time.sleep(2.5)   # items younger than the SPA grace stay after a URL change
        drv.execute_script("go()")
        chk(wait_for(lambda: sitems() == {"det/c.mp4"}, 10), "spa (Firefox): pushState drops the old item, lists the new video", str(sitems()))
        if sitems() != {"det/c.mp4"}:
            for l in (ok_(api("logs", 400)) or [])[-400:]:
                if any(u in l for u in ["k=spa", "det/a.mp4", "SPA", "KEEP", "clearTab", "REMOVE"]):
                    print("    [trace]", l[:300])
        time.sleep(2)
        chk(sitems() == {"det/c.mp4"}, "spa (Firefox): list stays right", str(sitems()))

        # Toolbar button, context menu, shortcuts (MV2: browserAction, contextMenus, commands). The test API calls the handlers.
        menus = ok_(api("menus")) or []
        chk([m["id"] for m in menus] == ["streamdl-this", "streamdl-all", "streamdl-list"] and ("action" if args.mv3 else "browser_action") in menus[-1]["contexts"],
            "menu (Firefox): three entries, 'Open Segmentum list' also on the toolbar button", str(menus))
        cmds = {c["name"]: c.get("shortcut") for c in ok_(api("commands")) or []}
        chk(cmds == {("_execute_action" if args.mv3 else "_execute_browser_action"): "Alt+Shift+S", "open-list": "Alt+Shift+L", "download-first": "Alt+Shift+D", "download-all": "Alt+Shift+P"},
            "commands (Firefox): four shortcuts with the default keys", str(cmds))
        api("__set", {"toolbarClick": "quick"})
        drv.get(f"http://127.0.0.1:{PORT}/det.html?k=plain")
        wait_for(lambda: "[" in drv.title, 15)
        qtab = ok_(api("tabIdOf", "det.html?k=plain"))
        qitems = lambda: [i for i in (ok_(api("list")) or []) if i["tabId"] == qtab]
        wait_for(lambda: [i["state"] for i in qitems()] == [1], 30)
        q = qitems()
        # Without a user action, Firefox opens the list as a window. Thus click only when one item is listed.
        if not chk(len(q) == 1, "quick (Firefox): one item", f"{q} tab {qtab}"):
            trace(n=150)
        if len(q) == 1:
            chk(wait_for(lambda: ok_(api("popup", qtab)) == "", 5), "quick (Firefox): the tab with one item has no popup", repr(ok_(api("popup", qtab))))
            r = ok_(api("actionClick", qtab))
            chk(r == f"started {q[0]['id']}", "quick (Firefox): the click starts the only item", str(r))
            chk(state(q[0]["id"], "COMPLETED", 30000), "quick (Firefox): COMPLETED")
            chk(wait_for(lambda: (ok_(api("popup", qtab)) or "").endswith("/popup.html"), 5), "quick (Firefox): after the start the click opens the list")
            api("remove", q[0]["id"])
        drv.get(f"http://127.0.0.1:{PORT}/det.html?k=links")
        wait_for(lambda: "[" in drv.title, 15)
        wait_for(lambda: len(qitems()) == 2, 10)
        time.sleep(1)
        ids = sorted(i["id"] for i in qitems())
        chk(len(ids) == 2 and (ok_(api("popup", qtab)) or "").endswith("/popup.html"), "quick (Firefox): a tab with two items keeps the popup", str(ids))
        if len(ids) == 2:
            r = ok_(api("command", "download-first", qtab))
            chk(r == f"started {ids[0]}", "command download-first (Firefox): the first item starts", str(r))
            wait_for(lambda: (ok_(api("get", ids[0])) or {}).get("state") != 1, 5)
            r = ok_(api("menuClick", {"menuItemId": "streamdl-all", "pageUrl": drv.current_url}, qtab))
            chk(r == f"started {ids[1]}", "menu 'Download all videos on this page' (Firefox): the other item starts", str(r))
            for i in ids:
                chk(state(i, "COMPLETED", 30000), f"commands/menu (Firefox): item {i} COMPLETED")
                api("remove", i)
        api("__set", {"contextMenu": False})
        chk(wait_for(lambda: ok_(api("menus")) == [], 5), "menu off (Firefox): no entry registered", str(ok_(api("menus"))))
        api("__set", {"toolbarClick": "popup", "contextMenu": True})
        chk(wait_for(lambda: len(ok_(api("menus")) or []) == 3, 5), "menu on again (Firefox): three entries")

        # Firefox for Android readiness (docs/ANDROID.md): the pages in a 360 px wide frame, and the guards.
        mobile_js = """const d = document, w = window;
            const shown = el => el.getClientRects().length > 0;
            const small = [...d.querySelectorAll('button, select, a[href], input:not([type=hidden]), [role=tab]')].filter(shown)
                .map(el => el.matches('input[type=checkbox]') && el.closest('label') ? el.closest('label') : el.matches('input[type=file]') ? el.closest('label') : el)
                .filter(el => { const r = el.getBoundingClientRect(); return r.width < 43.5 || r.height < 43.5; }).map(el => el.id || el.className || el.tagName);
            return { vw: w.innerWidth, sw: d.documentElement.scrollWidth, small };"""
        for page in (f"popup.html?tab={ltab}", "options.html"):
            drv.execute_script("document.querySelector('#m')?.remove(); const f = document.createElement('iframe'); f.id = 'm';"
                               f" f.style = 'width:360px;height:740px;border:0'; f.src = 'moz-extension://{UUID}/{page}'; document.body.appendChild(f);")
            time.sleep(2)
            # The frame has another origin: run the check inside it.
            drv.switch_to.frame(drv.find_element(By.ID, "m"))
            m = drv.execute_script(mobile_js)
            drv.switch_to.default_content()
            name = page.split(".")[0]
            chk(m["vw"] == 360 and m["sw"] <= 360, f"mobile (Firefox): {name} at 360 px has no horizontal scroll", str(m))
            chk(not m["small"], f"mobile (Firefox): {name} touch targets at least 44 px", str(m["small"][:6]))
        drv.execute_script("document.querySelector('#m')?.remove()")
        caps0 = ok_(api("caps")) or {}
        print("  info  APIs in the Firefox background page:", caps0)
        caps = ok_(api("setMissing", ["contextMenus", "commands", "windows"])) or {}
        chk(caps.get("contextMenus") is False and caps.get("commands") is False and caps.get("windows") is False and caps.get("downloads") is True,
            "android guards (Firefox): the test switch removes contextMenus, commands, windows", str(caps))
        chk(ok_(api("menus")) == [] and ok_(api("commands")) == [], "android guards (Firefox): no menu entry, no shortcut, no error")
        caps = ok_(api("setMissing", [])) or {}
        chk(caps == caps0 and wait_for(lambda: len(ok_(api("menus")) or []) == 3, 5), "android guards (Firefox): switch off, all back", str(caps))

        errs = [l for l in (ok_(api("logs", 3000)) or []) if " - ERROR - " in l]
        chk(not errs, "no ERROR lines in the trace log", "\n".join(errs[:5]))
        print("RESULT:", "OK" if not fails else f"FAILED ({len(fails)}): " + "; ".join(fails))
        ok = not fails
        sys.exit(0 if ok else 1)
    if args.fmt == "suspend":
        # Firefox MV3: the background is an event page that Firefox stops when it is idle (IDLE_MS here).
        # The test stops it (Extension.terminateBackground, the call behind "Terminate background script" in about:debugging)
        # and lets it stop by itself, and checks: items back, running downloads continue without a click, keepalive, alarm.
        from selenium.webdriver.common.by import By
        fails = []

        def chk(cond, what, detail=""):
            print(("  ok    " if cond else "  FAIL  ") + what + (f"  [{detail}]" if detail and not cond else ""), flush=True)
            if not cond:
                fails.append(what + (f" [{detail}]" if detail else ""))
            return cond

        def ok_(r):
            return (r or {}).get("ok")

        def wait_for(cond, timeout, step=0.3):
            t1 = time.time()
            while time.time() - t1 < timeout:
                v = cond()
                if v:
                    return v
                time.sleep(step)
            return cond()

        def chrome(js, *a, asyn=False):
            """A script in the parent process (marionette chrome context)."""
            drv.set_context("chrome")
            try:
                return (drv.execute_async_script if asyn else drv.execute_script)(js, *a)
            finally:
                drv.set_context("content")

        def bg_state():
            # "running", "starting", "suspending", "stopped" (undefined before the first start)
            return chrome("const p = WebExtensionPolicy.getByID(arguments[0]); return p && p.extension ? String(p.extension.backgroundState) : null;", "streamdl@test")

        FORCE = [False]

        def terminate():
            # An API call of the page during the stop cancels it (the engine writes to storage after each segment).
            # `disableResetIdleForTest` prevents that, but it stays on for the rest of the run: only used after the keepalive phase.
            return chrome("const done = arguments[arguments.length - 1]; const x = WebExtensionPolicy.getByID(arguments[0]).extension;"
                          " Promise.resolve(x.terminateBackground({ ignoreDevToolsAttached: true, disableResetIdleForTest: arguments[1] })).then(() => done('ok'), e => done('error: ' + e));",
                          "streamdl@test", FORCE[0], asyn=True)

        def stop_page(label="the page stops"):
            ended = terminate() == "ok" and wait_for(lambda: bg_state() in ("stopped", "None", "null", None), 10)
            chk(ended, "terminateBackground: " + label, str(bg_state()))
            return ended

        def want(group):
            return not args.phase or group in args.phase.split(",")

        def kill(label):
            """Stops the page while it works. Firefox starts it again at once (events of the requests that the stop cancelled), so the state is only sampled."""
            states = []
            ended = terminate() == "ok"
            for _ in range(15):
                states.append(bg_state())
                time.sleep(0.1)
            chk(ended, "terminateBackground: " + label)
            print("  info  page state after the stop (100 ms steps):", [x[:3] for x in states])
            return ended

        def boot():
            return ok_(api("boot")) or {}

        def item(url_part, state=None):
            return next((i for i in ok_(api("list")) or [] if url_part in i["url"] and (state is None or i["state"] == state)), None)

        def sid():
            # Items get new ids at each wake-up of the page.
            return (item("slow/index.m3u8") or {}).get("id", -1)

        def fresh():
            """A finished download leaves the list. Detect the slow playlist again (how soon it goes depends on the speed of the machine)."""
            if not item("slow/index.m3u8"):
                api("detect", SLOWURL, "application/vnd.apple.mpegurl", dtab, PAGE)
                wait_for(lambda: item("slow/index.m3u8", 1), 15)

        def files():
            return sorted(f for f in os.listdir(dls) if not f.endswith(".part"))

        def decodes(path):
            dec = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-f", "null", "-"], capture_output=True, text=True)
            info = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", path], capture_output=True, text=True).stdout or "{}")
            return not dec.stderr.strip() and abs(float(info.get("format", {}).get("duration", 0)) - args.segments * SEG_S) < 6

        PAGE = f"http://127.0.0.1:{PORT}/page.html"
        SLOWURL = f"http://127.0.0.1:{PORT}/slow/index.m3u8"
        tid = ok_(api("tabIdOf", "page.html"))
        # ---- 0. the manifest and the permission
        b = boot()
        chk(b.get("eventPage") is True and b.get("wake") is False and b.get("count") == 1, "event page: first start of the session (no wake-up)", str(b))
        mfx = json.load(open(os.path.join(args.ext, "manifest.json")))
        chk(mfx["manifest_version"] == 3 and "scripts" in mfx["background"] and not mfx["background"].get("persistent"),
            "manifest: MV3 with background scripts, not persistent", str(mfx["background"]))
        access = ok_(api("hostAccess"))
        print("  info  host access (<all_urls>) after the temporary install:", access)
        chk(access is True, "host permission is granted for the test install (else detection tests are meaningless)", str(access))
        print("  info  background state:", bg_state())

        # ---- 1. items survive a stop of the page
        drv.get(f"http://127.0.0.1:{PORT}/det.html?k=plain")
        wait_for(lambda: "[" in drv.title, 15)
        dtab = ok_(api("tabIdOf", "det.html?k=plain"))
        api("detect", f"http://127.0.0.1:{PORT}/hls/index.m3u8", "application/vnd.apple.mpegurl", dtab, f"http://127.0.0.1:{PORT}/det.html?k=plain")
        wait_for(lambda: item("det/a.mp4") and item("hls/index.m3u8"), 10)
        if want("restore"):
            a_before = item("det/a.mp4")
            h_before = item("hls/index.m3u8")
            chk(a_before is not None and h_before is not None, "before: a media element (det/a.mp4) and a playlist are listed", str(ok_(api("list")))[:300])
            time.sleep(1.5)   # the page state is stored 0.4 s after the last change
            sess = ok_(api("session")) or {}
            chk(len((sess.get("engine") or {}).get("items", [])) >= 2 and any(t[0] == dtab for t in sess.get("tabs", [])),
                "session storage holds the items and the tab info", str(sess)[:300])
            chk(terminate() == "ok", "terminateBackground answered")
            chk(wait_for(lambda: bg_state() in ("stopped", "None", "null", None), 10), "the event page is stopped", str(bg_state()))
            b = boot()   # this call starts the page again
            chk(b.get("count") == 2 and b.get("wake") is True, "after the stop: new page, wake-up detected", str(b))
            a_after = wait_for(lambda: item("det/a.mp4"), 15)
            h_after = item("hls/index.m3u8")
            chk(a_after is not None and h_after is not None and a_after["tabId"] == dtab and h_after["tabId"] == dtab, "after: both items are listed again, in their tabs",
                str(ok_(api("list")))[:300])
            chk(wait_for(lambda: ok_(api("badge", dtab)) == "2", 5), "after: badge of the tab", str(ok_(api("badge", dtab))))
            tabs_info = ok_(api("tabs")) or {}
            chk(dtab in [int(k) for k in (tabs_info.get("info") or {})], "after: page info (title) of the tab is back", str(tabs_info)[:200])
            errs = [l for l in (ok_(api("logs", 3000)) or []) if " - ERROR - " in l]
            chk(not errs, "no ERROR lines after the restore", "\n".join(errs[:5]))

            # ---- 2. a page that stops by itself (no call from the test: the idle timer runs)
            t1 = time.time()
            chk(wait_for(lambda: bg_state() in ("stopped", "None", "null", None), IDLE_MS / 1000 * 3 + 20), f"idle: Firefox stops the page by itself after {IDLE_MS} ms",
                str(bg_state()))
            print(f"  info  stopped after {time.time() - t1:.1f} s")
        api("remove", (item("hls/index.m3u8") or {}).get("id", -1))

        if want("perm"):
            # ---- 2b. host permission withdrawn (MV3): no detection, a banner in the popup; granted again: detection works
            rv = api("revokeHost")
            print("  info  permissions.remove:", str(rv)[:200])
            chk(wait_for(lambda: ok_(api("hostAccess")) is False, 5), "permission withdrawn: hostAccess is false", str(rv)[:200])
            # The audio page loads its file with a detached <audio>: only a network request shows it (no content script).
            drv.get(f"http://127.0.0.1:{PORT}/det.html?k=audio")
            wait_for(lambda: "[" in drv.title, 15)
            time.sleep(3)
            ptab = ok_(api("tabIdOf", "det.html?k=audio"))
            seen = [(i["url"], i["via"]) for i in ok_(api("list")) or [] if i["tabId"] == ptab]
            # Observation only: a temporary add-on keeps its webRequest listeners and content script after permissions.remove (Firefox 161).
            print("  info  items found after the withdrawal (page of the tab):", seen)
            # The popup as a top-level page: the permissions API is not there in an iframe of a web page. A tab made by the browser UI code.
            web = drv.current_window_handle
            before = set(drv.window_handles)
            chrome("const win = Services.wm.getMostRecentWindow('navigator:browser'); win.gBrowser.selectedTab = win.gBrowser.addTrustedTab(arguments[0]);",
                   f"moz-extension://{UUID}/popup.html?tab={ptab}")
            time.sleep(2.5)
            new = [h for h in drv.window_handles if h not in before]
            chk(len(new) == 1, "popup opened as a top-level tab (browser UI call)", str(drv.window_handles))
            try:
                drv.switch_to.window(new[0])
                bar = drv.find_element(By.ID, "siteAccess")
                chk(bar.is_displayed() and drv.find_element(By.ID, "siteAccessGrant").is_displayed(), "popup: banner and button when the access is withdrawn",
                    f"granted={bar.get_attribute('data-granted')} error={bar.get_attribute('data-error')}")
                drv.find_element(By.ID, "siteAccessGrant").click()
                time.sleep(2)
                # The browser asks the user. The test accepts the prompt as the user would (its main button).
                answered = wait_for(lambda: chrome("const win = Services.wm.getMostRecentWindow('navigator:browser');"
                                                  " const n = win.PopupNotifications._currentNotifications.find(x => x.id === 'addon-webext-permissions');"
                                                  " if (!n) return false; n.mainAction.callback(); return true;"), 10)
                chk(answered, "popup: the button opens the browser's permission prompt")
                drv.close()
            except Exception as e:
                chk(False, "popup: banner and button when the access is withdrawn", str(e)[:300])
            finally:
                drv.switch_to.window(web)
            chk(wait_for(lambda: ok_(api("hostAccess")) is True, 10), "prompt accepted: hostAccess is true")
            drv.get(f"http://127.0.0.1:{PORT}/det.html?k=source")
            wait_for(lambda: "[" in drv.title, 15)
            stab = ok_(api("tabIdOf", "det.html?k=source"))
            chk(wait_for(lambda: [i for i in ok_(api("list")) or [] if i["tabId"] == stab and "det/b.mp4" in i["url"]], 10), "granted: detection works again on a new page")

        if want("download"):
            # ---- 3. keepalive: a download with slow segments runs longer than the idle timeout and the page stays
            SLOW_RATE = 500_000   # one segment (3.5 MB) takes 7 s, longer than IDLE_MS
            api("__set", {"__streamdlKeepaliveMs": 1500})
            stop_page()
            b = boot()
            n0 = b.get("count")
            api("detect", SLOWURL, "application/vnd.apple.mpegurl", dtab, PAGE)
            it = wait_for(lambda: item("slow/index.m3u8", 1), 15)
            chk(it is not None, "keepalive: slow playlist listed")
            iid = it["id"]
            api("start", iid)
            b0 = slow["bytes"]
            t1 = time.time()
            time.sleep(IDLE_MS / 1000 * 3 + 6)   # no call to the extension meanwhile
            chk(slow["bytes"] > b0 + 1_000_000 and slow["active"] > 0, "keepalive: the download runs", f"{slow['bytes'] - b0} bytes, {slow['active']} active")
            chk(bg_state() == "running", "keepalive: the page still runs after three idle timeouts without an event", str(bg_state()))
            b = boot()
            chk(b.get("count") == n0, "keepalive: no restart of the page", str(b))
            done = (ok_(api("get", iid)) or {}).get("progress", {}).get("doneSegments", 0)
            print(f"  info  {done} segments done after {time.time() - t1:.0f} s")

            FORCE[0] = True   # from here on the stops are hard (also while the page works)
            # ---- 4. a stop while the download runs: it continues without a click, from its kept segments
            r = ok_(api("get", iid)) or {}
            kept_before = (ok_(api("active")) or [])
            chk(bool(kept_before) and bool(kept_before[0].get("kept")), "stored: the running download has kept data", str(kept_before)[:200])
            bytes_before = slow["bytes"]
            kill("during the download")
            SLOW_RATE = 3_000_000   # the rest quickly
            reqs0 = slow["requests"]
            # No click: the wake-up (here: the next call) starts the download again.
            b = boot()
            chk(b.get("wake") is True and b.get("count") == n0 + 1, "wake-up after the stop", str(b))
            # FAILED (5) with "Interrupted" would mean that nobody continued the download.
            g = wait_for(lambda: (lambda i: i if i and i["state"] in (0, 2, 3, 6, 8) else None)(item("slow/index.m3u8")), 20) or item("slow/index.m3u8")
            chk(g is not None and g["state"] in (0, 2, 3, 6, 8), "resume: the download runs again without a click", str(g)[:300])
            iid2 = g["id"] if g else -1
            r = api("waitFor", iid2, "COMPLETED", 120000)
            chk("err" not in r, "resume: the download completes", str(r)[:300])
            time.sleep(1.5)
            fs = files()
            chk(len(fs) == 1 and decodes(os.path.join(dls, fs[0])), "resume: one file, complete, decodes", str(fs))
            total = sum(os.path.getsize(os.path.join(fx, f)) for f in os.listdir(fx) if f.endswith(".ts"))
            chk(slow["bytes"] < total * 1.5, "resume: kept segments are not fetched again (bytes sent below 1.5 times the size)", f"{slow['bytes']} for {total}")
            chk(wait_for(lambda: ok_(api("scratch")) == [], 6), "resume: scratch removed", str(ok_(api("scratch"))))
            b = boot()
            print("  info  boot:", b)

            # ---- 5. the alarm. First alone: no download, the alarm is the only thing that can start the page.
            api("__set", {"__streamdlKeepaliveMs": 0})   # no tick: it would remove an alarm of an idle page
            stop_page("alarm test: restart without a tick")
            n1 = boot().get("count")
            api("alarmIn", 0.1)
            stop_page("alarm test: stop without a download")
            t1 = time.time()
            woke = wait_for(lambda: bg_state() == "running", 100, 1.0)   # no call to the extension while we wait
            chk(woke, f"alarm: the stopped page is started by the alarm ({time.time() - t1:.0f} s)", str(bg_state()))
            chk(boot().get("count") == n1 + 1, "alarm: a new page", str(boot()))
            chk(wait_for(lambda: not any(a.get("name") == "streamdl-wake" for a in ok_(api("alarms")) or []), 15), "alarm: removed when nothing runs", str(ok_(api("alarms"))))
            api("__set", {"__streamdlKeepaliveMs": 1500})
            stop_page("alarm test: tick on again")
            # With a download: the alarm is set while it runs, and a stop in the middle ends with a continued download.
            SLOW_RATE = 500_000
            n1 = boot().get("count")
            # The finished download is gone from the list: detect the playlist again.
            api("detect", SLOWURL, "application/vnd.apple.mpegurl", dtab, PAGE)
            wait_for(lambda: item("slow/index.m3u8", 1), 15)
            api("start", sid())
            wait_for(lambda: slow["bytes"] > 1_000_000, 20)
            al = ok_(api("alarms")) or []
            chk(any(a.get("name") == "streamdl-wake" for a in al), "alarm: set while a download runs", str(al))
            files0 = len(files())
            kill("during a second download")
            SLOW_RATE = 3_000_000
            b = boot()
            # Firefox may start a page already for the events of the cancelled requests: a resume can happen in an earlier page.
            chk(b.get("count") > n1 and b.get("wake") is True, "second stop: a new page, wake-up detected", str(b))
            r = api("waitFor", sid(), "COMPLETED", 120000)
            chk("err" not in r, "second stop: the download completes", str(r)[:300])
            time.sleep(1.5)
            fs = files()
            chk(len(fs) == files0 + 1 and decodes(os.path.join(dls, fs[-1])), "second stop: a second complete file", str(fs))
            chk(wait_for(lambda: not any(a.get("name") == "streamdl-wake" for a in ok_(api("alarms")) or []), 15), "alarm: removed when the download ended", str(ok_(api("alarms"))))

            # ---- 6. a paused download does not continue by itself
            SLOW_RATE = 500_000
            fresh()
            api("start", sid())
            wait_for(lambda: ((ok_(api("get", sid())) or {}).get("progress", {}).get("doneSegments") or 0) >= 1, 40)
            api("pause", sid())
            chk(wait_for(lambda: (ok_(api("get", sid())) or {}).get("state") == 4, 10), "paused: state PAUSED")
            time.sleep(1.0)
            stop_page()
            reqs0 = slow["requests"]
            time.sleep(3)
            g = item("slow/index.m3u8") or {}
            chk(g.get("state") == 5 and "can resume" in str(g.get("error", "")), "paused + stop: the item waits as interrupted, can resume", str(g)[:300])
            chk(slow["requests"] == reqs0, "paused + stop: no request after the wake-up", str(slow["requests"] - reqs0))

            # ---- 7. a browser start (no session marker): the interrupted download waits for the user, then Resume continues it
            SLOW_RATE = 3_000_000
            api("start", sid())    # this is the user's Resume
            r = api("waitFor", sid(), "COMPLETED", 120000)
            chk("err" not in r, "resume by click (after the stop): completes", str(r)[:300])
            time.sleep(1.5)
            files1 = len(files())
            SLOW_RATE = 500_000
            fresh()
            api("start", sid())
            wait_for(lambda: ((ok_(api("get", sid())) or {}).get("progress", {}).get("doneSegments") or 0) >= 2, 40)
            api("dropMarker")       # as if the browser had just started
            kill("with the session marker removed")
            reqs0 = slow["requests"]
            b = boot()
            chk(b.get("wake") is False and b.get("resumed") == 0, "browser start: no wake-up, nothing resumed", str(b))
            time.sleep(3)
            g = item("slow/index.m3u8") or {}
            chk(g.get("state") == 5 and "can resume" in str(g.get("error", "")) and slow["requests"] == reqs0, "browser start: the item waits (interrupted, can resume)",
                f"{str(g)[:200]} {slow['requests'] - reqs0}")
            api("cancel", sid())
            chk(wait_for(lambda: ok_(api("scratch")) == [], 8), "cancel: scratch removed", str(ok_(api("scratch"))))
            SLOW_RATE = 3_000_000
        errs = [l for l in (ok_(api("logs", 3000)) or []) if " - ERROR - " in l]
        chk(not errs, "no ERROR lines in the trace log", "\n".join(errs[:5]))
        print("RESULT:", "OK" if not fails else f"FAILED ({len(fails)}): " + "; ".join(fails))
        sys.exit(0 if not fails else 1)
    print(api("detect", f"http://127.0.0.1:{PORT}/{ENTRY}", "application/dash+xml" if ENTRY.endswith(".mpd") else "application/vnd.apple.mpegurl"))
    items = []
    for _ in range(20):
        items = api("list").get("ok") or []
        if items:
            break
        time.sleep(0.5)
    if not items:
        sys.exit("nothing listed; logs: " + str(api("logs", 60)))
    print("listed:", [(i.get("type"), i.get("source")) for i in items])
    iid = items[0]["id"]
    if args.spike:
        print("spike:", args.spike, api("__set", {"spike": args.spike}))
    t0 = time.time()
    base_pids = anon_pids(root)
    peak = {p: v for p, (_, v) in base_pids.items()}
    stop = threading.Event()

    def sample():
        while not stop.is_set():
            for p, (_, v) in anon_pids(root).items():
                peak[p] = max(peak.get(p, 0), v)
            stop.wait(0.3)
    th = threading.Thread(target=sample, daemon=True); th.start()
    if args.fmt == "dash":
        print("select subtitle:", api("select", iid, 0, 0, 0))
    if args.output != "mp4":
        print("output:", api("output", iid, "mkv" if args.output == "mkv" else None, args.output == "audio", args.output == "separate"))
    print("start:", api("start", iid))
    w = None
    while time.time() - t0 < 280:
        r = api("waitFor", iid, "COMPLETED", 15000)
        if r.get("ok") is not None or "err" not in r:
            w = "COMPLETED"
            break
        if "FAILED" in str(r.get("err")) or "state is 7" in str(r.get("err")):
            w = r.get("err")
            break
    g = (api("get", iid) or {}).get("ok") or {}
    print(f"final state {w} after {time.time() - t0:.1f}s; item: {json.dumps(g)[:300]}")
    if w != "COMPLETED":
        print("logs:", "\n".join(str(x) for x in ((api("logs", 40) or {}).get("ok") or [])))
    time.sleep(2)
    stop.set(); th.join()
    files = [f for f in os.listdir(dls) if not f.endswith(".part")] if not args.spike else []
    print("downloaded files:", files)
    if not files and not args.spike:
        ok = False
        print("logs:", "\n".join(str(x) for x in (api("logs", 80).get("ok") or [])))
    SEP = args.output == "separate"
    if SEP:
        sep_ok = sorted(re.sub(r".*\.(video|audio)\.(mp4|m4a)$", r"\1.\2", f) for f in files) == ["audio.m4a", "video.mp4"]
        print(f"  separate: two files <name>.video.mp4 and <name>.audio.m4a: {'ok' if sep_ok else 'WRONG'}")
        ok &= sep_ok
    for f in files:
        p = os.path.join(dls, f)
        vfile = not SEP or ".video." in f
        pr = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration,format_name:stream=codec_type,codec_name,width,height",
                             "-of", "json", p], capture_output=True, text=True)
        info = json.loads(pr.stdout or "{}")
        dec = subprocess.run(["ffmpeg", "-v", "error", "-i", p, "-f", "null", "-"], capture_output=True, text=True)
        # ffmpeg 8 prints this for every Opus track, also in files that it writes itself.
        dec.stderr = "\n".join(l for l in dec.stderr.splitlines() if "Error parsing Opus packet header" not in l)
        print(f"{f}: {os.path.getsize(p) / 2**20:.1f} MB, duration {info.get('format', {}).get('duration')}, streams "
              f"{[(s.get('codec_type'), s.get('codec_name')) for s in info.get('streams', [])]}, decode errors: {len(dec.stderr.strip().splitlines())}")
        exp = args.segments * SEG_S
        ok &= abs(float(info.get("format", {}).get("duration", 0)) - exp) < 6 and not dec.stderr.strip()
        kinds = sorted(st.get("codec_type") for st in info.get("streams", []))
        want_kinds = ["audio"] if args.output == "audio" or not vfile else ["audio", "subtitle", "video"] if args.fmt == "dash" else ["audio", "video"]
        ok &= kinds == ([k for k in want_kinds if k != "audio"] if SEP and vfile else want_kinds)
        if args.output in ("mkv", "audio"):
            # MKV: Matroska with the name .mkv. Audio only: AAC in MP4 named .m4a.
            want = ("matroska", ".mkv") if args.output == "mkv" else ("mp4", ".m4a")
            out_ok = want[0] in info.get("format", {}).get("format_name", "") and f.endswith(want[1])
            print(f"  output {args.output}: {info.get('format', {}).get('format_name')}, {f}: {'ok' if out_ok else 'WRONG'}")
            ok &= out_ok
        if args.output == "audio" and args.fmt in ("av", "dash", "dashsb", "dashwebm"):
            video_req = [x for x in GOT if re.search(r"/v\d+\.ts|stream0", x)]
            print(f"  audio only: video requests {len(video_req)} (want 0)")
            ok &= not video_req
        if args.fmt == "dash" and args.output != "audio" and vfile:
            sub = subprocess.run(["ffmpeg", "-v", "error", "-i", p, "-map", "0:s:0", "-f", "webvtt", "-"], capture_output=True, text=True).stdout
            subs_ok = ("subrip" if args.output == "mkv" else "mov_text") in str(info) and "00:01.000 --> 00:02.500\nHello" in sub and "00:03.000 --> 00:04.000\nFirefox" in sub
            print(f"  subtitle ({'text track' if args.output == 'mkv' else 'tx3g'}) embedded with both cues: {'ok' if subs_ok else 'MISSING'}")
            ok &= subs_ok
        if args.fmt in ("av", "dash", "dashsb", "dashwebm") and args.output not in ("audio", "separate"):
            sp = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,start_time,duration", "-of", "json", p],
                                           capture_output=True, text=True).stdout or "{}").get("streams", [])
            by = {st["codec_type"]: st for st in sp}
            av_ok = "audio" in by and "video" in by and abs(float(by["audio"]["start_time"]) - float(by["video"]["start_time"])) < 0.3 \
                and abs(float(by["audio"].get("duration", 0)) - float(by["video"].get("duration", 0))) < 1.0
            print(f"  av: video start {by.get('video', {}).get('start_time')} dur {by.get('video', {}).get('duration')}, "
                  f"audio start {by.get('audio', {}).get('start_time')} dur {by.get('audio', {}).get('duration')}: {'ok' if av_ok else 'MISMATCH'}")
            ok &= av_ok
    grow = sorted(((peak[p] - base_pids.get(p, ("", 0))[1], p, base_pids.get(p, ("?", 0))[0]) for p in peak), reverse=True)[:4]
    print("peak anon growth MB (top processes):", ", ".join(f"pid {p} {k} +{g:.0f}" for g, p, k in grow))
    print("RESULT:", "OK" if ok else "FAILED")
finally:
    if drv:
        try:
            drv.quit()
        except Exception:
            pass
    if "--keep" not in sys.argv:
        shutil.rmtree(work, ignore_errors=True)
