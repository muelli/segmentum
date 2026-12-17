#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = ["playwright==1.65.3"]
# ///
"""End-to-end test of the Segmentum build (.output/chrome-mv3) in Chromium. No user action.

It makes HLS and DASH fixtures with ffmpeg (cache: tests/.fixtures).
The media origin refuses requests without the page Referer.
It checks the listed items, downloads them and checks the files with ffprobe.

Usage: ./test_streamdl.py [--ext DIR] [--headed] [--keep]   (exit status 0 = all passed)
"""
import argparse
import atexit
import base64
import email.utils
import http.server
import json
import os
import re
import select
import shutil
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import sync_playwright

HERE = os.path.dirname(os.path.abspath(__file__))
# Screenshots of the mobile layout (not committed, see .gitignore).
SHOTS = os.path.join(HERE, ".shots")
ap = argparse.ArgumentParser()
ap.add_argument("--ext", default=os.path.join(HERE, "..", ".output", "chrome-mv3"))
ap.add_argument("--fixtures", default=os.path.join(HERE, ".fixtures"))
ap.add_argument("--headed", action="store_true", help="show the browser window (needs a display)")
ap.add_argument("--strict-memory", action="store_true", help="fail when memory growth exceeds the target (known gap, off by default)")
ap.add_argument("--keep", action="store_true", help="keep the profile and downloads directory and print where they are")
ap.add_argument("--quick", action="store_true", help="skip the main detection/download/memory part (iteration on the later sections)")
ap.add_argument("--only-new", action="store_true", help="with --quick: only the history and restart-recovery sections")
ap.add_argument("--only-output", action="store_true", help="only the output format section (MKV, audio only); implies --quick")
ap.add_argument("--only-sites", action="store_true",
                help="only the site rules, grouping, audio language, URL change, live edge, download from URL and batch section; implies --quick")
ap.add_argument("--only-listing", action="store_true", help="only list pages that link to video pages (popup: Videos on this page); implies --quick")
ap.add_argument("--only-rules", action="store_true", help="only the hide rules and sites without detection; implies --quick")
ap.add_argument("--only-actions", action="store_true", help="only the toolbar button, context menu and shortcuts; implies --quick")
ap.add_argument("--only-preview", action="store_true", help="only the thumbnails and the preview; implies --quick")
ap.add_argument("--only-separate", action="store_true", help="only video and audio kept separate (two files); implies --quick")
ap.add_argument("--only-streams3", action="store_true", help="only WebM DASH, WebVTT as MKV, closed captions and PeerTube captions; implies --quick")
ap.add_argument("--only-live-subs", action="store_true", help="only live recordings with subtitles (HLS WebVTT rendition); implies --quick")
ap.add_argument("--only-radio", action="store_true", help="only endless HTTP audio (web radio, ICY metadata): record until Stop; implies --quick")
ap.add_argument("--only-shots", action="store_true",
                help="only the store screenshots into $STREAMDL_SHOTS (see store/AMO.md); neutral host names, clean titles; implies --quick")
ap.add_argument("--only-mobile", action="store_true",
                help="only Firefox for Android readiness: layout at 360 px with touch, guards for missing APIs; implies --quick")
args = ap.parse_args()
args.quick = args.quick or args.only_output or args.only_sites or args.only_rules or args.only_actions or args.only_preview or args.only_separate \
    or args.only_mobile or args.only_shots or args.only_streams3 or args.only_live_subs or args.only_listing or args.only_radio

FAILURES: list[str] = []
# Host names of the two origins. The store screenshots show them, so they use neutral names (mapped to 127.0.0.1 in the browser).
PAGE_HOST, MEDIA_HOST = ("videos.example.test", "cdn.example.test") if args.only_shots else ("127.0.0.1", "127.0.0.1")


def check(cond: bool, what: str, detail: str = "") -> bool:
    print(("  ok    " if cond else "  FAIL  ") + what + (f"  [{detail}]" if detail and not cond else ""), flush=True)
    if not cond:
        FAILURES.append(what + (f" [{detail}]" if detail else ""))
    return cond


def run(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True)


def ffrun(*a: str) -> None:
    r = run(["ffmpeg", "-v", "error", "-y", *a])
    if r.returncode:
        sys.exit("ffmpeg failed: " + " ".join(a) + "\n" + r.stderr)


# ------------------------------------------------------------------------------------------------ big fixture
BIG_SEGMENTS, BIG_SEG_SECONDS = 40, 10     # About 300 MB.
MEM_RATIO = 0.4                            # Maximum peak memory growth, as a part of the output size.


def make_big_fixture(d: str) -> None:
    """Encode one segment, then copy it with a timestamp offset. This is fast.

    The segment is 9.5 s, because AAC frames go past their nominal end."""
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    base = os.path.join(d, "base.ts")
    ffrun("-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=25,noise=alls=40:allf=t",
          "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100",
          "-c:v", "libx264", "-preset", "ultrafast", "-b:v", "6M", "-maxrate", "6M", "-bufsize", "6M",
          "-g", "50", "-sc_threshold", "0", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
          "-t", str(BIG_SEG_SECONDS - 0.5), "-f", "mpegts", base)
    lines = ["#EXTM3U", "#EXT-X-VERSION:3", f"#EXT-X-TARGETDURATION:{BIG_SEG_SECONDS}", "#EXT-X-PLAYLIST-TYPE:VOD"]
    for i in range(BIG_SEGMENTS):
        name = f"s{i:03d}.ts"
        ffrun("-i", base, "-c", "copy", "-output_ts_offset", str(i * BIG_SEG_SECONDS), "-f", "mpegts", os.path.join(d, name))
        lines += [f"#EXTINF:{BIG_SEG_SECONDS}.000,", name]
    lines.append("#EXT-X-ENDLIST")
    open(os.path.join(d, "index.m3u8"), "w").write("\n".join(lines) + "\n")
    os.remove(base)


def make_bigav_fixture(d: str) -> None:
    """Make separate video and audio layers with different segment counts.

    Each audio segment starts with an ID3 timestamp tag, as in real HLS."""
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    base = os.path.join(d, "base.ts")
    ffrun("-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=25,noise=alls=40:allf=t",
          "-c:v", "libx264", "-preset", "ultrafast", "-b:v", "6M", "-maxrate", "6M", "-bufsize", "6M",
          "-g", "50", "-sc_threshold", "0", "-pix_fmt", "yuv420p", "-an", "-t", str(BIG_SEG_SECONDS), "-f", "mpegts", base)
    lines = ["#EXTM3U", "#EXT-X-VERSION:3", f"#EXT-X-TARGETDURATION:{BIG_SEG_SECONDS}", "#EXT-X-PLAYLIST-TYPE:VOD"]
    for i in range(BIG_SEGMENTS):
        name = f"v{i:03d}.ts"
        ffrun("-i", base, "-c", "copy", "-output_ts_offset", str(i * BIG_SEG_SECONDS), "-f", "mpegts", os.path.join(d, name))
        lines += [f"#EXTINF:{BIG_SEG_SECONDS}.000,", name]
    lines.append("#EXT-X-ENDLIST")
    open(os.path.join(d, "video.m3u8"), "w").write("\n".join(lines) + "\n")
    os.remove(base)
    ffrun("-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100", "-t", str(BIG_SEGMENTS * BIG_SEG_SECONDS),
          "-c:a", "aac", "-b:a", "128k", "-f", "segment", "-segment_time", "20", "-segment_format", "adts",
          "-segment_list", os.path.join(d, "audio.m3u8"), "-segment_list_type", "m3u8", os.path.join(d, "a%03d.aac"))
    priv = b"PRIV" + (53).to_bytes(4, "big") + b"\0\0" + b"com.apple.streaming.transportStreamTimestamp\0" + (0).to_bytes(8, "big")
    tag = b"ID3\x04\0\0" + bytes([0, 0, (len(priv) >> 7) & 0x7f, len(priv) & 0x7f]) + priv
    for f in sorted(os.listdir(d)):
        if f.endswith(".aac"):
            data = open(os.path.join(d, f), "rb").read()
            open(os.path.join(d, f), "wb").write(tag + data)
    open(os.path.join(d, "master.m3u8"), "w").write(
        '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=6000000,RESOLUTION=1280x720,CODECS="avc1.64001f"\nvideo.m3u8\n'
        '#EXT-X-STREAM-INF:BANDWIDTH=128000,CODECS="mp4a.40.2"\naudio.m3u8\n')


class MemSampler:
    """Sample anonymous memory per Chromium process type.

    Anonymous memory is what a download keeps in RAM. OPFS files are in the page cache.
    growth() does not include the browser process.
    Playwright network tracking adds about 0.8 byte per fetched byte there (spike_fetch_memory.py).
    """

    def __init__(self, root: int, interval: float = 0.2):
        self.root, self.interval = root, interval
        self.base: dict[str, float] = {}
        self.peak: dict[str, float] = {}
        self._stop = threading.Event()

    def __enter__(self):
        self.base = anon_by_kind(self.root)
        self.peak = dict(self.base)
        self._t = threading.Thread(target=self._run, daemon=True)
        self._t.start()
        return self

    def _sample(self):
        for k, v in anon_by_kind(self.root).items():
            self.peak[k] = max(self.peak.get(k, 0.0), v)

    def _run(self):
        while not self._stop.is_set():
            self._sample()
            self._stop.wait(self.interval)

    def __exit__(self, *exc):
        self._stop.set()
        self._t.join()
        self._sample()

    def by_kind(self) -> dict[str, float]:
        return {k: max(0.0, self.peak.get(k, 0.0) - self.base.get(k, 0.0)) for k in self.peak}

    def growth(self) -> float:
        return sum(v for k, v in self.by_kind().items() if k != "browser")

    def browser_growth(self) -> float:
        return self.by_kind().get("browser", 0.0)


def _proc_children() -> dict[int, list[int]]:
    kids: dict[int, list[int]] = {}
    for d in os.listdir("/proc"):
        if d.isdigit():
            try:
                with open(f"/proc/{d}/stat") as f:
                    ppid = int(f.read().rsplit(")", 1)[1].split()[1])
                kids.setdefault(ppid, []).append(int(d))
            except OSError:
                pass
    return kids


def chromium_pids(root: int) -> list[int]:
    """The Playwright driver starts the browser. The browser starts the helpers."""
    kids = _proc_children()
    out, todo = [], list(kids.get(root, []))
    while todo:
        p = todo.pop()
        todo.extend(kids.get(p, []))
        try:
            with open(f"/proc/{p}/cmdline", "rb") as f:
                argv0 = f.read().split(b"\0")[0].decode(errors="replace")
        except OSError:
            continue
        if "chrom" in argv0.lower():
            out.append(p)
    return out


def proc_kind(pid: int) -> str:
    """Helpers write argv as one string. Thus search all of it."""
    try:
        cmd = open(f"/proc/{pid}/cmdline", "rb").read()
    except OSError:
        return "?"
    m = re.search(rb"--type=([\w-]+)", cmd)
    t = m.group(1).decode() if m else "browser"
    if t == "utility":
        sm = re.search(rb"--utility-sub-type=([\w.]+)", cmd)
        t = "utility:" + (sm.group(1).decode().split(".")[-1] if sm else "")
    return t


def anon_by_kind(root: int) -> dict[str, float]:
    res: dict[str, float] = {}
    for p in chromium_pids(root):
        try:
            with open(f"/proc/{p}/smaps_rollup") as f:
                for line in f:
                    if line.startswith("Anonymous:"):
                        k = proc_kind(p)
                        res[k] = res.get(k, 0.0) + int(line.split()[1]) / 1024
                        break
        except OSError:
            pass
    return res


def anon_mb(root: int) -> float:
    total = 0
    for p in chromium_pids(root):
        try:
            with open(f"/proc/{p}/smaps_rollup") as f:
                for line in f:
                    if line.startswith("Anonymous:"):
                        total += int(line.split()[1])
                        break
        except OSError:
            pass
    return total / 1024


# ---------------------------------------------------------------------------------------------------------- fixtures
def make_fixtures(d: str) -> None:
    if os.path.exists(os.path.join(d, ".done2")):
        return
    shutil.rmtree(d, ignore_errors=True)
    for sub in ("akamai", "std"):
        os.makedirs(os.path.join(d, sub))

    def ff(*a: str) -> None:
        r = run(["ffmpeg", "-v", "error", "-y", *a])
        if r.returncode:
            sys.exit("ffmpeg failed: " + " ".join(a) + "\n" + r.stderr)

    enc = ["-c:v", "libx264", "-preset", "veryfast", "-g", "50", "-keyint_min", "50", "-sc_threshold", "0",
           "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "64k", "-ar", "44100", "-t", "6"]
    for name, size in (("hi", "320x180"), ("lo", "160x90")):
        ff("-f", "lavfi", "-i", f"testsrc2=size={size}:rate=25", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100",
           *enc, os.path.join(d, f"src_{name}.mp4"))
    src_hi, src_lo = os.path.join(d, "src_hi.mp4"), os.path.join(d, "src_lo.mp4")

    # akamai: separate video and audio layers.
    a = os.path.join(d, "akamai")
    ff("-i", src_hi, "-an", "-c:v", "copy", "-f", "segment", "-segment_time", "2", "-segment_format", "mpegts",
       "-segment_list", os.path.join(a, "video.m3u8"), "-segment_list_type", "m3u8", os.path.join(a, "v_%03d.ts"))
    ff("-i", src_hi, "-vn", "-c:a", "copy", "-f", "segment", "-segment_time", "2", "-segment_format", "adts",
       "-segment_list", os.path.join(a, "audio.m3u8"), "-segment_list_type", "m3u8", os.path.join(a, "a_%03d.aac"))
    # Real HLS audio segments start with an ID3 tag. This breaks a simple demuxer.
    for f in sorted(os.listdir(a)):
        if f.endswith(".aac"):
            data = open(os.path.join(a, f), "rb").read()
            priv = b"PRIV" + (53).to_bytes(4, "big") + b"\0\0" + b"com.apple.streaming.transportStreamTimestamp\0" + (0).to_bytes(8, "big")
            tag = b"ID3\x04\0\0" + bytes([0, 0, (len(priv) >> 7) & 0x7f, len(priv) & 0x7f]) + priv
            open(os.path.join(a, f), "wb").write(tag + data)
    open(os.path.join(a, "master.m3u8"), "w").write(
        '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=400000,RESOLUTION=320x180,CODECS="avc1.64000d"\nvideo.m3u8\n'
        '#EXT-X-STREAM-INF:BANDWIDTH=64000,CODECS="mp4a.40.2"\naudio.m3u8\n')

    # std: two fMP4 video qualities and an EXT-X-MEDIA audio rendition.
    s = os.path.join(d, "std")
    ff("-i", src_hi, "-i", src_lo, "-map", "0:v", "-map", "1:v", "-map", "0:a", "-c", "copy", "-f", "hls",
       "-hls_time", "2", "-hls_playlist_type", "vod", "-hls_segment_type", "fmp4",
       "-var_stream_map", "v:0,agroup:aud,name:hi v:1,agroup:aud,name:lo a:0,agroup:aud,name:en,default:yes",
       "-master_pl_name", "master.m3u8", "-hls_fmp4_init_filename", "init_%v.mp4",
       "-hls_segment_filename", os.path.join(s, "%v_%03d.m4s"), os.path.join(s, "%v.m3u8"))
    shutil.copy(os.path.join(s, "master.m3u8"), os.path.join(s, "master2.m3u8"))

    shutil.copy(src_hi, os.path.join(d, "plain.mp4"))
    open(os.path.join(d, "subs.vtt"), "w").write("WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nHello\n\n00:00:02.000 --> 00:00:04.000\nWorld\n")
    open(os.path.join(d, ".done2"), "w").write("ok")


DASH_KEY = ".done-dash2"


def boxes(data: bytes):
    p = 0
    while p + 8 <= len(data):
        size = int.from_bytes(data[p:p + 4], "big")
        yield p, size, data[p + 4:p + 8].decode("latin1")
        if size < 8:
            return
        p += size


def make_dash_fixtures(d: str) -> None:
    """Small DASH fixtures, one directory each (see the module docstring)."""
    if os.path.exists(os.path.join(d, DASH_KEY)):
        return
    for sub in ("dashnum", "dashtl", "dashsb", "dashlist", "dashmp"):
        shutil.rmtree(os.path.join(d, sub), ignore_errors=True)
        os.makedirs(os.path.join(d, sub))
    tmp = os.path.join(d, "dash-src")
    os.makedirs(tmp, exist_ok=True)

    def src(name, size, seconds, freq=440, gop=25):
        out = os.path.join(tmp, name)
        ffrun("-f", "lavfi", "-i", f"testsrc2=size={size}:rate=25", "-f", "lavfi", "-i", f"sine=frequency={freq}:sample_rate=44100",
              "-c:v", "libx264", "-preset", "veryfast", "-g", str(gop), "-keyint_min", str(gop), "-sc_threshold", "0",
              "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "64k", "-ar", "44100", "-t", str(seconds), out)
        return out
    hi6, lo6 = src("hi6.mp4", "320x180", 6, gop=50), src("lo6.mp4", "160x90", 6, gop=50)
    hi10 = src("hi10.mp4", "320x180", 10)
    p1, p2 = src("p1.mp4", "320x180", 4, 440, 50), src("p2.mp4", "320x180", 4, 660, 50)
    dash = ["-f", "dash", "-adaptation_sets", "id=0,streams=v id=1,streams=a"]

    # dashnum: move files to media/v and media/a to test nested BaseURLs.
    n = os.path.join(d, "dashnum")
    ffrun("-i", hi6, "-i", lo6, "-map", "0:v", "-map", "1:v", "-map", "0:a", "-c", "copy", "-f", "dash", "-seg_duration", "2",
          "-use_template", "1", "-use_timeline", "0", "-adaptation_sets", "id=0,streams=0,1 id=1,streams=2", os.path.join(n, "manifest.mpd"))
    os.makedirs(os.path.join(n, "media", "v")); os.makedirs(os.path.join(n, "media", "a"))
    for f in os.listdir(n):
        m = re.search(r"stream(\d+)", f)
        if m:
            shutil.move(os.path.join(n, f), os.path.join(n, "media", "a" if m.group(1) == "2" else "v", f))
    x = open(os.path.join(n, "manifest.mpd")).read()
    x = re.sub(r"(<Period[^>]*>)", r"<BaseURL>media/</BaseURL>\n\t\1", x, count=1)
    x = re.sub(r'(<AdaptationSet id="0"[^>]*>)', r"\1\n\t\t\t<BaseURL>v/</BaseURL>", x)
    x = re.sub(r'(<AdaptationSet id="1"[^>]*>)', r"\1\n\t\t\t<BaseURL>a/</BaseURL>", x)
    open(os.path.join(n, "manifest.mpd"), "w").write(x)
    # dashdrm: the content is clear. Only the MPD has ContentProtection.
    open(os.path.join(n, "drm.mpd"), "w").write(re.sub(
        r'(<AdaptationSet id="0"[^>]*>)', r'\1\n\t\t\t<ContentProtection schemeIdUri="urn:mpeg:dash:mp4protection:2011" value="cenc"/>', x))

    ffrun("-i", hi10, "-map", "0:v", "-map", "0:a", "-c", "copy", *dash, "-seg_duration", "1", "-use_template", "1", "-use_timeline", "1",
          "-media_seg_name", "chunk-$RepresentationID$-$Time$.$ext$", "-init_seg_name", "init-$RepresentationID$-$Bandwidth$.$ext$",
          os.path.join(d, "dashtl", "manifest.mpd"))
    # ffmpeg 8 names the first audio segment with t=-1024, but the MPD has t="0".
    for f in os.listdir(os.path.join(d, "dashtl")):
        if re.fullmatch(r"chunk-1--\d+\.m4s", f):
            os.rename(os.path.join(d, "dashtl", f), os.path.join(d, "dashtl", "chunk-1-0.m4s"))

    # dashsb: change the MPD to SegmentBase@indexRange.
    sb = os.path.join(d, "dashsb")
    ffrun("-i", hi10, "-map", "0:v", "-map", "0:a", "-c", "copy", *dash, "-seg_duration", "1", "-single_file", "1", "-global_sidx", "1",
          "-use_template", "0", "-use_timeline", "0", os.path.join(sb, "manifest.mpd"))
    x = open(os.path.join(sb, "manifest.mpd")).read()

    def segbase(m):
        f = re.search(r"<BaseURL>([^<]+)</BaseURL>", m.group(0)).group(1)
        data = open(os.path.join(sb, f), "rb").read()
        sidx = next((p, size) for p, size, t in boxes(data) if t == "sidx")
        return re.sub(r"<SegmentList.*?</SegmentList>",
                      f'<SegmentBase indexRange="{sidx[0]}-{sidx[0] + sidx[1] - 1}"><Initialization range="0-{sidx[0] - 1}"/></SegmentBase>',
                      m.group(0), flags=re.S)
    x = re.sub(r"<Representation.*?</Representation>", segbase, x, flags=re.S)
    assert "SegmentBase" in x and "SegmentList" not in x
    open(os.path.join(sb, "manifest.mpd"), "w").write(x)

    ffrun("-i", hi6, "-map", "0:v", "-map", "0:a", "-c", "copy", *dash, "-seg_duration", "2", "-use_template", "0", "-use_timeline", "0",
          os.path.join(d, "dashlist", "manifest.mpd"))

    # dashmp: each Period starts at timestamp 0.
    mp = os.path.join(d, "dashmp")
    periods = []
    for i, s_ in enumerate((p1, p2)):
        sub = os.path.join(mp, f"p{i + 1}")
        os.makedirs(sub)
        ffrun("-i", s_, "-map", "0:v", "-map", "0:a", "-c", "copy", *dash, "-seg_duration", "2", "-use_template", "1", "-use_timeline", "1",
              os.path.join(sub, "m.mpd"))
        body = re.search(r"<Period[^>]*>(.*)</Period>", open(os.path.join(sub, "m.mpd")).read(), re.S).group(1)
        os.remove(os.path.join(sub, "m.mpd"))
        periods.append(f'<Period id="{i}" start="PT{4 * i}.0S" duration="PT4.0S">\n\t\t<BaseURL>p{i + 1}/</BaseURL>{body}</Period>')
    open(os.path.join(mp, "manifest.mpd"), "w").write(
        '<?xml version="1.0" encoding="utf-8"?>\n<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" profiles="urn:mpeg:dash:profile:isoff-live:2011" '
        'type="static" mediaPresentationDuration="PT8.0S" minBufferTime="PT2.0S">\n\t' + "\n\t".join(periods) + "\n</MPD>\n")
    shutil.rmtree(tmp)
    open(os.path.join(d, DASH_KEY), "w").write("ok")


HLS3_KEY = ".done-hls3"
SUBS_CUES = [(0.5, 1.5, "One"), (1.8, 2.4, "Span"), (2.5, 3.5, "Two"), (4.5, 5.5, "Three")]
LIVE_SEGMENTS, LIVE_WINDOW = 6, 3


def make_hls3_fixtures(d: str) -> None:
    """HLS completeness fixtures (ROADMAP step 3), one directory each (see the module docstring)."""
    if os.path.exists(os.path.join(d, HLS3_KEY)):
        return
    subs = ("aes", "aesiv", "brts", "brfmp4", "disc", "subs", "sampleaes", "live")
    for sub in subs:
        shutil.rmtree(os.path.join(d, sub), ignore_errors=True)
        os.makedirs(os.path.join(d, sub))
    tmp = os.path.join(d, "hls3-src")
    os.makedirs(tmp, exist_ok=True)

    def src(name, seconds, freq=440, gop=25):
        out = os.path.join(tmp, name)
        ffrun("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25", "-f", "lavfi", "-i", f"sine=frequency={freq}:sample_rate=44100",
              "-c:v", "libx264", "-preset", "veryfast", "-g", str(gop), "-keyint_min", str(gop), "-sc_threshold", "0",
              "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "64k", "-ar", "44100", "-t", str(seconds), out)
        return out
    s6, s10 = src("s6.mp4", 6, gop=50), src("s10.mp4", 10)
    p1, p2 = src("p1.mp4", 4, 440, 50), src("p2.mp4", 4, 660, 50)
    hls = ["-c", "copy", "-f", "hls", "-hls_playlist_type", "vod"]

    a = os.path.join(d, "aes")
    open(os.path.join(a, "key.bin"), "wb").write(bytes(range(16)))
    open(os.path.join(tmp, "aes.keyinfo"), "w").write(f"key.bin\n{os.path.join(a, 'key.bin')}\n")
    ffrun("-i", s10, *hls, "-hls_time", "1", "-hls_key_info_file", os.path.join(tmp, "aes.keyinfo"),
          "-hls_segment_filename", os.path.join(a, "s%03d.ts"), os.path.join(a, "index.m3u8"))
    # ffmpeg writes IV=0. Encrypt again with the media sequence number as IV.
    x = open(os.path.join(a, "index.m3u8")).read()
    assert "METHOD=AES-128" in x
    x = re.sub(r",IV=0x[0-9a-fA-F]+", "", x).replace("#EXT-X-MEDIA-SEQUENCE:0", "#EXT-X-MEDIA-SEQUENCE:5")
    open(os.path.join(a, "index.m3u8"), "w").write(x)
    for i, f in enumerate(sorted(f for f in os.listdir(a) if f.endswith(".ts"))):
        path = os.path.join(a, f)
        plain = subprocess.run(["openssl", "aes-128-cbc", "-d", "-K", bytes(range(16)).hex(), "-iv", "0" * 32, "-in", path],
                               capture_output=True, check=True).stdout
        assert plain[:1] == b"G"
        open(path, "wb").write(subprocess.run(["openssl", "aes-128-cbc", "-K", bytes(range(16)).hex(), "-iv", f"{5 + i:032x}"],
                                              input=plain, capture_output=True, check=True).stdout)
    # aesiv: explicit IV. The key is in a different directory.
    a2 = os.path.join(d, "aesiv")
    os.makedirs(os.path.join(a2, "keys"))
    open(os.path.join(a2, "keys", "k.key"), "wb").write(bytes.fromhex("00112233445566778899aabbccddeeff"))
    open(os.path.join(tmp, "aesiv.keyinfo"), "w").write(f"keys/k.key\n{os.path.join(a2, 'keys', 'k.key')}\n0123456789abcdef0123456789abcdef\n")
    ffrun("-i", s6, *hls, "-hls_time", "2", "-hls_key_info_file", os.path.join(tmp, "aesiv.keyinfo"),
          "-hls_segment_filename", os.path.join(a2, "s%03d.ts"), os.path.join(a2, "index.m3u8"))
    assert "IV=0x" in open(os.path.join(a2, "index.m3u8")).read()
    # sampleaes: the extension must mark it and not download it.
    x = open(os.path.join(a2, "index.m3u8")).read()
    x = re.sub(r"#EXT-X-KEY:[^\n]*", '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="../aesiv/keys/k.key",KEYFORMAT="identity"', x)
    open(os.path.join(d, "sampleaes", "index.m3u8"), "w").write(x.replace("\ns0", "\n../aesiv/s0"))
    ffrun("-i", s6, *hls, "-hls_time", "2", "-hls_flags", "single_file", "-hls_segment_filename", os.path.join(d, "brts", "all.ts"),
          os.path.join(d, "brts", "index.m3u8"))
    ffrun("-i", s6, *hls, "-hls_time", "2", "-hls_flags", "single_file", "-hls_segment_type", "fmp4",
          "-hls_segment_filename", os.path.join(d, "brfmp4", "all.mp4"), os.path.join(d, "brfmp4", "index.m3u8"))
    assert "BYTERANGE" in open(os.path.join(d, "brts", "index.m3u8")).read()
    assert re.search(r"#EXT-X-MAP:.*BYTERANGE", open(os.path.join(d, "brfmp4", "index.m3u8")).read())
    # disc: timestamps start again after EXT-X-DISCONTINUITY.
    dd = os.path.join(d, "disc")
    lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:2", "#EXT-X-PLAYLIST-TYPE:VOD"]
    for i, s_ in enumerate((p1, p2)):
        ffrun("-i", s_, *hls, "-hls_time", "2", "-hls_segment_filename", os.path.join(dd, f"p{i}_%03d.ts"), os.path.join(tmp, f"p{i}.m3u8"))
        body = [l for l in open(os.path.join(tmp, f"p{i}.m3u8")).read().splitlines() if l.startswith("#EXTINF") or (l and not l.startswith("#"))]
        if i:
            lines.append("#EXT-X-DISCONTINUITY")
        lines += body
    open(os.path.join(dd, "index.m3u8"), "w").write("\n".join(lines + ["#EXT-X-ENDLIST"]) + "\n")
    # subs: "en" has X-TIMESTAMP-MAP and one cue in two segments. "de" comes from ffmpeg.
    sd = os.path.join(d, "subs")
    ffrun("-i", s6, *hls, "-hls_time", "2", "-hls_segment_filename", os.path.join(sd, "v%03d.ts"), os.path.join(sd, "video.m3u8"))
    pts = float(json.loads(run(["ffprobe", "-v", "error", "-select_streams", "v", "-show_entries", "stream=start_time", "-of", "json",
                                os.path.join(sd, "v000.ts")]).stdout)["streams"][0]["start_time"])
    def ts(t):
        return f"00:00:{int(t):02d}.{round((t % 1) * 1000):03d}"
    vl = ["#EXTM3U", "#EXT-X-TARGETDURATION:2", "#EXT-X-MEDIA-SEQUENCE:0", "#EXT-X-PLAYLIST-TYPE:VOD"]
    for k in range(3):
        cues = [c for c in SUBS_CUES if c[0] < 2 * (k + 1) and c[1] > 2 * k]
        open(os.path.join(sd, f"en{k}.vtt"), "w").write(
            f"WEBVTT\nX-TIMESTAMP-MAP=MPEGTS:{round(pts * 90000)},LOCAL:00:00:00.000\n\n" +
            "\n\n".join(f"{ts(a_)} --> {ts(b_)}\n{t_}" for a_, b_, t_ in cues) + "\n")
        vl += ["#EXTINF:2.000,", f"en{k}.vtt"]
    open(os.path.join(sd, "en.m3u8"), "w").write("\n".join(vl + ["#EXT-X-ENDLIST"]) + "\n")
    open(os.path.join(sd, "de0.vtt"), "w").write("WEBVTT\n\n00:00.580 --> 00:01.580\nEins\n")
    open(os.path.join(sd, "de.m3u8"), "w").write("#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXT-X-PLAYLIST-TYPE:VOD\n#EXTINF:6.000,\nde0.vtt\n#EXT-X-ENDLIST\n")
    open(os.path.join(sd, "master.m3u8"), "w").write(
        '#EXTM3U\n#EXT-X-VERSION:3\n'
        '#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="English",LANGUAGE="en",DEFAULT=NO,AUTOSELECT=YES,URI="en.m3u8"\n'
        '#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="Deutsch",LANGUAGE="de",DEFAULT=NO,URI="de.m3u8"\n'
        '#EXT-X-STREAM-INF:BANDWIDTH=366224,RESOLUTION=320x180,FRAME-RATE=25.000,CODECS="avc1.64000c,mp4a.40.2",SUBTITLES="subs"\nvideo.m3u8\n')
    # live: the media server makes the playlist (see live_playlist).
    ffrun("-i", s10, *hls, "-hls_time", "1", "-hls_segment_filename", os.path.join(d, "live", "s%03d.ts"), os.path.join(tmp, "live.m3u8"))
    shutil.rmtree(tmp)
    open(os.path.join(d, HLS3_KEY), "w").write("ok")


live_state: dict = {"t0": None}


def live_playlist() -> str:
    """Add one segment per second after the clock starts. Show the last LIVE_WINDOW segments."""
    n = 2 if live_state["t0"] is None else min(LIVE_SEGMENTS, 2 + int(time.time() - live_state["t0"]))
    first = max(0, n - LIVE_WINDOW)
    lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:1", f"#EXT-X-MEDIA-SEQUENCE:{first}"]
    for i in range(first, n):
        lines += ["#EXTINF:1.000,", f"s{i:03d}.ts"]
    if n == LIVE_SEGMENTS:
        lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"


# Live with a DVR window: DVR_WINDOW of the LIVE_SEGMENTS2 segments are there at the start, then one more each second.
DVR_WINDOW, LIVE_SEGMENTS2 = 8, 10
dvr_state: dict = {"dvre": None, "dvrs": None}


def dvr_playlist(variant: str) -> str:
    t0 = dvr_state[variant]
    n = DVR_WINDOW if t0 is None else min(LIVE_SEGMENTS2, DVR_WINDOW + int(time.time() - t0))
    first = max(0, n - DVR_WINDOW)
    lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:1", f"#EXT-X-MEDIA-SEQUENCE:{first}"]
    for i in range(first, n):
        lines += ["#EXTINF:1.000,", f"s{i:03d}.ts"]
    if n == LIVE_SEGMENTS2:
        lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"


# Live HLS with a WebVTT subtitle rendition: LS_TOTAL segments of 1 s. LS_N0 are there at the start, then one more each second.
# The window shows the last LS_WINDOW. Video and subtitle playlists move together. The cues are on the stream clock (as ffmpeg and
# Apple tools write them): X-TIMESTAMP-MAP gives the MPEG-TS time of cue time 0. A cue crossing a segment boundary repeats.
LS_TOTAL, LS_N0, LS_WINDOW = 12, 5, 3
LS_CUES = [(0.5, 1.5, "Zero"), (1.8, 3.4, "One"), (3.6, 4.4, "Two"), (5.2, 5.8, "Three"), (6.5, 8.6, "Four"), (9.0, 9.6, "Five"), (10.2, 11.5, "Six")]
LS_KEY = ".done-livesubs1"
ls_state: dict = {"t0": None}


def make_livesubs_fixtures(d: str) -> None:
    """Segments of live HLS with subtitles (livesubs): video v%03d.ts with sound, WebVTT en%d.vtt. The server makes the playlists."""
    if os.path.exists(os.path.join(d, LS_KEY)):
        return
    sd = os.path.join(d, "livesubs")
    shutil.rmtree(sd, ignore_errors=True)
    os.makedirs(sd)
    src = os.path.join(sd, "src.mp4")
    ffrun("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100",
          "-c:v", "libx264", "-preset", "veryfast", "-g", "25", "-keyint_min", "25", "-sc_threshold", "0",
          "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "64k", "-ar", "44100", "-t", str(LS_TOTAL), src)
    ffrun("-i", src, "-c", "copy", "-f", "hls", "-hls_playlist_type", "vod", "-hls_time", "1",
          "-hls_segment_filename", os.path.join(sd, "v%03d.ts"), os.path.join(sd, "video.m3u8"))
    os.remove(src)
    os.remove(os.path.join(sd, "video.m3u8"))
    pts = float(json.loads(run(["ffprobe", "-v", "error", "-select_streams", "v", "-show_entries", "stream=start_time", "-of", "json",
                                os.path.join(sd, "v000.ts")]).stdout)["streams"][0]["start_time"])
    ts = lambda t: f"00:00:{int(t):02d}.{round((t % 1) * 1000):03d}"
    for k in range(LS_TOTAL):
        cues = [c for c in LS_CUES if c[0] < k + 1 and c[1] > k]
        open(os.path.join(sd, f"en{k}.vtt"), "w").write(
            f"WEBVTT\nX-TIMESTAMP-MAP=MPEGTS:{round(pts * 90000)},LOCAL:00:00:00.000\n\n" +
            "\n\n".join(f"{ts(a_)} --> {ts(b_)}\n{t_}" for a_, b_, t_ in cues) + "\n")
    open(os.path.join(sd, "master.m3u8"), "w").write(
        '#EXTM3U\n#EXT-X-VERSION:3\n'
        '#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="English",LANGUAGE="en",DEFAULT=NO,AUTOSELECT=YES,URI="en.m3u8"\n'
        '#EXT-X-STREAM-INF:BANDWIDTH=366224,RESOLUTION=320x180,FRAME-RATE=25.000,CODECS="avc1.64000c,mp4a.40.2",SUBTITLES="subs"\nvideo.m3u8\n')
    open(os.path.join(d, LS_KEY), "w").write("ok")


def livesubs_playlist(kind: str) -> str:
    """Media playlist `video` or `en` of livesubs for the time now."""
    t0 = ls_state["t0"]
    n = LS_N0 if t0 is None else min(LS_TOTAL, LS_N0 + int(time.time() - t0))
    first = max(0, n - LS_WINDOW)
    lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:1", f"#EXT-X-MEDIA-SEQUENCE:{first}"]
    for i in range(first, n):
        lines += ["#EXTINF:1.000,", f"v{i:03d}.ts" if kind == "video" else f"en{i}.vtt"]
    if n == LS_TOTAL:
        lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"


DASH2_KEY = ".done-dash5"
# Subtitle languages of dashsubs: AdaptationSet format, cue texts (times of SUBS_CUES).
DSUBS = {"en": ("vtt file", ["One", "Span", "Two", "Three"]), "de": ("vtt segments", ["Eins", "Spanne", "Zwei", "Drei"]),
         "fr": ("TTML file", ["Un", "Pont", "Deux", "Trois"]), "es": ("stpp segments", ["Uno", "Puente", "Dos", "Tres"]),
         "it": ("wvtt segments", ["Uno", "Ponte", "Due", "Tre"]), "pt": ("wvtt file", ["Um", "Ponte", "Dois", "Tres"])}
DSUBS_LANG = {"en": "eng", "de": "deu", "fr": "fra", "es": "spa", "it": "ita", "pt": "por"}
DLIVE_SEGMENTS, DLIVE_STOP_SEGMENTS = 6, 10


def mp4box(t: str, *parts: bytes) -> bytes:
    payload = b"".join(parts)
    return (8 + len(payload)).to_bytes(4, "big") + t.encode() + payload


def full_box(t: str, version: int, flags: int, *parts: bytes) -> bytes:
    return mp4box(t, bytes([version]) + flags.to_bytes(3, "big") + b"".join(parts))


def u32(*v: int) -> bytes:
    return b"".join(x.to_bytes(4, "big") for x in v)


def wvtt_init(timescale: int = 1000) -> bytes:
    """ftyp + moov of a WebVTT text track (ffmpeg cannot write wvtt in MP4)."""
    matrix = u32(0x10000, 0, 0, 0, 0x10000, 0, 0, 0, 0x40000000)
    mvhd = full_box("mvhd", 0, 0, u32(0, 0, 1000, 0, 0x10000), b"\x01\x00" + bytes(10), matrix, bytes(24), u32(2))
    tkhd = full_box("tkhd", 0, 3, u32(0, 0, 1, 0, 0), bytes(8), bytes(8), matrix, u32(0, 0))
    mdhd = full_box("mdhd", 0, 0, u32(0, 0, timescale, 0), b"\x55\xc4\x00\x00")
    hdlr = full_box("hdlr", 0, 0, u32(0), b"text", bytes(12), b"\0")
    dinf = mp4box("dinf", full_box("dref", 0, 0, u32(1), full_box("url ", 0, 1)))
    entry = mp4box("wvtt", bytes(6) + b"\x00\x01" + mp4box("vttC", b"WEBVTT"))
    stbl = mp4box("stbl", full_box("stsd", 0, 0, u32(1), entry), full_box("stts", 0, 0, u32(0)), full_box("stsc", 0, 0, u32(0)),
                  full_box("stsz", 0, 0, u32(0, 0)), full_box("stco", 0, 0, u32(0)))
    minf = mp4box("minf", full_box("nmhd", 0, 0), dinf, stbl)
    trak = mp4box("trak", tkhd, mp4box("mdia", mdhd, hdlr, minf))
    mvex = mp4box("mvex", full_box("trex", 0, 0, u32(1, 1, 0, 0, 0)))
    return mp4box("ftyp", b"iso6\0\0\0\0iso6") + mp4box("moov", mvhd + trak + mvex)


def wvtt_fragment(seq: int, start: int, cues: list[tuple[int, int, str, str]], end: int) -> bytes:
    """moof + mdat for the time span [start, end) in ms. `cues`: (start, end, text, iden) in ms, clipped to the span. Gaps are vtte samples."""
    samples: list[tuple[int, bytes]] = []
    t = start
    for a, b, text, iden in sorted(cues):
        if a > t:
            samples.append((a - t, mp4box("vtte", b"")))
        payload = (mp4box("iden", iden.encode()) if iden else b"") + mp4box("payl", text.encode())
        samples.append((b - a, mp4box("vttc", payload)))
        t = b
    if t < end:
        samples.append((end - t, mp4box("vtte", b"")))
    def moof(offset: int) -> bytes:
        trun = full_box("trun", 0, 0x301, u32(len(samples), offset), *(u32(d, len(s)) for d, s in samples))
        tfhd = full_box("tfhd", 0, 0x20000, u32(1))
        tfdt = full_box("tfdt", 1, 0, start.to_bytes(8, "big"))
        return mp4box("moof", full_box("mfhd", 0, 0, u32(seq)), mp4box("traf", tfhd, tfdt, trun))
    head = moof(0)
    return moof(len(head) + 8) + mp4box("mdat", b"".join(s for _, s in samples))


def make_dash2_fixtures(d: str) -> None:
    """DASH subtitles (dashsubs) and live DASH (dashlive) fixtures."""
    if os.path.exists(os.path.join(d, DASH2_KEY)):
        return
    for sub in ("dashsubs", "dashlive"):
        shutil.rmtree(os.path.join(d, sub), ignore_errors=True)
        os.makedirs(os.path.join(d, sub))
    tmp = os.path.join(d, "dash2-src")
    os.makedirs(tmp, exist_ok=True)

    def src(name, seconds, gop):
        out = os.path.join(tmp, name)
        ffrun("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100",
              "-c:v", "libx264", "-preset", "veryfast", "-g", str(gop), "-keyint_min", str(gop), "-sc_threshold", "0",
              "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "64k", "-ar", "44100", "-t", str(seconds), out)
        return out
    s10 = src("s10.mp4", 10, 25)
    dash = ["-c", "copy", "-f", "dash", "-adaptation_sets", "id=0,streams=v id=1,streams=a", "-use_template", "1"]

    # dashsubs: ffmpeg writes video and audio (10 x 1 s: chunked remux). The text AdaptationSets are added: one per format.
    sd = os.path.join(d, "dashsubs")
    ffrun("-i", s10, "-map", "0:v", "-map", "0:a", *dash, "-seg_duration", "1", "-use_timeline", "0", os.path.join(sd, "manifest.mpd"))

    def ts(t):
        return f"00:00:{int(t):02d}.{round((t % 1) * 1000):03d}"
    cues = {lang: [(a, b, txt) for (a, b, _), txt in zip(SUBS_CUES, texts)] for lang, (_, texts) in DSUBS.items()}
    open(os.path.join(sd, "subs_en.vtt"), "w").write("WEBVTT\n\n" + "\n\n".join(f"{ts(a)} --> {ts(b)}\n{t}" for a, b, t in cues["en"]) + "\n")
    for k in range(5):   # 2 s segments; "Spanne" is in two of them
        part = [c for c in cues["de"] if c[0] < 2 * (k + 1) and c[1] > 2 * k]
        open(os.path.join(sd, f"sub_de_{k + 1}.vtt"), "w").write("WEBVTT\n\n" + "\n\n".join(f"{ts(a)} --> {ts(b)}\n{t}" for a, b, t in part) + "\n")
    fr = cues["fr"]
    open(os.path.join(sd, "subs_fr.ttml"), "w").write(
        '<?xml version="1.0" encoding="utf-8"?>\n<tt xmlns="http://www.w3.org/ns/ttml" xmlns:ttp="http://www.w3.org/ns/ttml#parameter" '
        'ttp:tickRate="10000000" xml:lang="fr"><body><div>\n'
        f'<p begin="{ts(fr[0][0])}" end="{ts(fr[0][1])}">{fr[0][2]}</p>\n'
        f'<p begin="{round(fr[1][0] * 1e7)}t" end="{round(fr[1][1] * 1e7)}t">{fr[1][2]}</p>\n'
        f'<p begin="{fr[2][0]}s" dur="{fr[2][1] - fr[2][0]:.1f}s">{fr[2][2]}</p>\n'
        f'<p begin="{ts(fr[3][0])}" end="{ts(fr[3][1])}">{fr[3][2][:2]}<span>{fr[3][2][2:]}</span></p>\n</div></body></tt>\n')
    open(os.path.join(sd, "stpp_init.mp4"), "wb").write(mp4box("ftyp", b"iso6\0\0\0\0") + mp4box("moov", b""))
    for k in range(4):   # 3 s segments, TTML in mdat (media time)
        part = [c for c in cues["es"] if c[0] < 3 * (k + 1) and c[1] > 3 * k]
        doc = ('<?xml version="1.0" encoding="UTF-8"?><tt xmlns="http://www.w3.org/ns/ttml" xml:lang="es"><body><div>' +
               "".join(f'<p begin="{ts(a)}" end="{ts(b)}">{t}</p>' for a, b, t in part) + "</div></body></tt>")
        open(os.path.join(sd, f"stpp_{k + 1}.m4s"), "wb").write(mp4box("moof", b"\0" * 8) + mp4box("mdat", doc.encode()))
    # wvtt: 3 s segments with fragments in media time (cues that cross a boundary are split, as a packager does it). Init: timescale 1000.
    ms = lambda c: (round(c[0] * 1000), round(c[1] * 1000))
    it = [(*ms(c), txt, "") for c, txt in zip(SUBS_CUES, DSUBS["it"][1])]
    open(os.path.join(sd, "wvtt_init.mp4"), "wb").write(wvtt_init())
    for k in range(4):
        a, b = 3000 * k, 3000 * (k + 1)
        part = [(max(x, a), min(y, b), txt, "") for x, y, txt, _ in it if x < b and y > a]
        open(os.path.join(sd, f"wvtt_{k + 1}.m4s"), "wb").write(wvtt_fragment(k + 1, a, part, b))
    # pt: one MP4 file (moov and fragments), with identifiers, timescale 90000 (the track has its own timescale), two fragments.
    pt = [(*ms(c), txt, f"p{i}") for i, (c, txt) in enumerate(zip(SUBS_CUES, DSUBS["pt"][1]))]
    allf = wvtt_init(90000)
    for k in range(2):
        a, b = 3000 * k, 3000 * (k + 1)
        part = [(max(x, a), min(y, b), txt, iden) for x, y, txt, iden in pt if x < b and y > a]
        frag = wvtt_fragment(k + 1, a * 90, [(x * 90, y * 90, t, i) for x, y, t, i in part], b * 90)
        allf += frag
    open(os.path.join(sd, "wvtt_all.mp4"), "wb").write(allf)
    open(os.path.join(sd, "subs_sv.foo"), "w").write("not a subtitle format")
    text_sets = (
        '<AdaptationSet id="2" contentType="text" mimeType="text/vtt" lang="en"><Representation id="sub_en" bandwidth="256">'
        '<BaseURL>subs_en.vtt</BaseURL></Representation></AdaptationSet>\n'
        '<AdaptationSet id="3" contentType="text" mimeType="text/vtt" lang="de"><Representation id="sub_de" bandwidth="256">'
        '<SegmentTemplate timescale="1" duration="2" startNumber="1" media="sub_de_$Number$.vtt"/></Representation></AdaptationSet>\n'
        '<AdaptationSet id="4" contentType="text" mimeType="application/ttml+xml" lang="fr"><Representation id="sub_fr" bandwidth="256">'
        '<BaseURL>subs_fr.ttml</BaseURL></Representation></AdaptationSet>\n'
        '<AdaptationSet id="5" contentType="text" mimeType="application/mp4" codecs="stpp" lang="es"><Representation id="sub_es" bandwidth="256">'
        '<SegmentTemplate timescale="1000" duration="3000" startNumber="1" initialization="stpp_init.mp4" media="stpp_$Number$.m4s"/>'
        '</Representation></AdaptationSet>\n'
        '<AdaptationSet id="6" contentType="text" mimeType="application/mp4" codecs="wvtt" lang="it"><Representation id="sub_it" bandwidth="256">'
        '<SegmentTemplate timescale="1000" duration="3000" startNumber="1" initialization="wvtt_init.mp4" media="wvtt_$Number$.m4s"/></Representation></AdaptationSet>\n'
        '<AdaptationSet id="7" contentType="text" mimeType="application/mp4" codecs="wvtt" lang="pt"><Representation id="sub_pt" bandwidth="256">'
        '<BaseURL>wvtt_all.mp4</BaseURL></Representation></AdaptationSet>\n'
        '<AdaptationSet id="8" contentType="text" mimeType="application/x-foo" lang="sv"><Representation id="sub_sv" bandwidth="256">'
        '<BaseURL>subs_sv.foo</BaseURL></Representation></AdaptationSet>\n')
    x = open(os.path.join(sd, "manifest.mpd")).read()
    open(os.path.join(sd, "manifest.mpd"), "w").write(x.replace("</Period>", text_sets + "</Period>"))

    # dashlive: 1 s segments. The media server makes the MPD from the template (see dash_live_mpd).
    dl = os.path.join(d, "dashlive")
    ffrun("-i", s10, "-map", "0:v", "-map", "0:a", *dash, "-seg_duration", "1", "-use_timeline", "1", os.path.join(dl, "manifest.mpd"))
    x = open(os.path.join(dl, "manifest.mpd")).read()
    timeline = {}
    for rep, body in re.findall(r'<Representation id="(\d+)".*?<SegmentTimeline>(.*?)</SegmentTimeline>', x, re.S):
        segs, t = [], 0
        for s in re.finditer(r"<S\s([^>]*)/>", body):
            a = dict(re.findall(r'(\w+)="(-?\d+)"', s.group(1)))
            t = int(a.get("t", t))
            for _ in range(int(a.get("r", 0)) + 1):
                segs.append((t, int(a["d"])))
                t += int(a["d"])
        timeline[rep] = segs
    assert len(timeline) == 2 and all(len(v) >= DLIVE_STOP_SEGMENTS for v in timeline.values()), timeline
    json.dump(timeline, open(os.path.join(dl, "timeline.json"), "w"))
    os.rename(os.path.join(dl, "manifest.mpd"), os.path.join(dl, "template.xml"))
    shutil.rmtree(tmp)
    open(os.path.join(d, DASH2_KEY), "w").write("ok")


DLS_KEY = ".done-dashlivesubs1"


def make_dashlivesubs_fixtures(d: str) -> None:
    """Subtitle segments for the MPD dashlive/subs.mpd: dsub-N.vtt (WebVTT) and dsub_init.mp4 + dsub-N.m4s (wvtt) for the 1 s segment N."""
    if os.path.exists(os.path.join(d, DLS_KEY)):
        return
    dd = os.path.join(d, "dashlive")
    ts = lambda t: f"00:00:{int(t):02d}.{round((t % 1) * 1000):03d}"
    open(os.path.join(dd, "dsub_init.mp4"), "wb").write(wvtt_init())
    for k in range(DLIVE_STOP_SEGMENTS):
        cues = [c for c in LS_CUES if c[0] < k + 1 and c[1] > k]
        open(os.path.join(dd, f"dsub-{k + 1}.vtt"), "w").write(
            "WEBVTT\n\n" + "\n\n".join(f"{ts(a_)} --> {ts(b_)}\n{t_}" for a_, b_, t_ in cues) + "\n")
        part = [(round(max(a_, k) * 1000), round(min(b_, k + 1) * 1000), t_, "") for a_, b_, t_ in cues]
        open(os.path.join(dd, f"dsub-{k + 1}.m4s"), "wb").write(wvtt_fragment(k + 1, k * 1000, part, (k + 1) * 1000))
    open(os.path.join(d, DLS_KEY), "w").write("ok")


DASH3_KEY = ".done-dash3-1"
DASH3_DIRS = ("dashwebm", "dashwebmsb", "dashvp8", "dashav1", "cc", "ptv")


def make_dash3_fixtures(d: str) -> None:
    """WebM DASH: dashwebm (template + timeline, 1 s), dashwebmsb (SegmentBase, Cues index), dashvp8 (VP8 + Vorbis), dashav1.
    HLS: cc (CEA-608 in EXT-X-MEDIA, no subtitle file), ptv (a plain playlist for the PeerTube page)."""
    if os.path.exists(os.path.join(d, DASH3_KEY)):
        return
    for sub_ in DASH3_DIRS:
        shutil.rmtree(os.path.join(d, sub_), ignore_errors=True)
        os.makedirs(os.path.join(d, sub_))
    tmp = os.path.join(d, "dash3-src")
    os.makedirs(tmp, exist_ok=True)

    def src(name, seconds, size, video, audio):
        out = os.path.join(tmp, name)
        ffrun("-f", "lavfi", "-i", f"testsrc2=size={size}:rate=25", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
              *video, *audio, "-t", str(seconds), out)
        return out
    vp9 = ["-c:v", "libvpx-vp9", "-b:v", "200k", "-g", "25", "-keyint_min", "25", "-deadline", "realtime", "-cpu-used", "8", "-pix_fmt", "yuv420p"]
    vp8 = ["-c:v", "libvpx", "-b:v", "200k", "-g", "50", "-deadline", "realtime", "-cpu-used", "8", "-pix_fmt", "yuv420p"]
    av1 = ["-c:v", "libsvtav1", "-preset", "12", "-g", "50", "-pix_fmt", "yuv420p"]
    opus = ["-c:a", "libopus", "-b:a", "48k"]
    vorbis = ["-c:a", "libvorbis", "-b:a", "64k"]
    sets = ["-adaptation_sets", "id=0,streams=v id=1,streams=a"]
    w10 = src("w10.webm", 10, "320x180", vp9, opus)

    # dashwebm: 10 segments of 1 s (the chunked remux). A WebVTT file is added as a subtitle.
    wd = os.path.join(d, "dashwebm")
    ffrun("-i", w10, "-map", "0:v", "-map", "0:a", "-c", "copy", "-f", "dash", "-seg_duration", "1", "-use_template", "1", "-use_timeline", "1",
          *sets, os.path.join(wd, "manifest.mpd"))
    def ts(t):
        return f"00:00:{int(t):02d}.{round((t % 1) * 1000):03d}"
    open(os.path.join(wd, "subs_en.vtt"), "w").write("WEBVTT\n\n" + "\n\n".join(
        f"{ts(a)} --> {ts(b)}\n{t}" for (a, b, _), t in zip(SUBS_CUES, DSUBS["en"][1])) + "\n")
    x = open(os.path.join(wd, "manifest.mpd")).read()
    open(os.path.join(wd, "manifest.mpd"), "w").write(x.replace("</Period>",
         '<AdaptationSet id="2" contentType="text" mimeType="text/vtt" lang="en"><Representation id="sub_en" bandwidth="256">'
         '<BaseURL>subs_en.vtt</BaseURL></Representation></AdaptationSet>\n</Period>'))

    # dashwebmsb: one WebM file for each of video and audio, clusters of 1 s, Cues at the end (SegmentBase@indexRange).
    sb = os.path.join(d, "dashwebmsb")
    ffrun("-i", w10, "-map", "0:v", "-c:v", "copy", "-f", "webm", "-dash", "1", "-cluster_time_limit", "1000", os.path.join(sb, "video.webm"))
    ffrun("-i", w10, "-map", "0:a", "-c:a", "copy", "-f", "webm", "-dash", "1", "-cluster_time_limit", "1000", os.path.join(sb, "audio.webm"))
    ffrun("-f", "webm_dash_manifest", "-i", os.path.join(sb, "video.webm"), "-f", "webm_dash_manifest", "-i", os.path.join(sb, "audio.webm"),
          "-c", "copy", "-map", "0", "-map", "1", "-f", "webm_dash_manifest", "-adaptation_sets", "id=0,streams=0 id=1,streams=1", os.path.join(sb, "manifest.mpd"))

    # dashvp8: VP8 + Vorbis, 3 segments of 2 s. MP4 players mostly cannot play these, so the default container is MKV.
    v8 = src("v8.webm", 6, "320x180", vp8, vorbis)
    ffrun("-i", v8, "-map", "0:v", "-map", "0:a", "-c", "copy", "-f", "dash", "-seg_duration", "2", "-use_template", "1", "-use_timeline", "1",
          *sets, os.path.join(d, "dashvp8", "manifest.mpd"))

    # dashav1: AV1 + Opus, 2 segments of 2 s.
    a1 = src("a1.webm", 4, "160x90", av1, opus)
    ffrun("-i", a1, "-map", "0:v", "-map", "0:a", "-c", "copy", "-f", "dash", "-seg_duration", "2", "-use_template", "1", "-use_timeline", "1",
          *sets, os.path.join(d, "dashav1", "manifest.mpd"))

    # cc: a master with CEA-608 closed captions (EXT-X-MEDIA TYPE=CLOSED-CAPTIONS). The captions are in the video, not in a file.
    # ptv: a plain playlist (the PeerTube page test). Both reuse the video-only segments of akamai.
    ak = os.path.join(d, "akamai")
    for sub_ in ("cc", "ptv"):
        for f in sorted(os.listdir(ak)):
            if f.startswith("v_") and f.endswith(".ts"):
                shutil.copy(os.path.join(ak, f), os.path.join(d, sub_, f))
    shutil.copy(os.path.join(ak, "video.m3u8"), os.path.join(d, "cc", "video.m3u8"))
    shutil.copy(os.path.join(ak, "video.m3u8"), os.path.join(d, "ptv", "index.m3u8"))
    open(os.path.join(d, "cc", "master.m3u8"), "w").write(
        '#EXTM3U\n#EXT-X-MEDIA:TYPE=CLOSED-CAPTIONS,GROUP-ID="cc",NAME="English",LANGUAGE="en",DEFAULT=YES,INSTREAM-ID="CC1"\n'
        '#EXT-X-MEDIA:TYPE=CLOSED-CAPTIONS,GROUP-ID="cc",NAME="Espanol",LANGUAGE="es",INSTREAM-ID="CC3"\n'
        '#EXT-X-STREAM-INF:BANDWIDTH=400000,RESOLUTION=320x180,CODECS="avc1.64000d",CLOSED-CAPTIONS="cc"\nvideo.m3u8\n')
    shutil.rmtree(tmp)
    open(os.path.join(d, DASH3_KEY), "w").write("ok")


# PeerTube test page: /w/<id> (meta og:platform), the captions API of its origin and the caption files.
PT_CAPTIONS = {"en": ("English", DSUBS["en"][1]), "fr": ("Fran\u00e7ais", DSUBS["fr"][1])}


def pt_vtt(lang: str) -> str:
    ts = lambda t: f"00:00:{int(t):02d}.{round((t % 1) * 1000):03d}"
    return "WEBVTT\n\n" + "\n\n".join(f"{ts(a)} --> {ts(b)}\n{t}" for (a, b, _), t in zip(SUBS_CUES, PT_CAPTIONS[lang][1])) + "\n"


# Clock start of each live MPD variant (None: not started, two segments are available).
dlive_state: dict = {"live": None, "num": None, "stop": None, "dvre": None, "dvrs": None, "subs": None}


def dash_live_mpd(variant: str) -> str:
    """Live MPD from the dashlive template. One segment more each second after the clock starts.
    live: SegmentTimeline with $Number$, sliding window of 3, static after DLIVE_SEGMENTS.
    num: SegmentTemplate@duration from availabilityStartTime (no timeline), static after DLIVE_SEGMENTS.
    stop: as live, but never static (the test stops it)."""
    d = os.path.join(args.fixtures, "dashlive")
    timeline = json.load(open(os.path.join(d, "timeline.json")))
    x = open(os.path.join(d, "template.xml")).read()
    t0 = dlive_state[variant]
    dvr = variant.startswith("dvr")   # dvre, dvrs: a window of DVR_WINDOW segments at the start, static after DLIVE_STOP_SEGMENTS
    total = DLIVE_STOP_SEGMENTS if variant in ("stop", "subs") or dvr else DLIVE_SEGMENTS
    n0, window = (DVR_WINDOW, DVR_WINDOW) if dvr else (5, 3) if variant == "subs" else (2, 3)
    n = n0 if t0 is None else min(total, n0 + int(time.time() - t0))
    static = variant != "stop" and n == total
    iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + f".{int((t % 1) * 1000):03d}Z"
    ast = (t0 if t0 is not None else time.time()) - 2.5
    if static:
        root = f'type="static" mediaPresentationDuration="PT{total}.0S"'
    else:
        root = (f'type="dynamic" availabilityStartTime="{iso(ast)}" publishTime="{iso(time.time())}" '
                f'minimumUpdatePeriod="PT1S" timeShiftBufferDepth="PT{window}S"')
    x = re.sub(r'type="static"\s+mediaPresentationDuration="[^"]*"', root, x)

    def template(m):
        rep, ts_ = m.group(1), int(re.search(r'timescale="(\d+)"', m.group(2)).group(1))
        names = 'initialization="init-stream$RepresentationID$.m4s" media="chunk-stream$RepresentationID$-$Number%05d$.m4s"'
        if variant == "num":
            return f'{m.group(0)[:m.start(2) - m.start(0)]}<SegmentTemplate timescale="{ts_}" duration="{ts_}" {names} startNumber="1"/>'
        first = max(0, n - window)
        ss = "".join(f'<S t="{t}" d="{dd}"/>' for t, dd in timeline[rep][first:n])
        return (f'{m.group(0)[:m.start(2) - m.start(0)]}<SegmentTemplate timescale="{ts_}" {names} startNumber="{first + 1}">'
                f"<SegmentTimeline>{ss}</SegmentTimeline></SegmentTemplate>")
    x = re.sub(r'<Representation id="(\d+)".*?(<SegmentTemplate.*?</SegmentTemplate>)', template, x, flags=re.S)
    if variant == "subs":
        # Two text sets on the timeline of the video: WebVTT segments (en) and wvtt segments (it). Cue times count from the Period start.
        first = max(0, n - window)
        tl = "<SegmentTimeline>" + "".join(f'<S t="{i * 1000}" d="1000"/>' for i in range(first, n)) + "</SegmentTimeline>"
        sets = (f'<AdaptationSet id="2" contentType="text" mimeType="text/vtt" lang="en"><Representation id="9" bandwidth="256">'
                f'<SegmentTemplate timescale="1000" media="dsub-$Number$.vtt" startNumber="{first + 1}">{tl}</SegmentTemplate></Representation></AdaptationSet>'
                f'<AdaptationSet id="3" contentType="text" mimeType="application/mp4" codecs="wvtt" lang="it"><Representation id="10" bandwidth="256">'
                f'<SegmentTemplate timescale="1000" initialization="dsub_init.mp4" media="dsub-$Number$.m4s" startNumber="{first + 1}">{tl}</SegmentTemplate>'
                f'</Representation></AdaptationSet>')
        x = x.replace("</Period>", sets + "</Period>")
    return x


DET_KEY = ".done-det1"
SITES_KEY = ".done-sites1"
SITES_LIST = 35   # links on the list page: more than the default link limit (30)


def make_sites_fixtures(d: str) -> None:
    """Site rules, grouping and language: derivative files, a redirecting mirror, the list page files, two-language masters."""
    if os.path.exists(os.path.join(d, SITES_KEY)):
        return
    for sub in ("vod", "files"):
        shutil.rmtree(os.path.join(d, sub), ignore_errors=True)
    plain, lo = os.path.join(d, "plain.mp4"), os.path.join(d, "src_lo.mp4")
    for rel, src in (("vod/alpha/720p.mp4", plain), ("vod/alpha/360p.mp4", lo), ("vod/beta/480p.mp4", plain),
                     ("files/one.mp4", plain), ("files/two.mp4", lo), ("det/g1.mp4", plain), ("det/g2.mp4", lo),
                     *((f"vod/l{i:02d}/v.mp4", lo) for i in range(SITES_LIST))):
        os.makedirs(os.path.dirname(os.path.join(d, rel)), exist_ok=True)
        shutil.copy(src, os.path.join(d, rel))
    # HLS master with two audio languages, German first (DEFAULT=YES).
    st = os.path.join(d, "std")
    shutil.copy(os.path.join(st, "en.m3u8"), os.path.join(st, "en2.m3u8"))
    open(os.path.join(st, "lang.m3u8"), "w").write(
        '#EXTM3U\n#EXT-X-VERSION:7\n'
        '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="Deutsch",LANGUAGE="de",DEFAULT=YES,URI="en.m3u8"\n'
        '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="English",LANGUAGE="en",DEFAULT=NO,URI="en2.m3u8"\n'
        '#EXT-X-STREAM-INF:BANDWIDTH=263628,RESOLUTION=320x180,CODECS="avc1.64000c,mp4a.40.2",AUDIO="aud"\nhi.m3u8\n')
    # DASH with two audio AdaptationSets (de first, en second) on the same audio segments.
    x = open(os.path.join(d, "dashnum", "manifest.mpd")).read()
    aset = re.search(r'\s*<AdaptationSet id="1" contentType="audio".*?</AdaptationSet>', x, re.S).group(0)
    de = aset.replace('lang="und"', 'lang="de"')
    en = (aset.replace('id="1"', 'id="2"', 1).replace('lang="und"', 'lang="en"').replace('Representation id="2"', 'Representation id="3"')
          .replace("$RepresentationID$", "2"))
    open(os.path.join(d, "dashnum", "lang.mpd"), "w").write(x.replace(aset, de + en))
    open(os.path.join(d, SITES_KEY), "w").write("ok")


# Pages under /sites/ use the test site rule (src/sites.ts, test builds only). %M% is the media origin.
SITE_PAGES = {
    "rule": '<title>Rule page</title><h1 class="video-title">Rule Video | Test Site</h1>'
            '<a href="%M%vod/alpha/720p.mp4">720p</a> <a href="%M%vod/alpha/360p.mp4">360p</a> <a href="%M%vod/beta/480p.mp4">beta</a>'
            ' <a href="%M%media/stream/7">stream</a> <a href="%M%ads/promo.mp4">ad</a><script>document.title += " [done]"</script>',
    # one.mp4: a link and a video that both redirect. two.mp4: a redirecting link and a direct request of the file.
    "redir": '<title>Redirect page</title><a href="%M%r/one.mp4">one</a><video src="%M%r/one.mp4" preload="auto" muted></video>'
             '<a href="%M%r/two.mp4">two</a><script>fetch("%M%files/two.mp4").then(r => r.arrayBuffer())'
             '.then(() => setTimeout(() => document.title += " [done]", 500))</script>',
    "list": '<title>List page</title><h1 class="video-title">All talks | Test Site</h1>'
            + "".join(f'<p><a href="%M%vod/l{i:02d}/v.mp4">talk {i}</a></p>' for i in range(SITES_LIST))
            + '<script>document.title += " [done]"</script>',
}
# Any host: the rule comes from the generator meta tag.
DET_META = ('<meta name="generator" content="TestTube"><meta property="og:title" content="Meta Video - TestTube"><title>meta</title>'
            '<video src="%M%det/a.mp4" preload="none"></video><script>document.title += " [done]"</script>')


# List pages (--only-listing): a channel page that links to video pages. %M% is the media origin, %P% the number of the media port.
# The page of "needs scripts" builds the media URL in a script from pieces, as real players do. A text search finds nothing.
LISTING_PAGES = {
    "index": '<title>Channel</title><h1>Channel</h1><script>document.cookie = "sid=listing1; path=/"</script>'
             '<nav><a href="/listing/about.html"><img alt="logo" src="data:image/gif;base64,R0lGODlhAQABAAAAACw="></a></nav>'
             '<a href="/listing/v/mp4.html"><img alt="Movie MP4" src="data:image/gif;base64,R0lGODlhAQABAAAAACw="></a>'
             '<a href="/listing/watch/hls.html">HLS clip</a> <a href="/listing/watch/none.html">Needs scripts</a>'
             '<a href="/listing/watch/broken.html">Broken page</a> <a href="/listing/watch/hls.html#again">HLS clip again</a>'
             '<a href="/listing/about.html">About us</a> <a href="https://other.example/watch/1">Elsewhere</a>'
             '<a href="/listing/index.html#top">this page</a>',
    "withvideo": '<title>Video page</title><video src="%M%files/one.mp4" preload="auto" muted></video><a href="/listing/watch/hls.html">Related</a>',
    "rule": '<title>Rule list</title><ul>' + "".join(f'<li class="card"><a class="t" href="/listing/clip/{i}" data-name="Clip number {i}">x</a></li>' for i in (1, 2, 3, 4, 5, 6, 7, 99))
            + '</ul><a href="/listing/watch/other.html">not in the selector</a>',
    "v/mp4": '<title>MP4 Page | Site</title><meta property="og:title" content="Fun MP4"><video controls src="%M%files/one.mp4"></video>',
    "watch/hls": '<title>HLS Page</title><meta property="og:video" content="%M%std/master.m3u8"><meta property="og:title" content="Fun HLS">',
    "watch/none": '<title>Needs JS</title><div id="app"></div><script>var u = ["http://127.0.0.1:", "%P%", "/files/one.mp4"].join("");'
                  'document.getElementById("app").innerHTML = "<video src=" + u + "></video>";</script>',
    "watch/other": '<title>Other</title><video src="%M%files/two.mp4"></video>',
}
# A second list page for the background tab: two pages that build their video in script (after 600 ms, from pieces, so that the
# text of the page has no media URL), a page with a playlist in its text, and a page without any media.
LISTING_PAGES["index2"] = ('<title>Channel two</title><a href="/listing/watch/script.html">Script clip</a> <a href="/listing/watch/script2.html">Script clip two</a>'
                           ' <a href="/listing/watch/hls.html">HLS clip</a> <a href="/listing/watch/empty.html">Empty page</a>')
for _n, _f in (("script", "two"), ("script2", "one")):
    LISTING_PAGES["watch/" + _n] = ('<title>Script Page ' + _f + ' | Site</title><script>setTimeout(() => { const v = document.createElement("video");'
                                    ' v.src = ["http://127.0.0.1:", "%P%", "/files/' + _f + '.mp4"].join(""); v.preload = "auto"; v.muted = true; document.body.appendChild(v); }, 600)</script>')
LISTING_PAGES["watch/empty"] = '<title>Empty</title><p>No video here.</p>'
LISTING_PAGES["clip"] = '<title>Clip</title><script>var cfg = {"file":"%M%files/one.mp4","quality":"hd"};</script>'
# Requests for the video pages: path, Cookie and Referer. Two at a time at most is the rule of the extension.
listing_log = {"fetched": [], "active": 0, "max": 0, "lock": threading.Lock()}

OUT_KEY = ".done-out1"


def make_output_fixtures(d: str) -> None:
    """Fixtures for the output formats: mp3hls (video .ts layer + ID3-tagged MP3 audio layer), vp9opus (VP9 + Opus in fMP4)."""
    if os.path.exists(os.path.join(d, OUT_KEY)):
        return
    for sub in ("mp3hls", "vp9opus"):
        shutil.rmtree(os.path.join(d, sub), ignore_errors=True)
        os.makedirs(os.path.join(d, sub))
    m = os.path.join(d, "mp3hls")
    src = os.path.join(d, "src_hi.mp4")
    ffrun("-i", src, "-an", "-c:v", "copy", "-f", "segment", "-segment_time", "2", "-segment_format", "mpegts",
          "-segment_list", os.path.join(m, "video.m3u8"), "-segment_list_type", "m3u8", os.path.join(m, "v_%03d.ts"))
    ffrun("-i", src, "-vn", "-c:a", "libmp3lame", "-b:a", "96k", "-f", "segment", "-segment_time", "2", "-segment_format", "mp3",
          "-segment_format_options", "write_xing=0:id3v2_version=0",
          "-segment_list", os.path.join(m, "audio.m3u8"), "-segment_list_type", "m3u8", os.path.join(m, "a_%03d.mp3"))
    priv = b"PRIV" + (53).to_bytes(4, "big") + b"\0\0" + b"com.apple.streaming.transportStreamTimestamp\0" + (0).to_bytes(8, "big")
    tag = b"ID3\x04\0\0" + bytes([0, 0, (len(priv) >> 7) & 0x7f, len(priv) & 0x7f]) + priv
    for f in sorted(os.listdir(m)):
        if f.endswith(".mp3"):
            data = open(os.path.join(m, f), "rb").read()
            open(os.path.join(m, f), "wb").write(tag + data)
    open(os.path.join(m, "master.m3u8"), "w").write(
        '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=400000,RESOLUTION=320x180,CODECS="avc1.64000d"\nvideo.m3u8\n'
        '#EXT-X-STREAM-INF:BANDWIDTH=96000,CODECS="mp4a.40.34"\naudio.m3u8\n')
    v = os.path.join(d, "vp9opus")
    ffrun("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
          "-c:v", "libvpx-vp9", "-deadline", "realtime", "-cpu-used", "8", "-b:v", "300k", "-g", "50", "-keyint_min", "50",
          "-pix_fmt", "yuv420p", "-c:a", "libopus", "-b:a", "64k", "-t", "6", "-f", "hls", "-hls_time", "2", "-hls_playlist_type", "vod",
          "-hls_segment_type", "fmp4", "-hls_fmp4_init_filename", "init.mp4",
          "-hls_segment_filename", os.path.join(v, "s%03d.m4s"), os.path.join(v, "index.m3u8"))
    open(os.path.join(d, OUT_KEY), "w").write("ok")


def make_det_fixtures(d: str) -> None:
    """Media for the page-side detection pages: copies of plain.mp4, an mp3, two tiny 'tracking' mp4s."""
    det = os.path.join(d, "det")
    if os.path.exists(os.path.join(d, DET_KEY)):
        return
    shutil.rmtree(det, ignore_errors=True)
    os.makedirs(det)
    for n in ("a", "b", "c", "d", "frag", "f"):
        shutil.copy(os.path.join(d, "plain.mp4"), os.path.join(det, n + ".mp4"))
    ffrun("-f", "lavfi", "-i", "sine=frequency=330:sample_rate=44100", "-t", "20", "-c:a", "libmp3lame", "-b:a", "128k", os.path.join(det, "e.mp3"))
    ffrun("-f", "lavfi", "-i", "color=c=black:size=16x16:rate=1", "-frames:v", "1", "-c:v", "libx264", "-pix_fmt", "yuv420p", os.path.join(det, "pixel.mp4"))
    shutil.copy(os.path.join(det, "pixel.mp4"), os.path.join(det, "pixel2.mp4"))
    open(os.path.join(d, DET_KEY), "w").write("ok")


def make_thumb_fixtures(d: str) -> None:
    """Media for the thumbnail pages (MSE players, placeholder pictures). Added to the det folder, which other fixtures share."""
    det = os.path.join(d, "det")
    key = os.path.join(d, ".done-thumb1")
    if os.path.exists(key):
        return
    os.makedirs(det, exist_ok=True)
    # MSE players: fragmented MP4 (init + fragments) that the page appends to a SourceBuffer. msecolor shows colours at once.
    # mseblack starts with 2.5 s of black, as a video with a fade-in or a black leader does.
    frag = ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-profile:v", "baseline", "-level", "3.0", "-g", "25", "-movflags", "frag_keyframe+empty_moov+default_base_moof"]
    ffrun("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25", "-t", "6", *frag, os.path.join(det, "msecolor.mp4"))
    ffrun("-f", "lavfi", "-i", "color=c=black:size=320x180:rate=25:d=2.5", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:d=4",
          "-filter_complex", "[0:v][1:v]concat=n=2:v=1[o]", "-map", "[o]", *frag, os.path.join(det, "mseblack.mp4"))
    # Placeholders that a page shows before the real picture: a 1x1 transparent PNG and an empty file.
    open(os.path.join(det, "blank.png"), "wb").write(base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="))
    open(os.path.join(det, "empty.jpg"), "wb").close()
    open(key, "w").write("ok")


# Page-side detection pages. %M% is the media origin. ' [done]' in the title shows that the script ran.
DET_PAGES: dict = {
    # preload=none sends no request. og:title gives the file name.
    "plain": '<meta property="og:title" content="OG Plain Title"><title>det plain - Some Site</title>'
             '<video src="%M%det/a.mp4" preload="none"></video><script>document.title += " [done]"</script>',
    # Network and DOM both report it. The list must show it once.
    "source": '<title>det source</title><video controls preload="auto"><source src="%M%det/b.mp4" type="video/mp4"></video>'
              '<script>document.title += " [done]"</script>',
    "dynamic": '<title>det dynamic</title><script>setTimeout(() => { const v = document.createElement("video"); v.preload = "none"; '
               'v.src = "%M%det/c.mp4"; document.body.appendChild(v); document.title += " [done]"; }, 800)</script>',
    "iframe": '<title>det iframe</title><iframe src="/detframe.html"></iframe><script>document.title += " [done]"</script>',
    # A detached <audio> is visible on the network only.
    "audio": '<title>det audio</title><a href="%M%det/e.mp3">episode</a><script>const a = document.createElement("audio"); a.preload = "auto"; '
             'a.src = "%M%det/e.mp3"; a.load(); a.addEventListener("loadedmetadata", () => document.title += " [done]");'
             'a.addEventListener("error", () => document.title += " [error audio]");</script>',
    # MediaSource player: only the playlist must be listed.
    "mse": '<title>det mse</title><video id=v></video><script>(async () => { try { const ms = new MediaSource(); v.src = URL.createObjectURL(ms);'
           ' await new Promise(r => setTimeout(r, 300));'
           ' const m = await (await fetch("%M%std/master.m3u8")).text(); for (const l of m.split("\\n")) if (l && !l.startsWith("#")) await (await fetch(new URL(l, "%M%std/master.m3u8"))).text();'
           ' await (await fetch("%M%det/frag.mp4")).arrayBuffer(); document.title += " [done]"; } catch (e) { document.title += " [error " + e + "]"; } })()</script>',
    # Tracking pixels must not be listed.
    "tracking": '<title>det tracking</title><video src="%M%det/pixel.mp4" autoplay muted playsinline></video><script>'
                'fetch("%M%det/pixel2.mp4").then(r => r.arrayBuffer()).then(() => setTimeout(() => document.title += " [done]", 500))</script>',
    # MediaKeys on the page mark the playlist as DRM.
    "drm": '<title>det drm</title><video id=v></video><script>(async () => { try {'
           ' const acc = await navigator.requestMediaKeySystemAccess("org.w3.clearkey", [{initDataTypes: ["cenc"], videoCapabilities: [{contentType: \'video/mp4; codecs="avc1.42E01E"\'}]}]);'
           ' await v.setMediaKeys(await acc.createMediaKeys());'
           ' await (await fetch("%M%disc/index.m3u8")).text(); document.title += " [done]"; } catch (e) { document.title += " [error " + e + "]"; } })()</script>',
    # The link scan must list media links only.
    "links": '<title>det links</title><a href="%M%det/f.mp4">video</a> <a href="%M%det/e.mp3">episode</a> <a href="/det.html?k=plain">a page</a>'
             # A wiki page about a file has the file name in its URL. It is HTML, not media.
             ' <a href="/wiki/File:Clip.webm">file page</a>'
             '<script>document.title += " [done]"</script>',
    # go() changes the URL with pushState. There is no new document.
    "spa": '<title>det spa</title><video id=v src="%M%det/a.mp4" preload="none"></video><script>window.go = () => {'
           ' history.pushState({}, "", "/det.html?k=spa&page=2"); document.title = "det spa page 2"; v.remove();'
           ' const w = document.createElement("video"); w.preload = "none"; w.src = "%M%det/c.mp4"; document.body.appendChild(w); };'
           ' document.title += " [done]"</script>',
}
# The player fetches its playlist, then changes the query with replaceState. This is not a new page.
DET_PAGES["replace"] = ('<title>det replace</title><script>fetch("%M%disc/index.m3u8").then(r => r.text()).then(() => setTimeout(() => {'
                        ' history.replaceState({}, "", "/det.html?k=replace&player=1"); document.title += " [done]"; }, 300))</script>')
# A player keeps playing its video, but changes the query 3 s later (after the grace time). This is not a new page.
DET_PAGES["replace2"] = ('<title>det replace2</title><video id=v src="%M%det/b.mp4" preload="auto" muted></video><script>'
                         'fetch("%M%disc/index.m3u8").then(r => r.text()).then(() => setTimeout(() => {'
                         ' history.replaceState({}, "", "/det.html?k=replace2&t=42"); setTimeout(() => document.title += " [done]", 300); }, 3000))</script>')
# The same element gets a new source and the URL changes: a new video.
DET_PAGES["spa2"] = ('<title>det spa2</title><video id=v src="%M%det/a.mp4" preload="auto" muted></video><script>window.go = () => {'
                     ' history.pushState({}, "", "/det.html?k=spa2&page=2"); v.src = "%M%det/c.mp4"; }; document.title += " [done]"</script>')
# The <source> list of one element: two qualities of one item.
DET_PAGES["group"] = ('<title>det group</title><video preload="none"><source src="%M%det/g1.mp4" title="HD" type="video/mp4">'
                      '<source src="%M%det/g2.mp4" title="SD" type="video/mp4"></video><script>document.title += " [done]"</script>')
DET_PAGES["meta"] = DET_META
# Thumbnails: a same-origin poster (from the HTTP cache) and a cross-origin poster (skipped, no new request).
DET_PAGES["poster"] = ('<title>det poster</title><video poster="/det/poster.jpg" src="%M%det/a.mp4" preload="none"></video>'
                       '<video poster="%M%det/poster2.jpg" src="%M%det/b.mp4" preload="none"></video><script>document.title += " [done]"</script>')
# A playing same-origin video gives a frame. A cross-origin one taints the canvas: no thumbnail.
DET_PAGES["frame"] = ('<title>det frame</title><video src="/det/a.mp4" autoplay muted loop playsinline></video>'
                      '<video src="%M%det/c.mp4" autoplay muted loop playsinline></video><script>document.title += " [done]"</script>')
# MSE players, no src URL: the thumbnail is a frame of the blob video, and the item is the HLS playlist that the page also loads.
def _mse_page(name: str, extra: str = "") -> str:
    return ('<title>det ' + name + '</title>' + extra + '<video id=v muted playsinline></video><script>(async () => { try { const ms = new MediaSource();'
            ' v.src = URL.createObjectURL(ms); await new Promise(r => ms.addEventListener("sourceopen", r, {once: true}));'
            ' const sb = ms.addSourceBuffer(\'video/mp4; codecs="avc1.42E01E"\'); sb.appendBuffer(await (await fetch("/det/' + name + '.mp4")).arrayBuffer());'
            ' await new Promise(r => sb.addEventListener("updateend", r, {once: true})); ms.endOfStream();'
            ' await (await fetch("%M%std/master.m3u8")).text(); v.play(); document.title += " [done]"; } catch (e) { document.title += " [error " + e + "]"; } })()</script>')


DET_PAGES["radio1"] = ('<title>det radio1</title>' + "".join(f'<audio src="%M%radio/{n}" preload="none"></audio>' for n in (
    "icy-mp3", "head405-mp3", "retry-mp3", "stall-mp3", "limit-mp3", "fast-mp3", "finite.mp3", "chunked.mp3"))
    + '<script>document.title += " [done]"</script>')
# A script reads the headers of two streams and closes them (as a player does when it only probes).
DET_PAGES["radio2"] = ('<title>det radio2</title><script>const go = async u => { const c = new AbortController(); await fetch(u, {signal: c.signal}); c.abort(); };'
                       'Promise.all([go("%M%radio/plain-aac"), go("%M%radio/ogg-vorbis")]).catch(() => {}).then(() => document.title += " [done]")</script>')
DET_PAGES["msecolor"] = _mse_page("msecolor")
DET_PAGES["mseblack"] = _mse_page("mseblack")
# Placeholder pictures: poster and og:image are a transparent 1x1 PNG or an empty file. A JPEG of that is black.
DET_PAGES["blankposter"] = ('<title>det blankposter</title><meta property="og:image" content="/det/blank.png">'
                            '<video poster="/det/blank.png" src="%M%det/a.mp4" preload="none"></video>'
                            '<video poster="/det/empty.jpg" src="%M%det/b.mp4" preload="none"></video><script>document.title += " [done]"</script>')
# A video site that is a single-page app (YouTube): the tab title is only the site name when the player asks for its manifest,
# and the real title comes later. window.__done is the end marker (the title must stay clean).
_YT = '<meta property="og:site_name" content="YouTube">'
_YT_FETCH = 'fetch("%M%std/master.m3u8").then(r => r.text())'
DET_PAGES["yt1"] = '<title>YouTube</title>' + _YT + '<meta property="og:title" content="YouTube"><script>' + _YT_FETCH + '.then(() => setTimeout(() => {' \
                   ' document.title = "(3) Real Late Title - YouTube"; window.__done = true; }, 1500))</script>'
# The URL and the tab title change, but og:title keeps the title of the first video (stale) for a while.
DET_PAGES["yt2"] = '<title>First Video - YouTube</title>' + _YT + '<meta property="og:title" content="First Video"><script>' + _YT_FETCH + '.then(() => setTimeout(() => {' \
                   ' history.pushState({}, "", "/det.html?k=yt2&v=2"); document.title = "Second Video - YouTube";' \
                   ' fetch("%M%disc/index.m3u8").then(r => r.text()).then(() => { window.__done = true; }); }, 3000))</script>'
DET_PAGES["yt3"] = '<title>YouTube</title>' + _YT + '<script>' + _YT_FETCH + '.then(() => { window.__listed = true; setTimeout(() => {' \
                   ' document.title = "Late Title - YouTube"; window.__done = true; }, 5000); })</script>'
DET_PAGES["yt4"] = '<title>YouTube</title>' + _YT + '<meta property="og:title" content="YouTube"><script>' + _YT_FETCH + '.then(() => { window.__done = true; })</script>'
# An EME page whose playlist cannot be loaded (404 segments): a download that fails on such a page says that the page uses DRM.
DET_PAGES["drmfail"] = DET_PAGES["drm"].replace('%M%disc/index.m3u8', '%M%flaky/disc/index.m3u8')
DET_FRAME = '<title>frame</title><video src="%M%det/d.mp4" preload="none"></video>'
# Pages of the store screenshots (--only-shots): only a title. The items are added with the control API.
SHOT_TITLES = {"lake": "Mountain lake timelapse", "tram": "City tram ride", "piano": "Piano concert in the park", "market": "Street market walk",
               "birds": "Forest birds at dawn", "harbour": "Harbour at sunrise"}
for _k, _t in SHOT_TITLES.items():
    DET_PAGES["shot-" + _k] = f'<meta property="og:title" content="{_t}"><title>{_t} - Example Videos</title><h1>{_t}</h1>'

TYPES = {".mpd": "application/dash+xml", ".m3u8": "application/x-mpegURL", ".ts": "video/MP2T", ".aac": "audio/aac", ".m4s": "video/iso.segment",
         ".mp4": "video/mp4", ".mp3": "audio/mpeg", ".vtt": "text/vtt", ".html": "text/html; charset=utf-8", ".jpg": "image/jpeg", ".png": "image/png"}

PAGE = """<!doctype html><meta charset=utf-8><title>%TITLE%</title><body>player simulation
<script>
// what a player does: master, variants and renditions, init segments, the first two segments of each
const base = %MEDIA%, entry = %ENTRY%;
const text = async u => { const r = await fetch(u); if (!r.ok) throw new Error(u + ' ' + r.status); return r; };
async function play(u) {
  const body = await (await text(u)).text();
  const uris = [...body.matchAll(/URI="([^"]+)"/g)].map(m => m[1])
      .concat(body.split('\\n').filter(l => l && !l.startsWith('#')));
  const rel = x => new URL(x, u).href;
  if (/STREAM-INF|TYPE=AUDIO/.test(body)) { for (const x of uris) await play(rel(x)); return; }
  let n = 0;
  for (const x of uris) { if (n++ < 3) await (await text(rel(x))).arrayBuffer(); }
}
const ranged = async u => { const r = await fetch(u, {headers: {Range: 'bytes=0-1999'}}); if (!r.ok) throw new Error(u + ' ' + r.status); await r.arrayBuffer(); };
(async () => { try { for (const u of entry) { if (/\\.m3u8/.test(u)) await play(base + u); else if (u.endsWith('@range')) await ranged(base + u.slice(0, -6));
                else await (await text(base + u)).arrayBuffer(); }
                document.title += ' [done]'; } catch (e) { document.title += ' [error ' + e + ']'; } })();
</script>"""


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a): pass

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super().end_headers()


def serve(directory: str, handler_extra) -> tuple[socketserver.TCPServer, int]:
    class H(Quiet):
        def __init__(self, *a, **k):
            super().__init__(*a, directory=directory, **k)

        def guess_type(self, path):
            return TYPES.get(os.path.splitext(path)[1].lower(), "application/octet-stream")

        def do_GET(self):
            if handler_extra(self, "GET"):
                return
            m = re.match(r"bytes=(\d+)-(\d*)$", self.headers.get("Range", ""))
            path = self.translate_path(self.path)
            if m and os.path.isfile(path):
                size = os.path.getsize(path)
                start, end = int(m.group(1)), min(int(m.group(2) or size - 1), size - 1)
                with open(path, "rb") as f:
                    f.seek(start)
                    body = f.read(end - start + 1)
                self.send_response(206)
                self.send_header("Content-Type", self.guess_type(path))
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()
                self.wfile.write(body)
                return
            super().do_GET()

        def do_HEAD(self):
            if handler_extra(self, "HEAD"):
                return
            super().do_HEAD()

    class S(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True
    srv = S(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, srv.server_address[1]


def probe(path: str) -> dict:
    r = run(["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", path])
    return json.loads(r.stdout or "{}") if r.returncode == 0 else {}

def decode_errors(path: str, ignore: str = "") -> str:
    """ffmpeg decode errors. `ignore`: a regex of lines that are not errors of the file."""
    r = run(["ffmpeg", "-v", "error", "-i", path, "-f", "null", "-"])
    lines = [l for l in r.stderr.strip().splitlines() if not (ignore and re.search(ignore, l))]
    return "\n".join(lines) if lines or r.returncode == 0 else f"exit status {r.returncode}"


# ffmpeg 8 prints this for every Opus track in Matroska or Ogg, also for files that it writes itself.
OPUS_NOISE = r"\[opus @ [0-9a-fx]+\] Error parsing Opus packet header\."


def verify_media(path: str, label: str, height: int, audio: bool, dur_min: float = 5.0, dur_max: float = 7.0, ignore: str = ""):
    info = probe(path)
    v = [s for s in info.get("streams", []) if s["codec_type"] == "video"]
    a = [s for s in info.get("streams", []) if s["codec_type"] == "audio"]
    check(bool(info), f"{label}: ffprobe reads it", path)
    if not info:
        return
    check(len(v) == 1 and v[0]["height"] == height, f"{label}: one video stream, {height}p", str([(s["codec_name"], s.get("height")) for s in v]))
    check(len(a) == (1 if audio else 0), f"{label}: {'an' if audio else 'no'} audio stream", str([s["codec_name"] for s in a]))
    dur = float(info["format"].get("duration", 0))
    check(dur_min <= dur <= dur_max, f"{label}: duration in [{dur_min}, {dur_max}] s", f"{dur:.2f}")
    if a:
        check(abs(float(a[0].get("start_time", 0)) - float(v[0].get("start_time", 0))) < 0.3, f"{label}: audio and video start together",
              f"v={v[0].get('start_time')} a={a[0].get('start_time')}")
        ad = float(a[0].get("duration", dur))
        check(abs(ad - dur) < 0.5, f"{label}: audio length matches", f"{ad:.2f} vs {dur:.2f}")
    err = decode_errors(path, ignore)
    check(not err, f"{label}: decodes without errors", err[:300])


def verify_continuous(path: str, label: str, frames: int):
    """Find gaps and overlaps, for example at a Period boundary."""
    for kind, max_gap in (("v", 0.1), ("a", 0.1)):
        r = run(["ffprobe", "-v", "error", "-select_streams", kind, "-show_entries", "packet=pts_time", "-of", "csv=p=0", path])
        pts = sorted(float(x) for x in r.stdout.split() if x.strip() not in ("", "N/A"))
        gaps = [b - a for a, b in zip(pts, pts[1:])]
        check(bool(gaps) and max(gaps) < max_gap and min(gaps) > 0, f"{label}: {kind} timestamps continuous (no gap/overlap)",
              f"max gap {max(gaps, default=0):.3f}, min {min(gaps, default=0):.3f}")
        if kind == "v":
            check(abs(len(pts) - frames) <= 2, f"{label}: {frames} video frames", str(len(pts)))


def verify_mkv(path: str, label: str, height: int, codecs: list[str], dur_min: float = 5.0, dur_max: float = 7.0, ignore: str = ""):
    """A Matroska file with one video stream and the codecs `codecs` (video, audio), checked as verify_media does."""
    verify_media(path, label, height, len(codecs) > 1, dur_min, dur_max, ignore)
    info = probe(path)
    check("matroska" in info.get("format", {}).get("format_name", ""), f"{label}: Matroska container", info.get("format", {}).get("format_name", ""))
    got = [s["codec_name"] for s in info.get("streams", []) if s["codec_type"] in ("video", "audio")]
    check(got == codecs, f"{label}: codecs {codecs}", str(got))
    seek = run(["ffmpeg", "-v", "error", "-ss", str(max(0.0, dur_min - 2)), "-i", path, "-t", "1", "-f", "null", "-"])
    err = "\n".join(l for l in seek.stderr.strip().splitlines() if not (ignore and re.search(ignore, l)))
    check(seek.returncode == 0 and not err, f"{label}: seeking near the end works (Cues)", err[:200])


def verify_audio_only(path: str, label: str, codec: str, dur_min: float, dur_max: float, ignore: str = ""):
    """One audio stream of `codec`, nothing else, duration in range, decodes without errors."""
    info = probe(path)
    kinds = [(s["codec_type"], s["codec_name"]) for s in info.get("streams", [])]
    check(kinds == [("audio", codec)], f"{label}: only one {codec} audio stream, no video", str(kinds))
    dur = float(info.get("format", {}).get("duration", 0))
    check(dur_min <= dur <= dur_max, f"{label}: duration in [{dur_min}, {dur_max}] s", f"{dur:.2f}")
    err = decode_errors(path, ignore)
    check(not err, f"{label}: decodes without errors", err[:300])


def verify_split(vfile: str, afile: str, label: str, height: int, vcodec: str, acodec: str, dur_min: float, dur_max: float):
    """Two files of one download: the video file without audio, the audio file without video, of the same length."""
    vi, ai = probe(vfile), probe(afile)
    vk = [s["codec_type"] for s in vi.get("streams", []) if s["codec_type"] in ("video", "audio")]
    ak = [(s["codec_type"], s["codec_name"]) for s in ai.get("streams", [])]
    v = [s for s in vi.get("streams", []) if s["codec_type"] == "video"]
    check(vk == ["video"] and v[0]["codec_name"] == vcodec and v[0].get("height") == height,
          f"{label}: video file has one {vcodec} {height}p video stream and no audio", str([(s["codec_type"], s["codec_name"]) for s in vi.get("streams", [])]))
    check(ak == [("audio", acodec)], f"{label}: audio file has one {acodec} audio stream and no video", str(ak))
    vd, ad = float(vi.get("format", {}).get("duration", 0)), float(ai.get("format", {}).get("duration", 0))
    check(dur_min <= vd <= dur_max, f"{label}: video duration in [{dur_min}, {dur_max}] s", f"{vd:.2f}")
    check(abs(vd - ad) < 0.5, f"{label}: video and audio durations equal within 0.5 s", f"{vd:.2f} vs {ad:.2f}")
    for f in (vfile, afile):
        err = decode_errors(f)
        check(not err, f"{label}: {os.path.basename(f)} decodes without errors", err[:300])


def vtt_cues(text: str) -> list[tuple[float, float, str]]:
    """(start, end, text) of each cue. Hours are optional (ffmpeg's WebVTT writer omits them)."""
    t = lambda h, mi, se, ms: int(h or 0) * 3600 + int(mi) * 60 + int(se) + int(ms) / 1000
    out = []
    for m in re.finditer(r"(?:(\d+):)?(\d{2}):(\d{2})\.(\d{3}) --> (?:(\d+):)?(\d{2}):(\d{2})\.(\d{3})[^\n]*\n(.*?)(?:\n\n|\n*\Z)", text, re.S):
        g = m.groups()
        out.append((t(*g[0:4]), t(*g[4:8]), g[8].strip()))
    return out


def check_embedded_subs(path: str, label: str, lang: str, want: list[tuple[float, float, str]], codec: str = "mov_text"):
    """The file has one subtitle stream (MP4: tx3g = mov_text, MKV: subrip) in `lang` with the cues of `want` (times within 0.1 s)."""
    subs = [s for s in probe(path).get("streams", []) if s["codec_type"] == "subtitle"]
    check(len(subs) == 1 and subs[0]["codec_name"] == codec and subs[0].get("tags", {}).get("language") == lang,
          f"{label}: one embedded subtitle stream ({codec}, {lang})", str([(s["codec_name"], s.get("tags")) for s in subs]))
    r = run(["ffmpeg", "-v", "error", "-i", path, "-map", "0:s:0", "-f", "webvtt", "-"])
    got = vtt_cues(r.stdout)
    check([c[2] for c in got] == [c[2] for c in want], f"{label}: the cues once each, in order", str(got))
    if len(got) == len(want):
        off = max(abs(a[0] - b[0]) + abs(a[1] - b[1]) for a, b in zip(got, want))
        check(off < 0.1, f"{label}: cue times on the video timeline", f"max offset {off:.3f} s: {got}")


# ------------------------------------------------------------------------------------------------ endless audio (web radio)
RADIO_KEY = ".done-radio1"
# Looped source files: MP3 (no Xing and no ID3 tag, so that a loop is a valid stream), ADTS AAC, Ogg Opus, Ogg Vorbis. 4 s each.
RADIO_FILES = {"mp3": "src.mp3", "aac": "src.aac", "opus": "src.opus.ogg", "ogg": "src.vorbis.ogg"}
RADIO_SRC: dict[str, bytes] = {}
# name -> (kind, Content-Type, icy-name or None, icy-metaint when the client asks for metadata, option)
RADIO_ROUTES = {
    "icy-mp3": ("mp3", "audio/mpeg", "Test Radio", 8192, ""),
    "retry-mp3": ("mp3", "audio/mpeg", "Retry Radio", 0, ""),
    "head405-mp3": ("mp3", "audio/mpeg", "Head Radio", 0, ""),
    "plain-aac": ("aac", "audio/aac", None, 0, ""),
    "ogg-opus": ("opus", "audio/ogg", "Opus Radio", 0, ""),
    "ogg-vorbis": ("ogg", "audio/ogg", None, 0, ""),
    "stall-mp3": ("mp3", "audio/mpeg", "Stall Radio", 0, "stall"),
    "limit-mp3": ("mp3", "audio/mpeg", "Limit Radio", 0, ""),
    "fast-mp3": ("mp3", "audio/mpeg", "Fast Radio", 8192, "fast"),
}
# `active`: open streams. `fail`: the next GETs of retry-mp3 answer 503. `requests`: (name, method, Icy-MetaData header, Referer).
radio = {"active": 0, "fail": 0, "sent": 0, "blocks": 0, "requests": [], "lock": threading.Lock()}


def make_radio_fixtures(d: str) -> None:
    r = os.path.join(d, "radio")
    if not os.path.exists(os.path.join(d, RADIO_KEY)):
        shutil.rmtree(r, ignore_errors=True)
        os.makedirs(r)
        sine = ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100", "-t", "4"]
        ffrun(*sine, "-c:a", "libmp3lame", "-b:a", "64k", "-write_xing", "0", "-id3v2_version", "0", os.path.join(r, RADIO_FILES["mp3"]))
        mp3 = os.path.join(r, RADIO_FILES["mp3"])
        raw, at = open(mp3, "rb").read(), 0
        while at + 4 <= len(raw) and raw[at] == 0xFF and (raw[at + 1] & 0xE0) == 0xE0:   # MPEG-1 Layer III, 64 kbit/s, 44.1 kHz: 208 or 209 bytes
            n = 144 * 64000 // 44100 + ((raw[at + 2] >> 1) & 1)
            if at + n > len(raw):
                break
            at += n
        open(mp3, "wb").write(raw[:at])
        ffrun(*sine, "-c:a", "aac", "-b:a", "64k", "-f", "adts", os.path.join(r, RADIO_FILES["aac"]))
        ffrun(*sine, "-c:a", "libopus", "-b:a", "48k", "-f", "ogg", os.path.join(r, RADIO_FILES["opus"]))
        ffrun(*sine, "-c:a", "libvorbis", "-b:a", "64k", "-f", "ogg", os.path.join(r, RADIO_FILES["ogg"]))
        open(os.path.join(d, RADIO_KEY), "w").write("ok")
    for kind, name in RADIO_FILES.items():
        RADIO_SRC[kind] = open(os.path.join(r, name), "rb").read()


def radio_expected(kind: str, size: int) -> bytes:
    """What the file of a recording holds: the looped source from its start (each connection starts at offset 0)."""
    src = RADIO_SRC[kind]
    return (src * (size // len(src) + 1))[:size]


def radio_meta_block(k: int) -> bytes:
    """ICY metadata block number k: a title in block 0 and 3, else an empty block (one 0 byte)."""
    title = {0: "Test Artist - Song One", 3: "Test Artist - Song Two"}.get(k)
    if title is None:
        return b"\0"
    text = f"StreamTitle='{title}';StreamUrl='';".encode()
    text += b"\0" * (-len(text) % 16)
    return bytes([len(text) // 16]) + text


def radio_serve(h, method: str, path: str) -> bool:
    """/radio/<name>: endless streams as Icecast sends them (no Content-Length), and two finite files that look similar."""
    name = path[len("/radio/"):]
    radio["requests"].append((name, method, h.headers.get("Icy-MetaData", ""), h.headers.get("Referer", "")))
    if name in ("finite.mp3", "chunked.mp3"):
        body = RADIO_SRC["mp3"] * 3   # above the minimum size of a file item
        h.send_response(200)
        h.send_header("Content-Type", "audio/mpeg")
        h.send_header("ETag", '"radio-finite"')
        if name == "finite.mp3":
            h.send_header("Content-Length", str(len(body)))
            h.send_header("Accept-Ranges", "bytes")
        h.end_headers()
        if method == "GET":
            h.wfile.write(body)
        return True
    cfg = RADIO_ROUTES.get(name)
    if not cfg:
        return False
    kind, ctype, station, metaint, opt = cfg
    if method == "HEAD" and name.startswith("head405"):
        h.send_response(405)
        h.send_header("Content-Length", "0")
        h.end_headers()
        return True
    if method == "GET" and name == "retry-mp3" and radio["fail"] > 0:
        radio["fail"] -= 1
        h.send_response(503)
        h.send_header("Content-Length", "0")
        h.end_headers()
        return True
    icy = h.headers.get("Icy-MetaData") == "1" and metaint > 0
    h.send_response(200)
    h.send_header("Content-Type", ctype)
    h.send_header("Cache-Control", "no-cache")
    h.send_header("Access-Control-Allow-Origin", "*")
    h.send_header("Access-Control-Expose-Headers", "*")
    if station:
        h.send_header("icy-name", station)
        h.send_header("icy-br", "64")
        h.send_header("icy-genre", "Test")
    if icy:
        h.send_header("icy-metaint", str(metaint))
    h.end_headers()
    if method == "HEAD":
        return True
    src = RADIO_SRC[kind]
    rate = 20_000_000 if opt == "fast" else len(src) / 4.0   # real time: 4 s of audio in the file
    pos = sent_audio = k = 0
    with radio["lock"]:
        radio["active"] += 1
    try:
        while True:
            n = metaint if icy else 1000
            if opt == "stall" and sent_audio >= 8000:
                # No more data, but the connection stays open until the client closes it.
                while True:
                    if select.select([h.connection], [], [], 0.5)[0] and not h.connection.recv(1, socket.MSG_PEEK):
                        return True
            piece = (src * 2)[pos:pos + n]
            pos = (pos + n) % len(src)
            sent_audio += n
            out = piece + (radio_meta_block(k) if icy else b"")
            if icy:
                k += 1
                radio["blocks"] += 1
            for i in range(0, len(out), 1000):
                h.wfile.write(out[i:i + 1000])
                radio["sent"] += len(out[i:i + 1000])
                time.sleep(min(1000, len(out) - i) / rate)
    except (BrokenPipeError, ConnectionResetError, OSError):
        pass
    finally:
        with radio["lock"]:
            radio["active"] -= 1
    return True


# ------------------------------------------------------------------------------------------------------------ main
make_fixtures(args.fixtures)
make_dash_fixtures(args.fixtures)
make_hls3_fixtures(args.fixtures)
make_livesubs_fixtures(args.fixtures)
make_dash2_fixtures(args.fixtures)
make_dashlivesubs_fixtures(args.fixtures)
make_dash3_fixtures(args.fixtures)
make_det_fixtures(args.fixtures)
make_radio_fixtures(args.fixtures)
make_thumb_fixtures(args.fixtures)
for _poster in ("poster.jpg", "poster2.jpg"):
    if not os.path.exists(os.path.join(args.fixtures, "det", _poster)):
        ffrun("-f", "lavfi", "-i", "testsrc2=size=320x180", "-frames:v", "1", os.path.join(args.fixtures, "det", _poster))
make_output_fixtures(args.fixtures)
make_sites_fixtures(args.fixtures)
# As Apple's examples: one video playlist in three audio groups, a backup of a variant, one audio name in each group.
open(os.path.join(args.fixtures, "std", "master3.m3u8"), "w").write("\n".join([
    "#EXTM3U",
    '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aac",NAME="English",LANGUAGE="en",DEFAULT=YES,URI="en.m3u8"',
    '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="ac3",NAME="English",LANGUAGE="en",DEFAULT=YES,URI="en.m3u8?g=ac3"',
    '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="ec3",NAME="English",LANGUAGE="en",DEFAULT=YES,URI="en.m3u8?g=ec3"',
    '#EXT-X-STREAM-INF:BANDWIDTH=500000,RESOLUTION=320x180,CODECS="avc1.64000d,ac-3",AUDIO="ac3"', "hi.m3u8",
    '#EXT-X-STREAM-INF:BANDWIDTH=400000,RESOLUTION=320x180,CODECS="avc1.64000d,mp4a.40.2",AUDIO="aac"', "hi.m3u8",
    '#EXT-X-STREAM-INF:BANDWIDTH=400000,RESOLUTION=320x180,CODECS="avc1.64000d,mp4a.40.2",AUDIO="aac"', "hi.m3u8?backup=1",
    '#EXT-X-STREAM-INF:BANDWIDTH=550000,RESOLUTION=320x180,CODECS="avc1.64000d,ec-3",AUDIO="ec3"', "hi.m3u8",
    '#EXT-X-STREAM-INF:BANDWIDTH=200000,RESOLUTION=160x90,CODECS="avc1.64000d,ec-3",AUDIO="ec3"', "lo.m3u8",
    '#EXT-X-STREAM-INF:BANDWIDTH=150000,RESOLUTION=160x90,CODECS="avc1.64000d,mp4a.40.2",AUDIO="aac"', "lo.m3u8",
    '#EXT-X-I-FRAME-STREAM-INF:BANDWIDTH=40000,RESOLUTION=320x180,CODECS="avc1.64000d",URI="iframes.m3u8"', ""]))
# The I-frame playlist that a player loads next to the master (trick play). It is no item.
open(os.path.join(args.fixtures, "std", "iframes.m3u8"), "w").write("\n".join([
    "#EXTM3U", "#EXT-X-VERSION:4", "#EXT-X-TARGETDURATION:2", "#EXT-X-I-FRAMES-ONLY",
    "#EXTINF:2.0,", "#EXT-X-BYTERANGE:1000@0", "seg0.ts", "#EXT-X-ENDLIST", ""]))
print("fixtures:", args.fixtures, f"({sum(os.path.getsize(os.path.join(r, f)) for r, _, fs in os.walk(args.fixtures) for f in fs) // 1024} kB)")
BIG_URL = "big/index.m3u8"
big_dir = os.path.join(args.fixtures, "big")
if not args.only_sites and not args.only_rules and not args.only_actions and not args.only_streams3 and not args.only_live_subs and not args.only_listing and not args.only_radio:
    print("generating the big fixture (about 300 MB, deleted at exit) ...", flush=True)
    make_big_fixture(big_dir)
    # A plain file of 60 s (about 45 MB) for the Range continuation after a restart.
    ffrun("-i", os.path.join(big_dir, "index.m3u8"), "-t", "60", "-c", "copy", "-movflags", "+faststart", os.path.join(big_dir, "bigplain.mp4"))
    atexit.register(shutil.rmtree, big_dir, True)
    print(f"big fixture: {sum(os.path.getsize(os.path.join(big_dir, f)) for f in os.listdir(big_dir)) // 2**20} MB")
BIGAV_URL = "bigav/master.m3u8"
bigav_dir = os.path.join(args.fixtures, "bigav")
if not args.quick or args.only_output or args.only_separate:
    print("generating the bigav fixture (separate video and audio layers, about 300 MB, deleted at exit) ...", flush=True)
    make_bigav_fixture(bigav_dir)
    atexit.register(shutil.rmtree, bigav_dir, True)
    print(f"bigav fixture: {sum(os.path.getsize(os.path.join(bigav_dir, f)) for f in os.listdir(bigav_dir)) // 2**20} MB")
BIGS = (BIG_URL, BIGAV_URL)

media_log = {"ok": 0, "denied": 0, "denied_urls": [], "paths": [], "vod_referers": set(), "ranges": []}
# Requests for the same-origin poster on the page origin.
page_log = {"poster": 0}
# /slow/ counts sent bytes. Thus a test sees transfers after pause, cancel or remove.
SLOW_RATE = 3_000_000
# fast: no throttling (set by a test once the throttled part is checked)
slow = {"active": 0, "bytes": 0, "requests": 0, "lock": threading.Lock(), "fast": False}
# /slow/big/changing.m3u8 is shorter while changed["on"].
changed = {"on": False}
# /flaky/ segments fail while flaky["fail"]. /once/ segments fail one time.
flaky = {"fail": True, "seen": set()}


def serve_slow(h, method, rel):
    path = os.path.join(args.fixtures, rel)
    if not os.path.isfile(path):
        h.send_response(404)
        h.send_header("Content-Length", "0")
        h.end_headers()
        return
    size = os.path.getsize(path)
    m = re.match(r"bytes=(\d+)-(\d*)$", h.headers.get("Range", ""))
    start, end = (int(m.group(1)), min(int(m.group(2) or size - 1), size - 1)) if m else (0, size - 1)
    h.send_response(206 if m else 200)
    h.send_header("Content-Type", TYPES.get(os.path.splitext(path)[1].lower(), "application/octet-stream"))
    if m:
        h.send_header("Content-Range", f"bytes {start}-{end}/{size}")
    h.send_header("Content-Length", str(end - start + 1))
    h.send_header("Accept-Ranges", "bytes")
    # Validators: a part file continues only with the same ones. etag_salt makes a "new" file.
    mtime = os.path.getmtime(path)
    h.send_header("ETag", f'"{size:x}-{int(mtime):x}{slow.get("etag_salt", "")}"')
    h.send_header("Last-Modified", email.utils.formatdate(mtime, usegmt=True))
    h.end_headers()
    if method != "GET":
        return
    with slow["lock"]:
        slow["active"] += 1
        slow["requests"] += 1
    try:
        with open(path, "rb") as f:
            f.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = f.read(min(32768, left))
                h.wfile.write(chunk)
                left -= len(chunk)
                with slow["lock"]:
                    slow["bytes"] += len(chunk)
                if not slow.get("fast"):
                    time.sleep(len(chunk) / SLOW_RATE)
    except (BrokenPipeError, ConnectionResetError):
        pass
    finally:
        with slow["lock"]:
            slow["active"] -= 1
page_port = 0


def serve_file(h, method, rel):
    """A fixture file at another path, with its media type."""
    path = os.path.join(args.fixtures, rel)
    body = open(path, "rb").read()
    h.send_response(200)
    h.send_header("Content-Type", TYPES.get(os.path.splitext(path)[1].lower(), "application/octet-stream"))
    h.send_header("Content-Length", str(len(body)))
    h.end_headers()
    if method == "GET":
        h.wfile.write(body)


def media_extra(h, method):
    ref = h.headers.get("Referer", "")
    if not ref.startswith(f"http://{PAGE_HOST}:{page_port}/"):
        media_log["denied"] += 1
        media_log["denied_urls"].append(f"{method} {h.path} referer={ref!r}")
        h.send_response(403)
        h.send_header("Content-Length", "0")
        h.end_headers()
        return True
    media_log["ok"] += 1
    media_log["paths"].append(urlparse(h.path).path)
    path = urlparse(h.path).path
    media_log["ranges"].append((path, h.headers.get("Range", "")))
    if path == "/slow/big/changing.m3u8":
        # The big playlist. With changed["on"] it has 5 segments less, as after a new upload.
        lines = open(os.path.join(args.fixtures, BIG_URL)).read().splitlines()
        if changed["on"]:
            cut = [i for i, l in enumerate(lines) if l.startswith("#EXTINF")][-5]
            lines = lines[:cut] + ["#EXT-X-ENDLIST"]
        body = ("\n".join(lines) + "\n").encode()
        h.send_response(200)
        h.send_header("Content-Type", "application/x-mpegURL")
        h.send_header("Content-Length", str(len(body)))
        h.end_headers()
        if method == "GET":
            h.wfile.write(body)
        return True
    if path.startswith("/slow/"):
        serve_slow(h, method, path[len("/slow/"):])
        return True
    if path.startswith("/radio/"):
        return radio_serve(h, method, path)
    for prefix in ("/flaky/", "/once/"):
        if path.startswith(prefix):
            rel = path[len(prefix):]
            fail = not rel.endswith(".m3u8") and (flaky["fail"] if prefix == "/flaky/" else rel not in flaky["seen"])
            if prefix == "/once/":
                flaky["seen"].add(rel)
            if fail:
                h.send_response(404)
                h.send_header("Content-Length", "0")
                h.end_headers()
                return True
            serve_slow(h, method, rel)
            return True
    if path.startswith("/vod/"):
        media_log["vod_referers"].add(ref)
    if path.startswith("/r/"):
        h.send_response(302)
        h.send_header("Location", "/files/" + path[3:])
        h.send_header("Content-Length", "0")
        h.end_headers()
        return True
    if re.fullmatch(r"/media/stream/\d+", path):
        serve_file(h, method, "plain.mp4")
        return True
    lm = re.fullmatch(r"/dashlive/(live|num|stop|dvre|dvrs|subs)\.mpd", path)
    hm = re.fullmatch(r"/live/(dvre|dvrs)\.m3u8", path)
    sm = re.fullmatch(r"/livesubs/(video|en)\.m3u8", path)
    if urlparse(h.path).path == "/live/index.m3u8" or lm or hm or sm:
        body = (dash_live_mpd(lm.group(1)) if lm else dvr_playlist(hm.group(1)) if hm else
                livesubs_playlist(sm.group(1)) if sm else live_playlist()).encode()
        h.send_response(200)
        h.send_header("Content-Type", "application/dash+xml" if lm else "application/x-mpegURL")
        h.send_header("Content-Length", str(len(body)))
        h.end_headers()
        if method == "GET":
            h.wfile.write(body)
        return True
    return False


def page_extra(h, method):
    u = urlparse(h.path)
    if u.path.startswith("/radio/"):
        return radio_serve(h, method, u.path)
    if u.path in ("/det/poster.jpg", "/det/blank.png", "/det/empty.jpg"):
        # Cacheable, as images on real sites are. The thumbnail reads it from the HTTP cache only.
        page_log["poster"] += u.path == "/det/poster.jpg"
        body = open(os.path.join(args.fixtures, u.path[1:]), "rb").read()
        h.send_response(200)
        h.send_header("Content-Type", "image/png" if u.path.endswith(".png") else "image/jpeg")
        h.send_header("Content-Length", str(len(body)))
        h.send_header("Cache-Control", "max-age=3600")
        http.server.BaseHTTPRequestHandler.end_headers(h)
        if method == "GET":
            h.wfile.write(body)
        return True
    if u.path in ("/det.html", "/detframe.html"):
        html = DET_FRAME if u.path == "/detframe.html" else DET_PAGES[parse_qs(u.query)["k"][0]]
        body = ("<!doctype html><meta charset=utf-8>" + html.replace("%M%", f"http://{MEDIA_HOST}:{media_port}/")).encode()
        h.send_response(200)
        h.send_header("Content-Type", "text/html; charset=utf-8")
        h.send_header("Content-Length", str(len(body)))
        h.end_headers()
        if method == "GET":
            h.wfile.write(body)
        return True
    if u.path.startswith("/listing/"):
        name = u.path[len("/listing/"):]
        name = "clip" if re.fullmatch(r"clip/\d+", name) else name[:-5] if name.endswith(".html") else name
        if name not in LISTING_PAGES and name not in ("about", "watch/broken"):
            return False
        video_page = name.startswith(("v/", "watch/", "clip"))
        if video_page and method == "GET":
            with listing_log["lock"]:
                listing_log["fetched"].append({"path": u.path, "cookie": h.headers.get("Cookie", ""), "referer": h.headers.get("Referer", "")})
                listing_log["active"] += 1
                listing_log["max"] = max(listing_log["max"], listing_log["active"])
            time.sleep(0.7)
            with listing_log["lock"]:
                listing_log["active"] -= 1
        if name == "watch/broken":
            h.send_response(500)
            h.send_header("Content-Length", "0")
            h.end_headers()
            return True
        html = LISTING_PAGES.get(name, "<title>About</title><p>about</p>")
        body = ("<!doctype html><meta charset=utf-8>" + html.replace("%M%", f"http://{MEDIA_HOST}:{media_port}/").replace("%P%", str(media_port))).encode()
        h.send_response(200)
        h.send_header("Content-Type", "text/html; charset=utf-8")
        h.send_header("Content-Length", str(len(body)))
        h.end_headers()
        if method == "GET":
            h.wfile.write(body)
        return True
    if u.path.startswith("/sites/") and u.path.endswith(".html") and u.path[7:-5] in SITE_PAGES:
        body = ("<!doctype html><meta charset=utf-8>" + SITE_PAGES[u.path[7:-5]].replace("%M%", f"http://{MEDIA_HOST}:{media_port}/")).encode()
        h.send_response(200)
        h.send_header("Content-Type", "text/html; charset=utf-8")
        h.send_header("Content-Length", str(len(body)))
        h.end_headers()
        if method == "GET":
            h.wfile.write(body)
        return True
    if u.path == "/wiki/File:Clip.webm":
        body = b"<!doctype html><title>File:Clip.webm</title>" + b"<p>about the file</p>" * 5000
        h.send_response(200)
        h.send_header("Content-Type", "text/html; charset=utf-8")
        h.send_header("Content-Length", str(len(body)))
        h.end_headers()
        if method == "GET":
            h.wfile.write(body)
        return True
    cm = re.fullmatch(r"/api/v1/videos/([\w-]+)/captions", u.path)
    if cm:
        body = json.dumps({"total": len(PT_CAPTIONS), "data": [
            {"language": {"id": k, "label": v[0]}, "captionPath": f"/lazy-static/video-captions/{cm.group(1)}-{k}.vtt"} for k, v in PT_CAPTIONS.items()]}).encode()
        h.send_response(200)
        h.send_header("Content-Type", "application/json")
        h.send_header("Content-Length", str(len(body)))
        h.end_headers()
        if method == "GET":
            h.wfile.write(body)
        return True
    vm = re.fullmatch(r"/lazy-static/video-captions/[\w-]+-(en|fr)\.vtt", u.path)
    if vm:
        body = pt_vtt(vm.group(1)).encode()
        h.send_response(200)
        h.send_header("Content-Type", "text/vtt; charset=utf-8")
        h.send_header("Content-Length", str(len(body)))
        h.end_headers()
        if method == "GET":
            h.wfile.write(body)
        return True
    if u.path == "/page.html" or re.fullmatch(r"/w/[\w-]+", u.path):
        q = parse_qs(u.query)
        lang = re.sub(r"[^A-Za-z-]", "", q.get("lang", [""])[0])
        peertube = '<meta property="og:platform" content="PeerTube">' if u.path.startswith("/w/") else ""
        body = (PAGE.replace("<!doctype html>", "<!doctype html>" + (f'<html lang="{lang}">' if lang else "") + peertube).replace("%TITLE%", q["title"][0]).replace("%MEDIA%", json.dumps(f"http://{MEDIA_HOST}:{media_port}/"))
                .replace("%ENTRY%", json.dumps(q["u"]))).encode()
        h.send_response(200)
        h.send_header("Content-Type", "text/html; charset=utf-8")
        h.send_header("Content-Length", str(len(body)))
        h.end_headers()
        if method == "GET":
            h.wfile.write(body)
        return True
    return False


# The page fetches from the media origin and needs CORS.
_orig = Quiet.end_headers


def _cors(self):
    if getattr(self.server, "cors", False):
        self.send_header("Access-Control-Allow-Origin", f"http://{PAGE_HOST}:{page_port}")
    _orig(self)


Quiet.end_headers = _cors

media_srv, media_port = serve(args.fixtures, media_extra)
media_srv.cors = True
page_srv, page_port = serve(args.fixtures, page_extra)
print(f"page origin http://{PAGE_HOST}:{page_port}, media origin http://{MEDIA_HOST}:{media_port} (403 without the page as Referer)")

# The big fixtures make files of more than 1 GB, and the browser keeps a scratch copy. A full /tmp (tmpfs) makes
# the browser fail with FILE_FAILED, and the recovery checks then fail with no clear reason. Stop at once instead.
_free_gb = shutil.disk_usage(tempfile.gettempdir()).free / 2**30
if _free_gb < 4:
    sys.exit(f"only {_free_gb:.1f} GB free in {tempfile.gettempdir()}; free space or set TMPDIR to a larger disk (tests/isolated.sh passes it on)")
profile = tempfile.mkdtemp(prefix="streamdl-test-profile-")
dl_dir = tempfile.mkdtemp(prefix="streamdl-test-downloads-")
M = f"http://{MEDIA_HOST}:{media_port}/"

SCENARIOS = [
    # name, entry URLs, number of new items
    ("akamai", ["akamai/master.m3u8"], 1),
    ("std", ["std/master.m3u8"], 1),
    ("std2", ["std/master2.m3u8"], 1),
    ("plainmp4", ["plain.mp4"], 1),
    ("vtt", ["subs.vtt"], 1),
    ("dashnum", ["dashnum/manifest.mpd"], 1),
    ("dashtl", ["dashtl/manifest.mpd"], 1),
    # The media file range belongs to the MPD item.
    ("dashsb", ["dashsb/manifest.mpd", "dashsb/manifest-stream0.mp4@range"], 1),
    ("dashlist", ["dashlist/manifest.mpd"], 1),
    ("dashmp", ["dashmp/manifest.mpd"], 1),
    ("dashdrm", ["dashnum/drm.mpd"], 1),
    ("aes", ["aes/index.m3u8"], 1),
    ("aesiv", ["aesiv/index.m3u8"], 1),
    ("brts", ["brts/index.m3u8"], 1),
    ("brfmp4", ["brfmp4/index.m3u8"], 1),
    ("disc", ["disc/index.m3u8"], 1),
    # The subtitle requests belong to the master.
    ("hlssubs", ["subs/master.m3u8"], 1),
    ("sampleaes", ["sampleaes/index.m3u8"], 1),
    ("live", ["live/index.m3u8"], 1),
    ("big", [BIG_URL], 1),
    ("bigav", [BIGAV_URL], 1),
]
HLS3 = {"aes": "aes/index.m3u8", "aesiv": "aesiv/index.m3u8", "brts": "brts/index.m3u8", "brfmp4": "brfmp4/index.m3u8",
        "disc": "disc/index.m3u8", "hlssubs": "subs/master.m3u8", "live": "live/index.m3u8"}
SAMPLEAES_URL = "sampleaes/index.m3u8"
SUBS_URL, LIVE_URL = HLS3["hlssubs"], HLS3["live"]
DASH = {"dashnum": "dashnum/manifest.mpd", "dashtl": "dashtl/manifest.mpd", "dashsb": "dashsb/manifest.mpd",
        "dashlist": "dashlist/manifest.mpd", "dashmp": "dashmp/manifest.mpd"}
DRM_URL = "dashnum/drm.mpd"

with sync_playwright() as p:
    pw = p   # later code reuses the name p
    ctx = p.chromium.launch_persistent_context(
        profile, channel="chromium", headless=not args.headed,
        args=[f"--disable-extensions-except={args.ext}", f"--load-extension={args.ext}"]
        + (["--host-resolver-rules=MAP *.example.test 127.0.0.1"] if args.only_shots else []),
        ignore_default_args=["--disable-extensions"], downloads_path=dl_dir, accept_downloads=True)

    print("\n=== extension")
    sw = next((w for w in ctx.service_workers if w.url.startswith("chrome-extension://")), None) \
        or ctx.wait_for_event("serviceworker", timeout=15_000)
    ext_id = re.match(r"chrome-extension://([a-p]{32})/", sw.url).group(1)
    api = sw.evaluate("() => globalThis.__streamdl && globalThis.__streamdl.api")
    check(api == 2, "control API present (api 2)", str(api))

    def listing():
        return sw.evaluate("() => globalThis.__streamdl.list()")

    if args.quick and not args.only_sites and not args.only_rules and not args.only_actions and not args.only_streams3 and not args.only_live_subs and not args.only_listing \
            and not args.only_shots and not args.only_radio:
        # Later sections need std and the DRM-marked MPD.
        for name, entry, n in [x for x in SCENARIOS if x[0] in ("std", "dashdrm")]:
            pg = ctx.new_page()
            pg.goto(f"http://127.0.0.1:{page_port}/page.html?title={name}&u={entry[0]}")
            try:
                pg.wait_for_function("document.title.includes('[')", timeout=20_000)
            except Exception:
                pass
            pg.close()
        time.sleep(2)
        by_url = {i["url"][len(M):]: i for i in listing()}
    if not args.quick:
        print("\n=== detection")
        for name, entry, n in SCENARIOS:
            before = len(listing())
            pg = ctx.new_page()
            pg.on("pageerror", lambda e: print("  [page error]", e))
            qs = "&".join(["title=" + name] + ["u=" + u for u in entry])
            pg.goto(f"http://127.0.0.1:{page_port}/page.html?{qs}")
            try:
                pg.wait_for_function("document.title.includes('[')", timeout=20_000)
            except Exception:
                pass
            title = pg.title()
            check("[done]" in title, f"page {name}: the player simulation fetched everything", title)
            deadline = time.time() + 15
            while time.time() < deadline and len(listing()) < before + n:
                time.sleep(0.2)
            time.sleep(1.5)   # Wait for unwanted items.
            now = listing()
            check(len(now) == before + n, f"page {name}: exactly {n} new item(s)", f"{len(now) - before} new: " + ", ".join(i["url"][len(M):] for i in now[before:]))
            pg.close()

        items = listing()
        by_url = {i["url"][len(M):]: i for i in items}
        print("  items:", {k: (v["id"], v["state"]) for k, v in by_url.items()})
        check(set(by_url) == {"akamai/master.m3u8", "std/master.m3u8", "std/master2.m3u8", "plain.mp4", "subs.vtt", BIG_URL, BIGAV_URL,
                              *DASH.values(), DRM_URL, *HLS3.values(), SAMPLEAES_URL},
              "listed exactly: 3 masters, the mp4, the vtt, the two big playlists, the six MPDs and the eight HLS step-3 playlists "
              "(no variant playlists, segments, init files, keys, subtitle playlists or .vtt segments)",
              str(sorted(by_url)))
        for name, url in DASH.items():
            if url in by_url:
                check(by_url[url]["type"] == "VIDEO_DASH_XML", f"{name}: typed VIDEO_DASH_XML", by_url[url]["type"])
        for i in items:
            check(i["state"] == 1, f"item {i['id']} fetched (IDLE)", str(i["state"]))

        for l in sw.evaluate("() => globalThis.__streamdl.logs(5000)"):
            if " - ERROR - " in l or " - WARN - " in l or "Referer" in l:
                print("  [trace]", l[:400])

        print("\n=== grouping and choices")
        ak = by_url.get("akamai/master.m3u8")
        if ak:
            check(len(ak["qualities"]["video"]) == 1, "akamai: one video quality", str(ak["qualities"]))
            check(ak["qualities"]["audio"][-1] == "None" and len(ak["qualities"]["audio"]) == 2, "akamai: audio-only layer offered as audio track (+ None)", str(ak["qualities"]))
            check(ak["selected"]["audio"] == 0, "akamai: the audio layer is preselected", str(ak["selected"]))
        st = by_url.get("std/master.m3u8")
        if st:
            check(len(st["qualities"]["video"]) == 2, "std: two video qualities", str(st["qualities"]))
            check(any("90p" in q for q in st["qualities"]["video"]) and any("180p" in q for q in st["qualities"]["video"]), "std: qualities named by height", str(st["qualities"]))
            check("180p" in st["qualities"]["video"][st["selected"]["video"]], "std: best quality preselected", str(st["selected"]))
            check(st["qualities"]["audio"][-1] == "None" and len(st["qualities"]["audio"]) == 2, "std: EXT-X-MEDIA audio offered (+ None)", str(st["qualities"]))
            check(st["selected"]["audio"] == 0, "std: its audio rendition is preselected", str(st["selected"]))
        dn = by_url.get(DASH["dashnum"])
        if dn:
            check(len(dn["qualities"]["video"]) == 2 and "180p" in dn["qualities"]["video"][0] and "90p" in dn["qualities"]["video"][1],
                  "dashnum: two video qualities named by height, best first", str(dn["qualities"]))
            check(len(dn["qualities"]["audio"]) == 2 and dn["qualities"]["audio"][-1] == "None", "dashnum: separate audio AdaptationSet offered (+ None)", str(dn["qualities"]))
            check({k: dn["selected"][k] for k in ("video", "audio")} == {"video": 0, "audio": 0}, "dashnum: best quality and the audio preselected", str(dn["selected"]))
        for name in ("dashtl", "dashsb", "dashlist", "dashmp"):
            it = by_url.get(DASH[name])
            if it:
                check(len(it["qualities"]["video"]) == 1 and len(it["qualities"]["audio"]) == 2 and {k: it["selected"][k] for k in ("video", "audio")} == {"video": 0, "audio": 0},
                      f"{name}: one video quality, its audio preselected", f"{it['qualities']} {it['selected']}")
        dr = by_url.get(DRM_URL)
        if dr:
            check(all("[DRM]" in q for q in dr["qualities"]["video"]) and not any("[DRM]" in q for q in dr["qualities"]["audio"]),
                  "dashdrm: protected video tracks marked [DRM], the clear audio not", str(dr["qualities"]))
        hs = by_url.get(SUBS_URL)
        if hs:
            check(hs["qualities"].get("subtitles") == ["English", "Deutsch"] and hs["selected"].get("subtitle") == -1,
                  "hlssubs: two subtitle renditions offered, none preselected", f"{hs['qualities']} {hs['selected']}")
            check(len(hs["qualities"]["video"]) == 1 and hs["qualities"]["audio"] == ["None"], "hlssubs: one quality (muxed audio)", str(hs["qualities"]))
        sa = by_url.get(SAMPLEAES_URL)
        if sa:
            check(all("[DRM]" in q for q in sa["qualities"]["video"]), "sampleaes: SAMPLE-AES track marked [DRM]", str(sa["qualities"]))
        for name in ("aes", "aesiv"):
            it = by_url.get(HLS3[name])
            if it:
                check(not any("[DRM]" in q for q in it["qualities"]["video"]), f"{name}: AES-128 with a key URL is not marked [DRM]", str(it["qualities"]))
        lv = by_url.get(LIVE_URL)
        if lv:
            check(all("[LIVE]" in q for q in lv["qualities"]["video"]), "live: playlist without EXT-X-ENDLIST marked [LIVE]", str(lv["qualities"]))
        check(by_url["subs.vtt"]["type"] == "SUB_VTT" and by_url["plain.mp4"]["type"] == "VIDEO_FILE", "plain files typed correctly")

        # Select the low quality for 'std'. 'std2' keeps the default.
        if st:
            lo = next(i for i, q in enumerate(st["qualities"]["video"]) if "90p" in q)
            sw.evaluate("([id, v, a]) => globalThis.__streamdl.select(id, v, a)", [st["id"], lo, st["selected"]["audio"]])

        print("\n=== popup")
        pp = ctx.new_page()
        pp.on("pageerror", lambda e: FAILURES.append("popup page error: " + str(e)))
        pp.goto(f"chrome-extension://{ext_id}/popup.html")
        time.sleep(2)
        n_entries = pp.locator(".entry").count()
        check(n_entries == len(items), "popup lists all items", f"{n_entries} entries")
        pp.screenshot(path=os.path.join(HERE, ".popup-test.png"))

        print("\n=== downloads")
        # Start the subtitle from the popup to test the port path.
        start_order = ["subs.vtt"] + [u for u in by_url if u not in ("subs.vtt", DRM_URL, SAMPLEAES_URL)]
        if SUBS_URL in by_url:
            sw.evaluate("([id]) => globalThis.__streamdl.select(id, 0, 0, 0)", [by_url[SUBS_URL]["id"]])
        big_growth: dict[str, float] = {}
        big_mem: dict[str, MemSampler] = {}
        for url in start_order:
            it = by_url[url]
            t0 = time.time()
            mem = MemSampler(os.getpid()) if url in BIGS else None
            if mem:
                mem.__enter__()
            if url == LIVE_URL:
                live_state["t0"] = time.time()
            if url == "subs.vtt":
                pp.locator(f'.entry[data-id="{it["id"]}"] [data-action="start"]').click()
            else:
                sw.evaluate("(id) => globalThis.__streamdl.start(id)", it["id"])
            timeout_ms = 300_000 if url in BIGS else 60_000
            try:
                final = sw.evaluate(f"(id) => globalThis.__streamdl.waitFor(id, 'COMPLETED', {timeout_ms})", it["id"])
                check(True, f"{url}: COMPLETED in {time.time() - t0:.1f}s")
            except Exception as e:
                check(False, f"{url}: COMPLETED", str(e)[:200])
            finally:
                if mem:
                    mem.__exit__(None, None, None)
                    big_growth[url] = mem.growth()
                    big_mem[url] = mem
        for label, url in (("dashdrm", DRM_URL), ("sampleaes", SAMPLEAES_URL)):
            if url not in by_url:
                continue
            sw.evaluate("(id) => globalThis.__streamdl.start(id)", by_url[url]["id"])
            try:
                sw.evaluate("(id) => globalThis.__streamdl.waitFor(id, 'FAILED', 10000)", by_url[url]["id"])
                err_ = sw.evaluate("(id) => globalThis.__streamdl.get(id)", by_url[url]["id"])["error"]
                check("Protected by DRM, cannot be downloaded" in err_, f"{label}: download refused (FAILED) with the plain reason, nothing fetched", err_)
            except Exception as e:
                check(False, f"{label}: download refused (FAILED)", str(e)[:200])
        pp.close()
        try:
            scratch = sw.evaluate("() => globalThis.__streamdl.scratch()")
        except Exception as e:
            scratch = "no scratch API: " + str(e)[:100]
        check(scratch == [], "scratch directories are removed once the downloads are finished", str(scratch))
        dls = sw.evaluate("() => globalThis.__streamdl.downloads()")
        print("  chrome.downloads:", [(d["id"], os.path.basename(d["filename"]), d["state"], d.get("fileSize")) for d in dls])
        check(len(dls) == len(start_order) and all(d["state"] == "complete" for d in dls),
              "one finished browser download per item (not the DRM ones; the hlssubs subtitle is in its MP4)", str(len(dls)))

        # Playwright can rename downloads to GUIDs. Then the start order identifies them.
        files = [d["filename"] for d in sorted(dls, key=lambda d: d["id"])]
        names = [os.path.basename(f) for f in files]
        print("  files:", names)

        per_item = list(zip(start_order, files))
        for url, f in per_item:
            if url == "akamai/master.m3u8":
                verify_media(f, "akamai (video .ts + audio .aac)", 180, True)
            elif url == "std/master.m3u8":
                verify_media(f, "std, low quality chosen (fMP4 + audio rendition)", 90, True)
            elif url == "std/master2.m3u8":
                verify_media(f, "std2, default quality", 180, True)
            elif url == "plain.mp4":
                verify_media(f, "plain mp4", 180, True)
            elif url == DASH["dashnum"]:
                verify_media(f, "dashnum ($Number$ template, nested BaseURL, separate audio)", 180, True)
            elif url == DASH["dashtl"]:
                verify_media(f, "dashtl ($Time$ + SegmentTimeline, 10 segments: chunked)", 180, True, 9.5, 10.5)
            elif url == DASH["dashsb"]:
                verify_media(f, "dashsb (SegmentBase indexRange, byte ranges)", 180, True, 9.5, 10.5)
            elif url == DASH["dashlist"]:
                verify_media(f, "dashlist (SegmentList)", 180, True)
            elif url == DASH["dashmp"]:
                verify_media(f, "dashmp (two Periods concatenated)", 180, True, 7.5, 8.5)
                verify_continuous(f, "dashmp", 200)
            elif url == HLS3["aes"]:
                verify_media(f, "aes (AES-128, IV from media sequence 5.., 10 x 1 s: chunked)", 180, True, 9.5, 10.5)
                verify_continuous(f, "aes", 250)
            elif url == HLS3["aesiv"]:
                verify_media(f, "aesiv (AES-128, explicit IV, key in another directory)", 180, True)
            elif url == HLS3["brts"]:
                verify_media(f, "brts (EXT-X-BYTERANGE into one .ts)", 180, True)
            elif url == HLS3["brfmp4"]:
                verify_media(f, "brfmp4 (EXT-X-MAP and segments as byte ranges of one fMP4)", 180, True)
            elif url == HLS3["disc"]:
                verify_media(f, "disc (EXT-X-DISCONTINUITY, timestamps restart)", 180, True, 7.5, 8.5)
                verify_continuous(f, "disc", 200)
            elif url == SUBS_URL:
                verify_media(f, "hlssubs (video with subtitle renditions)", 180, True)
                # X-TIMESTAMP-MAP applied, the cue repeated in two segments kept once.
                check_embedded_subs(f, "hlssubs (English rendition embedded)", "eng", SUBS_CUES)
            elif url == LIVE_URL:
                verify_media(f, f"live (sliding window of {LIVE_WINDOW}, recorded until EXT-X-ENDLIST)", 180, True, LIVE_SEGMENTS - 0.6, LIVE_SEGMENTS + 0.6)
                verify_continuous(f, "live", LIVE_SEGMENTS * 25)
            elif url == "subs.vtt":
                check(open(f, errors="replace").read().startswith("WEBVTT"), "vtt saved unchanged")
            elif url in BIGS:
                label = "big" if url == BIG_URL else "bigav"
                verify_media(f, f"{label} (720p, 40 segments, remuxed{', separate audio' if url == BIGAV_URL else ''})", 720, True, 385.0, 405.0)
                size = os.path.getsize(f)
                if url not in big_growth:
                    check(False, f"{label}: memory was measured", "the download did not run")
                else:
                    g, m = big_growth[url], big_mem[url]
                    print(f"  {label} by process type (peak growth MB): " + ", ".join(f"{k} {v:.0f}" for k, v in sorted(m.by_kind().items(), key=lambda kv: -kv[1]) if v >= 5), flush=True)
                    print(f"  {label} baseline MB / peak MB by type: " + ", ".join(f"{k} {m.base.get(k, 0):.0f}/{m.peak[k]:.0f}" for k in sorted(m.peak)), flush=True)
                    print(f"  memory during the {label} download: peak growth {g:.1f} MB, output {size / 2**20:.1f} MB "
                          f"({g / (size / 2**20):.0%} of the output)", flush=True)
                    ok = g < MEM_RATIO * size / 2**20
                    if ok or args.strict_memory:
                        check(ok, f"{label}: peak memory growth below {MEM_RATIO:.0%} of the output size",
                              f"{g:.1f} MB for {size / 2**20:.1f} MB")
                    else:
                        print(f"  KNOWN  {label}: peak memory growth above {MEM_RATIO:.0%} of the output size (use --strict-memory to fail on it)", flush=True)

        print("\n=== trace log")
        logs = sw.evaluate("() => globalThis.__streamdl.logs(5000)")
        saved = [re.search(r" as (.*)$", l).group(1) for l in logs if "downloads.download ->" in l]
        print("  file names requested:", saved)
        for want in ("akamai", "std", "std2", "plainmp4", "vtt", "big", "bigav", *DASH, *HLS3):
            check(any(n.startswith(want) for n in saved), f"saved file name derives from the page title ({want}...)", str(saved))
        check(sum(n.endswith(".mp4") for n in saved) == 6 + len(DASH) + len(HLS3) and sum(n.endswith(".vtt") for n in saved) == 1,
              f"extensions: {6 + len(DASH) + len(HLS3)} .mp4 (HLS and DASH remuxed) and one .vtt (no subtitle side file)", str(saved))
        for name in DASH:
            # The page adds " [done]" to its title when its script has run: a title that comes late is the name (retitle).
            check(any(re.fullmatch(re.escape(name) + r"(_\[done\])?_manifest\.mp4", n) for n in saved), f"{name}: file name is <page title>_<mpd name>.mp4", str(saved))
        errors = [l for l in logs if " - ERROR - " in l]
        check(not errors, "no ERROR lines in the trace log", "\n    " + "\n    ".join(e[:300] for e in errors[:8]))
        check(media_log["denied"] == 0, "no request was refused by the media origin (Referer reached it)",
              f"{media_log['denied']} denied, e.g. {media_log['denied_urls'][:3]}")
        print(f"  media origin served {media_log['ok']} requests with the right Referer; trace has {len(logs)} lines")

    # ------------------------------------------------------------------------------------------ step 5: usability
    def api(fn: str, *a):
        global sw
        try:
            return sw.evaluate(f"(a) => globalThis.__streamdl.{fn}(...a)", list(a))
        except Exception as e:
            # Chromium can stop an idle service worker (seen after a browser restart). Wake it and call again.
            if "has been closed" not in str(e):
                raise
            waker = ctx.new_page()
            waker.goto(f"chrome-extension://{ext_id}/popup.html")
            time.sleep(1.0)
            sw = [w for w in ctx.service_workers if w.url.startswith(f"chrome-extension://{ext_id}/")][-1]
            waker.close()
            print(f"  (service worker woken again for {fn})", flush=True)
            return sw.evaluate(f"(a) => globalThis.__streamdl.{fn}(...a)", list(a))

    def wait_state(iid: int, state: str, timeout_ms: int = 30_000) -> bool:
        try:
            api("waitFor", iid, state, timeout_ms)
            return True
        except Exception:
            return False

    def scratch_empty(timeout: float = 6.0) -> list:
        deadline = time.time() + timeout
        sc = api("scratch")
        while sc and time.time() < deadline:
            time.sleep(0.2)
            sc = api("scratch")
        return sc

    def quiet_network(label: str):
        """Nothing of the throttled download is transferred any more: no transfer open, no byte sent for 2 s."""
        time.sleep(1.0)   # Aborted requests can need time to close.
        b0, r0 = slow["bytes"], slow["requests"]
        time.sleep(2.0)
        check(slow["active"] == 0 and slow["bytes"] == b0 and slow["requests"] == r0, f"{label}: no request left running, nothing transferred afterwards",
              f"active {slow['active']}, {slow['bytes'] - b0} bytes and {slow['requests'] - r0} requests in 2 s")

    def wait_for(cond, timeout: float, step: float = 0.2):
        deadline = time.time() + timeout
        while time.time() < deadline:
            v = cond()
            if v:
                return v
            time.sleep(step)
        return cond()

    def popup(tab_id: int):
        page = ctx.new_page()
        page.on("pageerror", lambda e: FAILURES.append("popup page error: " + str(e)))
        page.goto(f"chrome-extension://{ext_id}/popup.html?tab={tab_id}")
        page.wait_for_selector("#dl-entries")
        time.sleep(0.8)
        return page

    def entry(page, iid: int):
        return page.locator(f'.entry[data-id="{iid}"]')

    def shots_sections():
        """Scenes of the store screenshots (store/AMO.md). Writes PNG files into $STREAMDL_SHOTS. Popups are drawn 1.5 times larger."""
        out = os.environ.get("STREAMDL_SHOTS", "")
        if not out:
            sys.exit("--only-shots needs STREAMDL_SHOTS=<directory>")
        os.makedirs(out, exist_ok=True)
        # The audio rendition of the standard master has a test name. A copy with real names shows in the picker.
        txt = open(os.path.join(args.fixtures, "std", "master.m3u8")).read()
        open(os.path.join(args.fixtures, "std", "master_shot.m3u8"), "w").write(re.sub(r'(TYPE=AUDIO[^\n]*?NAME=")[^"]*', r"\1English", txt))
        Z = 1.5

        def add(key: str, rel: str, mime: str, name: str):
            """A page with a title, and a stream on it. The file name must come from the title; then it is renamed (spaces)."""
            pg = ctx.new_page()
            url = f"http://{PAGE_HOST}:{page_port}/det.html?k=shot-{key}"
            pg.goto(url)
            tab = api("tabIdOf", f"k=shot-{key}")
            time.sleep(1.0)
            api("detect", M + rel, mime, tab, url)
            it = wait_for(lambda: next((i for i in listing() if i["url"] == M + rel and i["tabId"] == tab and i["state"] == 1), None), 15)
            if not check(it is not None, f"shots {key}: listed"):
                return pg, tab, None
            check(it["fileName"].startswith(SHOT_TITLES[key].replace(" ", "_")), f"shots {key}: file name comes from the page title", it["fileName"])
            api("rename", it["id"], name)
            return pg, tab, it

        def shot(pp, name: str, scheme: str, keep: int):
            """Screenshot of the popup with its first `keep` items. The popup is zoomed, so the text stays sharp."""
            pp.set_viewport_size({"width": round(460 * Z), "height": 1100})
            pp.emulate_media(color_scheme=scheme)
            pp.evaluate(f"() => {{ document.documentElement.style.zoom = {Z}; }}")
            time.sleep(0.3)
            boxes_ = [pp.locator(".entry:visible").nth(i).bounding_box() for i in range(min(keep, pp.locator(".entry:visible").count()))]
            h = max(b["y"] + b["height"] for b in boxes_) + 12
            pp.screenshot(path=os.path.join(out, name), clip={"x": 0, "y": 0, "width": round(460 * Z), "height": round(h)})

        pages = {}
        # The list shows the newest item first: the HLS item with the pickers is added last.
        for key, rel, mime, name in (("birds", "plain.mp4", "video/mp4", "Forest birds at dawn.mp4"),
                                     ("piano", DRM_URL, "application/dash+xml", "Piano concert in the park.mp4"),
                                     ("tram", "dashnum/manifest.mpd", "application/dash+xml", "City tram ride.mp4"),
                                     ("lake", "std/master_shot.m3u8", "application/x-mpegURL", "Mountain lake timelapse.mp4")):
            pages[key] = add(key, rel, mime, name)
        pg_l, tab_l, lake = pages["lake"]
        pp = popup(tab_l)
        pp.locator("#view-all").click()
        time.sleep(0.5)
        print("  list:", pp.locator(".entry:visible .title").all_inner_texts())
        shot(pp, "popup-streams.png", "light", 4)
        pp.close()

        # Progress: the throttled big playlist, started from its popup entry.
        pg_h, tab_h, big = add("harbour", "slow/" + BIG_URL, "application/x-mpegURL", "Harbour at sunrise.mp4")
        if big:
            pp = popup(tab_h)
            pp.locator("#view-all").click()
            entry(pp, big["id"]).locator('[data-action="start"]').click()
            wait_for(lambda: (api("get", big["id"])["progress"]["percent"] or 0) >= 0.35, 90)
            time.sleep(0.6)
            check(re.search(r"\d+% .* MB/s", entry(pp, big["id"]).locator(".progress-text").inner_text()) is not None, "shots: progress line with speed",
                  entry(pp, big["id"]).locator(".progress-text").inner_text())
            print("  list:", pp.locator(".entry:visible .title").all_inner_texts())
            shot(pp, "popup-progress-light.png", "light", 3)
            shot(pp, "popup-progress-dark.png", "dark", 3)
            api("cancel", big["id"])
            wait_state(big["id"], "IDLE", 10_000)
            pp.close()
            api("remove", big["id"])
            check(scratch_empty() == [], "shots: scratch directory removed")
            quiet_network("shots")

        # Error: segments that answer 404.
        flaky["fail"] = True
        pg_m, tab_m, mk = add("market", "flaky/" + HLS3["disc"], "application/x-mpegURL", "Street market walk.mp4")
        if mk:
            pp = popup(tab_m)
            pp.locator("#view-all").click()
            entry(pp, mk["id"]).locator('[data-action="start"]').click()
            check(wait_state(mk["id"], "FAILED", 20_000), "shots: segments answering 404 -> FAILED")
            time.sleep(0.6)
            # The message has the test address of the segment. The screenshot shows a plain one.
            pp.evaluate("() => { const e = document.querySelector('.entry .error'); const n = e.textContent.match(/Segment (\\d+)/)[1]; e.textContent = e.textContent.replace(/\\(http[^)]*\\)/, `(https://cdn.example.test/video/segment-${n.padStart(3, '0')}.ts)`); }")
            shot(pp, "popup-error.png", "light", 3)
            pp.close()
        flaky["fail"] = False

        op = ctx.new_page()
        op.set_viewport_size({"width": 700, "height": 900})
        op.goto(f"chrome-extension://{ext_id}/options.html")
        time.sleep(0.8)
        # The top of the page: the saving and download settings (the rest is long lists).
        op.screenshot(path=os.path.join(out, "options.png"), clip={"x": 0, "y": 0, "width": 700, "height": op.locator("fieldset").nth(1).bounding_box()["y"]
                                                                  + op.locator("fieldset").nth(1).bounding_box()["height"] + 16})
        op.close()
        for pg_ in (pg_l, pg_h, pg_m):
            pg_.close()

    if args.only_shots:
        shots_sections()
        ctx.close()
        shutil.rmtree(profile, ignore_errors=True)
        shutil.rmtree(dl_dir, ignore_errors=True)
        print("\n" + ("ALL PASSED" if not FAILURES else f"{len(FAILURES)} FAILED:\n  - " + "\n  - ".join(FAILURES)))
        sys.exit(1 if FAILURES else 0)

    print("\n=== detection beyond network requests (content script, per tab)")
    sw.evaluate("() => globalThis.__streamdl.clearLogs()")
    denied0 = media_log["denied"]

    def tab_items(tab_id: int) -> dict:
        return {i["url"][len(M):]: i for i in listing() if i["tabId"] == tab_id}

    def det_page(pg, key: str, expect: set, tab_id=None):
        pg.goto(f"http://127.0.0.1:{page_port}/det.html?k={key}")
        try:
            pg.wait_for_function("document.title.includes('[')", timeout=15_000)
        except Exception:
            pass
        check("[done]" in pg.title(), f"det {key}: page script ran", pg.title())
        if tab_id is None:
            tab_id = sw.evaluate("(p) => globalThis.__streamdl.tabIdOf(p)", f"det.html?k={key}")
        deadline = time.time() + 10
        while time.time() < deadline and set(tab_items(tab_id)) != expect:
            time.sleep(0.2)
        time.sleep(2.5)   # Wait for unwanted items.
        got = tab_items(tab_id)
        check(set(got) == expect, f"det {key}: tab lists exactly {sorted(expect) or 'nothing'}", str(sorted(got)))
        badge = sw.evaluate("(t) => globalThis.__streamdl.badge(t)", tab_id)
        check(badge == (str(len(expect)) if expect else ""), f"det {key}: badge shows {len(expect) or 'nothing'}", repr(badge))
        return tab_id, got

    # Navigation must remove the items of the old page.
    pg = ctx.new_page()
    tid, got = det_page(pg, "plain", {"det/a.mp4"})
    a = got.get("det/a.mp4")
    if a:
        check(a["type"] == "VIDEO_FILE" and a["via"] == "dom", "det plain: <video preload=none> found in the DOM (VIDEO_FILE)", f"{a['type']} {a['via']}")
        check(a["fileName"].startswith("OG_Plain_Title_"), "det plain: file name from og:title", a["fileName"])
    det_page(pg, "source", {"det/b.mp4"}, tid)
    check("det/a.mp4" not in {i["url"][len(M):] for i in listing()}, "navigation: the previous page's item is removed from the list")
    pg.close()
    det = {}
    for key, expect in (("dynamic", {"det/c.mp4"}), ("iframe", {"det/d.mp4"}), ("audio", {"det/e.mp3"}),
                        ("mse", {"std/master.m3u8"}), ("tracking", set()), ("drm", {"disc/index.m3u8"}),
                        ("replace", {"disc/index.m3u8"})):
        pg = ctx.new_page()
        det[key] = det_page(pg, key, expect)
        pg.close()
    au = det["audio"][1].get("det/e.mp3")
    if au:
        check(au["type"] == "AUDIO_FILE", "det audio: typed AUDIO_FILE", au["type"])
    ms = det["mse"][1].get("std/master.m3u8")
    if ms:
        check(ms["type"] == "VIDEO_M3U8_REMOTE" and not ms["drm"], "det mse: the master playlist (not the blob, not the fragment), no DRM mark", f"{ms['type']} drm={ms['drm']}")
    tabs_state = sw.evaluate("() => globalThis.__streamdl.tabs()")
    check(det["mse"][0] in tabs_state["mse"], "det mse: the tab is known as a MediaSource page", str(tabs_state))
    dr = det["drm"][1].get("disc/index.m3u8")
    if dr:
        check(dr["drm"] is True, "det drm: stream of an EME page marked drm", str(dr.get("drm")))
    others = [i for i in listing() if i["tabId"] not in (det["drm"][0],) and i.get("drm") and i["url"][len(M):] not in (DRM_URL, SAMPLEAES_URL)]
    check(not others, "det: no other item marked drm", str([i["url"] for i in others]))
    fr = det["iframe"][1].get("det/d.mp4")
    if fr:
        sw.evaluate("(id) => globalThis.__streamdl.start(id)", fr["id"])
        try:
            sw.evaluate("(id) => globalThis.__streamdl.waitFor(id, 'COMPLETED', 60000)", fr["id"])
            check(True, "det iframe: the video found in the iframe downloads (Referer = frame URL)")
            dl = [d for d in sw.evaluate("() => globalThis.__streamdl.downloads()") if d["state"] == "complete"]
            newest = max(dl, key=lambda d: d["id"])["filename"]
            verify_media(newest, "det iframe video", 180, True)
        except Exception as e:
            check(False, "det iframe: download COMPLETED", str(e)[:200])
    logs2 = sw.evaluate("() => globalThis.__streamdl.logs(5000)")
    errors = [l for l in logs2 if " - ERROR - " in l]
    check(not errors, "detection: no ERROR lines in the trace log", "\n    " + "\n    ".join(e[:300] for e in errors[:8]))
    check(media_log["denied"] == denied0, "detection: no request refused by the media origin", str(media_log["denied_urls"][-3:]))

    print("\n=== HLS master with a video playlist in many audio groups (real sites: Apple examples, Akamai live)")
    m3_page = f"http://127.0.0.1:{page_port}/det.html?k=tracking&m=3"
    m3pg = ctx.new_page()
    m3pg.goto(m3_page)
    m3_tab = sw.evaluate("(p) => globalThis.__streamdl.tabIdOf(p)", "k=tracking&m=3")
    sw.evaluate("([u, t, r]) => globalThis.__streamdl.detect(u, 'application/x-mpegURL', t, r)", [M + "std/master3.m3u8", m3_tab, m3_page])
    m3 = None
    for _ in range(75):
        m3 = next((i for i in listing() if i["url"] == M + "std/master3.m3u8" and i["state"] == 1), None)
        if m3:
            break
        time.sleep(0.2)
    if check(m3 is not None, "master3: listed"):
        q = m3["qualities"]
        check(q["video"] == ["180p 400k", "90p 150k"], "master3: one quality for each video playlist (no copy for each audio group, no backup)", str(q["video"]))
        check(q["audio"] == ["English (AAC)", "English (AC-3)", "English (E-AC-3)", "None"], "master3: one audio name in three groups, named by codec", str(q["audio"]))
        check(m3["selected"]["audio"] == 0, "master3: the AAC audio preselected", str(m3["selected"]))
        sw.evaluate("([u, t, r]) => globalThis.__streamdl.detect(u, 'application/x-mpegURL', t, r)", [M + "std/iframes.m3u8", m3_tab, m3_page])
        time.sleep(2)
        check(not any(i["url"] == M + "std/iframes.m3u8" for i in listing()), "master3: the I-frame playlist of the master is no item")
    m3pg.close()

    # ------------------------------------------------------------- step 5: history and recovery after a restart
    def ext_worker_targets(cdp):
        return [t for t in cdp.send("Target.getTargets")["targetInfos"] if t["type"] == "service_worker" and ext_id in t["url"]]

    def restart_worker(label: str):
        """Stops the service worker as Chromium does when it is idle. Returns the new worker (woken by engine signals)."""
        global sw
        sw.evaluate("() => { globalThis.__testMarker = 1; }")
        helper = ctx.new_page()
        cdp = ctx.new_cdp_session(helper)
        try:
            for t in ext_worker_targets(cdp):
                cdp.send("Target.closeTarget", {"targetId": t["targetId"]})
            time.sleep(1.0)
            # Wake the worker before an evaluate: an evaluate in a stopped worker does not return.
            helper.goto(f"chrome-extension://{ext_id}/popup.html")
            time.sleep(1.0)
            sw = [w for w in ctx.service_workers if w.url.startswith(f"chrome-extension://{ext_id}/")][-1]
            check(sw.evaluate("() => globalThis.__testMarker") is None, f"{label}: the service worker restarted (globals gone)")
        except Exception as e:
            check(False, f"{label}: the service worker restarted", str(e)[:200])
        finally:
            cdp.detach()
            helper.close()

    def slow_item(key: str, rel: str = BIG_URL, mime: str = "application/x-mpegURL"):
        """A page in a new tab and a throttled file (default: the big playlist) listed in it. Returns (page, tab id, item)."""
        pg = ctx.new_page()
        url = f"http://127.0.0.1:{page_port}/det.html?k=tracking&r={key}"
        pg.goto(url)
        pg.wait_for_function("document.title.includes('[')", timeout=15_000)
        tab = api("tabIdOf", f"r={key}")
        api("detect", M + "slow/" + rel, mime, tab, url)
        it = wait_for(lambda: next((i for i in listing() if i["url"] == M + "slow/" + rel and i["tabId"] == tab and i["state"] == 1), None), 15)
        check(it is not None, f"{key}: throttled {rel} listed")
        return pg, tab, it

    def big_bytes(names=None) -> int:
        """Bytes of the big segments (all, or the given names)."""
        return sum(os.path.getsize(os.path.join(big_dir, f)) for f in os.listdir(big_dir) if re.fullmatch(r"s\d{3}\.ts", f) and (names is None or f in names))

    def stored(url: str):
        """The stored record of a running or interrupted download (what a new engine reads)."""
        return next((r for r in api("active") if r["source"] == url), None)

    def kept_done(url: str) -> int:
        r = stored(url)
        return sum(len(t["done"]) for t in r["kept"]["tracks"]) if r and r.get("kept") else 0

    def close_engine():
        """Closes the offscreen document: the engine stops as after a crash. The next call starts a new one."""
        sw.evaluate("() => chrome.offscreen.closeDocument()")

    def resumable(url: str, tab: int, timeout: float = 15):
        """The item of a recovered download, once it is FAILED (with its kept data or without)."""
        return wait_for(lambda: next((i for i in listing() if i["url"] == url and i["tabId"] == tab and i["state"] == 5), None), timeout)

    def newest_file() -> str:
        dls = api("downloads")
        return max(dls, key=lambda d: d["id"])["filename"] if dls else ""

    def duration(path: str) -> float:
        return float(probe(path).get("format", {}).get("duration", 0))

    def drop_file(path: str):
        """Deletes a checked download. /tmp is a small tmpfs, and these files are 50 to 400 MB."""
        try:
            os.remove(path)
        except OSError:
            pass

    def run_to(iid: int, pct: float):
        api("start", iid)
        return wait_for(lambda: (api("get", iid)["progress"]["percent"] or 0) >= pct, 60)

    # Duration of an uninterrupted download of the big playlist (worker restart section).
    ref = {"big": 0.0}

    def new_sections():
        global sw, ctx
        print("\n=== history")
        api("clearLogs")
        hp = ctx.new_page()
        h_tab, h_items = det_page(hp, "links", {"det/f.mp4", "det/e.mp3"})
        hf, he = h_items.get("det/f.mp4"), h_items.get("det/e.mp3")
        page_url = f"http://127.0.0.1:{page_port}/det.html?k=links"
        h0 = len(api("history"))
        if hf and he:
            api("start", hf["id"])
            check(wait_state(hf["id"], "COMPLETED", 30_000), "history: small download COMPLETED")
            hist = wait_for(lambda: len(api("history")) > h0 and api("history"), 5) or []
            h = hist[0] if hist else {}
            check(h.get("state") == "completed" and h.get("url") == M + "det/f.mp4" and h.get("page") == page_url and h.get("fileName") == hf["fileName"]
                  and h.get("size", 0) > 0 and abs(h.get("date", 0) / 1000 - time.time()) < 60 and h.get("downloadId") is not None and h.get("title"),
                  "history: completed download stored (title, url, page, date, size, file name, download id)", str(h)[:300])
        _, _, sl = slow_item("hist")
        if sl:
            run_to(sl["id"], 0.05)
            api("cancel", sl["id"])
            check(wait_for(lambda: api("history")[0]["state"] == "cancelled" and api("history")[0]["url"] == M + "slow/" + BIG_URL, 5),
                  "history: cancelled download stored", str(api("history")[:1])[:200])
            api("remove", sl["id"])
        flaky["fail"] = True
        api("detect", M + "flaky/" + HLS3["disc"], "application/x-mpegURL", h_tab, page_url)
        fl = wait_for(lambda: next((i for i in listing() if i["url"] == M + "flaky/" + HLS3["disc"] and i["tabId"] == h_tab and i["state"] == 1), None), 15)
        if fl:
            api("start", fl["id"])
            wait_state(fl["id"], "FAILED", 20_000)
            hist = api("history")
            check(hist[0]["state"] == "failed" and "HTTP 404" in hist[0]["error"], "history: failed download stored with its error", str(hist[:1])[:200])
            api("remove", fl["id"])
        flaky["fail"] = False
        new_hist = api("history")[:len(api("history")) - h0]
        check(not any(h["url"] == M + "det/e.mp3" for h in new_hist), "history: items that were not downloaded are not stored", str(new_hist)[:300])

        pp = popup(h_tab)
        pp.locator("#view-history").click()
        hist = api("history")
        rows = pp.locator("#history .history-entry")
        check(pp.locator("#history").is_visible() and pp.locator("#dl-entries").is_hidden() and rows.count() == len(hist),
              "popup: 'History' view lists every stored entry", f"{rows.count()} of {len(hist)}")
        first = rows.nth(0)
        check(first.locator(".tag-failed").is_visible() and "HTTP 404" in first.locator(".error").inner_text(), "popup history: newest first, failed entry shows its error")
        done = pp.locator(f'#history .history-entry[data-state="COMPLETED"]').first
        check(done.locator('[data-action="show"]').is_visible() and done.locator('[data-action="redownload"]').is_visible(),
              "popup history: completed entry offers 'Show file' and 'Download again'")
        check(done.locator('[data-action="open-file"]').is_hidden(), "popup history: no 'Open' on Chromium (needs the downloads.open permission)")
        check(pp.locator("#clearHistory").is_visible() and pp.locator("#clearButton").is_hidden(), "popup history: 'clear history' replaces 'clear list'")
        unnamed = pp.evaluate("""() => [...document.querySelectorAll('button, select, input')].filter(b => b.offsetParent !== null)
            .filter(b => !(b.getAttribute('aria-label') || b.title || b.textContent.trim())).map(b => b.outerHTML.slice(0, 80))""")
        check(unnamed == [], "popup history: every visible control has a label", str(unnamed))
        n_before = len(hist)
        pp.locator('#history .history-entry[data-state="CANCELLED"] [data-action="remove"]').first.click()
        check(wait_for(lambda: len(api("history")) == n_before - 1 and rows.count() == n_before - 1, 3),
              "popup history: remove one entry", str(len(api("history"))))
        # Download again: the item of the tab was cleared, so a new item comes from the history entry.
        api("remove", hf["id"]) if hf else None
        saves0 = sum(1 for l in api("logs", 5000) if "downloads.download ->" in l)
        pp.locator('#history .history-entry[data-state="COMPLETED"] [data-action="redownload"]').first.click()
        again = wait_for(lambda: next((i for i in listing() if i["url"] == M + "det/f.mp4" and i["via"] == "history"), None), 10)
        check(again is not None and again["tabId"] == -1, "popup history: 'Download again' lists the item again", str(again)[:200])
        if again:
            check(wait_state(again["id"], "COMPLETED", 30_000), "history: download again -> COMPLETED (Referer of the stored page accepted)")
            check(api("get", again["id"])["fileName"] == hf["fileName"], "history: download again keeps the stored file name", api("get", again["id"])["fileName"])
            check(sum(1 for l in api("logs", 5000) if "downloads.download ->" in l) == saves0 + 1, "history: download again saves one file")
        if os.environ.get("STREAMDL_SHOTS"):
            pp.screenshot(path=os.path.join(os.environ["STREAMDL_SHOTS"], "popup-history.png"), full_page=True)
        pp.locator("#clearHistory").click()
        check(wait_for(lambda: api("history") == [], 3), "popup history: clear removes all entries")
        check(rows.count() == 0 and pp.locator("#empty").is_visible(), "popup history: empty history shows the hint")
        pp.close()

        op = ctx.new_page()
        op.goto(f"chrome-extension://{ext_id}/options.html")
        op.wait_for_selector("#keepHistory")
        check(op.locator("#keepHistory").is_checked(), "options: 'keep history' on by default")
        api("start", again["id"]) if again else None
        wait_state(again["id"], "COMPLETED", 30_000) if again else None
        check(wait_for(lambda: len(api("history")) == 1, 3), "history: new entry after a download")
        op.locator("#keepHistory").uncheck()
        check(wait_for(lambda: api("history") == [] and api("settings")["keepHistory"] is False, 3), "options: 'keep history' off deletes the history")
        if again:
            api("start", again["id"])
            wait_state(again["id"], "COMPLETED", 30_000)
            time.sleep(0.5)
            check(api("history") == [], "history: nothing stored while 'keep history' is off")
        op.locator("#keepHistory").check()
        time.sleep(0.3)
        op.close()
        if again:
            api("remove", again["id"])
        hp.close()

        print("\n=== recovery: service worker restart during a download")
        slow["fast"] = False
        pg1, t1, it1 = slow_item("sw")
        if it1:
            pp = popup(t1)
            dls0 = len(api("downloads"))
            run_to(it1["id"], 0.1)
            restart_worker("worker restart")
            check(api("get", it1["id"])["state"] in (2, 3), "worker restart: the download still runs in the engine", str(api("get", it1["id"])["state"]))
            p0 = api("get", it1["id"])["progress"]["doneBytes"]
            check(wait_for(lambda: api("get", it1["id"])["progress"]["doneBytes"] > p0, 10), "worker restart: progress goes on")
            slow["fast"] = True
            check(wait_state(it1["id"], "COMPLETED", 120_000), "worker restart: the download COMPLETED")
            dls = api("downloads")
            check(len(dls) == dls0 + 1, "worker restart: one file saved", str(len(dls) - dls0))
            if len(dls) == dls0 + 1:
                verify_media(max(dls, key=lambda d: d["id"])["filename"], "download across a worker restart", 720, True, 385.0, 405.0)
                ref["big"] = duration(newest_file())
                drop_file(newest_file())
            check(wait_for(lambda: entry(pp, it1["id"]).locator(".tag-done").is_visible(), 5), "worker restart: the open popup connects again and shows 'Completed'")
            check(api("history")[0]["state"] == "completed" and api("history")[0]["url"] == M + "slow/" + BIG_URL, "worker restart: history entry of the download")
            check(scratch_empty() == [], "worker restart: no scratch left", str(api("scratch")))
            pp.close()
            # The new worker must not reuse the ids of the session rules (Referer) of the old one.
            api("remove", it1["id"])
            slow["fast"] = False
            restart_worker("worker restart while idle")
            _, _, it1b = slow_item("sw2")
            if it1b:
                slow["fast"] = True
                api("start", it1b["id"])
                # The big file is 1.4 GB: on a slow disk it needs more than 60 s, as the first download above (120 s).
                check(wait_state(it1b["id"], "COMPLETED", 120_000), "worker restart: a new download after the restart COMPLETED (Referer rule set)",
                      str({k: api("get", it1b["id"]).get(k) for k in ("state", "error", "progress")})[:300])
                api("remove", it1b["id"])
        pg1.close()

        print("\n=== recovery: engine restart (offscreen document closed) during a download")
        slow["fast"] = False
        big = M + "slow/" + BIG_URL
        pg2, t2, it2 = slow_item("eng")
        if it2:
            n_hist0 = len(api("history"))
            run_to(it2["id"], 0.1)
            check(wait_for(lambda: kept_done(big) >= 3, 30), "engine restart: complete segments are stored with the running download", str(stored(big))[:300])
            rec0 = stored(big)
            check(rec0 is not None and rec0["state"] in ("STARTED", "INITIALIZING") and rec0["kept"]["scratch"] in api("scratch"),
                  "engine restart: the stored state names the scratch directory", str(rec0)[:300])
            close_engine()
            rec = resumable(big, t2)
            items = [i for i in listing() if i["url"] == big and i["tabId"] == t2]
            check(len(items) == 1 and rec is not None and rec["error"].startswith("Interrupted, can resume") and (rec["kept"] or {}).get("done", 0) >= 3,
                  "engine restart: the download comes back as 'Interrupted, can resume (N of M segments, X MB kept)'", str(items)[:300])
            scratch_dir = rec0["kept"]["scratch"] if rec0 else ""
            check(scratch_dir in api("scratch"), "engine restart: the scratch of the interrupted download is kept", str(api("scratch")))
            quiet_network("engine restart")
            check(len(api("history")) == n_hist0, "engine restart: no history entry for the interruption", str(api("history")[:1])[:200])
            if rec and rec["kept"]:
                check(rec["kept"]["total"] == 40 and f"{rec['kept']['done']} of 40 segments" in rec["error"], "engine restart: N of M segments in the message", rec["error"])
                check(rec["fileName"] == it2["fileName"], "engine restart: file name kept", rec["fileName"])
                pp = popup(t2)
                e2 = entry(pp, rec["id"])
                check(e2.locator(".tag-failed").is_visible() and e2.locator('[data-action="retry"]').is_visible()
                      and e2.locator('[data-action="retry"]').inner_text().strip() == "Resume" and "can resume" in e2.locator(".error").inner_text(),
                      "popup: interrupted download shows the kept segments and 'Resume'", e2.locator(".error").inner_text())
                pp.close()
                # A segment file cut as by a crash during its write: the next engine does not count it, Resume fetches it again.
                files = api("scratchFiles", scratch_dir)
                first = stored(big)["kept"]["tracks"][0]["done"][0]
                api("scratchCut", scratch_dir, f"{first[1]}.seg", first[2] // 2)
                close_engine()
                rec2 = resumable(big, t2)
                check(rec2 is not None and rec2["kept"] is not None and rec2["kept"]["done"] == rec["kept"]["done"] - 1,
                      "engine restart again: the item stays resumable, the cut segment is not counted", str(rec2)[:300])
                check(len(api("history")) == n_hist0, "engine restart again: no history entry")
                kept_bytes = sum(d[3] for t in stored(big)["kept"]["tracks"] for d in t["done"] if files.get(f"{d[1]}.seg") == d[2] and d[1] != first[1])
                pp = popup(t2)
                slow["fast"] = True
                dls0 = len(api("downloads"))
                b0 = slow["bytes"]
                if rec2:
                    entry(pp, rec2["id"]).locator('[data-action="retry"]').click()
                    check(wait_state(rec2["id"], "COMPLETED", 120_000), "engine restart: Resume from the popup -> COMPLETED")
                    sent = slow["bytes"] - b0
                    remaining = big_bytes() - kept_bytes
                    check(abs(sent - remaining) < 64 * 1024, "engine restart: Resume fetches only the missing segments (and the cut one)",
                          f"sent {sent / 1e6:.1f} MB, missing {remaining / 1e6:.1f} MB, all {big_bytes() / 1e6:.1f} MB")
                    check(any("1 fetched again" in l for l in api("logs", 5000)), "engine restart: the cut segment is fetched again")
                    dls = api("downloads")
                    if check(len(dls) == dls0 + 1, "engine restart: one file saved after Resume"):
                        verify_media(newest_file(), "resumed download", 720, True, 385.0, 405.0)
                        if ref["big"]:
                            check(abs(duration(newest_file()) - ref["big"]) < 0.05, "engine restart: same duration as an uninterrupted download",
                                  f"{duration(newest_file()):.3f} vs {ref['big']:.3f}")
                        drop_file(newest_file())
                    hist = api("history")
                    check(len(hist) == n_hist0 + 1 and hist[0]["state"] == "completed" and hist[0]["url"] == big,
                          "engine restart: one history entry, at the end (completed)", str(hist[:2])[:300])
                    check(api("active") == [], "engine restart: nothing stored as running after the resume", str(api("active"))[:200])
                    check(scratch_empty() == [], "engine restart: scratch removed after the resume")
                    api("remove", rec2["id"])
                pp.close()
        pg2.close()

        print("\n=== recovery: the playlist changed before the resume")
        slow["fast"] = False
        changed["on"] = False
        chg = M + "slow/big/changing.m3u8"
        pgc, tc, itc = slow_item("chg", "big/changing.m3u8")
        if itc:
            run_to(itc["id"], 0.05)
            wait_for(lambda: kept_done(chg) >= 1, 30)
            close_engine()
            recc = resumable(chg, tc)
            check(recc is not None and recc["kept"] is not None, "changed playlist: interrupted download is resumable", str(recc)[:200])
            quiet_network("changed playlist")
            changed["on"] = True
            slow["fast"] = True
            b0 = slow["bytes"]
            if recc:
                api("start", recc["id"])
                check(wait_state(recc["id"], "COMPLETED", 120_000), "changed playlist: download COMPLETED")
                done = api("get", recc["id"])
                check(done["notice"] == "changed", "changed playlist: the item tells that it started from zero", str(done.get("notice")))
                sent = slow["bytes"] - b0
                check(abs(sent - big_bytes([f"s{i:03d}.ts" for i in range(35)])) < 64 * 1024, "changed playlist: all 35 segments fetched again (from zero)",
                      f"{sent / 1e6:.1f} MB")
                verify_media(newest_file(), "changed playlist", 720, True, 345.0, 355.0)
                drop_file(newest_file())
                pp = popup(tc)
                check("playlist changed" in entry(pp, recc["id"]).locator(".error").inner_text(), "popup: the item tells 'The playlist changed ... from zero'")
                pp.close()
                check(scratch_empty() == [], "changed playlist: no scratch left", str(api("scratch")))
                api("remove", recc["id"])
        changed["on"] = False
        pgc.close()

        print("\n=== recovery: a plain file continues with Range")
        slow["fast"] = False
        plain = M + "slow/big/bigplain.mp4"
        plain_path = os.path.join(big_dir, "bigplain.mp4")
        plain_size = os.path.getsize(plain_path)
        pgp, tp, itp = slow_item("plain", "big/bigplain.mp4", "video/mp4")
        if itp:
            run_to(itp["id"], 0.2)
            check(wait_for(lambda: ((stored(plain) or {}).get("kept") or {}).get("file") is not None, 10),
                  "plain file: the part file and its validators are stored", str(stored(plain))[:300])
            close_engine()
            recp = resumable(plain, tp)
            check(recp is not None and recp["kept"] is not None and recp["kept"]["bytes"] > 0 and recp["error"].startswith("Interrupted, can resume"),
                  "plain file: resumable with the bytes kept", str(recp)[:300])
            quiet_network("plain file")
            if recp and recp["kept"]:
                part = recp["kept"]["bytes"]
                slow["fast"] = True
                b0 = slow["bytes"]
                n_ranges = len(media_log["ranges"])
                api("start", recp["id"])
                check(wait_state(recp["id"], "COMPLETED", 60_000), "plain file: Resume -> COMPLETED")
                ranges = [r for p_, r in media_log["ranges"][n_ranges:] if p_ == "/slow/big/bigplain.mp4" and r]
                check(ranges == [f"bytes={part}-"], "plain file: one Range request from the kept byte count", f"{ranges} kept {part}")
                sent = slow["bytes"] - b0
                check(abs(sent - (plain_size - part)) < 1024, "plain file: only the rest is fetched", f"sent {sent}, rest {plain_size - part}")
                f = newest_file()
                check(os.path.getsize(f) == plain_size and open(f, "rb").read() == open(plain_path, "rb").read(),
                      "plain file: the saved file is identical to the original")
                drop_file(f)
                # A new file on the server (other ETag): the part file is of no use, the file starts again.
                slow["fast"] = False
                api("start", recp["id"])
                wait_for(lambda: (api("get", recp["id"])["progress"]["percent"] or 0) >= 0.1, 30)
                close_engine()
                recq = resumable(plain, tp)
                quiet_network("plain file again")
                slow["etag_salt"] = "-new"
                slow["fast"] = True
                b0 = slow["bytes"]
                n_ranges = len(media_log["ranges"])
                if recq:
                    api("start", recq["id"])
                    check(wait_state(recq["id"], "COMPLETED", 60_000), "plain file, new ETag: download COMPLETED")
                    ranges = [r for p_, r in media_log["ranges"][n_ranges:] if p_ == "/slow/big/bigplain.mp4" and r]
                    check(ranges == [] and abs(slow["bytes"] - b0 - plain_size) < 1024, "plain file, new ETag: the file starts again (no Range)",
                          f"{ranges} sent {slow['bytes'] - b0}")
                    check(os.path.getsize(newest_file()) == plain_size, "plain file, new ETag: full file saved")
                    drop_file(newest_file())
                    api("remove", recq["id"])
                slow.pop("etag_salt", None)
            check(scratch_empty() == [], "plain file: no scratch left", str(api("scratch")))
        pgp.close()

        print("\n=== recovery: limit of the kept data, clear button, cancel")

        def kept_all() -> int:
            return sum(len(t["done"]) for r in api("active") if r.get("kept") for t in r["kept"]["tracks"])

        slow["fast"] = False
        pga, ta, ita = slow_item("capA")
        pgb, tb, itb = slow_item("capB")
        if ita and itb:
            run_to(ita["id"], 0.05)
            wait_for(lambda: kept_all() >= 1, 30)
            api("pause", ita["id"])
            wait_state(ita["id"], "PAUSED", 10_000)
            a_done = kept_all()
            run_to(itb["id"], 0.05)
            wait_for(lambda: kept_all() > a_done, 30)
            close_engine()
            ra, rb = resumable(big, ta), resumable(big, tb)
            check(ra is not None and rb is not None and ra["kept"] is not None and rb["kept"] is not None,
                  "limit: the paused and the running download are both kept", f"{ra} {rb}"[:300])
            quiet_network("limit")
            if ra and rb and ra["kept"] and rb["kept"]:
                op = ctx.new_page()
                op.goto(f"chrome-extension://{ext_id}/options.html")
                op.wait_for_selector("#keepPartialMB")
                check(wait_for(lambda: "Kept partial downloads: 2" in op.locator("#keptInfo").inner_text(), 5),
                      "options: 'Kept partial downloads' shows the two downloads", op.locator("#keptInfo").inner_text())
                sizes = [sum(api("scratchFiles", r["kept"]["scratch"]).values()) for r in api("active") if r.get("kept")]
                cap = max(sizes) // 2**20 + 1
                check(len(sizes) == 2 and sum(sizes) > cap * 2**20, "limit: both together are larger than the limit for the test", str(sizes))
                op.locator("#keepPartialMB").fill(str(cap))
                op.locator("#keepPartialMB").dispatch_event("change")
                check(wait_for(lambda: api("settings")["keepPartialMB"] == cap, 3), "options: the limit is stored", str(api("settings")["keepPartialMB"]))
                close_engine()
                ra2, rb2 = resumable(big, ta), resumable(big, tb)
                check(ra2 is not None and ra2["kept"] is None and ra2["error"].startswith("Interrupted:") and rb2 is not None and rb2["kept"] is not None,
                      "limit: the oldest kept data (the paused download) is removed, the newest stays", f"A {ra2 and ra2['kept']} B {rb2 and rb2['kept']}")
                check(len(api("scratch")) == 1, "limit: one scratch directory left", str(api("scratch")))
                check(wait_for(lambda: "Kept partial downloads: 1" in op.locator("#keptInfo").inner_text(), 5),
                      "options: the count follows", op.locator("#keptInfo").inner_text())
                op.locator("#clearKept").click()
                check(wait_for(lambda: api("scratch") == [] and all(i["kept"] is None for i in listing() if i["url"] == big), 5),
                      "options: 'Delete kept partial downloads' removes the scratch and the resume data", str(api("scratch")))
                check(wait_for(lambda: op.locator("#clearKept").is_disabled() and "Kept partial downloads: 0" in op.locator("#keptInfo").inner_text(), 5),
                      "options: nothing kept, the button is off", op.locator("#keptInfo").inner_text())
                op.locator("#keepPartialMB").fill("2048")
                op.locator("#keepPartialMB").dispatch_event("change")
                wait_for(lambda: api("settings")["keepPartialMB"] == 2048, 3)
                op.close()
                # Cancel of an interrupted download removes its kept data. The history gets one entry.
                n_hist = len(api("history"))
                if ra2:
                    run_to(ra2["id"], 0.05)
                    wait_for(lambda: kept_all() >= 1, 30)
                    close_engine()
                    rc = resumable(big, ta)
                    check(rc is not None and rc["kept"] is not None and len(api("scratch")) == 1, "cancel: the download is interrupted with kept data", str(rc)[:200])
                    quiet_network("cancel kept")
                    if rc:
                        api("cancel", rc["id"])
                        check(scratch_empty() == [], "cancel: the kept scratch is removed", str(api("scratch")))
                        check(api("get", rc["id"])["kept"] is None and not any(r.get("kept") for r in api("active")), "cancel: no resume data left",
                              str(api("active"))[:200])
                        hist = api("history")
                        check(len(hist) == n_hist + 1 and hist[0]["state"] == "cancelled", "cancel: one history entry (cancelled)", str(hist[:1])[:200])
            for i in listing():
                if i["url"] == big and i["tabId"] in (ta, tb):
                    api("remove", i["id"])
        pga.close()
        pgb.close()

        print("\n=== recovery and history after a browser restart")
        slow["fast"] = False
        big = M + "slow/" + BIG_URL
        pg3, t3, it3 = slow_item("br")
        hist_before = api("history")
        if it3:
            run_to(it3["id"], 0.1)
            check(wait_for(lambda: kept_done(big) >= 2, 30), "browser restart: complete segments stored before the restart")
            time.sleep(0.5)
        ctx.close()
        quiet_network("browser restart")
        ctx = pw.chromium.launch_persistent_context(
            profile, channel="chromium", headless=not args.headed,
            args=[f"--disable-extensions-except={args.ext}", f"--load-extension={args.ext}"],
            ignore_default_args=["--disable-extensions"], downloads_path=dl_dir, accept_downloads=True)
        sw = next((w for w in ctx.service_workers if w.url.startswith("chrome-extension://")), None) \
            or ctx.wait_for_event("serviceworker", timeout=15_000)
        rec3 = wait_for(lambda: next((i for i in listing() if i["url"] == big), None), 15)
        hist = api("history")
        check(len(hist_before) > 0 and hist == hist_before, "browser restart: the history is still there, no entry for the interruption",
              f"{len(hist)} vs {len(hist_before)}")
        if it3:
            check(rec3 is not None and rec3["state"] == 5 and rec3["error"].startswith("Interrupted, can resume") and (rec3["kept"] or {}).get("done", 0) >= 2,
                  "browser restart: the running download shows as 'Interrupted, can resume' with its segments", str(rec3)[:300])
            check(len(api("scratch")) == 1, "browser restart: its scratch is kept", str(api("scratch")))
            pp = popup(-1)
            pp.locator("#view-history").click()
            check(pp.locator("#history .history-entry").count() == len(api("history")), "browser restart: popup shows the history")
            pp.close()
            if rec3 and rec3["kept"]:
                kept_bytes = sum(d[3] for t in stored(big)["kept"]["tracks"] for d in t["done"])
                slow["fast"] = True
                b0 = slow["bytes"]
                dls0 = len(api("downloads"))
                api("start", rec3["id"])
                check(wait_state(rec3["id"], "COMPLETED", 120_000), "browser restart: Resume of the interrupted download -> COMPLETED")
                sent = slow["bytes"] - b0
                check(abs(sent - (big_bytes() - kept_bytes)) < 64 * 1024, "browser restart: Resume fetches only the missing segments",
                      f"sent {sent / 1e6:.1f} MB, missing {(big_bytes() - kept_bytes) / 1e6:.1f} MB")
                if check(len(api("downloads")) == dls0 + 1, "browser restart: one file saved"):
                    verify_media(newest_file(), "resumed after a browser restart", 720, True, 385.0, 405.0)
                    if ref["big"]:
                        check(abs(duration(newest_file()) - ref["big"]) < 0.05, "browser restart: same duration as an uninterrupted download",
                              f"{duration(newest_file()):.3f} vs {ref['big']:.3f}")
                    drop_file(newest_file())
                hist = api("history")
                check(hist[1:] == hist_before and hist[0]["state"] == "completed" and hist[0]["url"] == big,
                      "browser restart: one history entry, at the end", str(hist[:1])[:200])
                check(scratch_empty() == [], "browser restart: no scratch left after the resume", str(api("scratch")))
        slow["fast"] = False
        logs = api("logs", 5000)
        errors = [l for l in logs if " - ERROR - " in l and "segment failed: " not in l]
        check(not errors, "recovery: no ERROR lines in the trace log after the restart", "\n    " + "\n    ".join(e[:300] for e in errors[:8]))

    def output_sections():
        """Output formats: MKV (remux, subtitles as text) and audio only (no video fetched when the audio is separate)."""
        print("\n=== output formats (MKV, audio only)")
        api("clearLogs")
        denied_o = media_log["denied"]
        ref = f"http://127.0.0.1:{page_port}/page.html?title=out"

        def oitem(url: str, ctype: str):
            """The item of `url` in tab -1 (API detection with the page as Referer), fetched."""
            it = next((i for i in listing() if i["url"] == M + url and i["tabId"] == -1), None)
            if not it:
                api("detect", M + url, ctype, -1, ref)
                it = wait_for(lambda: next((i for i in listing() if i["url"] == M + url and i["tabId"] == -1 and i["state"] == 1), None), 15)
            check(bool(it), f"{url}: listed and fetched")
            return it

        def odl(it, label: str, fmt=None, audio_only=None, select=None, ext=None, timeout_ms=120_000):
            """Sets the output, checks the shown name (extension `ext`), downloads. Returns (file, final item)."""
            if select is not None:
                api("select", it["id"], *select)
            api("output", it["id"], fmt, audio_only)
            shown = api("get", it["id"])["fileName"]
            if ext:
                check(shown.endswith("." + ext), f"{label}: the name shows .{ext} before the download", shown)
            before = {d["id"] for d in api("downloads")}
            api("start", it["id"])
            ok = wait_state(it["id"], "COMPLETED", timeout_ms)
            final = api("get", it["id"])
            check(ok, f"{label}: COMPLETED", "" if ok else str(final.get("error")))
            new = wait_for(lambda: [d for d in api("downloads") if d["id"] not in before and d["state"] == "complete"], 10) or []
            check(len(new) == 1, f"{label}: one file saved", str([os.path.basename(d["filename"]) for d in new]))
            if ext:
                check(final["fileName"].endswith("." + ext), f"{label}: saved as .{ext}", final["fileName"])
            return (new[0]["filename"] if new else None), final

        def requested(since: int, pattern: str) -> list:
            return [x for x in media_log["paths"][since:] if re.search(pattern, x)]

        # Popup: format picker and audio only, the shown name follows them.
        ak = oitem("akamai/master.m3u8", "application/x-mpegURL")
        if ak:
            check(ak["output"] == {"format": "mp4", "audioOnly": False, "formats": True, "audioOnlyOffered": True, "audioSeparate": True, "separate": False,
                                   "mkvCodecs": [], "mkvAuto": False},
                  "akamai: output info (MP4 default, audio only offered, separate audio)", str(ak.get("output")))
            pp = popup(-1)
            pp.locator("#view-all").click()
            e = entry(pp, ak["id"])
            fmt, box = e.locator(".q-format"), e.locator(".q-audio-only input")
            check(fmt.is_visible() and box.is_visible(), "popup: format picker and 'Audio only' shown for a stream")
            check(e.locator(".q-format").get_attribute("aria-label") == "Output format", "popup: format picker has a label",
                  str(e.locator(".q-format").get_attribute("aria-label")))
            fmt.select_option("mkv")
            check(wait_for(lambda: api("get", ak["id"])["fileName"].endswith(".mkv"), 5), "popup: MKV chosen -> name ends .mkv", api("get", ak["id"])["fileName"])
            check(wait_for(lambda: e.locator(".name").text_content().endswith(".mkv"), 5), "popup: the shown name ends .mkv", e.locator(".name").text_content())
            box.check()
            check(wait_for(lambda: api("get", ak["id"])["fileName"].endswith(".m4a"), 5), "popup: audio only -> name ends .m4a", api("get", ak["id"])["fileName"])
            check(wait_for(lambda: not fmt.is_visible(), 5), "popup: format picker hidden for audio only")
            check("not downloaded" in (e.locator(".q-audio-only").get_attribute("title") or ""), "popup: tooltip says the video is not downloaded",
                  str(e.locator(".q-audio-only").get_attribute("title")))
            box.uncheck()
            time.sleep(0.5)
            fmt.select_option("mp4")
            check(wait_for(lambda: api("get", ak["id"])["fileName"].endswith(".mp4"), 5), "popup: back to MP4 -> name ends .mp4", api("get", ak["id"])["fileName"])
            pp.close()

            # MKV from HLS (TS video layer + ADTS audio layer).
            f, _ = odl(ak, "akamai MKV", "mkv", False, ext="mkv")
            if f:
                verify_mkv(f, "akamai MKV (HLS .ts + .aac)", 180, ["h264", "aac"])
            # Audio only from the separate audio layer: no video segment is requested.
            n0 = len(media_log["paths"])
            f, final = odl(ak, "akamai audio only", None, True, ext="m4a")
            check(requested(n0, r"^/akamai/v_") == [] and requested(n0, r"^/akamai/a_"), "akamai audio only: no video segment requested",
                  str(requested(n0, r"^/akamai/v_")[:3]))
            if f:
                verify_audio_only(f, "akamai audio only (.m4a from the ADTS layer)", "aac", 5.0, 7.0)
            h = api("history")
            check(bool(h) and h[0]["fileName"].endswith(".m4a"), "history shows the final name (.m4a)", h[0]["fileName"] if h else "")
            api("output", ak["id"], "mp4", False)

        # MKV with an embedded text subtitle: HLS (muxed TS, unchunked) and DASH (chunked).
        hs = oitem("subs/master.m3u8", "application/x-mpegURL")
        if hs:
            f, _ = odl(hs, "hlssubs MKV + English", "mkv", False, select=(0, 0, 0), ext="mkv")
            if f:
                verify_mkv(f, "hlssubs MKV", 180, ["h264", "aac"])
                check_embedded_subs(f, "hlssubs MKV (English as text track)", "eng", SUBS_CUES, "subrip")
            # Audio only from a stream with sound in the video: the video is fetched and dropped.
            f, _ = odl(hs, "hlssubs audio only (muxed TS)", None, True, ext="m4a")
            if f:
                verify_audio_only(f, "hlssubs audio only (video dropped)", "aac", 5.0, 7.0)
            api("output", hs["id"], "mp4", False)
        ds = oitem("dashsubs/manifest.mpd", "application/dash+xml")
        if ds:
            f, _ = odl(ds, "dashsubs MKV + en", "mkv", False, select=(ds["selected"]["video"], ds["selected"]["audio"], 0), ext="mkv")
            if f:
                verify_mkv(f, "dashsubs MKV (10 x 1 s: pieces joined)", 180, ["h264", "aac"], 9.5, 10.5)
                verify_continuous(f, "dashsubs MKV", 250)
                check_embedded_subs(f, "dashsubs MKV (en as text track)", "eng", [(a, b, t) for (a, b, _), t in zip(SUBS_CUES, DSUBS["en"][1])], "subrip")
            n0 = len(media_log["paths"])
            f, _ = odl(ds, "dashsubs audio only", None, True, select=(ds["selected"]["video"], ds["selected"]["audio"], -1), ext="m4a")
            check(not requested(n0, r"^/dashsubs/.*stream0"), "dashsubs audio only: no video segment requested",
                  str(requested(n0, r"^/dashsubs/")[:6]))
            if f:
                verify_audio_only(f, "dashsubs audio only (DASH audio AdaptationSet)", "aac", 9.5, 10.5)
            api("output", ds["id"], "mp4", False)

        # Codecs beyond H.264/AAC: VP9 + Opus in fMP4 segments.
        vo = oitem("vp9opus/index.m3u8", "application/x-mpegURL")
        if vo:
            f, _ = odl(vo, "vp9opus MKV", "mkv", False, ext="mkv")
            if f:
                verify_mkv(f, "vp9opus MKV (VP9 + Opus)", 180, ["vp9", "opus"], ignore=OPUS_NOISE)
            f, _ = odl(vo, "vp9opus audio only", None, True)
            if f:
                check(api("get", vo["id"])["fileName"].endswith(".mka"), "vp9opus audio only: Opus saved as .mka", api("get", vo["id"])["fileName"])
                verify_audio_only(f, "vp9opus audio only (.mka)", "opus", 5.0, 7.0, OPUS_NOISE)
            api("output", vo["id"], "mp4", False)

        # MP3 audio layer: audio only gives an .mp3.
        m3 = oitem("mp3hls/master.m3u8", "application/x-mpegURL")
        if m3:
            n0 = len(media_log["paths"])
            f, _ = odl(m3, "mp3hls audio only", None, True, ext="mp3")
            check(requested(n0, r"^/mp3hls/v_") == [], "mp3hls audio only: no video segment requested", str(requested(n0, r"^/mp3hls/v_")[:3]))
            if f:
                verify_audio_only(f, "mp3hls audio only (.mp3 from ID3-tagged MP3 segments)", "mp3", 5.0, 7.0)

        # Plain files: an MP4 file gives .m4a; an MP3 file stays as it is.
        pm = oitem("plain.mp4", "video/mp4")
        if pm:
            check(pm["output"]["formats"] is False and pm["output"]["audioOnlyOffered"] is True, "plain.mp4: no container choice, audio only offered", str(pm["output"]))
            api("output", pm["id"], "mkv", None)
            check(api("get", pm["id"])["fileName"].endswith(".mp4"), "plain.mp4: MKV does not apply to a plain file", api("get", pm["id"])["fileName"])
            f, _ = odl(pm, "plain.mp4 audio only", None, True, ext="m4a")
            if f:
                verify_audio_only(f, "plain.mp4 audio only (file remuxed, video dropped)", "aac", 5.0, 7.0)
            api("output", pm["id"], "mp4", False)
        mp = oitem("det/e.mp3", "audio/mpeg")
        if mp:
            check(mp["output"]["audioOnlyOffered"] is False, "plain mp3: audio only not offered (it is audio)", str(mp["output"]))
            f, _ = odl(mp, "plain mp3 with audio only requested", None, True, ext="mp3")
            if f:
                check(open(f, "rb").read() == open(os.path.join(args.fixtures, "det", "e.mp3"), "rb").read(), "plain mp3: saved unchanged (ID3 tag kept)")

        # Options: default output format MKV applies to new items.
        op = ctx.new_page()
        op.goto(f"chrome-extension://{ext_id}/options.html")
        op.wait_for_selector("#outputFormat")
        op.select_option("#outputFormat", "mkv")
        check(wait_for(lambda: api("settings")["outputFormat"] == "mkv", 5), "options: default output format MKV stored", str(api("settings").get("outputFormat")))
        check(op.locator("#example").text_content().endswith(".mkv"), "options: the example name ends .mkv", op.locator("#example").text_content())
        st = oitem("std/master2.m3u8", "application/x-mpegURL")
        if st:
            check(st["fileName"].endswith(".mkv") and st["output"]["format"] == "mkv", "options: a new stream item gets .mkv", st["fileName"])
            f, _ = odl(st, "std2 MKV (default from the options, fMP4 + audio rendition)", ext="mkv")
            if f:
                verify_mkv(f, "std2 MKV (fMP4)", 180, ["h264", "aac"])
            api("remove", st["id"])
        op.select_option("#outputFormat", "mp4")
        check(wait_for(lambda: api("settings")["outputFormat"] == "mp4", 5), "options: back to MP4")
        op.close()

        # Big separate layers into MKV, pieces joined: memory as for the MP4 path.
        if os.path.isdir(bigav_dir):
            bv = oitem(BIGAV_URL, "application/x-mpegURL")
            if bv:
                mem = MemSampler(os.getpid())
                with mem:
                    t0 = time.time()
                    f, _ = odl(bv, "bigav MKV", "mkv", False, ext="mkv", timeout_ms=300_000)
                print(f"  bigav MKV in {time.time() - t0:.1f}s")
                if f:
                    verify_mkv(f, "bigav MKV (720p, 40 + 20 segments, pieces joined)", 720, ["h264", "aac"], 385.0, 405.0)
                    size = os.path.getsize(f)
                    g = mem.growth()
                    print("  bigav MKV by process type (peak growth MB): " + ", ".join(f"{k} {v:.0f}" for k, v in sorted(mem.by_kind().items(), key=lambda kv: -kv[1]) if v >= 5))
                    print(f"  memory during the bigav MKV download: peak growth {g:.1f} MB, output {size / 2**20:.1f} MB ({g / (size / 2**20):.0%} of the output)")
                    ok = g < MEM_RATIO * size / 2**20
                    if ok or args.strict_memory:
                        check(ok, f"bigav MKV: peak memory growth below {MEM_RATIO:.0%} of the output size", f"{g:.1f} MB for {size / 2**20:.1f} MB")
                    else:
                        print(f"  KNOWN  bigav MKV: peak memory growth above {MEM_RATIO:.0%} of the output size (use --strict-memory to fail on it)")
                    os.remove(f)
        bg = oitem(BIG_URL, "application/x-mpegURL")
        if bg:
            mem = MemSampler(os.getpid())
            with mem:
                f, _ = odl(bg, "big audio only (muxed TS, 40 segments: pieces, video dropped)", None, True, ext="m4a", timeout_ms=300_000)
            if f:
                verify_audio_only(f, "big audio only", "aac", 385.0, 405.0)
                print(f"  memory during the big audio-only download: peak growth {mem.growth():.1f} MB (input about 280 MB, output {os.path.getsize(f) / 2**20:.1f} MB)")
                os.remove(f)
            api("output", bg["id"], "mp4", False)

        check(scratch_empty() == [], "output formats: scratch removed")
        logs = api("logs", 5000)
        errors = [l for l in logs if " - ERROR - " in l]
        check(not errors, "output formats: no ERROR lines in the trace log", "\n    " + "\n    ".join(e[:300] for e in errors[:8]))
        check(media_log["denied"] == denied_o, "output formats: no request refused by the media origin", str(media_log["denied_urls"][-3:]))

    def separate_sections():
        """Video and audio kept separate: two files from one download (HLS, DASH, big layers), option, history, cancel, retry."""
        print("\n=== video and audio kept separate (two files)")
        api("clearLogs")
        denied_s = media_log["denied"]
        ref = f"http://127.0.0.1:{page_port}/page.html?title=sep"

        def sitem(url: str, ctype: str = "application/x-mpegURL"):
            it = next((i for i in listing() if i["url"] == M + url and i["tabId"] == -1), None)
            if not it:
                api("detect", M + url, ctype, -1, ref)
                it = wait_for(lambda: next((i for i in listing() if i["url"] == M + url and i["tabId"] == -1 and i["state"] == 1), None), 15)
            check(bool(it), f"{url}: listed and fetched")
            return it

        def sdl(it, label: str, count: int = 2, timeout_ms: int = 120_000, state: str = "COMPLETED"):
            """Starts `it` and returns its new files: the file of the item's download id (the video file) first."""
            before = {d["id"] for d in api("downloads")}
            api("start", it["id"])
            ok = wait_state(it["id"], state, timeout_ms)
            check(ok, f"{label}: {state}", "" if ok else str(api("get", it["id"]).get("error")))
            new = (wait_for(lambda: len([d for d in api("downloads") if d["id"] not in before and d["state"] == "complete"]) >= count
                            and [d for d in api("downloads") if d["id"] not in before and d["state"] == "complete"], 10) or []) if count else []
            first = api("get", it["id"]).get("downloadId")
            names = [d["filename"] for d in sorted(new, key=lambda d: d["id"] != first)]
            # A hard link keeps the data if the test browser deletes its copy (seen once, a flake of the harness).
            for i, n in enumerate(names):
                try:
                    os.link(n, n + ".keep")
                    names[i] = n + ".keep"
                except OSError:
                    pass
            check(len(names) == count, f"{label}: {count} file(s) saved", str([os.path.basename(n) for n in names]))
            return names

        def pair(it, names: list, base: str, vext: str, aext: str, label: str):
            """(video file, audio file). The browser saves under other names in the test, so the item tells the names."""
            want = [base + ".video." + vext, base + ".audio." + aext]
            got = api("get", it["id"])["fileNames"]
            check(got == want, f"{label}: names <name>.video.{vext} and <name>.audio.{aext}", f"{got} vs {want}")
            return (names[0], names[1]) if len(names) == 2 else (None, None)

        stem = lambda n: re.sub(r"\.[A-Za-z0-9]{1,5}$", "", n)

        # HLS: video layer and ADTS audio layer.
        ak = sitem("akamai/master.m3u8")
        if ak:
            check(ak["output"]["separate"] is False and ak["output"]["audioSeparate"] is True, "akamai: merge by default, separate audio track", str(ak["output"]))
            pp = popup(-1)
            pp.locator("#view-all").click()
            e = entry(pp, ak["id"])
            av = e.locator(".q-av")
            check(av.is_visible() and av.is_enabled() and av.input_value() == "merge", "popup: 'Merge into one file' shown and enabled for separate tracks")
            check(av.get_attribute("aria-label") == "Video and audio", "popup: the merge choice has a label", str(av.get_attribute("aria-label")))
            av.select_option("separate")
            check(wait_for(lambda: api("get", ak["id"])["output"]["separate"] is True, 5), "popup: 'Keep separate' stored for the item")
            two = lambda n: len(n) == 2 and n[0].endswith(".video.mp4") and n[1].endswith(".audio.m4a")
            check(wait_for(lambda: two(api("get", ak["id"])["fileNames"]), 5), "akamai: the two names before the download",
                  str({k: api("get", ak["id"])[k] for k in ("fileNames", "output", "selected")}))
            check(wait_for(lambda: "\n" in (e.locator(".name").get_attribute("title") or ""), 5), "popup: the name tooltip lists both files",
                  str(e.locator(".name").get_attribute("title")))
            e.locator(".q-audio-only input").check()
            check(wait_for(lambda: av.is_hidden(), 5), "popup: merge choice hidden for audio only")
            e.locator(".q-audio-only input").uncheck()
            check(wait_for(lambda: av.is_visible() and av.input_value() == "separate", 5), "popup: 'Keep separate' kept after audio only off")
            pp.close()
            base = stem(api("get", ak["id"])["fileName"])
            files = sdl(ak, "akamai keep separate")
            v, a = pair(ak, files, base, "mp4", "m4a", "akamai keep separate")
            if v and a:
                verify_split(v, a, "akamai keep separate (HLS .ts + .aac)", 180, "h264", "aac", 5.0, 7.0)
            fin = api("get", ak["id"])
            check(len(fin["fileNames"]) == 2 and fin["downloadId"] is not None, "akamai: item lists both saved files, 'show file' has the first", str(fin.get("fileNames")))
            h = api("history")[0]
            check(h.get("fileNames") == fin["fileNames"] and h["state"] == "completed" and h.get("downloadId") == fin["downloadId"],
                  "history: the entry lists both file names, its download id is the video file", str(h)[:300])
            pp = popup(-1)
            pp.locator("#view-history").click()
            row = pp.locator("#history .history-entry").first
            txt = row.locator(".name").text_content() or ""
            check(all(n in txt for n in fin["fileNames"]), "popup history: the entry shows both file names", txt)
            pp.close()
            # MKV container: the video file is .mkv, the audio file stays .m4a.
            api("output", ak["id"], "mkv", None, None)
            files = sdl(ak, "akamai keep separate MKV")
            v, a = pair(ak, files, base, "mkv", "m4a", "akamai keep separate MKV")
            if v and a:
                verify_split(v, a, "akamai keep separate MKV", 180, "h264", "aac", 5.0, 7.0)
            api("output", ak["id"], "mp4", False, False)

        # DASH: separate AdaptationSets, 10 x 1 s (pieces), with a subtitle: it goes into the video file.
        ds = sitem("dashsubs/manifest.mpd", "application/dash+xml")
        if ds:
            api("select", ds["id"], ds["selected"]["video"], ds["selected"]["audio"], 0)
            api("output", ds["id"], "mp4", False, True)
            base = stem(api("get", ds["id"])["fileName"])
            files = sdl(ds, "dashsubs keep separate + en")
            v, a = pair(ds, files, base, "mp4", "m4a", "dashsubs keep separate")
            if v and a:
                verify_split(v, a, "dashsubs keep separate (DASH)", 180, "h264", "aac", 9.5, 10.5)
                check_embedded_subs(v, "dashsubs keep separate (en in the video file)", "eng", [(x, y, t) for (x, y, _), t in zip(SUBS_CUES, DSUBS["en"][1])])
                check(not [s for s in probe(a).get("streams", []) if s["codec_type"] == "subtitle"], "dashsubs keep separate: no subtitle in the audio file")
            api("output", ds["id"], "mp4", False, False)

        # Muxed source: sound in the video, one track. The choice is disabled and has no effect.
        hs = sitem("subs/master.m3u8")
        if hs:
            api("output", hs["id"], None, None, True)
            g = api("get", hs["id"])
            check(g["output"]["audioSeparate"] is False and len(g["fileNames"]) == 1, "hlssubs (muxed TS): keep separate does not apply, one file", str(g["fileNames"]))
            pp = popup(-1)
            pp.locator("#view-all").click()
            av = entry(pp, hs["id"]).locator(".q-av")
            check(av.is_visible() and av.is_disabled() and av.input_value() == "merge", "popup: merge choice disabled for a muxed source")
            check("same stream" in (av.get_attribute("title") or ""), "popup: tooltip says sound and picture are in the same stream", str(av.get_attribute("title")))
            pp.close()
            files = sdl(hs, "hlssubs with keep separate set (muxed)", 1)
            if files:
                verify_media(files[0], "hlssubs muxed: one file with video and audio", 180, True)
            api("output", hs["id"], None, None, False)

        # Default from the options, and the choice for each item.
        op = ctx.new_page()
        op.goto(f"chrome-extension://{ext_id}/options.html")
        op.wait_for_selector("#avOutput")
        op.select_option("#avOutput", "separate")
        check(wait_for(lambda: api("settings")["avOutput"] == "separate", 5), "options: default 'Keep separate' stored", str(api("settings").get("avOutput")))
        st = sitem("std/master2.m3u8")
        if st:
            check(st["output"]["separate"] is True and len(st["fileNames"]) == 2, "options: a new item gets 'Keep separate'", str(st["output"]))
            api("output", st["id"], None, None, False)
            check(api("get", st["id"])["output"]["separate"] is False, "the item choice overrides the default")
            files = sdl(st, "std2 merged (item choice over the default)", 1)
            if files:
                verify_media(files[0], "std2 merged", 180, True)
            api("output", st["id"], None, None, True)
            base = stem(api("get", st["id"])["fileName"])
            files = sdl(st, "std2 keep separate (fMP4 + audio rendition)")
            v, a = pair(st, files, base, "mp4", "m4a", "std2 keep separate")
            if v and a:
                verify_split(v, a, "std2 keep separate (fMP4)", 180, "h264", "aac", 5.0, 7.0)
            api("remove", st["id"])
        op.select_option("#avOutput", "merge")
        check(wait_for(lambda: api("settings")["avOutput"] == "merge", 5), "options: back to 'Merge into one file'")
        op.close()

        # Cancel in the middle (throttled big layers): no scratch, no request left.
        slow["fast"] = False
        sv = sitem("slow/" + BIGAV_URL)
        if sv:
            api("output", sv["id"], None, None, True)
            api("start", sv["id"])
            check(wait_for(lambda: (api("get", sv["id"])["progress"]["percent"] or 0) >= 0.05, 60), "slow bigav keep separate: running")
            api("cancel", sv["id"])
            check(wait_state(sv["id"], "IDLE", 15_000), "slow bigav keep separate: cancel -> IDLE")
            check(scratch_empty() == [], "slow bigav keep separate: cancel leaves no scratch", str(api("scratch")))
            quiet_network("slow bigav keep separate cancel")
            check(api("history")[0]["state"] == "cancelled", "slow bigav keep separate: one cancelled history entry")
            api("remove", sv["id"])
        slow["fast"] = False

        # Retry after a failure: the segments fail, then the retry saves both files.
        flaky["fail"] = True
        fk = sitem("flaky/akamai/master.m3u8")
        if fk:
            api("output", fk["id"], None, None, True)
            sdl(fk, "flaky keep separate", 0, 30_000, "FAILED")
            check(scratch_empty() == [], "flaky keep separate: failure leaves no scratch", str(api("scratch")))
            flaky["fail"] = False
            base = stem(api("get", fk["id"])["fileName"])
            files = sdl(fk, "flaky keep separate retry")
            v, a = pair(fk, files, base, "mp4", "m4a", "flaky keep separate retry")
            if v and a:
                verify_split(v, a, "flaky keep separate retry", 180, "h264", "aac", 5.0, 7.0)
            api("remove", fk["id"])
        flaky["fail"] = False

        # Big separate layers (chunked remux): memory as for one file.
        if os.path.isdir(bigav_dir):
            bv = sitem(BIGAV_URL)
            if bv:
                api("output", bv["id"], "mp4", False, False)
                mem = MemSampler(os.getpid())
                with mem:
                    files = sdl(bv, "bigav merged (reference)", 1, 300_000)
                merged = mem.growth()
                print(f"  memory during bigav merged: peak growth {merged:.1f} MB")
                for f in files:
                    os.remove(f)
                    os.path.exists(f[:-5]) and os.remove(f[:-5])
                api("output", bv["id"], "mp4", False, True)
                base = stem(api("get", bv["id"])["fileName"])
                mem = MemSampler(os.getpid())
                with mem:
                    t0 = time.time()
                    files = sdl(bv, "bigav keep separate", 2, 300_000)
                print(f"  bigav keep separate in {time.time() - t0:.1f}s")
                v, a = pair(bv, files, base, "mp4", "m4a", "bigav keep separate")
                if v and a:
                    verify_split(v, a, "bigav keep separate (720p, 40 + 20 segments)", 720, "h264", "aac", 385.0, 405.0)
                    size = os.path.getsize(v) + os.path.getsize(a)
                    g = mem.growth()
                    print(f"  memory during bigav keep separate: peak growth {g:.1f} MB, output {size / 2**20:.1f} MB ({g / (size / 2**20):.0%} of the output)")
                    check(g < merged * 1.25 + 32, "bigav keep separate: peak memory growth not above the merged download (two files one after the other)",
                          f"{g:.1f} MB vs {merged:.1f} MB")
                    ok = g < MEM_RATIO * size / 2**20
                    if ok or args.strict_memory:
                        check(ok, f"bigav keep separate: peak memory growth below {MEM_RATIO:.0%} of the output size", f"{g:.1f} MB for {size / 2**20:.1f} MB")
                    else:
                        print(f"  KNOWN  bigav keep separate: peak memory growth above {MEM_RATIO:.0%} of the output size (use --strict-memory to fail on it)")
                for f in files:
                    os.remove(f)
                    os.path.exists(f[:-5]) and os.remove(f[:-5])
                api("output", bv["id"], "mp4", False, False)

        check(scratch_empty() == [], "keep separate: scratch removed")
        errors = [l for l in api("logs", 5000) if " - ERROR - " in l and "segment failed: " not in l]
        check(not errors, "keep separate: no ERROR lines in the trace log", "\n    " + "\n    ".join(e[:300] for e in errors[:8]))
        check(media_log["denied"] == denied_s, "keep separate: no request refused by the media origin", str(media_log["denied_urls"][-3:]))

    def sites_sections():
        """Site rules, derivative groups, redirects, audio language, URL rewrites, live edge, download from URL, batch."""
        api("clearLogs")
        denied_s = media_log["denied"]
        lo_size, plain_size = os.path.getsize(os.path.join(args.fixtures, "src_lo.mp4")), os.path.getsize(os.path.join(args.fixtures, "plain.mp4"))

        def run_dl(iid: int, label: str, state: str = "COMPLETED", timeout_ms: int = 60_000) -> list:
            before = {d["id"] for d in api("downloads")}
            api("start", iid)
            ok = wait_state(iid, state, timeout_ms)
            check(ok, f"{label}: {state}", "" if ok else str((api("get", iid) or {}).get("error")))
            new = wait_for(lambda: [d for d in api("downloads") if d["id"] not in before and d["state"] == "complete"], 10) or []
            return [d["filename"] for d in new]

        def page_item(title: str, url: str, lang: str = ""):
            """Loads the player page for `url` (with <html lang>) in a new tab. Returns the item of that tab once it is fetched."""
            pg = ctx.new_page()
            pg.goto(f"http://127.0.0.1:{page_port}/page.html?title={title}&u={url}" + (f"&lang={lang}" if lang else ""))
            try:
                pg.wait_for_function("document.title.includes('[')", timeout=20_000)
            except Exception:
                pass
            tab = api("tabIdOf", f"title={title}&")
            it = wait_for(lambda: next((i for i in listing() if i["url"] == M + url and i["tabId"] == tab and i["state"] == 1), None), 15)
            # The content script reports the page language after the player requested the playlist.
            time.sleep(1.5)
            it = it and api("get", it["id"])
            pg.close()
            check(bool(it), f"{title}: listed and fetched")
            return it

        print("\n=== site rules: shipped rules on known URLs (no network)")
        cases = [
            ("https://commons.wikimedia.org/wiki/File:Cat.webm", "https://upload.wikimedia.org/wikipedia/commons/transcoded/c/c3/Cat.webm/Cat.webm.480p.vp9.webm", "commons", "480p.vp9.webm"),
            ("https://commons.wikimedia.org/wiki/File:Cat.webm", "https://upload.wikimedia.org/wikipedia/commons/transcoded/c/c3/Cat.webm/Cat.webm.360p.mpeg4.mov", "commons", "360p.mpeg4.mov"),
            ("https://commons.wikimedia.org/wiki/File:Cat.webm", "https://upload.wikimedia.org/wikipedia/commons/c/c3/Cat.webm?utm_source=commons", "commons", None),
            ("https://archive.org/details/DuckandC1951", "https://archive.org/download/DuckandC1951/DuckandC1951_512kb.mp4", "archive.org", "DuckandC1951_512kb.mp4"),
            ("https://archive.org/details/DuckandC1951", "https://archive.org/download/DuckandC1951/DuckandC1951.ia.mp4", "archive.org", None),
            ("https://archive.org/details/DuckandC1951", "https://dn720004.ca.archive.org/0/items/DuckandC1951/DuckandC1951.mp4", "archive.org", None),
            ("https://media.ccc.de/v/fsck-2026-160-x", "https://cdn.media.ccc.de/events/fsck/2026/h264-hd/fsck2026-160-deu-Make_Backups_hd.mp4", "media.ccc.de", "h264-hd"),
            ("https://media.ccc.de/v/fsck-2026-160-x", "https://cdn.media.ccc.de/events/fsck/2026/webm-sd/fsck2026-160-deu-Make_Backups_webm-sd.webm", "media.ccc.de", "webm-sd"),
            ("https://media.ccc.de/v/fsck-2026-160-x", "https://ftp.fau.de/cdn.media.ccc.de/events/fsck/2026/h264-sd/fsck2026-160-deu-Make_Backups_sd.mp4", "media.ccc.de", "h264-sd"),
        ]
        keys: dict = {}
        for page, media, rid, label in cases:
            r = api("siteRule", page, media)
            check(bool(r) and r["id"] == rid and bool(r["groupKey"]), f"shipped rule {rid}: {media.rsplit('/', 1)[-1]} has a group key", str(r))
            if label and r:
                check(r["label"] == label, f"shipped rule {rid}: quality name {label}", str(r))
            keys.setdefault(rid, set()).add(r and r["groupKey"])
        for rid, ks in keys.items():
            check(len(ks) == 1, f"shipped rule {rid}: derivatives and mirrors of one video share one group key", str(ks))
        edit = api("siteRule", "https://archive.org/details/DuckandC1951", "https://archive.org/download/DuckandC1951/DuckandC1951_edit.mp4")
        check(bool(edit) and edit["groupKey"] not in keys.get("archive.org", set()), "archive.org: another edit (_edit) is another video", str(edit))
        check(api("siteRule", "https://example.org/watch/1") is None, "no rule for a site without a rule")

        print("\n=== file names: a generic or late page title (a single-page app such as YouTube)")
        P_ = f"http://127.0.0.1:{page_port}/"

        def yt_page(key: str):
            pg = ctx.new_page()
            pg.goto(P_ + f"det.html?k={key}")
            tab = api("tabIdOf", f"det.html?k={key}")
            find = lambda u: next((i for i in listing() if i["tabId"] == tab and i["url"] == M + u), None)
            return pg, tab, find

        pg, tab, find = yt_page("yt1")
        first = wait_for(lambda: find("std/master.m3u8"), 15)
        check(bool(first) and not first["fileName"].startswith("YouTube"), "title: the site name alone ('YouTube') is no file name", first and first["fileName"])
        pg.wait_for_function("window.__done", timeout=15_000)
        late = wait_for(lambda: (lambda i: i if i and i["fileName"].startswith("Real_Late_Title") else None)(find("std/master.m3u8")), 15)
        check(bool(late), "title: the item gets the real title once the page sets it ('(3) ' and ' - YouTube' removed)", (find("std/master.m3u8") or {}).get("fileName"))
        pg.close()

        pg, tab, find = yt_page("yt2")
        pg.wait_for_function("window.__done", timeout=20_000)
        second = wait_for(lambda: (lambda i: i if i and i["fileName"].startswith("Second_Video") else None)(find("disc/index.m3u8")), 15)
        check(bool(second), "title: after a navigation the tab title wins over a stale og:title", (find("disc/index.m3u8") or {}).get("fileName"))
        pg.close()

        pg, tab, find = yt_page("yt3")
        it = wait_for(lambda: (lambda i: i if i and i["state"] == 1 else None)(find("std/master.m3u8")), 15)
        if it:
            api("rename", it["id"], "my-name.mp4")
            pg.wait_for_function("window.__done", timeout=20_000)
            time.sleep(3)
            check(find("std/master.m3u8")["fileName"] == "my-name.mp4", "title: a name that the user typed stays when the title changes", find("std/master.m3u8")["fileName"])
        pg.close()

        pg, tab, find = yt_page("yt4")
        pg.wait_for_function("window.__done", timeout=15_000)
        time.sleep(3)
        it = find("std/master.m3u8")
        check(bool(it) and "YouTube" not in it["fileName"], "title: a page with only the site name as title gives the name from the URL", it and it["fileName"])
        pg.close()

        print("\n=== site rules on a test page: title, include and ignore patterns, Referer, derivative group")
        rp = ctx.new_page()
        rp.goto(f"http://127.0.0.1:{page_port}/sites/rule.html")
        rp.wait_for_function("document.title.includes('[')", timeout=15_000)
        r_tab = api("tabIdOf", "sites/rule.html")
        want = {"vod/alpha/720p.mp4", "vod/beta/480p.mp4", "media/stream/7"}
        wait_for(lambda: set(tab_items(r_tab)) == want and all(i["state"] == 1 for i in tab_items(r_tab).values()), 15)
        time.sleep(2)
        got = tab_items(r_tab)
        check(set(got) == want, "rule: one item for the two alpha files, the included URL without extension, no ignored URL", str(sorted(got)))
        al, be, sm = got.get("vod/alpha/720p.mp4"), got.get("vod/beta/480p.mp4"), got.get("media/stream/7")
        if al:
            check(al["qualities"]["video"] == ["720p", "360p"] and al["selected"]["video"] == 0, "rule group: two qualities named by the rule label", str(al["qualities"]))
        check(all(i["fileName"].startswith("Rule_Video_") for i in got.values()), "rule: file names from the title selector (' | Test Site' removed)",
              str([i["fileName"] for i in got.values()]))
        check(not any(p.startswith("/ads/") for p in media_log["paths"]), "rule: the ignored URL is never requested")
        pp = popup(r_tab)
        check(pp.locator("#batchBar").is_visible(), "batch: the bar shows for three items")
        for it_, want_ in ((al, "MP4"), (be, "MP4"), (sm, "MP4")):
            if it_:
                b_ = entry(pp, it_["id"]).locator(".badge")
                check(b_.is_visible() and b_.inner_text() == want_ and "Plain media file" in (b_.get_attribute("title") or ""),
                      f"badge: an item from a site rule shows its container ({want_}) with a tooltip", f"{b_.inner_text()} {b_.get_attribute('title')}")
        if be and sm:
            entry(pp, be["id"]).locator(".pick").check()
            entry(pp, sm["id"]).locator(".pick").check()
            check("2" in (pp.locator("#batchCount").text_content() or ""), "batch: two selected", pp.locator("#batchCount").text_content())
            pp.locator("#downloadSelected").click()
            check(wait_state(be["id"], "COMPLETED") and wait_state(sm["id"], "COMPLETED"), "batch: 'download selected' downloads the selected items")
            check(api("get", al["id"])["state"] == 1, "batch: the item that is not selected stays idle")
            check(pp.locator(".pick:checked").count() == 0, "batch: the selection is cleared after the action")
            entry(pp, sm["id"]).locator(".pick").check()
            pp.locator("#removeSelected").click()
            check(wait_for(lambda: sm["id"] not in {i["id"] for i in listing()}, 5), "batch: 'remove selected' removes the selected item")
        pp.close()
        if al:
            api("select", al["id"], 1, 0)
            a2 = wait_for(lambda: (lambda x: x if x["size"] == lo_size else None)(api("get", al["id"])), 5)
            check(bool(a2), "rule group: the chosen quality gives its size", str(api("get", al["id"])["size"]))
            files = run_dl(al["id"], "rule group 360p")
            if files:
                verify_media(files[0], "rule group: the chosen derivative (360p file)", 90, True)
        check(media_log["vod_referers"] == {f"http://127.0.0.1:{page_port}/"}, "rule: the Referer is only the page origin (referer: origin)",
              str(media_log["vod_referers"]))
        rp.close()

        print("\n=== one file seen twice (redirect), <source> group, rule by meta tag")
        dp = ctx.new_page()
        dp.goto(f"http://127.0.0.1:{page_port}/sites/redir.html")
        dp.wait_for_function("document.title.includes('[')", timeout=15_000)
        d_tab = api("tabIdOf", "sites/redir.html")
        time.sleep(3)
        bases = sorted(u.rsplit("/", 1)[-1] for u in tab_items(d_tab))
        check(bases == ["one.mp4", "two.mp4"], "redirect: one item for each file (link + redirected request; link + direct request)",
              str(sorted(tab_items(d_tab))))
        dp.close()
        gp = ctx.new_page()
        _, g = det_page(gp, "group", {"det/g1.mp4"})
        gi = g.get("det/g1.mp4")
        if gi:
            check(gi["qualities"]["video"] == ["HD (MP4)", "SD (MP4)"], "<source> group: one item, a quality for each source", str(gi["qualities"]))
            api("select", gi["id"], 1, 0)
            check(bool(wait_for(lambda: api("get", gi["id"])["size"] == lo_size, 5)), "<source> group: the second source gives its size")
        _, mt = det_page(gp, "meta", {"det/a.mp4"})
        mi = mt.get("det/a.mp4")
        if mi:
            check(mi["fileName"].startswith("Meta_Video_"), "rule by meta tag (any host): title from og:title, ' - TestTube' removed", mi["fileName"])
        gp.close()

        print("\n=== default audio language: page language, then browser language")
        ui = sw.evaluate("() => navigator.language").split("-")[0].lower()
        fallback_de = "de" if ui not in ("de", "en") else ui
        for lang, want_lang in (("de", "de"), ("fr", fallback_de), ("", fallback_de)):
            it = page_item(f"dashlang{lang or 'none'}", "dashnum/lang.mpd", lang)
            if it:
                name = it["qualities"]["audio"][it["selected"]["audio"]]
                check(name.startswith(want_lang + " "), f"dash audio: page lang {lang or 'none'} (browser {ui}) selects {want_lang}", f"{it['qualities']['audio']} -> {name}")
                if lang == "de":
                    files = run_dl(it["id"], "dash two audio languages")
                    if files:
                        verify_media(files[0], "dash two audio languages", 180, True)
        for lang, want_name in (("en", "English"), ("de", "Deutsch")):
            it = page_item(f"hlslang{lang}", "std/lang.m3u8", lang)
            if it:
                name = it["qualities"]["audio"][it["selected"]["audio"]]
                check(name == want_name, f"hls audio: page lang {lang} selects {want_name} (DEFAULT=YES is Deutsch)", f"{it['qualities']['audio']} -> {name}")

        print("\n=== URL change in the page: a query rewrite keeps the items, a new video does not")
        up = ctx.new_page()
        u_tab, _ = det_page(up, "replace2", {"det/b.mp4", "disc/index.m3u8"})
        check(any("the same media plays (KEEP items)" in l for l in api("logs", 5000)), "replace2: the background found the same media element")
        _, _ = det_page(up, "spa2", {"det/a.mp4"}, u_tab)
        up.evaluate("go()")
        check(bool(wait_for(lambda: set(tab_items(u_tab)) == {"det/c.mp4"}, 10)), "spa2: a new source in the same element is a new page (old item removed, new one listed)",
              str(sorted(tab_items(u_tab))))
        up.close()

        print("\n=== live recordings: live edge (default) and start of the time-shift window (option)")
        op = ctx.new_page()
        op.goto(f"chrome-extension://{ext_id}/options.html")
        op.wait_for_selector("#liveFromStart")
        check(not op.locator("#liveFromStart").is_checked() and api("settings")["liveFromStart"] is False, "options: live recordings start at the live edge by default")
        for kind, fmt, clock in (("hls", "live/{}.m3u8", dvr_state), ("dash", "dashlive/{}.mpd", dlive_state)):
            for variant, from_start in (("dvre", False), ("dvrs", True)):
                if op.locator("#liveFromStart").is_checked() != from_start:
                    op.locator("#liveFromStart").click()
                    wait_for(lambda: api("settings")["liveFromStart"] is from_start, 3)
                label = f"{kind} live {'from the window start' if from_start else 'at the live edge'}"
                it = page_item(f"{kind}{variant}", fmt.format(variant))
                if not it:
                    continue
                check(it["live"], f"{label}: listed as live", str(it["qualities"]))
                clock[variant] = time.time()
                files = run_dl(it["id"], label)
                if files:
                    if from_start:
                        verify_media(files[0], f"{label}: all {LIVE_SEGMENTS2} s (window of {DVR_WINDOW} + 2 new)", 180, True, LIVE_SEGMENTS2 - 0.6, LIVE_SEGMENTS2 + 0.6)
                    else:
                        verify_media(files[0], f"{label}: 3 segments before the edge + the new ones, not the window of {DVR_WINDOW}", 180, True, 2.5, 6.6)
        op.locator("#liveFromStart").click()
        wait_for(lambda: api("settings")["liveFromStart"] is False, 3)
        op.close()
        edge_logs = [l for l in api("logs", 5000) if "the recording starts" in l]
        check(sum("at the live edge" in l for l in edge_logs) >= 2 and sum("at the start of the window" in l for l in edge_logs) >= 2,
              "live: the trace names the start point of each recording", "\n    " + "\n    ".join(l[-120:] for l in edge_logs))

        print("\n=== download from URL (popup), http and https only")
        r = api("addUrls", ["file:///etc/passwd", "javascript:alert(1)", "ftp://127.0.0.1/x.mp4", "not a url", "data:video/mp4;base64,AAAA"], "")
        check(r["added"] == [] and len(r["refused"]) == 5, "paste: file, javascript, ftp, plain text and data are refused", str(r))
        r = api("addUrls", [M + "plain.mp4"], "javascript:alert(1)")
        check(r["added"] == [] and r["refused"] == ["javascript:alert(1)"], "paste: a Referer that is not http(s) is refused", str(r))
        r = api("addUrls", [f"http://127.0.0.1:{page_port}/det.html?k=plain"], "")
        check(r["added"] == [] and len(r["unknown"]) == 1, "paste: a web page is not added (not a playlist or media file)", str(r))
        pp = popup(r_tab)
        pp.locator("#addUrlButton").click()
        check(pp.locator("#addUrls").is_visible(), "paste: the popup form opens")
        page_ref = f"http://127.0.0.1:{page_port}/watch/1"
        pp.locator("#urlList").fill(M + "std/master.m3u8\nfile:///etc/passwd")
        pp.locator("#urlReferer").fill(page_ref)
        pp.locator("#addUrlSubmit").click()
        res = pp.locator("#addUrlResult")
        check("file:///etc/passwd" in (res.text_content() or "") and "bad" in (res.get_attribute("class") or ""), "paste: the popup refuses the bad line and adds nothing",
              res.text_content())
        time.sleep(0.5)
        check(not [i for i in listing() if i["via"] == "paste"], "paste: nothing added for a list with a bad line")
        pp.locator("#urlList").fill(M + "std/master.m3u8\n\n  " + M + "dashnum/manifest.mpd  \n")
        pp.locator("#addUrlSubmit").click()
        pasted = wait_for(lambda: (lambda l: l if len(l) == 2 and all(i["state"] == 1 for i in l) else None)([i for i in listing() if i["via"] == "paste"]), 15) or []
        check(len(pasted) == 2 and all(i["tabId"] == -1 for i in pasted), "paste: two items, in no tab", str([(i["url"], i["tabId"], i["state"]) for i in pasted]))
        check(pp.locator("#view-all").get_attribute("aria-selected") == "true" and pp.locator(".entry:visible").count() >= 2,
              "paste: the popup shows the view 'All' with the new items")
        check("2" in (res.text_content() or ""), "paste: the result names the number of added items", res.text_content())
        pp.close()
        ps = next((i for i in pasted if i["url"] == M + "std/master.m3u8"), None)
        if ps:
            check(len(ps["qualities"]["video"]) == 2 and ps["qualities"]["audio"][-1] == "None", "paste: the same quality and audio choices as a found item", str(ps["qualities"]))
            lo = next(i for i, q in enumerate(ps["qualities"]["video"]) if "90p" in q)
            api("select", ps["id"], lo, ps["selected"]["audio"])
            files = run_dl(ps["id"], "paste std low quality (Referer from the form)")
            if files:
                verify_media(files[0], "paste std low quality", 90, True)
        r = api("addUrls", [M + "plain.mp4", M + "plain.mp4"], page_ref)
        pf = wait_for(lambda: next((i for i in listing() if i["via"] == "paste" and i["url"] == M + "plain.mp4" and i["state"] == 1), None), 10)
        check(len(r["added"]) == 2 and len([i for i in listing() if i["via"] == "paste" and i["url"] == M + "plain.mp4"]) == 1, "paste: one item for a URL pasted twice")
        if pf:
            files = run_dl(pf["id"], "paste plain mp4")
            if files:
                verify_media(files[0], "paste plain mp4", 180, True)

        print("\n=== list page: download all videos on the page (links of the page only)")
        paths0 = len(media_log["paths"])
        lp = ctx.new_page()
        lp.goto(f"http://127.0.0.1:{page_port}/sites/list.html")
        lp.wait_for_function("document.title.includes('[')", timeout=15_000)
        l_tab = api("tabIdOf", "sites/list.html")
        wait_for(lambda: len([i for i in tab_items(l_tab).values() if i["state"] == 1]) >= SITES_LIST, 30)
        time.sleep(1.5)
        li = tab_items(l_tab)
        check(len(li) == SITES_LIST, f"list: all {SITES_LIST} links listed (the rule allows more than the 30 links of other pages)", str(len(li)))
        pp = popup(l_tab)
        btn = pp.locator("#downloadPage")
        check(btn.is_visible() and str(SITES_LIST) in (btn.text_content() or ""), "list: 'download all videos on this page' with the count", btn.text_content())
        n0 = len([d for d in api("downloads") if d["state"] == "complete"])
        btn.click()
        done = wait_for(lambda: all(i["state"] == 6 for i in tab_items(l_tab).values()), 180, 1.0)
        check(bool(done), f"list: all {SITES_LIST} downloads COMPLETED", str(sorted({i['state'] for i in tab_items(l_tab).values()})))
        n1 = len([d for d in api("downloads") if d["state"] == "complete"])
        check(n1 - n0 == SITES_LIST, f"list: {SITES_LIST} files saved", str(n1 - n0))
        extra = [x for x in media_log["paths"][paths0:] if not re.fullmatch(r"/vod/l\d\d/v\.mp4", x)]
        check(not extra, "list: no request besides the linked media files (no crawling)", str(extra[:5]))
        pp.close()
        lp.close()

        check(scratch_empty() == [], "sites: scratch removed")
        logs = api("logs", 5000)
        errors = [l for l in logs if " - ERROR - " in l]
        check(not errors, "sites: no ERROR lines in the trace log", "\n    " + "\n    ".join(e[:300] for e in errors[:8]))
        check(media_log["denied"] == denied_s, "sites: no request refused by the media origin", str(media_log["denied_urls"][-3:]))

    def listing_sections():
        """List pages: links that look like video pages, the popup list, nothing fetched before a click, 2 at a time, status per entry."""
        api("clearLogs")
        denied_l = media_log["denied"]
        listing_log["fetched"].clear()
        listing_log["max"] = 0
        # The first part is about the text of the pages only: no background tab.
        sw.evaluate("() => chrome.storage.local.set({listingTab: false})")
        print("\n=== list pages: a channel page that links to video pages")
        pg = ctx.new_page()
        pg.goto(f"http://127.0.0.1:{page_port}/listing/index.html")
        pg.wait_for_function("document.cookie.includes('sid=')", timeout=15_000)
        tab = api("tabIdOf", "listing/index.html")
        time.sleep(1.5)
        pp = popup(tab)
        box = pp.locator("#listing")
        check(wait_for(lambda: box.is_visible(), 10), "listing: the section shows for a page with links to video pages and no item")
        check(box.evaluate("el => el.open"), "listing: open at first when the tab has no item")
        rows = pp.locator("#listingList li")
        urls = [r.get_attribute("data-url") for r in rows.all()]
        base = f"http://127.0.0.1:{page_port}/listing/"
        check(urls == [base + "v/mp4.html", base + "watch/hls.html", base + "watch/none.html", base + "watch/broken.html"],
              "listing: exactly the four video pages (thumbnail link, path hints; no nav, about, other site, this page, duplicate)", str(urls))
        check(rows.nth(0).locator("a").text_content() == "Movie MP4", "listing: the title of a thumbnail link comes from the image alt text", str(rows.nth(0).locator("a").text_content()))
        check(rows.nth(1).locator("a").text_content() == "HLS clip", "listing: the title of a text link is its text")
        check(not listing_log["fetched"] and not tab_items(tab), "listing: nothing is fetched and no item exists before a click", str(listing_log["fetched"]))
        check(pp.locator("#listingAll").is_visible(), "listing: the button 'Find all videos' shows")

        # A URL that is not in the list is never fetched, also when a message asks for it.
        pp.evaluate("""([tab, url]) => { const p = chrome.runtime.connect({ name: "popup" });
            p.postMessage({ type: "listingResolve", data: { tabId: tab, urls: [url] } }); }""", [tab, base + "watch/evil.html"])
        time.sleep(1.5)
        check(not listing_log["fetched"], "listing: a URL outside the list is not fetched", str(listing_log["fetched"]))

        rows.nth(0).locator("button").click()
        check(wait_for(lambda: rows.nth(0).get_attribute("data-status") == "found", 10), "listing: one click on 'Find video' finds the MP4 page", str(rows.nth(0).get_attribute("data-status")))
        got = wait_for(lambda: tab_items(tab), 10)
        mp4 = next((i for k, i in got.items() if k == "files/one.mp4"), None)
        check(len(listing_log["fetched"]) == 1 and listing_log["fetched"][0]["path"].endswith("/v/mp4.html"), "listing: only that page was fetched", str(listing_log["fetched"]))
        check(bool(mp4) and mp4["type"] == "VIDEO_FILE" and mp4["fileName"].startswith("Fun_MP4_"), "listing: the item is in the tab, named by the og:title of the video page",
              str(mp4 and mp4["fileName"]))
        check("sid=listing1" in listing_log["fetched"][0]["cookie"], "listing: the cookies of the browser go with the request", str(listing_log["fetched"][0]))

        listing_log["max"] = 0
        pp.locator("#listingAll").click()
        done = wait_for(lambda: all(rows.nth(i).get_attribute("data-status") in ("found", "none", "error") for i in range(4)), 20)
        check(bool(done), "listing: 'Find all videos' ends with a status for each entry",
              str([rows.nth(i).get_attribute("data-status") for i in range(4)]))
        check(listing_log["max"] == 2, "listing: two pages at a time at most", str(listing_log["max"]))
        check(rows.nth(1).get_attribute("data-status") == "found" and rows.nth(2).get_attribute("data-status") == "none"
              and rows.nth(3).get_attribute("data-status") == "error", "listing: HLS page found, script page nothing, broken page error",
              str([rows.nth(i).get_attribute("data-status") for i in range(4)]))
        check(len([f for f in listing_log["fetched"] if f["path"].endswith("/v/mp4.html")]) == 1, "listing: a page that is done is not fetched again by 'Find all'")
        check("nothing" in (rows.nth(2).locator(".lstatus").text_content() or "").lower() or "no video" in (rows.nth(2).locator(".lstatus").text_content() or "").lower(),
              "listing: 'nothing found' text for the page that needs scripts", str(rows.nth(2).locator(".lstatus").text_content()))
        check("500" in (rows.nth(3).locator(".lstatus").text_content() or ""), "listing: the error text names the HTTP status", str(rows.nth(3).locator(".lstatus").text_content()))
        check(rows.nth(3).locator("button").is_visible() and rows.nth(2).locator("a").get_attribute("href") == base + "watch/none.html",
              "listing: a failed entry has 'Try again', every entry links to its page")
        got = tab_items(tab)
        check(set(got) == {"files/one.mp4", "std/master.m3u8"}, "listing: the tab has the MP4 and the HLS item", str(sorted(got)))
        hls = got.get("std/master.m3u8")
        if hls:
            check(hls["fileName"].startswith("Fun_HLS_"), "listing: the HLS item is named by the og:title of its page", hls["fileName"])
        check(pp.locator("#listing").is_visible(), "listing: the section stays after the first item (the user used it)")
        if mp4:
            before = {d["id"] for d in api("downloads")}
            api("start", mp4["id"])
            check(wait_state(mp4["id"], "COMPLETED"), "listing: the found item downloads (Referer: the video page)")
            new = [d for d in api("downloads") if d["id"] not in before and d["state"] == "complete"]
            check(bool(new) and os.path.getsize(new[0]["filename"]) > 1000, "listing: the file is saved", str(new))
        pp.close()
        pg.close()

        print("\n=== list pages: a page that builds its video in script (background tab), then 'Find and download all'")
        sw.evaluate("() => chrome.storage.local.set({listingTab: true, maxDownloads: 1})")
        time.sleep(0.5)
        tabs_now = lambda: sw.evaluate("async () => (await chrome.tabs.query({})).length")
        pg = ctx.new_page()
        pg.goto(f"http://127.0.0.1:{page_port}/listing/index2.html")
        tab = api("tabIdOf", "listing/index2.html")
        time.sleep(1.5)
        pp = popup(tab)
        rows = pp.locator("#listingList li")
        check(wait_for(lambda: rows.count() == 4, 10), "background tab: the list has four entries", str(rows.count()))
        btn = pp.locator("#listingAllDl")
        check(btn.is_visible() and "(4)" in btn.inner_text() and pp.locator("#listingAll").is_visible(),
              "find and download: a second button shows the count next to 'Find all videos'", btn.inner_text())
        check(bool(btn.get_attribute("title")), "find and download: the button has a tooltip")
        n_items0, base_tabs = len(tab_items(tab)), tabs_now()
        check(n_items0 == 0, "find and download: nothing is listed before the click", str(sorted(tab_items(tab))))
        dls0 = len(api("downloads"))
        btn.click()
        peak, states_peak = base_tabs, 0
        end = time.time() + 120
        while time.time() < end:
            peak = max(peak, tabs_now())
            running = [i for i in listing() if i["tabId"] == tab and i["state"] in (2, 3)]
            states_peak = max(states_peak, len(running))
            if all(rows.nth(i).get_attribute("data-status") in ("found", "none", "error") for i in range(4)) and pp.locator("#listingStarted").is_visible():
                break
            time.sleep(0.15)
        st = [rows.nth(i).get_attribute("data-status") for i in range(4)]
        check(st == ["found", "found", "found", "none"], "background tab: script pages and the playlist page found, the empty page 'nothing found'", str(st))
        check(peak <= base_tabs + 1, "background tab: at most one extra tab at a time", f"{base_tabs} -> {peak}")
        check(bool(wait_for(lambda: tabs_now() == base_tabs, 10)), "background tab: the tab is closed again", f"{base_tabs} -> {tabs_now()}")
        got = tab_items(tab)
        check(set(got) == {"files/two.mp4", "files/one.mp4", "std/master.m3u8"}, "background tab: the items belong to the tab of the list page", str(sorted(got)))
        check(all(i["via"] == "listing" for i in got.values()), "background tab: items are marked 'listing'", str({k: i["via"] for k, i in got.items()}))
        check(got.get("files/two.mp4", {}).get("fileName", "").startswith("Script_Page_two_"), "background tab: the item is named by the title of its page",
              str({k: i["fileName"] for k, i in got.items()}))
        check("2 " in (pp.locator("#listingStarted").inner_text() or "") or "3 " in (pp.locator("#listingStarted").inner_text() or ""),
              "find and download: the popup says how many downloads started", pp.locator("#listingStarted").inner_text())
        check(bool(wait_for(lambda: all(i["state"] == 6 for i in tab_items(tab).values()) and len(tab_items(tab)) == 3, 90)),
              "find and download: every found item downloaded", str({k: i["state"] for k, i in tab_items(tab).items()}))
        check(states_peak <= 1, "find and download: the limit of parallel downloads (1) holds, the others wait", str(states_peak))
        queued = [l for l in api("logs", 5000) if "QUEUED (maximum number of downloads running)" in l]
        check(len(queued) >= 1, "find and download: started in a row with a limit of 1, the others wait in the queue", str(len(queued)))
        check(len(api("downloads")) - dls0 == 3, "find and download: three files saved", str(len(api("downloads")) - dls0))
        pp.close()
        # The page of the user stays: its own tab was never navigated.
        check(pg.url.endswith("/listing/index2.html"), "background tab: the tab of the user was not navigated", pg.url)
        pg.close()
        # The setting off: no tab is opened, the script page gives 'nothing found'.
        sw.evaluate("() => chrome.storage.local.set({listingTab: false})")
        time.sleep(0.5)
        pg = ctx.new_page()
        pg.goto(f"http://127.0.0.1:{page_port}/listing/index2.html")
        tab2 = api("tabIdOf", "listing/index2.html")
        time.sleep(1.5)
        base_tabs = tabs_now()
        res = api("listingFind", tab2, [f"http://127.0.0.1:{page_port}/listing/watch/script.html"])
        check([e["status"] for e in res["entries"] if e["url"].endswith("/watch/script.html")] == ["none"], "background tab: option off: the script page gives 'nothing found'", str(res["entries"]))
        check(tabs_now() == base_tabs, "background tab: option off: no tab opened")
        pg.close()
        sw.evaluate("() => chrome.storage.local.remove(['listingTab', 'maxDownloads'])")

        print("\n=== list pages: a page with its own video, a rule with selector, include, exclude, title and media patterns")
        vp = ctx.new_page()
        vp.goto(f"http://127.0.0.1:{page_port}/listing/withvideo.html")
        v_tab = api("tabIdOf", "listing/withvideo.html")
        check(bool(wait_for(lambda: tab_items(v_tab), 10)), "listing: a page with its own video lists it")
        pp = popup(v_tab)
        check(not pp.locator("#listing").is_visible(), "listing: the section is hidden when the tab already has an item")
        pp.close()
        vp.close()
        listing_log["fetched"].clear()
        rp = ctx.new_page()
        rp.goto(f"http://127.0.0.1:{page_port}/listing/rule.html")
        r_tab = api("tabIdOf", "listing/rule.html")
        time.sleep(1.5)
        pp = popup(r_tab)
        rows = pp.locator("#listingList li")
        check(wait_for(lambda: rows.count() == 5, 10), "rule listing: selector, exclude and max give five entries (clip 99 and the other link left out)", str(rows.count()))
        titles = [r.locator("a").text_content() for r in rows.all()]
        check(titles == [f"Clip number {i}" for i in range(1, 6)], "rule listing: titles from the data-name attribute", str(titles))
        rows.nth(0).locator("button").click()
        check(wait_for(lambda: rows.nth(0).get_attribute("data-status") == "found", 10), "rule listing: the media pattern finds the file in the script of the page",
              str(rows.nth(0).get_attribute("data-status")))
        check(len(listing_log["fetched"]) == 1, "rule listing: one page fetched", str(listing_log["fetched"]))
        pp.close()
        rp.close()

        print("\n=== list pages: phone layout (360 px)")
        lp = ctx.new_page()
        lp.goto(f"http://127.0.0.1:{page_port}/listing/index.html")
        l_tab = api("tabIdOf", "listing/index.html")
        time.sleep(1.5)
        mp = mobile_page(f"chrome-extension://{ext_id}/popup.html?tab={l_tab}")
        mp.wait_for_selector("#listing:not([hidden])", timeout=10_000)
        time.sleep(0.5)
        check_layout(mp, "listing phone layout", "listing.png")
        mp.close()
        lp.close()

        logs = api("logs", 5000)
        errors = [l for l in logs if " - ERROR - " in l]
        check(not errors, "listing: no ERROR lines in the trace log", "\n    " + "\n    ".join(e[:300] for e in errors[:8]))
        check(media_log["denied"] == denied_l, "listing: no request refused by the media origin", str(media_log["denied_urls"][-3:]))

    def rules_sections():
        """Sites without detection, hide rules (text, glob, regex, size, shipped list), import/export, restart."""
        global sw, ctx
        api("clearLogs")
        api("setRules", {"blocked": [], "hide": [], "presetOff": []})
        plain_size = os.path.getsize(os.path.join(args.fixtures, "plain.mp4"))

        def set_rules(r: dict):
            api("setRules", r)
            want = {"blocked": r.get("blocked", []), "presetOff": r.get("presetOff", []),
                    "hide": [(h["type"], h["pattern"], h.get("minSize", 0), h.get("enabled", True)) for h in r.get("hide", [])]}
            got = lambda: (lambda s: {"blocked": s["blocked"], "presetOff": s["presetOff"],
                                      "hide": [(h["type"], h["pattern"], h["minSize"], h["enabled"]) for h in s["hide"]]})(api("rules"))
            check(wait_for(lambda: got() == want, 5), "rules stored", str(api("rules")))
            time.sleep(0.5)   # the background applies the change

        def badge(tab: int) -> str:
            return api("badge", tab)

        print("\n=== sites without detection: popup button, options list")
        bp = ctx.new_page()
        b_tab, got = det_page(bp, "plain", {"det/a.mp4"})
        pp = popup(b_tab)
        btn = pp.locator("#blockSite")
        check(btn.is_visible() and btn.get_attribute("aria-pressed") == "false" and "127.0.0.1" in (btn.get_attribute("title") or ""),
              "block: the popup offers 'do not detect on 127.0.0.1'", str(btn.get_attribute("title")))
        btn.click()
        check(bool(wait_for(lambda: api("rules")["blocked"] == ["127.0.0.1"], 5)), "block: the popup button stores the site", str(api("rules")))
        check(bool(wait_for(lambda: not tab_items(b_tab) and badge(b_tab) == "", 5)), "block: the items of the tab are removed, no badge",
              f"{sorted(tab_items(b_tab))} badge={badge(b_tab)!r}")
        check(bool(wait_for(lambda: btn.get_attribute("aria-pressed") == "true", 3)), "block: the button shows the site as off")
        check("127.0.0.1" in (pp.locator("#empty").text_content() or ""), "block: the popup says that detection is off", pp.locator("#empty").text_content())
        pp.close()
        paths0, denied0 = len(media_log["paths"]), media_log["denied"]
        for key in ("plain", "links", "dynamic"):
            bp.goto(f"http://127.0.0.1:{page_port}/det.html?k={key}")
            bp.wait_for_function("document.title.includes('[')", timeout=15_000)
            time.sleep(2.5)
            check(not tab_items(b_tab) and badge(b_tab) == "", f"block: det {key} lists nothing, no badge", f"{sorted(tab_items(b_tab))} {badge(b_tab)!r}")
        check(len(media_log["paths"]) == paths0 and media_log["denied"] == denied0, "block: no request of ours to the media server (no size check)",
              str(media_log["paths"][paths0:][:5]))
        op = ctx.new_page()
        op.on("pageerror", lambda e: FAILURES.append("options page error: " + str(e)))
        op.goto(f"chrome-extension://{ext_id}/options.html")
        op.wait_for_selector("#blockedList")
        row = op.locator("#blockedList li", has_text="127.0.0.1")
        check(row.count() == 1, "block: the options page lists the site")
        row.locator("button.remove").click()
        check(bool(wait_for(lambda: api("rules")["blocked"] == [], 5)), "block: 'remove' in the options page switches detection on again", str(api("rules")))
        op.locator("#siteInput").fill("https://www.Example.ORG/watch?v=1")
        op.locator("#addSite button").click()
        check(bool(wait_for(lambda: api("rules")["blocked"] == ["example.org"], 5)), "block: the options page adds a site by URL (host, no www.)", str(api("rules")))
        op.locator("#siteInput").fill("not a site!")
        op.locator("#addSite button").click()
        time.sleep(0.3)
        check(api("rules")["blocked"] == ["example.org"] and "bad" in (op.locator("#rulesStatus").get_attribute("class") or ""),
              "block: a bad site name is refused", op.locator("#rulesStatus").text_content())
        det_page(bp, "plain", {"det/a.mp4"}, b_tab)
        # Subdomains are covered. A blocked host "localhost" blocks the page, not the media origin.
        set_rules({"blocked": ["localhost"]})
        paths0 = len(media_log["paths"])
        lp = ctx.new_page()
        lp.goto(f"http://localhost:{page_port}/det.html?k=links")
        lp.wait_for_function("document.title.includes('[')", timeout=15_000)
        l_tab = api("tabIdOf", f"localhost:{page_port}/det.html?k=links")
        time.sleep(3)
        check(not tab_items(l_tab) and badge(l_tab) == "" and len(media_log["paths"]) == paths0,
              "block: the content script reports nothing on a blocked site (links page: no item, no badge, no request)", str(sorted(tab_items(l_tab))))
        lp.close()
        set_rules({})

        print("\n=== hide rules: glob, regex, size, the shipped list, 'show hidden'")
        set_rules({"hide": [{"type": "glob", "pattern": "*/det/c.*", "minSize": 0, "enabled": True},
                            {"type": "regex", "pattern": r"/det/e\.mp3$", "minSize": 0, "enabled": True}]})
        hp = ctx.new_page()
        hp.goto(f"http://127.0.0.1:{page_port}/det.html?k=dynamic")
        hp.wait_for_function("document.title.includes('[')", timeout=15_000)
        h_tab = api("tabIdOf", "det.html?k=dynamic")
        c = wait_for(lambda: tab_items(h_tab).get("det/c.mp4"), 10)
        check(bool(c) and c.get("hidden") == "*/det/c.*", "glob rule: the item is listed as hidden by the rule", str(c and c.get("hidden")))
        check(badge(h_tab) == "", "glob rule: a hidden item does not count in the badge", repr(badge(h_tab)))
        pp = popup(h_tab)
        check(pp.locator(".entry:visible").count() == 0, "popup: the hidden item does not show")
        tog = pp.locator("#showHidden")
        check(tog.is_visible() and "(1)" in (tog.text_content() or ""), "popup: 'show hidden items (1)'", tog.text_content())
        tog.click()
        e = pp.locator(".entry:visible")
        check(e.count() == 1 and e.locator(".tag-hidden").count() == 1 and tog.get_attribute("aria-pressed") == "true",
              "popup: the toggle shows the hidden item with the tag 'Hidden'")
        tog.click()
        check(pp.locator(".entry:visible").count() == 0, "popup: the toggle hides it again")
        pp.close()
        hp.close()
        ap_ = ctx.new_page()
        ap_.goto(f"http://127.0.0.1:{page_port}/det.html?k=audio")
        ap_.wait_for_function("document.title.includes('[')", timeout=15_000)
        a_tab = api("tabIdOf", "det.html?k=audio")
        e3 = wait_for(lambda: tab_items(a_tab).get("det/e.mp3"), 10)
        check(bool(e3) and e3.get("hidden") == r"/det/e\.mp3$" and badge(a_tab) == "", "regex rule: the mp3 is hidden, no badge", str(e3 and e3.get("hidden")))
        ap_.close()
        # Size rule: hide /det/a.mp4 only when smaller than its size + 1 (the size comes from the size check).
        set_rules({"hide": [{"type": "text", "pattern": "/DET/a.mp4", "minSize": plain_size + 1, "enabled": True}]})
        bp.goto(f"http://127.0.0.1:{page_port}/det.html?k=plain")
        a = wait_for(lambda: (lambda x: x if x and x.get("hidden") else None)(tab_items(b_tab).get("det/a.mp4")), 10)
        check(bool(a) and badge(b_tab) == "", "size rule: a file smaller than the rule size is hidden (text match ignores case)", str(tab_items(b_tab)))
        set_rules({"hide": [{"type": "text", "pattern": "/det/a.mp4", "minSize": plain_size, "enabled": True}]})
        a = wait_for(lambda: (lambda x: x if x and not x.get("hidden") else None)(tab_items(b_tab).get("det/a.mp4")), 5)
        check(bool(a) and wait_for(lambda: badge(b_tab) == "1", 3), "size rule: the same file is not smaller than its own size: it shows again (badge 1)",
              f"{tab_items(b_tab)} {badge(b_tab)!r}")
        set_rules({"hide": [{"type": "text", "pattern": "/det/a.mp4", "minSize": 0, "enabled": False}]})
        check(not tab_items(b_tab).get("det/a.mp4", {}).get("hidden"), "a rule that is switched off hides nothing")
        # Tracking pixels: with no minimum size the shipped list hides them.
        op.locator("#minFileSizeKiB").fill("0")
        op.locator("#minFileSizeKiB").press("Tab")
        check(bool(wait_for(lambda: api("settings")["minFileSize"] == 0, 3)), "options: minimum size 0")
        tp = ctx.new_page()
        tp.goto(f"http://127.0.0.1:{page_port}/det.html?k=tracking")
        tp.wait_for_function("document.title.includes('[')", timeout=15_000)
        t_tab = api("tabIdOf", "det.html?k=tracking")
        px = wait_for(lambda: (lambda d: d if len(d) == 2 else None)(tab_items(t_tab)), 10) or {}
        check(set(px) == {"det/pixel.mp4", "det/pixel2.mp4"} and all(i.get("hidden") for i in px.values()) and badge(t_tab) == "",
              "shipped list: tracking pixels are listed hidden, no badge", str({k: v.get("hidden") for k, v in px.items()}))
        preset = op.locator('#presetList li[data-id="preset:pixel"] input[type=checkbox]')
        check(preset.is_checked(), "options: the shipped pixel rule is on")
        preset.uncheck()
        check(bool(wait_for(lambda: api("rules")["presetOff"] == ["preset:pixel"], 3)), "options: a shipped rule can be switched off")
        check(bool(wait_for(lambda: all(not i.get("hidden") for i in tab_items(t_tab).values()) and badge(t_tab) == "2", 5)),
              "shipped rule off: the pixels show (badge 2)", f"{badge(t_tab)!r}")
        preset.check()
        wait_for(lambda: api("rules")["presetOff"] == [], 3)
        tp.close()
        op.locator("#minFileSizeKiB").fill("64")
        op.locator("#minFileSizeKiB").press("Tab")
        wait_for(lambda: api("settings")["minFileSize"] == 65536, 3)

        print("\n=== rule form, export and import (strict), unsafe regular expressions")
        set_rules({})
        op.locator("#ruleType").select_option("regex")
        op.locator("#rulePattern").fill("(a|ab)*c")
        op.locator("#addRule button").click()
        time.sleep(0.3)
        check(api("rules")["hide"] == [] and bool(op.locator("#ruleError").text_content()), "form: an unsafe regex (a|ab)*c is refused", op.locator("#ruleError").text_content())
        op.locator("#rulePattern").fill(".*.*x")
        op.locator("#addRule button").click()
        time.sleep(0.3)
        check(api("rules")["hide"] == [], "form: an unsafe regex .*.*x is refused")
        op.locator("#rulePattern").fill(r"\.ads\.example\.com/.*\.mp4")
        op.locator("#ruleMinSize").fill("100")
        op.locator("#addRule button").click()
        check(bool(wait_for(lambda: [(h["type"], h["minSize"]) for h in api("rules")["hide"]] == [("regex", 102400)], 3)), "form: a safe regex with a size is added",
              str(api("rules")))
        op.locator("#ruleType").select_option("glob")
        op.locator("#rulePattern").fill("*://cdn.example.net/*")
        op.locator("#addRule button").click()
        wait_for(lambda: len(api("rules")["hide"]) == 2, 3)
        op.locator('#hideList li').nth(1).locator("input[type=checkbox]").uncheck()
        check(bool(wait_for(lambda: [h["enabled"] for h in api("rules")["hide"]] == [True, False], 3)), "form: a rule can be switched off")
        set_blocked = api("rules")
        set_blocked["blocked"] = ["example.org"]
        api("setRules", set_blocked)
        wait_for(lambda: op.locator("#blockedList li", has_text="example.org").count() == 1, 3)
        before = {d["id"] for d in api("downloads")}
        op.locator("#exportRules").click()
        exp = wait_for(lambda: [d for d in api("downloads") if d["id"] not in before and d["state"] == "complete"], 10) or []
        exported = None
        if check(len(exp) == 1, "export: one file through the downloads API", str([d.get("filename") for d in exp])):
            try:
                exported = json.load(open(exp[0]["filename"]))
            except Exception as e:
                check(False, "export: the file is JSON", str(e))
        if exported:
            check(exported.get("format") == "libre-streamdl-rules" and exported.get("blocked") == ["example.org"]
                  and [(h["type"], h["pattern"], h["enabled"]) for h in exported.get("hide", [])]
                  == [("regex", r"\.ads\.example\.com/.*\.mp4", True), ("glob", "*://cdn.example.net/*", False)],
                  "export: sites and rules in the file (no ids)", json.dumps(exported)[:300])
        tmpd = tempfile.mkdtemp(prefix="streamdl-test-rules-")

        def imp(name: str, content: str | bytes):
            p = os.path.join(tmpd, name)
            open(p, "wb").write(content.encode() if isinstance(content, str) else content)
            op.locator("#importRules").set_input_files(p)
            time.sleep(0.6)
            return op.locator("#rulesStatus").text_content() or "", "bad" in (op.locator("#rulesStatus").get_attribute("class") or "")

        good = {"format": "libre-streamdl-rules", "version": 1, "blocked": ["video.example.com", "www.Tracker.Example"],
                "hide": [{"type": "glob", "pattern": "*/det/c.*", "minSize": 0, "enabled": True}], "presetOff": ["preset:beacon"]}
        msg, bad = imp("good.json", json.dumps(good))
        r = api("rules")
        check(not bad and r["blocked"] == ["video.example.com", "tracker.example"] and [h["pattern"] for h in r["hide"]] == ["*/det/c.*"]
              and r["presetOff"] == ["preset:beacon"], "import: a good file replaces the rules", f"{msg} {r}")
        snapshot = api("rules")
        for name, content, what in (
                ("bad.json", "{not json", "not JSON"),
                ("extra.json", json.dumps({**good, "script": "alert(1)"}), "an unknown key"),
                ("format.json", json.dumps({**good, "format": "other"}), "another format"),
                ("rulekey.json", json.dumps({**good, "hide": [{"type": "glob", "pattern": "*x*", "run": True}]}), "an unknown rule key"),
                ("type.json", json.dumps({**good, "hide": [{"type": "js", "pattern": "x"}]}), "an unknown rule type"),
                ("domain.json", json.dumps({**good, "blocked": ["exa mple.org"]}), "a bad site name"),
                ("size.json", json.dumps({**good, "hide": [{"type": "text", "pattern": "x", "minSize": -1}]}), "a negative size"),
                ("long.json", json.dumps({**good, "hide": [{"type": "regex", "pattern": "a" * 201}]}), "a pattern longer than 200"),
                ("nested.json", json.dumps({**good, "hide": [{"type": "regex", "pattern": "^(a+)+$"}]}), "the unsafe regex ^(a+)+$"),
                ("backref.json", json.dumps({**good, "hide": [{"type": "regex", "pattern": "(a)\\1"}]}), "a back reference"),
                ("many.json", json.dumps({**good, "hide": [{"type": "text", "pattern": f"x{i}"} for i in range(201)]}), "201 rules"),
                ("big.json", json.dumps({**good, "pad": "x" * 70_000}), "a file over 64 KiB"),
                ("preset.json", json.dumps({**good, "presetOff": ["preset:nope"]}), "an unknown shipped rule")):
            msg, bad = imp(name, content)
            check(bad and api("rules") == snapshot, f"import: refused, rules unchanged: {what}", msg)
        check("(a+)+" in imp("nested.json", json.dumps({**good, "hide": [{"type": "regex", "pattern": "^(a+)+$"}]}))[0],
              "import: the message names the refused pattern")
        shutil.rmtree(tmpd, ignore_errors=True)
        op.close()

        print("\n=== rules after a browser restart")
        set_rules({"blocked": ["localhost"], "hide": [{"type": "glob", "pattern": "*/det/c.*", "minSize": 0, "enabled": True}], "presetOff": ["preset:beacon"]})
        stored = api("rules")
        hist = api("history")
        bp.close()
        ctx.close()
        ctx = pw.chromium.launch_persistent_context(
            profile, channel="chromium", headless=not args.headed,
            args=[f"--disable-extensions-except={args.ext}", f"--load-extension={args.ext}"],
            ignore_default_args=["--disable-extensions"], downloads_path=dl_dir, accept_downloads=True)
        sw = next((w for w in ctx.service_workers if w.url.startswith("chrome-extension://")), None) \
            or ctx.wait_for_event("serviceworker", timeout=15_000)
        check(api("rules") == stored, "restart: the rules are still there", str(api("rules")))
        check(api("history") == hist, "restart: the history is not changed by the rules (own storage key)")
        hp = ctx.new_page()
        hp.goto(f"http://127.0.0.1:{page_port}/det.html?k=dynamic")
        hp.wait_for_function("document.title.includes('[')", timeout=15_000)
        h_tab = api("tabIdOf", "det.html?k=dynamic")
        c = wait_for(lambda: tab_items(h_tab).get("det/c.mp4"), 10)
        check(bool(c) and c.get("hidden") == "*/det/c.*", "restart: the hide rule still applies", str(c))
        paths0 = len(media_log["paths"])
        hp.goto(f"http://localhost:{page_port}/det.html?k=links")
        hp.wait_for_function("document.title.includes('[')", timeout=15_000)
        time.sleep(3)
        check(not tab_items(h_tab) and len(media_log["paths"]) == paths0, "restart: the blocked site is still blocked", str(sorted(tab_items(h_tab))))
        hp.close()
        api("setRules", {"blocked": [], "hide": [], "presetOff": []})
        errors = [l for l in api("logs", 5000) if " - ERROR - " in l]
        check(not errors, "rules: no ERROR lines in the trace log", "\n    " + "\n    ".join(e[:300] for e in errors[:8]))

    def actions_sections():
        """Toolbar button (quick download), context menu and keyboard shortcuts. Native menus and keys cannot be
        clicked from Playwright: the test API calls the handlers of the real listeners."""
        api("clearLogs")
        denied0 = media_log["denied"]
        popup_url = f"chrome-extension://{ext_id}/popup.html"

        def list_targets(cdp):
            return [t_ for t_ in cdp.send("Target.getTargets")["targetInfos"] if t_["url"].startswith(popup_url)]

        def close_lists():
            # The toolbar popup is not a Playwright page. CDP sees it.
            helper = ctx.new_page()
            cdp = ctx.new_cdp_session(helper)
            try:
                for t_ in list_targets(cdp):
                    cdp.send("Target.closeTarget", {"targetId": t_["targetId"]})
                wait_for(lambda: api("lists") == 0, 5)
            finally:
                cdp.detach()
                helper.close()

        def list_opened(r, tab: int, label: str):
            # openPopup needs a focused window. Else the list opens as a small window with ?tab=.
            ok = r in ("popup", "window") and bool(wait_for(lambda: api("lists") > 0, 5))
            check(ok, f"{label}: the list opens ({r})", f"{r}, {api('lists')} lists connected")

        def det(key: str):
            pg_ = ctx.new_page()
            expect = {"plain": {"det/a.mp4"}, "source": {"det/b.mp4"}, "links": {"det/f.mp4", "det/e.mp3"}}[key]
            tab, got = det_page(pg_, key, expect)
            return pg_, tab, got

        print("\n=== toolbar button, context menu, keyboard shortcuts: registration and defaults")
        cfg = api("settings")
        check(cfg["toolbarClick"] == "popup" and cfg["contextMenu"] is True, "actions: defaults (click opens the list, context menu on)", str(cfg))
        menus = {m["id"]: m for m in api("menus")}
        check(list(menus) == ["streamdl-this", "streamdl-all", "streamdl-list"], "menu: three entries registered", str(list(menus)))
        if len(menus) == 3:
            check(menus["streamdl-this"]["title"] == "Download this video with Segmentum" and menus["streamdl-this"]["contexts"] == ["video", "audio", "link"],
                  "menu: 'Download this video with Segmentum' on video, audio and links", str(menus["streamdl-this"]))
            check(menus["streamdl-all"]["title"] == "Download all videos on this page" and "page" in menus["streamdl-all"]["contexts"],
                  "menu: 'Download all videos on this page' on the page", str(menus["streamdl-all"]))
            check(menus["streamdl-list"]["title"] == "Open Segmentum list" and "action" in menus["streamdl-list"]["contexts"],
                  "menu: 'Open Segmentum list' on the page and on the toolbar button", str(menus["streamdl-list"]))
        cmds = {c["name"]: c for c in api("commands")}
        check(set(cmds) == {"_execute_action", "open-list", "download-first", "download-all"}, "commands: four shortcuts declared", str(sorted(cmds)))
        keys = {n: c.get("shortcut", "") for n, c in cmds.items()}
        want = {"_execute_action": "Alt+Shift+S", "open-list": "Alt+Shift+L", "download-first": "Alt+Shift+D", "download-all": "Alt+Shift+P"}
        check(all(keys.get(n) in (k, "") for n, k in want.items()) and any(keys.values()), "commands: default keys Alt+Shift+S/L/D/P", str(keys))

        print("\n=== toolbar button: click opens the list (default)")
        p1, t1, g1 = det("plain")
        a = g1.get("det/a.mp4")
        check(api("popup", t1).endswith("/popup.html") and api("quickItem", t1) is None, "default: the tab has the popup", api("popup", t1))
        list_opened(api("actionClick", t1), t1, "default click")
        close_lists()
        check(a is not None and api("get", a["id"])["state"] == 1, "default click: nothing downloads")

        print("\n=== options: quick download and the context menu switch")
        op = ctx.new_page()
        op.on("pageerror", lambda e: FAILURES.append("options page error: " + str(e)))
        op.goto(f"chrome-extension://{ext_id}/options.html")
        op.wait_for_selector("#toolbarClick")
        rows = {r.get_attribute("data-command"): r.locator("code").text_content() for r in op.locator("#shortcuts li").all()}
        check(set(rows) == set(want), "options: the shortcuts are listed", str(rows))
        check(op.locator("#shortcutSettings").is_visible(), "options: a button opens the browser's shortcut settings")
        op.locator("#toolbarClick").select_option("quick")
        check(bool(wait_for(lambda: api("settings")["toolbarClick"] == "quick", 5)), "options: quick download stored")
        op.reload()
        op.wait_for_selector("#toolbarClick")
        check(op.locator("#toolbarClick").input_value() == "quick", "options: the setting stays after a reload")

        print("\n=== quick download: one item downloads on a click, two items open the list")
        check(bool(wait_for(lambda: api("popup", t1) == "" and a and api("quickItem", t1) == a["id"], 5)),
              "quick: a tab with one item has no popup (the click comes to the background)", repr(api("popup", t1)))
        if a:
            before = {d["id"] for d in api("downloads")}
            r = api("actionClick", t1)
            check(r == f"started {a['id']}", "quick: the click starts the only item", str(r))
            check(wait_state(a["id"], "COMPLETED", 30_000), "quick: the item downloads with the default choices")
            new = wait_for(lambda: [d for d in api("downloads") if d["id"] not in before and d["state"] == "complete"], 10) or []
            check(len(new) == 1, "quick: one file saved", str(new))
            check(bool(wait_for(lambda: api("popup", t1).endswith("/popup.html"), 5)), "quick: after the start a click opens the list again", api("popup", t1))
            list_opened(api("actionClick", t1), t1, "quick, finished item")
            close_lists()
        p2, t2, g2 = det("links")
        time.sleep(0.5)
        check(api("popup", t2).endswith("/popup.html") and api("quickItem", t2) is None, "quick: a tab with two items keeps the popup", api("popup", t2))
        list_opened(api("actionClick", t2), t2, "quick, two items")
        close_lists()
        check(all(i["state"] == 1 for i in g2.values()) and all(api("get", i["id"])["state"] == 1 for i in g2.values()), "quick, two items: nothing downloads")

        print("\n=== context menu: the handler downloads the right item")
        p1.close()   # tabIdOf finds the first tab with the URL
        p3, t3, g3 = det("plain")
        check(bool(wait_for(lambda: api("popup", t3) == "", 5)), "open list: the quick tab has no popup")
        r = api("menuClick", {"menuItemId": "streamdl-list", "pageUrl": p3.url}, t3)
        list_opened(r, t3, "menu 'Open Segmentum list' on a quick tab")
        check(api("popup", t3).endswith("/popup.html"), "open list: the popup is on while the list is open", api("popup", t3))
        close_lists()
        check(bool(wait_for(lambda: api("popup", t3) == "", 5)), "open list: the quick download comes back when the list closes", repr(api("popup", t3)))
        r = api("menuClick", {"menuItemId": "streamdl-all", "pageUrl": p2.url}, t2)
        ids2 = sorted(i["id"] for i in g2.values())
        check(r == "started " + ",".join(map(str, ids2)), "menu 'Download all videos on this page': both items start, oldest first", str(r))
        for i in ids2:
            check(wait_state(i, "COMPLETED", 30_000), f"menu all: item {i} COMPLETED")
        p2.close()
        p4, t4, g4 = det("source")
        b = g4.get("det/b.mp4")
        r = api("menuClick", {"menuItemId": "streamdl-this", "srcUrl": M + "det/b.mp4?player=1", "pageUrl": p4.url, "mediaType": "video"}, t4)
        check(b is not None and r == f"started {b['id']}", "menu 'Download this video' on the <video>: the item of the element starts (query ignored)", str(r))
        if b:
            check(wait_state(b["id"], "COMPLETED", 30_000), "menu this (video): COMPLETED")
        p5, t5, g5 = det("links")
        f = g5.get("det/f.mp4")
        r = api("menuClick", {"menuItemId": "streamdl-this", "linkUrl": M + "det/f.mp4", "pageUrl": p5.url}, t5)
        check(f is not None and r == f"started {f['id']}", "menu this on a media link: the listed item of the link starts", str(r))
        check(api("get", g5["det/e.mp3"]["id"])["state"] == 1, "menu this on a link: the other item stays")
        n0 = len(listing())
        r = api("menuClick", {"menuItemId": "streamdl-this", "linkUrl": M + "det/c.mp4", "pageUrl": p5.url}, t5)
        pasted = next((i for i in listing() if i["url"] == M + "det/c.mp4" and i["tabId"] == -1), None)
        check(pasted is not None and pasted["via"] == "paste" and r == f"started {pasted['id']}",
              "menu this on an unknown link: added by 'Download from URL' and started", f"{r} {pasted}")
        if pasted:
            check(wait_state(pasted["id"], "COMPLETED", 30_000), "menu this (unknown link): COMPLETED (the page is the Referer)")
        r = api("menuClick", {"menuItemId": "streamdl-this", "linkUrl": f"http://127.0.0.1:{page_port}/det.html?k=plain", "pageUrl": p5.url}, t5)
        check(r == "not media", "menu this on a link to a web page: nothing is added", str(r))
        check(len(listing()) == n0 + 1, "menu this: only the media link was added")

        print("\n=== keyboard shortcuts: the command handler")
        p5.close()
        p6, t6, g6 = det("links")
        ids6 = sorted(i["id"] for i in g6.values())
        r = api("command", "download-first", t6)
        check(r == f"started {ids6[0]}", "command download-first: the first item of the tab starts", str(r))
        wait_for(lambda: api("get", ids6[0])["state"] != 1, 5)
        r = api("command", "download-all", t6)
        check(r == f"started {ids6[1]}", "command download-all: the other ready item starts", str(r))
        for i in ids6:
            check(wait_state(i, "COMPLETED", 30_000), f"commands: item {i} COMPLETED")
        list_opened(api("command", "open-list", t6), t6, "command open-list")
        close_lists()
        check(api("command", "download-first", t6) == "none", "command download-first: nothing ready, nothing starts")

        print("\n=== the setting hides the context menu")
        op.locator("#contextMenu").uncheck()
        check(bool(wait_for(lambda: api("settings")["contextMenu"] is False and api("menus") == [], 5)), "menu off: no entry registered", str(api("menus")))
        op.locator("#contextMenu").check()
        check(bool(wait_for(lambda: len(api("menus")) == 3, 5)), "menu on again: three entries", str(api("menus")))
        op.locator("#toolbarClick").select_option("popup")
        check(bool(wait_for(lambda: api("popup", t3).endswith("/popup.html"), 5)), "quick off: the tab gets its popup back", repr(api("popup", t3)))
        op.close()
        for pg_ in (p3, p4, p6):
            pg_.close()
        check(scratch_empty() == [], "actions: no scratch left", str(api("scratch")))
        errors = [l for l in api("logs", 5000) if " - ERROR - " in l]
        check(not errors, "actions: no ERROR lines in the trace log", "\n    " + "\n    ".join(e[:300] for e in errors[:8]))
        check(media_log["denied"] == denied0, "actions: no request refused by the media origin", str(media_log["denied_urls"][-3:]))

    def preview_sections():
        """Thumbnails from the page (no new request) and the preview of the first segment in the popup."""
        api("clearLogs")
        denied0 = media_log["denied"]
        P = f"http://127.0.0.1:{page_port}/"
        thumb_ok = lambda t: isinstance(t, str) and t.startswith("data:image/jpeg;base64,") and len(t) <= 20 * 1024

        def page_items(key: str, want: set, wait_thumb: str | None = None):
            """Loads det page `key`. Returns (page, tab, {url: item}) once `want` (full URLs) is listed."""
            pg = ctx.new_page()
            pg.goto(P + f"det.html?k={key}")
            pg.wait_for_function("document.title.includes('[')", timeout=15_000)
            tab = api("tabIdOf", f"det.html?k={key}")
            items = lambda: {i["url"]: i for i in listing() if i["tabId"] == tab}
            wait_for(lambda: want <= set(items()), 15)
            if wait_thumb:
                wait_for(lambda: thumb_ok(items().get(wait_thumb, {}).get("thumb")), 10)
            time.sleep(2.5)   # A thumbnail that must not come would come in this time.
            return pg, tab, items()

        print("\n=== thumbnails: poster from the page (same origin from the HTTP cache, cross origin skipped)")
        posters0 = page_log["poster"]
        poster2_0 = media_log["paths"].count("/det/poster2.jpg")
        pa, pb = M + "det/a.mp4", M + "det/b.mp4"
        pg, tab, got = page_items("poster", {pa, pb}, pa)
        check(thumb_ok(got.get(pa, {}).get("thumb")), "thumbnail: same-origin <video poster> gives a small JPEG (<= 20 KB)",
              str(got.get(pa, {}).get("thumb"))[:80])
        check(got.get(pb, {}).get("thumb") is None, "thumbnail: cross-origin poster gives none", str(got.get(pb, {}).get("thumb"))[:80])
        check(page_log["poster"] - posters0 == 1, "thumbnail: the same-origin poster was requested once (by the page, not again)",
              str(page_log["poster"] - posters0))
        check(media_log["paths"].count("/det/poster2.jpg") - poster2_0 == 1, "thumbnail: no new request to the host of the cross-origin poster",
              str(media_log["paths"].count("/det/poster2.jpg") - poster2_0))
        pp = popup(tab)
        if pa in got:
            img = entry(pp, got[pa]["id"]).locator(".thumb")
            check(img.is_visible() and img.evaluate("i => i.naturalWidth === 160 && i.width === 64 && i.height === 36"),
                  "popup: thumbnail 64x36 left of the title", img.evaluate("i => [i.naturalWidth, i.width, i.height]"))
        if pb in got:
            check(entry(pp, got[pb]["id"]).locator(".thumb").is_hidden(), "popup: no thumbnail, no image")
        pp.close()
        stored = json.dumps(sw.evaluate("() => chrome.storage.local.get(null)"))
        check("data:image" not in stored, "thumbnail: nothing stored (history, running downloads, settings)")
        pg.close()

        print("\n=== thumbnails: one frame of a playing video")
        fa, fc = P + "det/a.mp4", M + "det/c.mp4"
        pg, tab, got = page_items("frame", {fa, fc}, fa)
        check(thumb_ok(got.get(fa, {}).get("thumb")), "thumbnail: frame of a playing same-origin video", str(got.get(fa, {}).get("thumb"))[:80])
        check(got.get(fc, {}).get("thumb") is None, "thumbnail: a cross-origin video taints the canvas: none", str(got.get(fc, {}).get("thumb"))[:80])
        if fa in got:
            api("remove", got[fa]["id"])
            check(all(i["id"] != got[fa]["id"] for i in listing()), "thumbnail: removed with its item")
        pg.close()

        print("\n=== thumbnails: never a black picture (MSE player, black start, placeholder poster)")
        stats_pg = ctx.new_page()
        stats_pg.goto("about:blank")
        STATS_JS = """async (src) => { const img = new Image(); img.src = src; await img.decode();
            const c = document.createElement('canvas'); c.width = 32; c.height = 18; const g = c.getContext('2d'); g.drawImage(img, 0, 0, 32, 18);
            const d = g.getImageData(0, 0, 32, 18).data; let sum = 0, sq = 0, n = 0;
            for (let i = 0; i < d.length; i += 4) { const l = 0.2126 * d[i] + 0.7152 * d[i + 1] + 0.0722 * d[i + 2]; sum += l; sq += l * l; n++; }
            const mean = sum / n; return { mean, sd: Math.sqrt(Math.max(0, sq / n - mean * mean)) }; }"""
        picture = lambda t: isinstance(t, str) and (lambda st: st["mean"] > 20 and st["sd"] > 8)(stats_pg.evaluate(STATS_JS, t))
        master = M + "std/master.m3u8"
        for key, what in (("msecolor", "MSE player (no src URL)"), ("mseblack", "MSE player that starts with 2.5 s of black")):
            pg = ctx.new_page()
            pg.goto(P + f"det.html?k={key}")
            pg.wait_for_function("document.title.includes('[')", timeout=15_000)
            tab = api("tabIdOf", f"det.html?k={key}")
            got_t = lambda: next((i.get("thumb") for i in listing() if i["tabId"] == tab and i["url"] == master), None)
            wait_for(lambda: picture(got_t()), 30)
            tt = got_t()
            st = stats_pg.evaluate(STATS_JS, tt) if tt else None
            check(bool(tt) and picture(tt), f"thumbnail: {what}: a real frame, not black", str(st))
            if tt:
                # The thumbnail does not turn black later (a later frame must not replace it).
                time.sleep(2)
                check(picture(got_t()), f"thumbnail: {what}: still a real frame 2 s later")
            pg.close()
        pg, tab, got = page_items("blankposter", {M + "det/a.mp4", M + "det/b.mp4"})
        check(all(i.get("thumb") is None for i in got.values()), "thumbnail: a transparent 1x1 poster/og:image and an empty poster give none, not a black picture",
              str([(u, (i.get("thumb") or "")[:30]) for u, i in got.items()]))
        pg.close()
        stats_pg.close()

        print("\n=== thumbnails: option off")
        sw.evaluate("() => chrome.storage.local.set({thumbnails: false})")
        time.sleep(0.5)
        check(all(not i.get("thumb") for i in listing()), "thumbnail option off: the thumbnails of the list are gone")
        pg, tab, got = page_items("frame", {fa, fc})
        pg2, tab2, got2 = page_items("poster", {pa, pb})
        check(all(i.get("thumb") is None for i in [*got.values(), *got2.values()]), "thumbnail option off: no thumbnail (poster, frame)",
              str([(u, (i.get("thumb") or "")[:30]) for u, i in [*got.items(), *got2.items()]]))
        pg.close()
        pg2.close()
        sw.evaluate("() => chrome.storage.local.remove('thumbnails')")

        print("\n=== preview: first segment, remuxed to a small MP4 in memory, played in the popup")
        cases = [("hls ts", "akamai/master.m3u8"), ("hls fmp4", "std/master.m3u8"), ("dash", "dashnum/manifest.mpd"),
                 ("hls aes-128", "aes/index.m3u8"), ("plain mp4", "plain.mp4")]
        items = {}
        for label, url in cases + [("dash drm", DRM_URL)]:
            pg = ctx.new_page()
            pg.goto(f"http://127.0.0.1:{page_port}/page.html?title=pv&u={url}")
            try:
                pg.wait_for_function("document.title.includes('[')", timeout=20_000)
            except Exception:
                pass
            it = wait_for(lambda: next((i for i in listing() if i["url"] == M + url and i["state"] == 1), None), 15)
            pg.close()
            if check(it is not None, f"preview {label}: item listed"):
                items[label] = it
        pp = popup(-1)
        pp.locator("#view-all").click()
        print("\n=== type badge: HLS, DASH, plain file (and DRM next to it)")
        for label, text, hint in (("hls ts", "HLS", "HLS stream"), ("dash", "DASH", "DASH stream"), ("plain mp4", "MP4", "Plain media file (MP4)"),
                                  ("dash drm", "DASH", "DASH stream")):
            it = items.get(label)
            if it:
                ent = entry(pp, it["id"])
                b_ = ent.locator(".badge")
                check(b_.is_visible() and b_.inner_text() == text and hint in (b_.get_attribute("title") or ""), f"badge {label}: shows {text} with the tooltip '{hint}'",
                      f"{b_.inner_text()} / {b_.get_attribute('title')}")
                # Top left: the badge is the first thing of the title line, before the name.
                pos = ent.evaluate("e => { const b = e.querySelector('.badge').getBoundingClientRect(), n = e.querySelector('.name').getBoundingClientRect(), t = e.getBoundingClientRect();"
                                   " return [b.left < n.left, b.top - t.top < 20, b.top <= n.top + 4]; }")
                check(all(pos), f"badge {label}: top left, before the file name", str(pos))
        if items.get("dash drm"):
            ent = entry(pp, items["dash drm"]["id"])
            check(ent.locator(".tag-drm").is_visible() and ent.locator(".badge").is_visible(), "badge: the DRM tag stays next to the badge")
        for label, url in cases:
            it = items.get(label)
            if not it:
                continue
            r0 = len(media_log["ranges"])
            r = api("preview", it["id"])
            check(r.get("ok") is True and 0 < r.get("size", 0) <= 8 << 20, f"preview {label}: MP4 made (at most 8 MB)", str(r)[:200])
            if label == "plain mp4":
                ranges = [rg for pth, rg in media_log["ranges"][r0:] if pth == "/plain.mp4"]
                check(ranges == ["bytes=0-2097151"], "preview plain mp4: only the first 2 MB requested (Range)", str(ranges))
            else:
                n = len(media_log["ranges"]) - r0
                check(n <= 3, f"preview {label}: only the first segment fetched (and init/key)", str(media_log["ranges"][r0:]))
            ent = entry(pp, it["id"])
            btn = ent.locator('[data-action="preview"]')
            if not check(btn.is_visible(), f"popup {label}: Preview button shown"):
                continue
            btn.click()
            video = ent.locator(".preview-video")
            try:
                pp.wait_for_function("(id) => { const v = document.querySelector(`.entry[data-id='${id}'] .preview-video`);"
                                     " return v && v.readyState >= 2 && v.duration > 0; }", arg=it["id"], timeout=15_000)
                st = video.evaluate("v => ({ready: v.readyState, dur: v.duration, src: v.src, w: v.videoWidth, muted: v.muted, controls: v.controls})")
                check(st["src"].startswith("blob:") and st["dur"] <= 10.5 and st["w"] > 0 and st["muted"] and st["controls"],
                      f"popup {label}: the preview plays (blob URL, video, at most 10 s, muted, controls)", str(st))
            except Exception as e:
                check(False, f"popup {label}: the preview plays", ent.locator(".preview-msg").inner_text() + " " + str(e)[:150])
            btn.click()
            check(ent.locator(".preview").is_hidden() and video.evaluate("v => !v.getAttribute('src')"), f"popup {label}: closing the preview frees the video")
        dr = items.get("dash drm")
        if dr:
            check(entry(pp, dr["id"]).locator('[data-action="preview"]').is_hidden(), "preview dash drm: no Preview button for a DRM item")
            r = api("preview", dr["id"])
            check(r.get("ok") is False and r.get("code") == "drm", "preview dash drm: the engine refuses (nothing fetched)", str(r))
        pp.close()
        ts = items.get("hls ts")
        if ts:
            r = api("preview", ts["id"], 20_000)
            check(r.get("ok") is False and r.get("code") == "large", "preview: size cap (a lower test cap) refuses a larger preview", str(r)[:200])

        print("\n=== preview: closing the popup stops it (throttled first segment)")
        slow["fast"] = False
        pg, tab, big = slow_item("preview")
        if big:
            pp = popup(tab)
            b0 = slow["requests"]
            entry(pp, big["id"]).locator('[data-action="preview"]').click()
            started = wait_for(lambda: slow["active"] > 0 and slow["requests"] > b0, 10)
            check(bool(started), "preview: the throttled first segment is loading")
            pp.close()
            quiet_network("preview after the popup closed")
            check(api("previews") == 0, "preview: no preview left running in the engine", str(api("previews")))
            check(scratch_empty() == [], "preview: no scratch left", str(api("scratch")))
            api("remove", big["id"])
        pg.close()
        errors = [l for l in api("logs", 5000) if " - ERROR - " in l]
        check(not errors, "preview: no ERROR lines in the trace log", "\n    " + "\n    ".join(e[:300] for e in errors[:8]))
        check(media_log["denied"] == denied0, "preview: no request refused by the media origin (Referer as for a download)", str(media_log["denied_urls"][-3:]))

    # JavaScript for the layout checks at a phone width. Interactive elements that show, their size (a checkbox in a
    # label counts as the label), and elements wider than the viewport.
    LAYOUT_JS = """() => {
        const vw = window.innerWidth;
        const shown = el => el.getClientRects().length > 0 && getComputedStyle(el).visibility !== 'hidden';
        const small = [], wide = [];
        for (const el of document.querySelectorAll('button, select, a[href], input:not([type=hidden]), [role=tab]')) {
            if (!shown(el)) continue;
            let t = el;
            if (el.matches('input[type=checkbox], input[type=radio]') && el.closest('label')) t = el.closest('label');
            if (el.matches('input[type=file]')) t = el.closest('label') || el;
            if (!shown(t)) continue;
            const r = t.getBoundingClientRect();
            if (r.width < 43.5 || r.height < 43.5)
                small.push((t.id || t.className || t.tagName) + ' ' + Math.round(r.width) + 'x' + Math.round(r.height));
        }
        for (const el of document.body.querySelectorAll('*')) {
            if (!shown(el) || el.closest('.views')) continue;
            const r = el.getBoundingClientRect();
            if (r.width > 0 && (r.right > vw + 0.5 || r.left < -0.5))
                wide.push((el.id || el.className || el.tagName) + ' ' + Math.round(r.left) + '..' + Math.round(r.right));
        }
        // The top row (tabs and icons): every part lies inside the viewport and the row does not scroll.
        const bar = document.querySelector('.bar'), cut = [];
        for (const el of (bar ? bar.querySelectorAll('*') : [])) {
            if (!shown(el)) continue;
            const r = el.getBoundingClientRect();
            if (r.width > 0 && (r.right > vw + 0.5 || r.left < -0.5)) cut.push((el.id || el.className || el.tagName) + ' ' + Math.round(r.left) + '..' + Math.round(r.right));
        }
        return { vw, sw: document.documentElement.scrollWidth, bsw: document.body.scrollWidth, small, wide, cut, barScroll: bar ? bar.scrollWidth - bar.clientWidth : 0,
                 coarse: matchMedia('(hover: none) and (pointer: coarse)').matches };
    }"""

    def mobile_page(url: str):
        """A page at 360 x 740 with touch, as a phone shows it (Chromium device emulation through CDP)."""
        pg = ctx.new_page()
        pg.on("pageerror", lambda e: FAILURES.append("mobile page error: " + str(e)))
        cdp = ctx.new_cdp_session(pg)
        cdp.send("Emulation.setDeviceMetricsOverride", {"width": 360, "height": 740, "deviceScaleFactor": 2, "mobile": True})
        pg._shot = lambda: cdp.send("Page.captureScreenshot", {"format": "png", "captureBeyondViewport": True, "clip": {
            "x": 0, "y": 0, "width": 360, "height": cdp.send("Page.getLayoutMetrics")["cssContentSize"]["height"], "scale": 1}})["data"]
        cdp.send("Emulation.setTouchEmulationEnabled", {"enabled": True, "maxTouchPoints": 5})
        pg.goto(url)
        return pg

    def check_layout(pg, label: str, shot: str):
        time.sleep(0.3)
        r = pg.evaluate(LAYOUT_JS)
        check(r["vw"] == 360, f"{label}: viewport 360 px wide", str(r["vw"]))
        check(r["sw"] <= r["vw"] and r["bsw"] <= r["vw"] and not r["wide"], f"{label}: no horizontal scroll, nothing wider than the screen",
              f"scrollWidth {r['sw']}/{r['bsw']}, wide: {r['wide'][:6]}")
        check(not r["small"], f"{label}: every touch target at least 44 x 44 px", str(r["small"][:8]))
        check(not r["cut"] and r["barScroll"] <= 0, f"{label}: the top row is not cut off", f"{r['cut'][:6]} scroll {r['barScroll']}")
        os.makedirs(SHOTS, exist_ok=True)
        # Through CDP: a Playwright screenshot resets the device metrics of the page.
        with open(os.path.join(SHOTS, shot), "wb") as f:
            f.write(base64.b64decode(pg._shot()))
        return r

    def topbar_checks(url: str):
        """The top row (tabs, icons) at the desktop width of 460 px and at 360 px, with English and German labels and two-digit
        counts (the German strings from the shipped _locales). Every part lies inside the viewport; the row does not scroll."""
        de_msgs = json.load(open(os.path.join(args.ext, "_locales", "de", "messages.json")))
        labels = {"en": ["This tab", "All", "Downloads", "History"], "de": [de_msgs[k]["message"] for k in ("viewTab", "viewAll", "viewDownloads", "viewHistory")]}
        for width in (460, 360):
            pg = ctx.new_page()
            pg.set_viewport_size({"width": width, "height": 700})
            pg.goto(url)
            pg.wait_for_selector("#dl-entries")
            time.sleep(0.5)
            for lang, names in labels.items():
                pg.evaluate("""(names) => { document.querySelectorAll('.views [role=tab]').forEach((b, i) => {
                    b.querySelector('span:not(.count)').textContent = names[i]; b.querySelector('.count').textContent = '88'; });
                    for (const id of ['blockSite', 'downloadAll', 'clearHistory']) document.getElementById(id).hidden = false; }""", names)
                r = pg.evaluate(LAYOUT_JS)
                check(not r["cut"] and r["barScroll"] <= 0 and r["sw"] <= r["vw"], f"top row at {width} px ({lang}, counts 88, all icons): nothing cut off",
                      f"{r['cut'][:6]} scroll {r['barScroll']} page {r['sw']}/{r['vw']}")
            pg.close()

    def mobile_sections():
        """Firefox for Android readiness (docs/ANDROID.md): layout at 360 px with touch, and the guards for the APIs
        that Firefox for Android does not have, with the APIs removed through the test switch (caps.ts)."""
        global sw
        api("clearLogs")
        print("\n=== mobile layout: popup at 360 x 740 with touch")
        hp = ctx.new_page()
        m_tab, m_items = det_page(hp, "links", {"det/f.mp4", "det/e.mp3"})
        mf = m_items.get("det/f.mp4")
        if mf:
            api("start", mf["id"])
            check(wait_state(mf["id"], "COMPLETED", 30_000), "mobile: one download COMPLETED (history entry, 'Show file')")
        std = next((i for i in listing() if i["url"] == M + "std/master.m3u8" and i["state"] == 1), None)
        pp = mobile_page(f"chrome-extension://{ext_id}/popup.html?tab={m_tab}")
        pp.wait_for_selector(".entry")
        time.sleep(0.8)
        r = check_layout(pp, "popup 'This tab'", "mobile-popup-tab.png")
        topbar_checks(f"chrome-extension://{ext_id}/popup.html?tab={m_tab}")
        print(f"  info  touch media query (hover: none and pointer: coarse) matches: {r['coarse']}")
        e_ = pp.locator(f'.entry[data-id="{mf["id"]}"]') if mf else None
        if e_ is not None:
            check(e_.locator('[data-action="show"]').is_visible(), "popup: 'Show file' shows while the API is there")
        pp.locator(".entry .pick").first.click()
        check(pp.locator("#batchBar").is_visible(), "popup: a tap on the checkbox selects (batch bar)")
        check_layout(pp, "popup with the batch bar", "mobile-popup-batch.png")
        pp.locator("#addUrlButton").click()
        check_layout(pp, "popup with 'Download from URL'", "mobile-popup-addurl.png")
        pp.locator("#addUrlCancel").click()
        pp.locator('.entry [data-action="rename"]').first.click()
        check(pp.locator(".entry .rename").first.is_visible(), "popup: rename opens")
        check_layout(pp, "popup with the rename field", "mobile-popup-rename.png")
        pp.locator(".entry .rename-cancel").first.click()
        pp.locator("#view-all").click()
        if std:
            se = pp.locator(f'.entry[data-id="{std["id"]}"]')
            check(se.locator(".q-video").is_visible(), "popup 'All': the stream shows its quality picker")
            se.locator('[data-action="preview"]').click()
            try:
                pp.wait_for_function("(id) => { const v = document.querySelector(`.entry[data-id='${id}'] .preview-video`);"
                                     " return v && v.readyState >= 2; }", arg=std["id"], timeout=15_000)
                w = se.locator(".preview-video").evaluate("v => v.getBoundingClientRect().width")
                check(0 < w <= 360, "popup: the preview fits the screen width", str(w))
            except Exception as e:
                check(False, "popup: the preview plays at 360 px", str(e)[:150])
            check_layout(pp, "popup 'All' with pickers and preview", "mobile-popup-all.png")
            se.locator('[data-action="preview"]').click()
        pp.locator("#view-downloads").click()
        check_layout(pp, "popup 'Downloads'", "mobile-popup-downloads.png")
        pp.locator("#view-history").click()
        check(pp.locator("#history .history-entry").count() > 0, "popup 'History': entries listed")
        check_layout(pp, "popup 'History'", "mobile-popup-history.png")
        pp.close()

        print("\n=== mobile layout: options at 360 x 740 with touch")
        api("setRules", {"blocked": ["video.example.org"], "presetOff": [],
                         "hide": [{"id": "m1", "type": "regex", "pattern": r"^https?://ads\.example\.(com|net|org)/a/very/long/path/[0-9a-f]{32}\.mp4$",
                                   "minSize": 102400, "enabled": True}]})
        op = mobile_page(f"chrome-extension://{ext_id}/options.html")
        op.wait_for_selector("#hideList li[data-id]")
        check_layout(op, "options (settings, sites, rule editor, preset list)", "mobile-options.png")
        api("setRules", {"blocked": [], "hide": [], "presetOff": []})

        print("\n=== Firefox for Android guards: no contextMenus, commands, windows, downloads (test switch)")
        full = api("caps")
        check(all(full.values()), "caps: Chromium has all optional APIs", str(full))
        missing = ["contextMenus", "commands", "windows", "downloads"]
        caps = api("setMissing", missing)
        check(not any(caps[k] for k in caps), "caps: the switch removes them (downloads.show/open/search with downloads)", str(caps))
        check(api("menus") == [], "no contextMenus: no menu entry, no error", str(api("menus")))
        check(api("commands") == [], "no commands: the shortcut list is empty, no error", str(api("commands")))
        check(bool(wait_for(lambda: op.locator("#contextMenuRow").is_hidden() and op.locator("#shortcutsBlock").is_hidden(), 5)),
              "options: no context menu switch and no shortcut list")
        check(op.locator("#noDownloadsApi").is_visible() and op.locator("#subfolderRow").is_hidden() and op.locator("#saveAsRow").is_hidden(),
              "options: no downloads API: the hint shows, folder and 'ask where to save' hide")
        with op.expect_download(timeout=10_000) as dl_info:
            op.locator("#exportRules").click()
        d = dl_info.value
        path = os.path.join(dl_dir, "mobile-rules.json")
        d.save_as(path)
        exported = json.load(open(path))
        check(d.suggested_filename == "segmentum-rules.json" and isinstance(exported, dict),
              "options: rules export without the downloads API (a link download)", f"{d.suggested_filename} {str(exported)[:80]}")
        check_layout(op, "options without the Android-missing parts", "mobile-options-android.png")
        op.close()

        pp = mobile_page(f"chrome-extension://{ext_id}/popup.html?tab={m_tab}")
        pp.wait_for_selector(".entry")
        time.sleep(0.8)
        if mf:
            check(pp.locator(f'.entry[data-id="{mf["id"]}"] [data-action="show"]').is_hidden(), "popup: no 'Show file' without downloads.show")
        pp.locator("#view-history").click()
        done = pp.locator('#history .history-entry[data-state="COMPLETED"]').first
        check(done.locator('[data-action="show"]').is_hidden() and done.locator('[data-action="open-file"]').is_hidden()
              and done.locator('[data-action="redownload"]').is_visible(), "popup history: no 'Show file'/'Open', 'Download again' stays")
        pp.close()

        r = api("command", "open-list", m_tab)
        check(r in ("popup", "tab"), "no windows: 'open the list' opens the popup or a tab, never a window", str(r))
        if r == "tab":
            check(bool(wait_for(lambda: any(f"popup.html?tab={m_tab}" in p_.url for p_ in ctx.pages), 5)), "no windows: the list opens in a tab")
        for p_ in [p_ for p_ in ctx.pages if "/popup.html" in p_.url]:
            p_.close()
        wait_for(lambda: api("lists") == 0, 5)

        print("\n=== no downloads API: the save page")
        me = m_items.get("det/e.mp3")
        if me:
            n_hist = len(api("history"))
            with ctx.expect_page(timeout=30_000) as pinfo:
                api("start", me["id"])
            sp = pinfo.value
            sp.wait_for_load_state()
            check("/save.html?s=" in sp.url, "save: a tab with the save page opens", sp.url)
            link = sp.locator("#saveLink")
            link.wait_for(state="visible", timeout=10_000)
            check(sp.locator("#saveName").inner_text() == me["fileName"], "save: the page names the file", sp.locator("#saveName").inner_text())
            check(link.get_attribute("download") == me["fileName"] and (link.get_attribute("href") or "").startswith("blob:"),
                  "save: the link is a blob URL with the file name", str(link.get_attribute("href"))[:60])
            check(api("get", me["id"])["state"] != 6, "save: not COMPLETED before the tap")
            with sp.expect_download(timeout=15_000) as dl_info:
                link.click()
            d = dl_info.value
            path = os.path.join(dl_dir, "mobile-" + d.suggested_filename)
            d.save_as(path)
            check(d.suggested_filename == me["fileName"] and os.path.getsize(path) > 0, "save: a tap saves the file", f"{d.suggested_filename} {os.path.getsize(path)}")
            pr = probe(path)
            check(any(s.get("codec_type") == "audio" for s in pr.get("streams", [])), "save: the saved file is the audio file (ffprobe)", str(pr)[:200])
            check(sp.locator("#saveDone").is_visible(), "save: the page says to close it when the browser has the file")
            check(api("pendingSaves") == [{"filename": me["fileName"], "clicked": True}], "save: the engine waits for the tab to close", str(api("pendingSaves")))
            sp.close()
            check(wait_state(me["id"], "COMPLETED", 10_000), "save: tab closed after the tap -> COMPLETED")
            h = wait_for(lambda: len(api("history")) > n_hist and api("history")[0], 5) or {}
            check(h.get("state") == "completed" and h.get("downloadId") is None, "save: history entry without a download id", str(h)[:200])
            check(scratch_empty() == [], "save: scratch removed")

            with ctx.expect_page(timeout=30_000) as pinfo:
                api("start", me["id"])
            sp = pinfo.value
            sp.locator("#saveLink").wait_for(state="visible", timeout=10_000)
            sp.close()
            check(wait_state(me["id"], "FAILED", 10_000), "save: tab closed without a tap -> FAILED")
            err = api("get", me["id"]).get("error", "")
            check("save page was closed" in err, "save: the error names the cause", err)
            check(scratch_empty() == [], "save: scratch removed after the failure")

        print("\n=== the switch is stored: a new background starts without the APIs")
        restart_worker("android guards")
        check(not any(api("caps")[k] for k in missing), "restart: the APIs are still removed", str(api("caps")))
        check(api("menus") == [], "restart: no menu entry made")
        caps = api("setMissing", [])
        check(all(caps.values()), "switch off: all APIs back", str(caps))
        check(bool(wait_for(lambda: len(api("menus")) == 3, 5)), "switch off: the three menu entries again", str(api("menus")))
        print("\n=== downloads namespace that is a stub (Firefox for Android 162: search says 'Not implemented', download never answers)")
        sw.evaluate("() => { globalThis.__realSearch = chrome.downloads.search;"
                    " chrome.downloads.search = () => Promise.reject(new Error('Not implemented')); }")
        caps = api("reprobe")
        check(not caps["downloads"] and not caps["downloads.search"] and not caps["downloads.show"],
              "stub: the probe makes the downloads API count as missing", str(caps))
        if me:
            with ctx.expect_page(timeout=30_000) as pinfo:
                api("start", me["id"])
            sp = pinfo.value
            check("/save.html?s=" in sp.url, "stub: the save page opens instead of a download that never ends", sp.url)
            sp.locator("#saveLink").wait_for(state="visible", timeout=10_000)
            # Only pages with "stubdl" in the address get the stub, so later sections stay untouched.
            ctx.add_init_script("if (location.search.includes('stubdl')) chrome.downloads.search = () => Promise.reject(new Error('Not implemented'));")
            pp = mobile_page(f"chrome-extension://{ext_id}/popup.html?tab={m_tab}&stubdl=1")
            pp.wait_for_selector(".entry")
            pt = pp.locator(f'.entry[data-id="{me["id"]}"] .progress-text')
            check(bool(wait_for(lambda: "Save the file" in pt.inner_text(), 5)),
                  "stub: the popup tells the user to open the save tab", pt.inner_text())
            pp.close()
            sp.close()
            check(wait_state(me["id"], "FAILED", 10_000), "stub: tab closed without a tap -> FAILED")
        sw.evaluate("() => { chrome.downloads.search = globalThis.__realSearch; }")
        caps = api("reprobe")
        check(all(caps.values()), "stub: the real API is back after a new probe", str(caps))

        hp.close()
        errors = [l for l in api("logs", 5000) if " - ERROR - " in l and "save page was closed" not in l]
        check(not errors, "mobile: no ERROR lines in the trace log (except the expected closed save page)",
              "\n    " + "\n    ".join(e[:300] for e in errors[:8]))

    def open_item(name: str, url: str):
        """Loads the player page for `url`. Returns its item once it is fetched (IDLE)."""
        pg = ctx.new_page()
        pg.goto(f"http://127.0.0.1:{page_port}/page.html?title={name}&u={url}")
        try:
            pg.wait_for_function("document.title.includes('[')", timeout=20_000)
        except Exception:
            pass
        it = wait_for(lambda: next((i for i in listing() if i["url"] == M + url and i["state"] == 1), None), 15)
        pg.close()
        check(bool(it), f"{name}: listed and fetched")
        return it

    def run_download(it, label: str, select=None, state: str = "COMPLETED", during=None):
        """Starts `it` and waits for `state`. Returns the files saved by it."""
        before = {d["id"] for d in api("downloads")}
        if select is not None:
            api("select", it["id"], *select)
        api("start", it["id"])
        if during:
            during()
        ok = wait_state(it["id"], state, 60_000)
        check(ok, f"{label}: {state}", "" if ok else str(next((i.get("error") for i in listing() if i["id"] == it["id"]), "")))
        new = wait_for(lambda: [d for d in api("downloads") if d["id"] not in before and d["state"] == "complete"], 10) or []
        return [d["filename"] for d in new]

    def radio_sections():
        """Endless HTTP audio (web radio): detection, record until Stop, ICY metadata, AAC, Ogg, HEAD refused, retry, stall, limit, cancel."""
        print("\n=== endless audio (web radio, ICY metadata)")
        api("clearLogs")
        denied5 = media_log["denied"]
        api("radioLimits", {"maxMs": 4 * 3600 * 1000, "stallMs": 30_000})

        def page_items(key: str, expect: set):
            pg = ctx.new_page()
            pg.goto(f"http://127.0.0.1:{page_port}/det.html?k={key}")
            try:
                pg.wait_for_function("document.title.includes('[')", timeout=15_000)
            except Exception:
                pass
            tab = sw.evaluate("(p) => globalThis.__streamdl.tabIdOf(p)", f"det.html?k={key}")
            wait_for(lambda: all(tab_items(tab).get(n_, {}).get("state") == 1 for n_ in expect), 25)
            time.sleep(1.0)
            return pg, tab, tab_items(tab)

        def stop_and_save(it, label: str, kind: str, ext: str, stop_after: float, state: str = "STOPPED", name_has: list[str] = []):
            """Starts, stops after `stop_after` s (state STOPPED), or waits for the end by itself (COMPLETED). Checks the saved file."""
            before = {d["id"] for d in api("downloads")}
            api("start", it["id"])
            check(wait_state(it["id"], "STARTED", 20_000), f"{label}: STARTED", str(api("get", it["id"]).get("error")))
            time.sleep(stop_after)
            if state == "STOPPED":
                api("stop", it["id"])
            ok = wait_state(it["id"], state, 30_000)
            check(ok, f"{label}: {state}", str(api("get", it["id"]).get("error")))
            new = wait_for(lambda: [d for d in api("downloads") if d["id"] not in before and d["state"] == "complete"], 10) or []
            check(len(new) == 1, f"{label}: one file saved", str([os.path.basename(d["filename"]) for d in new]))
            if len(new) != 1:
                return None
            f = new[0]["filename"]
            base = api("get", it["id"])["fileNames"][0]   # the name that the browser got (the saved file has a generated name)
            check(base.endswith("." + ext), f"{label}: the file ends .{ext}", base)
            for part in name_has:
                check(part in base, f"{label}: the name has {part}", base)
            data = open(f, "rb").read()
            check(len(data) > 2000 and data == radio_expected(kind, len(data)),
                  f"{label}: the file is the stream as sent (no metadata bytes, nothing lost, no re-encoding)", f"{len(data)} bytes")
            check(not re.search(rb"StreamTitle|StreamUrl", data), f"{label}: no ICY metadata text in the file")
            check(wait_for(lambda: radio["active"] == 0, 8), f"{label}: the connection to the server is closed", str(radio["active"]))
            check(scratch_empty() == [], f"{label}: scratch removed")
            return f

        def audio_ok(f: str, label: str, codec: str, dur: tuple[float, float] | None):
            pr = probe(f)
            names = [s_["codec_name"] for s_ in pr.get("streams", [])]
            check(names == [codec], f"{label}: ffprobe sees {codec}", str(names))
            # A recording stops anywhere in a frame, so ffmpeg can complain about the last one.
            ign = OPUS_NOISE + r"|invalid new backstep|Input buffer exhausted|Error submitting packet to decoder"
            check(decode_errors(f, ign) == "", f"{label}: decodes without errors", decode_errors(f, ign)[:300])
            if dur:
                d_ = float(pr.get("format", {}).get("duration", 0))
                check(dur[0] <= d_ <= dur[1], f"{label}: duration {d_:.1f} s is about the recorded time", str(dur))

        # --- detection: <audio> elements (DOM) of one page
        pg1, tab1, items = page_items("radio1", {"radio/icy-mp3", "radio/head405-mp3", "radio/retry-mp3", "radio/stall-mp3", "radio/limit-mp3",
                                                   "radio/fast-mp3", "radio/finite.mp3", "radio/chunked.mp3"})
        for n_ in ("icy-mp3", "head405-mp3", "retry-mp3", "stall-mp3", "limit-mp3", "fast-mp3"):
            i_ = items.get("radio/" + n_)
            check(bool(i_) and i_["type"] == "AUDIO_LIVE" and i_["live"], f"radio {n_}: listed as live audio (no size, no range)", str(i_ and (i_["type"], i_["state"])))
        check(items.get("radio/icy-mp3", {}).get("qualities", {}).get("video") == ["Live audio [LIVE]"], "radio icy-mp3: one quality named live audio",
              str(items.get("radio/icy-mp3", {}).get("qualities")))
        for n_ in ("finite.mp3", "chunked.mp3"):
            i_ = items.get("radio/" + n_)
            check(bool(i_) and i_["type"] == "AUDIO_FILE" and not i_["live"], f"radio {n_}: a finite audio file stays a file (length or validators)", str(i_ and (i_["type"], i_["live"])))
        it = items.get("radio/icy-mp3")
        if it:
            check("Test_Radio" in it["fileName"] and it["fileName"].endswith(".mp3"), "radio icy-mp3: the file name has the station name (icy-name) and .mp3", it["fileName"])

        # --- record icy-mp3 until Stop, with the popup open
        if it:
            pp = popup(tab1)
            e = entry(pp, it["id"])
            check(e.locator(".badge").text_content() == "LIVE" and e.locator(".type.fa-radio").count() == 1 and e.locator(".tag-live").is_visible(),
                  "radio popup: LIVE badge, radio icon and LIVE tag", e.locator(".badge").text_content())
            check(e.locator('[data-action="start"]').is_visible() and e.locator('[data-action="pause"]').is_hidden(), "radio popup: Download button, no Pause")
            n0 = radio["blocks"]
            before = {d["id"] for d in api("downloads")}
            e.locator('[data-action="start"]').click()
            check(wait_state(it["id"], "STARTED", 20_000), "radio icy-mp3: STARTED")
            time.sleep(3.0)
            check(e.locator('[data-action="stop"]').is_visible() and e.locator('[data-action="pause"]').is_hidden(), "radio popup: Stop is offered while recording, Pause is not")
            txt = e.locator(".progress-text").text_content() or ""
            check(re.search(r"\d+:\d\d recorded", txt) is not None and re.search(r"\d+(\.\d+)? [kK]?B", txt) is not None,
                  "radio popup: the progress line shows the recorded time and the bytes", txt)
            check(e.locator("progress").evaluate("p => !p.hasAttribute('value')"), "radio popup: the progress bar is indeterminate")
            e.locator('[data-action="stop"]').click()
            check(wait_state(it["id"], "STOPPED", 30_000), "radio icy-mp3: STOPPED after the Stop click", str(api("get", it["id"]).get("error")))
            new = wait_for(lambda: [d for d in api("downloads") if d["id"] not in before and d["state"] == "complete"], 10) or []
            check(len(new) == 1, "radio icy-mp3: one file saved", str(new))
            check(radio["blocks"] > n0 + 2, "radio icy-mp3: the server sent metadata blocks (the loader asked with Icy-MetaData: 1)", str(radio["blocks"] - n0))
            if new:
                f = new[0]["filename"]
                base = api("get", it["id"])["fileNames"][0]
                check("Test_Radio" in base and "Test_Artist_-_Song_One" in base and base.endswith(".mp3"),
                      "radio icy-mp3: the name has the station and the first stream title", base)
                data = open(f, "rb").read()
                check(len(data) > 10_000 and data == radio_expected("mp3", len(data)), "radio icy-mp3: the metadata blocks are removed, the audio is the stream as sent", f"{len(data)} bytes")
                check(not re.search(rb"StreamTitle|StreamUrl", data), "radio icy-mp3: no ICY text in the file")
                audio_ok(f, "radio icy-mp3", "mp3", (2.0, 5.5))
            check(wait_for(lambda: radio["active"] == 0, 8), "radio icy-mp3: the connection to the server is closed after Stop", str(radio["active"]))
            check(scratch_empty() == [], "radio icy-mp3: scratch removed")
            shown = api("get", it["id"])
            check(shown["state"] == 7 and shown["progress"]["phase"] == "" and shown["downloadId"] is not None, "radio icy-mp3: STOPPED, saved, no phase left", str(shown["progress"]["phase"]))
            check(e.locator('[data-action="start"]').is_visible(), "radio popup: Download again is offered after the Stop")
            pp.close()

        # --- the server refuses HEAD: the GET gives the headers (the item was listed above); a short recording
        h5 = items.get("radio/head405-mp3")
        if h5:
            f = stop_and_save(h5, "radio head405-mp3", "mp3", "mp3", 2.5, name_has=["Head_Radio"])
            if f:
                audio_ok(f, "radio head405-mp3", "mp3", (1.0, 4.0))

        # --- retry on connect failure: two 503, then it works
        r5 = items.get("radio/retry-mp3")
        if r5:
            radio["fail"] = 2
            f = stop_and_save(r5, "radio retry-mp3 (two refusals, then audio)", "mp3", "mp3", 2.0, name_has=["Retry_Radio"])
            check(radio["fail"] == 0, "radio retry-mp3: the loader tried again after the refusals", str(radio["fail"]))
            # Many refusals: it fails with a clear error, no file, no scratch
            radio["fail"] = 99
            before = {d["id"] for d in api("downloads")}
            api("start", r5["id"])
            check(wait_state(r5["id"], "FAILED", 30_000), "radio retry-mp3: FAILED after the retries")
            got = api("get", r5["id"])
            check("Could not connect" in got["error"] and "503" in got["error"], "radio retry-mp3: the error names the connection and the status", got["error"])
            check(len([d for d in api("downloads") if d["id"] not in before]) == 0, "radio retry-mp3: nothing saved")
            check(scratch_empty() == [], "radio retry-mp3: scratch removed after the failure")
            # Retry works when the server is back, and Cancel during the recording saves nothing
            radio["fail"] = 0
            api("start", r5["id"])
            check(wait_state(r5["id"], "STARTED", 20_000), "radio retry-mp3: Retry records again")
            time.sleep(1.5)
            api("cancel", r5["id"])
            check(wait_state(r5["id"], "IDLE", 20_000), "radio retry-mp3: Cancel goes back to IDLE")
            check(len([d for d in api("downloads") if d["id"] not in before]) == 0, "radio retry-mp3: Cancel saves nothing")
            check(wait_for(lambda: radio["active"] == 0, 8), "radio retry-mp3: Cancel closes the connection", str(radio["active"]))
            check(scratch_empty() == [], "radio retry-mp3: scratch removed after Cancel")

        # --- stall: the server stops sending, the recording ends by itself and the audio so far is saved
        s5 = items.get("radio/stall-mp3")
        if s5:
            api("radioLimits", {"stallMs": 3000})
            stop_and_save(s5, "radio stall-mp3 (no audio for 3 s)", "mp3", "mp3", 6.0, state="COMPLETED", name_has=["Stall_Radio"])
            api("radioLimits", {"stallMs": 30_000})

        # --- time limit
        l5 = items.get("radio/limit-mp3")
        if l5:
            api("radioLimits", {"maxMs": 3000})
            stop_and_save(l5, "radio limit-mp3 (time limit 3 s)", "mp3", "mp3", 5.0, state="COMPLETED", name_has=["Limit_Radio"])
            api("radioLimits", {"maxMs": 4 * 3600 * 1000})

        # --- a fast stream with metadata: about 30 MB, memory must stay small
        f5 = items.get("radio/fast-mp3")
        if f5:
            mem = MemSampler(os.getpid())
            with mem:
                f = stop_and_save(f5, "radio fast-mp3 (20 MB/s, metadata every 8192 bytes)", "mp3", "mp3", 4.0, name_has=["Fast_Radio"])
            if f:
                mb = os.path.getsize(f) / 2**20
                g = mem.growth()
                print(f"  radio fast: {mb:.1f} MB recorded, peak memory growth {g:.1f} MB")
                check(mb > 15 and g < 0.5 * mb + 40, "radio fast-mp3: memory stays bounded (the audio goes to a scratch file in chunks)", f"{g:.1f} MB for {mb:.1f} MB")
                drop_file(f)
        pg1.close()

        # --- a script probes two streams (xhr): no metadata (AAC, no icy headers at all) and Ogg
        pg2, tab2, items2 = page_items("radio2", {"radio/plain-aac", "radio/ogg-vorbis"})
        for n_ in ("plain-aac", "ogg-vorbis"):
            i_ = items2.get("radio/" + n_)
            check(bool(i_) and i_["type"] == "AUDIO_LIVE" and i_["via"] == "xhr", f"radio {n_}: found from the response headers (xhr)", str(i_ and (i_["type"], i_["via"])))
        check(wait_for(lambda: radio["active"] == 0, 8), "radio: the probing page left no stream open", str(radio["active"]))
        a5 = items2.get("radio/plain-aac")
        if a5:
            check(a5["fileName"].endswith(".aac"), "radio plain-aac: the name ends .aac", a5["fileName"])
            f = stop_and_save(a5, "radio plain-aac", "aac", "aac", 3.0)
            if f:
                audio_ok(f, "radio plain-aac", "aac", (1.5, 4.5))
        o5 = items2.get("radio/ogg-vorbis")
        if o5:
            f = stop_and_save(o5, "radio ogg-vorbis", "ogg", "ogg", 3.0)
            if f:
                check(probe(f).get("streams", [{}])[0].get("codec_name") == "vorbis", "radio ogg-vorbis: ffprobe sees vorbis")
        pg2.close()

        # --- pasted URL: HEAD shows endless Ogg Opus with icy-name; the file becomes .opus (the first Ogg page shows OpusHead)
        page_url = f"http://127.0.0.1:{page_port}/"
        r = api("addUrls", [page_url + "radio/ogg-opus", page_url + "radio/finite.mp3"], "")
        check(len(r["added"]) == 2, "radio paste: both URLs added", str(r))
        po = wait_for(lambda: next((i for i in listing() if i["url"] == page_url + "radio/ogg-opus" and i["state"] == 1), None), 15)
        pf = wait_for(lambda: next((i for i in listing() if i["url"] == page_url + "radio/finite.mp3" and i["state"] == 1), None), 15)
        check(bool(po) and po["type"] == "AUDIO_LIVE", "radio paste: the endless Ogg is live audio", str(po and po["type"]))
        check(bool(pf) and pf["type"] == "AUDIO_FILE", "radio paste: the finite mp3 is a file", str(pf and pf["type"]))
        if po:
            f = stop_and_save(po, "radio ogg-opus (pasted)", "opus", "opus", 3.0, name_has=["Opus_Radio"])
            if f:
                check(probe(f).get("streams", [{}])[0].get("codec_name") == "opus", "radio ogg-opus: ffprobe sees opus")

        logs5 = api("logs", 5000)
        errors = [l for l in logs5 if " - ERROR - " in l and "Could not connect: HTTP 503" not in l]   # the 503 test fails on purpose
        check(not errors, "radio: no ERROR lines in the trace log", "\n    " + "\n    ".join(e_[:300] for e_ in errors[:8]))
        check(media_log["denied"] == denied5, "radio: no request refused by the media origin", str(media_log["denied_urls"][-3:]))
        check(wait_for(lambda: radio["active"] == 0, 8), "radio: no stream is left open at the end", str(radio["active"]))

    def live_subs_sections():
        """Live HLS with a WebVTT rendition (window of 3): MP4 and MKV until ENDLIST, and a user stop. Cues checked with ffprobe/ffmpeg."""
        print("\n=== live recordings with subtitles (HLS WebVTT rendition, sliding window)")
        api("clearLogs")
        denied4 = media_log["denied"]
        it = open_item("livesubs", "livesubs/master.m3u8")
        if not it:
            return
        q = it["qualities"]
        check(it.get("live") and q.get("subtitles") == ["English"] and it["selected"].get("subtitle") == -1,
              "livesubs: listed as live with the English rendition, none preselected", f"{q} {it['selected']}")
        v, a = it["selected"]["video"], it["selected"]["audio"]

        def expect(k: int, upto: float = LS_TOTAL):
            """Cues of LS_CUES on the output timeline when the video starts at segment `k` (a cue before it starts at 0).
            The output starts at the first sample of any track, and the audio of a segment starts a little before its video."""
            starts = lambda i: {s_["codec_type"]: float(s_["start_time"]) for s_ in probe(os.path.join(args.fixtures, "livesubs", f"v{i:03d}.ts"))["streams"]}
            pts0, zero = starts(0)["video"], min(starts(k).values())
            return [(max(0.0, pts0 + a_ - zero), pts0 + b_ - zero, t_) for a_, b_, t_ in LS_CUES if pts0 + b_ > zero and a_ < upto]

        def record(label: str, fmt: str, stop_after: float = 0.0):
            """Records until ENDLIST (or a stop). Returns (file, first segment) or None."""
            api("select", it["id"], v, a, 0)
            api("output", it["id"], fmt)
            n0 = len(media_log["paths"])
            ls_state["t0"] = time.time()
            during = (lambda: (time.sleep(stop_after), api("stop", it["id"]))) if stop_after else None
            files = run_download(it, label, state="STOPPED" if stop_after else "COMPLETED", during=during)
            check(len(files) == 1, f"{label}: one file saved (the subtitle is inside)", str([os.path.basename(f) for f in files]))
            segs = [int(m.group(1)) for p_ in media_log["paths"][n0:] if (m := re.fullmatch(r"/livesubs/v(\d+)\.ts", p_))]
            check(bool(segs) and min(segs) in (LS_N0 - LS_WINDOW, LS_N0 - LS_WINDOW + 1),
                  f"{label}: the recording starts at the live edge (3 segments back)", str(sorted(set(segs))))
            return (files[0], min(segs)) if files and segs else None

        for fmt, codec in (("mp4", "mov_text"), ("mkv", "subrip")):
            label = f"livesubs {fmt.upper()} until ENDLIST"
            r = record(label, fmt)
            if r:
                f, k = r
                verify_media(f, label, 180, True, LS_TOTAL - k - 0.6, LS_TOTAL - k + 0.6)
                check_embedded_subs(f, label, "eng", expect(k), codec)
            check(scratch_empty() == [], f"{label}: scratch removed")

        label = "livesubs MP4 stopped by the user"
        r = record(label, "mp4", stop_after=4.5)
        if r:
            f, k = r
            dur = float(probe(f).get("format", {}).get("duration", 0))
            check(2.0 <= dur <= LS_TOTAL - k, f"{label}: a part of the stream is saved", f"{dur:.2f}")
            subs = [s_ for s_ in probe(f).get("streams", []) if s_["codec_type"] == "subtitle"]
            check(len(subs) == 1, f"{label}: the subtitle track is in the file", str(subs))
            got = vtt_cues(run(["ffmpeg", "-v", "error", "-i", f, "-map", "0:s:0", "-f", "webvtt", "-"]).stdout)
            want = {t_: (a_, b_) for a_, b_, t_ in expect(k)}
            bad = [c for c in got if c[2] not in want or abs(c[0] - want[c[2]][0]) > 0.1 or c[1] > want[c[2]][1] + 0.1]
            check(bool(got) and not bad and len({c[2] for c in got}) == len(got),
                  f"{label}: the cues are those of the saved part, each once, on the video timeline", f"{got} bad {bad}")
            missing = [t_ for a_, b_, t_ in expect(k) if b_ <= dur - 2 and t_ not in {c[2] for c in got}]
            check(not missing, f"{label}: no cue is missing that the saved part covers (the window slid past them)", f"{missing} in {got}")
            check(not any(c[0] > dur + 0.5 for c in got), f"{label}: no cue after the end of the video ({dur:.1f} s)", str(got))
        check(scratch_empty() == [], f"{label}: scratch removed")


        # --- live DASH (type=dynamic) with WebVTT segments (en) and wvtt segments (it): the cues count from the Period start
        dd = os.path.join(args.fixtures, "dashlive")

        def dexpect(k: int):
            """Cues of LS_CUES on the output timeline when the video starts at segment number k + 1 (the output starts at the first sample)."""
            def start(rep: str) -> float:
                with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as td:
                    f_ = os.path.join(td, "seg.mp4")
                    open(f_, "wb").write(open(os.path.join(dd, f"init-stream{rep}.m4s"), "rb").read() + open(os.path.join(dd, f"chunk-stream{rep}-{k + 1:05d}.m4s"), "rb").read())
                    return float(probe(f_)["streams"][0]["start_time"])
            zero = min(start("0"), start("1"))
            return [(max(0.0, a_ - zero), b_ - zero, t_) for a_, b_, t_ in LS_CUES if b_ > zero and a_ < DLIVE_STOP_SEGMENTS]

        dsub = open_item("dashlive_subs", "dashlive/subs.mpd")
        if dsub:
            check(dsub.get("live") and dsub["qualities"].get("subtitles") == ["en", "it"] and dsub["selected"].get("subtitle") == -1,
                  "dashlive subs: the text sets of a dynamic MPD are offered as subtitles", f"{dsub['qualities']} {dsub['selected']}")
            dv, da = dsub["selected"]["video"], dsub["selected"]["audio"]
            for lang, fmt, codec, label in (("en", "mp4", "mov_text", "WebVTT segments"), ("it", "mp4", "mov_text", "wvtt segments"), ("en", "mkv", "subrip", "WebVTT segments")):
                name = f"dashlive subs {fmt.upper()} ({lang}, {label}) until the MPD is static"
                api("select", dsub["id"], dv, da, 0 if lang == "en" else 1)
                api("output", dsub["id"], fmt)
                n0 = len(media_log["paths"])
                dlive_state["subs"] = time.time()
                files = run_download(dsub, name)
                check(len(files) == 1, f"{name}: one file saved (the subtitle is inside)", str([os.path.basename(f) for f in files]))
                segs = [int(m.group(1)) for p_ in media_log["paths"][n0:] if (m := re.fullmatch(r"/dashlive/chunk-stream0-(\d+)\.m4s", p_))]
                if files and segs:
                    k = min(segs) - 1
                    check(k in (2, 3), f"{name}: the recording starts at the live edge (3 segments back)", str(sorted(set(segs))))
                    verify_media(files[0], name, 180, True, DLIVE_STOP_SEGMENTS - k - 0.6, DLIVE_STOP_SEGMENTS - k + 0.6)
                    check_embedded_subs(files[0], name, DSUBS_LANG[lang], dexpect(k), codec)
                check(scratch_empty() == [], f"{name}: scratch removed")

        errors = [l for l in api("logs", 5000) if " - ERROR - " in l]
        check(not errors, "livesubs: no ERROR lines in the trace log", "\n    " + "\n    ".join(e[:300] for e in errors[:8]))
        check(media_log["denied"] == denied4, "livesubs: no request refused by the media origin", str(media_log["denied_urls"][-3:]))

    def streams3_sections():
        """WebM DASH (template, SegmentBase with Cues, VP8 + Vorbis, AV1), WebVTT in MP4 as MKV, CEA-608 listing, PeerTube captions."""
        print("\n=== WebM DASH, WebVTT in MP4 as MKV, closed captions, PeerTube captions")
        api("clearLogs")
        denied3 = media_log["denied"]
        en_cues = [(a, b, t) for (a, b, _), t in zip(SUBS_CUES, DSUBS["en"][1])]

        def dl(it, label: str, select=None, fmt=None, audio_only=None, ext=None):
            """Sets tracks and output, checks the shown name, downloads. Returns the file."""
            if select is not None:
                api("select", it["id"], *select)
            if fmt is not None or audio_only is not None:
                api("output", it["id"], fmt, audio_only)
            shown = api("get", it["id"])["fileName"]
            if ext:
                check(shown.endswith("." + ext), f"{label}: the name shows .{ext} before the download", shown)
            files = run_download(it, label)
            check(len(files) == 1, f"{label}: one file saved", str([os.path.basename(f) for f in files]))
            if ext and files:
                # The path in the downloads directory is a UUID (blob URL). The saved name is in the item.
                saved = api("get", it["id"])["fileName"]
                check(saved.endswith("." + ext), f"{label}: saved as .{ext}", saved)
            return files[0] if files else None

        def codecs_of(path: str) -> list:
            return [s_["codec_name"] for s_ in probe(path).get("streams", []) if s_["codec_type"] in ("video", "audio")]

        # --- WebM with SegmentTemplate: VP9 + Opus, 10 segments of 1 s (chunked remux, the init segment goes before each piece)
        wm = open_item("dashwebm", "dashwebm/manifest.mpd")
        if wm:
            q = wm["qualities"]
            check(len(q["video"]) == 1 and q["audio"][0].startswith("opus") and q["audio"][-1] == "None" and q["subtitles"] == ["en"],
                  "dashwebm: one VP9 quality, Opus audio, the WebVTT file as subtitle", str(q))
            check(wm["output"]["format"] == "mp4" and wm["output"]["mkvCodecs"] == [] and not wm["output"]["mkvAuto"],
                  "dashwebm: VP9 and Opus go into MP4 (no MKV advice)", str(wm["output"]))
            v, a = wm["selected"]["video"], wm["selected"]["audio"]
            f = dl(wm, "dashwebm MP4 (VP9 + Opus)", ext="mp4")
            if f:
                verify_media(f, "dashwebm MP4 (10 x 1 s WebM segments)", 180, True, 9.5, 10.5, OPUS_NOISE)
                check(codecs_of(f) == ["vp9", "opus"], "dashwebm MP4: codecs copied (vp9, opus)", str(codecs_of(f)))
                verify_continuous(f, "dashwebm MP4", 250)
            f = dl(wm, "dashwebm MKV + en", (v, a, 0), "mkv", ext="mkv")
            if f:
                verify_mkv(f, "dashwebm MKV (pieces joined)", 180, ["vp9", "opus"], 9.5, 10.5, OPUS_NOISE)
                verify_continuous(f, "dashwebm MKV", 250)
                check_embedded_subs(f, "dashwebm MKV (en as text track)", "eng", en_cues, "subrip")
            f = dl(wm, "dashwebm audio only", (v, a, -1), "mp4", True, ext="mka")
            if f:
                verify_audio_only(f, "dashwebm audio only (Opus in Matroska)", "opus", 9.5, 10.5, OPUS_NOISE)
            check(scratch_empty() == [], "dashwebm: scratch removed")

        # --- WebM with SegmentBase: the Cues give the clusters (ranges of video.webm and audio.webm)
        sb = open_item("dashwebmsb", "dashwebmsb/manifest.mpd")
        if sb:
            n0 = len(media_log["ranges"])
            f = dl(sb, "dashwebmsb MP4 (SegmentBase, Cues index)", ext="mp4")
            if f:
                verify_media(f, "dashwebmsb MP4 (10 clusters of 1 s)", 180, True, 9.5, 10.5, OPUS_NOISE)
                check(codecs_of(f) == ["vp9", "opus"], "dashwebmsb MP4: codecs copied (vp9, opus)", str(codecs_of(f)))
                verify_continuous(f, "dashwebmsb MP4", 250)
            got = [r for p_, r in media_log["ranges"][n0:] if p_.startswith("/dashwebmsb/") and r]
            check(len(got) >= 20, "dashwebmsb: index, init and each cluster were read as byte ranges", f"{len(got)} ranges")
            f = dl(sb, "dashwebmsb MKV", fmt="mkv", ext="mkv")
            if f:
                verify_mkv(f, "dashwebmsb MKV", 180, ["vp9", "opus"], 9.5, 10.5, OPUS_NOISE)

        # --- VP8 + Vorbis: MP4 players mostly cannot play them, so the default is MKV and the popup says so
        v8 = open_item("dashvp8", "dashvp8/manifest.mpd")
        if v8:
            o = v8["output"]
            check(o["format"] == "mkv" and o["mkvAuto"] and o["mkvCodecs"] == ["VP8", "Vorbis"] and v8["fileName"].endswith(".mkv"),
                  "dashvp8: MKV is the default container (VP8, Vorbis) and the name shows .mkv", f"{o} {v8['fileName']}")
            pp = popup(-1)
            pp.locator("#view-all").click()
            e = entry(pp, v8["id"])
            note = (e.locator(".error").text_content() or "") if e.locator(".error").is_visible() else ""
            check("VP8 + Vorbis" in note and "MKV" in note, "dashvp8: the popup tells why the file is MKV", note)
            check(e.locator(".q-format").input_value() == "mkv", "dashvp8: the format picker shows MKV", e.locator(".q-format").input_value())
            pp.close()
            f = dl(v8, "dashvp8 default (MKV)", ext="mkv")
            if f:
                verify_mkv(f, "dashvp8 MKV (VP8 + Vorbis copied)", 180, ["vp8", "vorbis"], 5.5, 6.5)
            api("output", v8["id"], "mp4")
            o = api("get", v8["id"])["output"]
            check(o["format"] == "mp4" and not o["mkvAuto"] and o["mkvCodecs"] == ["VP8", "Vorbis"], "dashvp8: a chosen MP4 stays MP4", str(o))
            pp = popup(-1)
            pp.locator("#view-all").click()
            note = (entry(pp, v8["id"]).locator(".error").text_content() or "")
            check("MKV is the better choice" in note, "dashvp8: with MP4 chosen the popup advises MKV", note)
            pp.close()
            f = dl(v8, "dashvp8 chosen MP4", ext="mp4")
            if f:
                check(codecs_of(f) == ["vp8", "vorbis"], "dashvp8 MP4: codecs copied (vp8, vorbis)", str(codecs_of(f)))

        # --- AV1 + Opus
        a1 = open_item("dashav1", "dashav1/manifest.mpd")
        if a1:
            f = dl(a1, "dashav1 MP4 (AV1 + Opus)", ext="mp4")
            if f:
                verify_media(f, "dashav1 MP4", 90, True, 3.5, 4.5, OPUS_NOISE)
                check(codecs_of(f) == ["av1", "opus"], "dashav1 MP4: codecs copied (av1, opus)", str(codecs_of(f)))

        # --- WebVTT in MP4 (wvtt) as MKV: the item of the subtitle section (it: segments, pt: one file with identifiers)
        if ds:
            v, a = ds["selected"]["video"], ds["selected"]["audio"]
            for k, lang in ((4, "it"), (5, "pt")):
                f = dl(ds, f"dashsubs {lang} (wvtt) MKV", (v, a, k), "mkv", ext="mkv")
                if f:
                    check_embedded_subs(f, f"dashsubs {lang} (wvtt) MKV", DSUBS_LANG[lang],
                                        [(x, y, t) for (x, y, _), t in zip(SUBS_CUES, DSUBS[lang][1])], "subrip")

        # --- CEA-608: listed as not supported, the video downloads without it
        cc = open_item("cc", "cc/master.m3u8")
        if cc:
            check(cc["qualities"].get("subtitles") == ["English (CEA-608) [not supported]", "Espanol (CEA-608) [not supported]"] and cc["selected"].get("subtitle") == -1,
                  "cc: CLOSED-CAPTIONS listed as subtitles marked not supported, none preselected", str(cc["qualities"]))
            f = dl(cc, "cc video without the captions", ext="mp4")
            if f:
                verify_media(f, "cc", 180, False, 5.5, 6.5)
            run_download(cc, "cc: the caption track: start refused", (cc["selected"]["video"], cc["selected"]["audio"], 0), "FAILED")
            err = next((i.get("error") for i in listing() if i["id"] == cc["id"]), "")
            check("CEA-608" in err and "not extracted" in err, "cc: the error names the closed captions", err)

        # --- PeerTube page: the API lists WebVTT files that become subtitles
        def pt_item(page_id: str, url: str, want_subs: list):
            pg = ctx.new_page()
            pg.goto(f"http://127.0.0.1:{page_port}/w/{page_id}?title=pt{page_id}&u={url}")
            try:
                pg.wait_for_function("document.title.includes('[')", timeout=20_000)
            except Exception:
                pass
            tab = api("tabIdOf", f"title=pt{page_id}&")
            it = wait_for(lambda: (lambda i: i if i and i["qualities"].get("subtitles") == want_subs else None)(
                next((x for x in listing() if x["url"] == M + url and x["tabId"] == tab and x["state"] == 1), None)), 15)
            pg.close()
            check(bool(it), f"peertube {page_id}: listed with the subtitles {want_subs}", str(next((x["qualities"] for x in listing() if x["url"] == M + url and x["tabId"] == tab), None)))
            return it

        pt = pt_item("abc123", "ptv/index.m3u8", ["English", "Fran\u00e7ais"])
        if pt:
            f = dl(pt, "peertube captions: French", (pt["selected"]["video"], pt["selected"]["audio"], 1), ext="mp4")
            if f:
                check_embedded_subs(f, "peertube captions: French WebVTT file embedded", "fra", [(x, y, t) for (x, y, _), t in zip(SUBS_CUES, PT_CAPTIONS["fr"][1])])
        # A language that the playlist has already (hlssubs: English, Deutsch) is not listed twice.
        pt2 = pt_item("def456", SUBS_URL, ["English", "Deutsch", "Fran\u00e7ais"])
        if pt2:
            check(pt2["qualities"]["subtitles"].count("English") == 1, "peertube captions: English of the playlist is not repeated", str(pt2["qualities"]))

        logs7 = api("logs", 5000)
        errors = [l for l in logs7 if " - ERROR - " in l]
        check(not errors, "streams3: no ERROR lines in the trace log", "\n    " + "\n    ".join(e[:300] for e in errors[:8]))
        check(media_log["denied"] == denied3, "streams3: no request refused by the media origin", str(media_log["denied_urls"][-3:]))

    if args.only_streams3:
        ds = open_item("dashsubs", "dashsubs/manifest.mpd")
        streams3_sections()
        ctx.close()
        shutil.rmtree(profile, ignore_errors=True)
        shutil.rmtree(dl_dir, ignore_errors=True)
        print("\n" + ("ALL PASSED" if not FAILURES else f"{len(FAILURES)} FAILED:\n  - " + "\n  - ".join(FAILURES)))
        sys.exit(1 if FAILURES else 0)

    if args.only_radio:
        radio_sections()
        ctx.close()
        shutil.rmtree(profile, ignore_errors=True)
        shutil.rmtree(dl_dir, ignore_errors=True)
        print("\n" + ("ALL PASSED" if not FAILURES else f"{len(FAILURES)} FAILED:\n  - " + "\n  - ".join(FAILURES)))
        sys.exit(1 if FAILURES else 0)

    if args.only_live_subs:
        live_subs_sections()
        ctx.close()
        shutil.rmtree(profile, ignore_errors=True)
        shutil.rmtree(dl_dir, ignore_errors=True)
        print("\n" + ("ALL PASSED" if not FAILURES else f"{len(FAILURES)} FAILED:\n  - " + "\n  - ".join(FAILURES)))
        sys.exit(1 if FAILURES else 0)

    if args.only_mobile:
        mobile_sections()
        ctx.close()
        shutil.rmtree(profile, ignore_errors=True)
        shutil.rmtree(dl_dir, ignore_errors=True)
        print("\n" + ("ALL PASSED" if not FAILURES else f"{len(FAILURES)} FAILED:\n  - " + "\n  - ".join(FAILURES)))
        sys.exit(1 if FAILURES else 0)

    if args.only_preview:
        preview_sections()
        ctx.close()
        shutil.rmtree(profile, ignore_errors=True)
        shutil.rmtree(dl_dir, ignore_errors=True)
        print("\n" + ("ALL PASSED" if not FAILURES else f"{len(FAILURES)} FAILED:\n  - " + "\n  - ".join(FAILURES)))
        sys.exit(1 if FAILURES else 0)

    if args.only_actions:
        actions_sections()
        ctx.close()
        shutil.rmtree(profile, ignore_errors=True)
        shutil.rmtree(dl_dir, ignore_errors=True)
        print("\n" + ("ALL PASSED" if not FAILURES else f"{len(FAILURES)} FAILED:\n  - " + "\n  - ".join(FAILURES)))
        sys.exit(1 if FAILURES else 0)

    if args.only_rules:
        rules_sections()
        ctx.close()
        shutil.rmtree(profile, ignore_errors=True)
        shutil.rmtree(dl_dir, ignore_errors=True)
        print("\n" + ("ALL PASSED" if not FAILURES else f"{len(FAILURES)} FAILED:\n  - " + "\n  - ".join(FAILURES)))
        sys.exit(1 if FAILURES else 0)

    if args.only_listing:
        listing_sections()
        ctx.close()
        shutil.rmtree(profile, ignore_errors=True)
        shutil.rmtree(dl_dir, ignore_errors=True)
        print("\n" + ("ALL PASSED" if not FAILURES else f"{len(FAILURES)} FAILED:\n  - " + "\n  - ".join(FAILURES)))
        sys.exit(1 if FAILURES else 0)

    if args.only_sites:
        sites_sections()
        ctx.close()
        shutil.rmtree(profile, ignore_errors=True)
        shutil.rmtree(dl_dir, ignore_errors=True)
        print("\n" + ("ALL PASSED" if not FAILURES else f"{len(FAILURES)} FAILED:\n  - " + "\n  - ".join(FAILURES)))
        sys.exit(1 if FAILURES else 0)

    if args.only_separate:
        separate_sections()
        ctx.close()
        shutil.rmtree(profile, ignore_errors=True)
        shutil.rmtree(dl_dir, ignore_errors=True)
        print("\n" + ("ALL PASSED" if not FAILURES else f"{len(FAILURES)} FAILED:\n  - " + "\n  - ".join(FAILURES)))
        sys.exit(1 if FAILURES else 0)

    if args.only_output:
        output_sections()
        ctx.close()
        shutil.rmtree(profile, ignore_errors=True)
        shutil.rmtree(dl_dir, ignore_errors=True)
        print("\n" + ("ALL PASSED" if not FAILURES else f"{len(FAILURES)} FAILED:\n  - " + "\n  - ".join(FAILURES)))
        sys.exit(1 if FAILURES else 0)

    if args.only_new:
        new_sections()
        ctx.close()
        shutil.rmtree(profile, ignore_errors=True)
        shutil.rmtree(dl_dir, ignore_errors=True)
        print("\n" + ("ALL PASSED" if not FAILURES else f"{len(FAILURES)} FAILED:\n  - " + "\n  - ".join(FAILURES)))
        sys.exit(1 if FAILURES else 0)

    sw.evaluate("() => globalThis.__streamdl.clearLogs()")
    denied0 = media_log["denied"]
    shots = os.environ.get("STREAMDL_SHOTS", "")

    print("\n=== download control (pause/resume/cancel/remove on the OPFS path, big fixture served throttled)")
    ctl = ctx.new_page()
    ctl.goto(f"http://127.0.0.1:{page_port}/det.html?k=tracking")
    ctl.wait_for_function("document.title.includes('[')", timeout=15_000)
    ctl_tab = api("tabIdOf", "det.html?k=tracking")
    page_url = f"http://127.0.0.1:{page_port}/det.html?k=tracking"
    api("detect", M + "slow/" + BIG_URL, "application/x-mpegURL", ctl_tab, page_url)
    big_item = wait_for(lambda: next((i for i in listing() if i["url"] == M + "slow/" + BIG_URL and i["state"] == 1), None), 15)
    check(big_item is not None, "control: throttled big playlist listed")
    big_total = sum(os.path.getsize(os.path.join(big_dir, f)) for f in os.listdir(big_dir) if f.endswith(".ts"))
    if big_item:
        bid = big_item["id"]
        check(big_item["duration"] == 400 and big_item["progress"]["totalSegments"] == 40, "control: duration 400 s and 40 segments known before the start",
              f"{big_item['duration']} {big_item['progress']['totalSegments']}")
        pp = popup(ctl_tab)
        check(entry(pp, bid).is_visible(), "popup: the item of this tab is shown (view 'This tab')")
        check("6:40" in entry(pp, bid).locator(".meta").inner_text(), "popup: duration shown in the item", entry(pp, bid).locator(".meta").inner_text())
        dls0 = len(api("downloads"))
        bytes0 = slow["bytes"]
        entry(pp, bid).locator('[data-action="start"]').click()
        samples = []
        it = None
        t0 = time.time()
        while time.time() - t0 < 60:
            it = api("get", bid)
            samples.append(it["progress"])
            if it["progress"]["percent"] and it["progress"]["percent"] >= 0.3:
                break
            time.sleep(0.3)
        p = it["progress"]
        check(p["percent"] >= 0.3, "control: download running (30 %)", str(p.get("percent")))
        est_ok = [s for s in samples if s.get("doneSegments", 0) >= 1 and s.get("size")]
        check(bool(est_ok) and all(abs(s["size"] - big_total) / big_total < 0.1 for s in est_ok),
              "progress: size estimate within 10 % of the real size once a segment is in", f"real {big_total}, estimates {[s.get('size') for s in est_ok][:5]}")
        check(p["speed"] > 0 and p.get("eta") is not None and 0 < p["eta"] < 600, "progress: speed and time left known", f"speed {p.get('speed')} eta {p.get('eta')}")
        pcts = [s["percent"] for s in samples if s.get("percent") is not None]
        check(all(b >= a - 0.02 for a, b in zip(pcts, pcts[1:])), "progress: percentage does not go backwards", str([round(x, 3) for x in pcts]))
        check(abs(p["doneSeconds"] / p["totalSeconds"] - p["percent"]) < 0.25 and p["totalSeconds"] == 400, "progress: media time done/total reported",
              f"{p.get('doneSeconds')}/{p.get('totalSeconds')}")
        txt = entry(pp, bid).locator(".progress-text").inner_text()
        check(re.search(r"\d+% · [\d.]+ MB of ~[\d.]+ MB · [\d.]+ MB/s · \d+:\d\d left", txt) is not None, "popup: progress line with %, bytes of size, speed and time left", txt)
        if shots:
            pp.emulate_media(color_scheme="dark")
            pp.screenshot(path=os.path.join(shots, "popup-progress-dark.png"))
            pp.emulate_media(color_scheme="light")
            pp.screenshot(path=os.path.join(shots, "popup-progress-light.png"))

        entry(pp, bid).locator('[data-action="pause"]').click()
        check(wait_state(bid, "PAUSED", 5000), "control: pause from the popup -> PAUSED")
        done_paused = api("get", bid)["progress"]["doneBytes"]
        quiet_network("pause")
        check(api("get", bid)["progress"]["doneBytes"] == done_paused, "pause: no progress while paused")
        check(entry(pp, bid).locator('[data-action="resume"]').is_visible() and entry(pp, bid).locator(".tag-paused").is_visible(),
              "popup: paused item shows 'Paused' and a resume button")
        entry(pp, bid).locator('[data-action="resume"]').click()
        ok = wait_state(bid, "COMPLETED", 150_000)
        check(ok, "control: resume from the popup -> COMPLETED")
        sent = slow["bytes"] - bytes0
        check(sent < big_total * 1.03 + 2_000_000, "resume: segments cut by the pause continue with a Range request (bytes sent about the size, not more)",
              f"{sent} sent for {big_total}")
        dls = api("downloads")
        check(len(dls) == dls0 + 1, "control: one file saved", f"{len(dls) - dls0}")
        if ok and len(dls) == dls0 + 1:
            newest = max(dls, key=lambda d: d["id"])["filename"]
            verify_media(newest, "paused and resumed big download", 720, True, 385.0, 405.0)
            done = api("get", bid)
            check(done["progress"]["sizeExact"] and done["size"] == os.path.getsize(newest), "progress: exact size after saving",
                  f"{done['size']} vs {os.path.getsize(newest)}")
            check(entry(pp, bid).locator('[data-action="show"]').is_visible() and entry(pp, bid).locator(".tag-done").is_visible(),
                  "popup: completed item shows 'Completed' and 'Show file'")
        check(scratch_empty() == [], "pause/resume: scratch directory removed after completion", str(api("scratch")))

        dls0 = len(api("downloads"))
        entry(pp, bid).locator('[data-action="start"]').click()
        wait_for(lambda: (api("get", bid)["progress"]["percent"] or 0) >= 0.2, 60)
        check(api("scratch") != [], "cancel: the download has a scratch directory while running")
        entry(pp, bid).locator('[data-action="cancel"]').click()
        check(wait_state(bid, "IDLE", 10_000), "control: cancel from the popup -> IDLE")
        check(scratch_empty() == [], "cancel: scratch directory removed", str(api("scratch")))
        quiet_network("cancel")
        check(len(api("downloads")) == dls0, "cancel: nothing saved")
        check(entry(pp, bid).locator('[data-action="start"]').is_visible() and entry(pp, bid).locator(".progress-area").is_hidden(),
              "popup: cancelled item can be started again, no progress bar")

        # Cancel during the remux.
        api("start", bid)
        phase = wait_for(lambda: api("get", bid)["progress"]["phase"] in ("mux", "save") and api("get", bid)["progress"]["phase"], 120, 0.1)
        if phase == "mux":
            check(entry(pp, bid).locator('[data-action="pause"]').is_hidden(), "popup: no pause button while the MP4 is written")
            api("cancel", bid)
            check(api("get", bid)["state"] == 1, "cancel during the remux -> IDLE")
            check(scratch_empty() == [], "cancel during the remux: scratch directory removed", str(api("scratch")))
            time.sleep(1.5)
            check(len(api("downloads")) == dls0, "cancel during the remux: nothing saved")
        else:
            print("  note  remux phase not caught (phase " + str(phase) + "); cancel during the remux not checked")
            wait_state(bid, "COMPLETED", 60_000)

        api("start", bid)
        wait_for(lambda: (api("get", bid)["progress"]["percent"] or 0) >= 0.15, 60)
        entry(pp, bid).locator('[data-action="remove"]').click()
        check(wait_for(lambda: all(i["id"] != bid for i in listing()), 5), "control: remove from the popup -> item gone")
        check(entry(pp, bid).count() == 0, "popup: removed item gone from the popup")
        check(scratch_empty() == [], "remove: scratch directory removed", str(api("scratch")))
        quiet_network("remove")
        pp.close()

    print("\n=== errors and retry")
    api("detect", M + "flaky/" + HLS3["disc"], "application/x-mpegURL", ctl_tab, page_url)
    fl = wait_for(lambda: next((i for i in listing() if i["url"] == M + "flaky/" + HLS3["disc"] and i["state"] == 1), None), 15)
    check(fl is not None, "errors: playlist with failing segments listed")
    if fl:
        pp = popup(ctl_tab)
        flaky["fail"] = True
        entry(pp, fl["id"]).locator('[data-action="start"]').click()
        check(wait_state(fl["id"], "FAILED", 20_000), "errors: segments answering 404 (after two retries) -> FAILED")
        err = api("get", fl["id"])["error"]
        check(re.search(r"^Segment \d+ of \d+ failed: HTTP 404", err) is not None, "errors: the item says which segment failed and why", err)
        time.sleep(0.5)
        e_el = entry(pp, fl["id"])
        check(e_el.locator(".error").is_visible() and "HTTP 404" in e_el.locator(".error").inner_text(), "popup: error message shown", e_el.locator(".error").inner_text())
        check(e_el.locator(".tag-failed").is_visible() and e_el.locator('[data-action="retry"]').is_visible(), "popup: 'Failed' tag and a retry button")
        if shots:
            pp.screenshot(path=os.path.join(shots, "popup-error.png"))
        check(scratch_empty() == [], "errors: scratch directory removed after the failure", str(api("scratch")))
        flaky["fail"] = False
        e_el.locator('[data-action="retry"]').click()
        check(wait_state(fl["id"], "COMPLETED", 30_000), "errors: retry from the popup -> COMPLETED")
        check(e_el.locator(".error").is_hidden(), "popup: error message gone after the retry")
        pp.close()
    api("detect", M + "once/" + HLS3["disc"], "application/x-mpegURL", ctl_tab, page_url)
    on = wait_for(lambda: next((i for i in listing() if i["url"] == M + "once/" + HLS3["disc"] and i["state"] == 1), None), 15)
    if on:
        api("start", on["id"])
        check(wait_state(on["id"], "COMPLETED", 30_000), "errors: every segment failing once is retried automatically -> COMPLETED")
    retries = [l for l in api("logs", 5000) if "retry 1 of 2" in l]
    check(len(retries) >= 1, "errors: retries logged (WARN)", str(len(retries)))

    # A real site (Wikimedia Commons, 96 MB WebM) gave an empty "saved" file after Stop.
    one = M + "slow/" + BIG_URL.replace("index.m3u8", "s000.ts")
    api("detect", one, "video/mp4", ctl_tab, page_url)
    sf = wait_for(lambda: next((i for i in listing() if i["url"] == one and i["state"] == 1), None), 15)
    if check(sf is not None, "stop file: throttled single file listed"):
        n_dl = len(api("downloads"))
        api("start", sf["id"])
        wait_state(sf["id"], "STARTED", 10_000)
        time.sleep(0.5)
        api("stop", sf["id"])
        check(wait_state(sf["id"], "STOPPED", 15_000), "stop file: Stop on a single file ends as STOPPED")
        got = api("get", sf["id"])
        check(len(api("downloads")) == n_dl and got.get("downloadId") is None, "stop file: no empty or cut file is saved", str(got.get("downloadId")))
        check("nothing saved" in (got["error"] or ""), "stop file: the item says that nothing was saved", repr(got["error"]))
        check(scratch_empty() == [], "stop file: scratch removed")
        api("remove", sf["id"])

    print("\n=== popup")
    lk = ctx.new_page()
    links_tab, links_items = det_page(lk, "links", {"det/f.mp4", "det/e.mp3"})
    if "det/f.mp4" in links_items:
        check(links_items["det/f.mp4"]["via"] == "dom", "links: <a href=...mp4> found in the page", links_items["det/f.mp4"]["via"])
    pp = popup(links_tab)
    vis = pp.locator(".entry:visible")
    check(vis.count() == 2, "popup: view 'This tab' shows the two items of the tab", str(vis.count()))
    check(pp.locator("#view-tab").get_attribute("aria-selected") == "true", "popup: opens on 'This tab'")
    pp.locator("#view-all").click()
    check(pp.locator(".entry:visible").count() == len(listing()), "popup: 'All' shows every item", f"{pp.locator('.entry:visible').count()} of {len(listing())}")
    pp.locator("#view-all").focus()
    pp.keyboard.press("ArrowRight")
    check(pp.locator("#view-downloads").get_attribute("aria-selected") == "true", "popup: views switch with the arrow keys")
    check(pp.locator(".entry:visible").count() == sum(1 for i in listing() if i["state"] not in (0, 1)), "popup: 'Downloads' shows started items only")
    pp.locator("#view-tab").click()
    unnamed = pp.evaluate("""() => [...document.querySelectorAll('button, select, input')].filter(b => b.offsetParent !== null)
        .filter(b => !(b.getAttribute('aria-label') || b.title || b.textContent.trim())).map(b => b.outerHTML.slice(0, 80))""")
    check(unnamed == [], "popup: every visible control has a label", str(unnamed))
    raw = pp.evaluate("() => [...document.querySelectorAll('[data-i18n]')].map(e => e.textContent).filter(t => /^[a-z]+[A-Z][A-Za-z]+$/.test(t))")
    check(raw == [], "popup: all strings translated (no message keys shown)", str(raw))
    fid = links_items.get("det/f.mp4", {}).get("id")
    if fid is not None:
        ent = entry(pp, fid)
        ent.locator('[data-action="rename"]').click()
        inp = ent.locator(".name-input")
        check(inp.is_visible() and inp.input_value() == links_items["det/f.mp4"]["fileName"][:-4], "popup: rename shows the name without extension",
              inp.input_value())
        inp.fill("Renamed by test")
        inp.press("Enter")
        check(wait_for(lambda: api("get", fid)["fileName"] == "Renamed by test.mp4", 3), "popup: rename -> engine file name (extension kept)", api("get", fid)["fileName"])
        ent.locator('[data-action="rename"]').click()
        ent.locator(".name-input").fill("not this")
        ent.locator(".name-input").press("Escape")
        check(ent.locator(".name").inner_text() == "Renamed by test.mp4" and ent.locator(".name-input").is_hidden(), "popup: Escape cancels a rename")
        try:
            ctx.grant_permissions(["clipboard-read", "clipboard-write"], origin=f"chrome-extension://{ext_id}")
        except Exception:
            pass
        ent.locator('[data-action="copy"]').click()
        time.sleep(0.3)
        check("copied" in pp.locator("#notify").inner_text().lower(), "popup: copy URL confirms", pp.locator("#notify").inner_text())
        try:
            clip = pp.evaluate("() => navigator.clipboard.readText()")
            check(clip == M + "det/f.mp4", "popup: the URL is on the clipboard", clip)
        except Exception as e:
            print("  note  clipboard not readable here:", str(e)[:80])
        # A new tab sends no Referer. Thus the media origin sends 403.
        n_denied = len(media_log["denied_urls"])
        with ctx.expect_page(timeout=5000) as newp:
            ent.locator('[data-action="open"]').click()
        opened = newp.value
        wait_for(lambda: len(media_log["denied_urls"]) > n_denied, 5)
        check(any("GET /det/f.mp4 " in u for u in media_log["denied_urls"][n_denied:]), "popup: open URL in a new tab (the tab requested it)",
              f"{opened.url} {media_log['denied_urls'][n_denied:]}")
        opened.close()
        denied0 += len(media_log["denied_urls"]) - n_denied
        check(pp.locator("#downloadAll").is_visible(), "popup: 'download all' offered for two idle items")
        pp.locator("#downloadAll").click()
        eid = links_items.get("det/e.mp3", {}).get("id")
        check(wait_state(fid, "COMPLETED", 30_000) and (eid is None or wait_state(eid, "COMPLETED", 30_000)), "popup: 'download all' downloads both")
        saved = [re.search(r" as (.*)$", l).group(1) for l in api("logs", 5000) if "downloads.download ->" in l]
        check("Renamed by test.mp4" in saved, "rename: saved under the new name", str(saved[-3:]))
        pp.locator("#clearButton").click()
        check(wait_for(lambda: not tab_items(links_tab), 3), "popup: clear removes the tab's finished items", str(sorted(tab_items(links_tab))))
        check(pp.locator(".entry:visible").count() == 0 and pp.locator("#empty").is_visible(), "popup: empty tab shows the hint")
    pp.close()
    lk.close()
    if "drm" in det:
        drm_tab = det["drm"][0]
        pp = popup(drm_tab)
        dr_items = tab_items(drm_tab)
        if dr_items:
            de = entry(pp, list(dr_items.values())[0]["id"])
            iid = list(dr_items.values())[0]["id"]
            check(de.locator(".tag-maybe").is_visible() and de.locator(".tag-drm").count() == 0 and de.locator('[data-action="start"]').is_enabled(),
                  "popup: stream of an EME page with a clear manifest has the soft tag 'may be DRM' (start possible)", de.inner_text()[:120])
            check(bool(de.locator(".tag-maybe").get_attribute("title")) and "may be protected" in de.locator(".tag-maybe").get_attribute("title"),
                  "popup: the soft tag has a tooltip that says why", str(de.locator(".tag-maybe").get_attribute("title")))
            check(de.locator('[data-action="preview"]').is_visible(), "popup: the preview is still offered for a 'may be DRM' item")
            de.locator('[data-action="start"]').click()
            check(wait_state(iid, "COMPLETED", 60_000), "popup: the 'may be DRM' item on a clear stream downloads (the guess does not block)", str(api("get", iid).get("error")))
        pp.close()
        pg = ctx.new_page()
        pg.goto(f"http://127.0.0.1:{page_port}/det.html?k=drmfail")
        pg.wait_for_function("document.title.includes('[')", timeout=15_000)
        ft = api("tabIdOf", "det.html?k=drmfail")
        flaky["fail"] = True
        fi = wait_for(lambda: next((i for i in listing() if i["url"] == M + "flaky/disc/index.m3u8" and i["tabId"] == ft and i["state"] == 1), None), 15)
        if check(bool(fi), "drm guess: the EME page's playlist is listed"):
            pp = popup(ft)
            fe = entry(pp, fi["id"])
            fe.locator('[data-action="start"]').click()
            wait_state(fi["id"], "FAILED", 30_000)
            check(bool(wait_for(lambda: "uses DRM" in fe.locator(".error").inner_text(), 5)), "drm guess: a failed download says that the page uses DRM and the stream may be protected",
                  fe.locator(".error").inner_text())
            check("HTTP 404" in fe.locator(".error").inner_text(), "drm guess: the real error stays in the text", fe.locator(".error").inner_text())
            api("remove", fi["id"])
            pp.close()
        flaky["fail"] = False
        pg.close()
    dd = next((i for i in listing() if i["url"] == M + DRM_URL), None)
    st = next((i for i in listing() if i["url"] == M + "std/master.m3u8"), None)
    pp = popup(-1)
    pp.locator("#view-all").click()
    if dd:
        de = entry(pp, dd["id"])
        st_ = de.locator('[data-action="start"]')
        check(de.locator(".tag-drm").is_visible() and de.locator(".tag-maybe").count() == 0 and st_.is_visible() and st_.is_enabled()
              and "protected by drm" in (de.locator(".tag-drm").get_attribute("title") or "").lower(),
              "popup: protected MPD tagged DRM with a tooltip, the Download button is enabled (not grey)", de.inner_text()[:200] + " " + str(de.locator(".tag-drm").get_attribute("title")))
        check(not de.locator('[data-action="start"]').evaluate("b => b.disabled") and de.locator('[data-action="start"]').evaluate("b => getComputedStyle(b).opacity") == "1",
              "popup: the Download button of a protected item does not look disabled")
        n_before = len(media_log["paths"])
        st_.click()
        check(bool(wait_for(lambda: api("get", dd["id"])["state"] == 5, 10)), "popup: a click on Download of a protected item refuses it (FAILED)")
        check("Protected by DRM, cannot be downloaded" in de.locator(".error").inner_text(), "popup: the click shows the plain reason on the item", de.locator(".error").inner_text())
        check(de.locator('[data-action="start"]').is_visible() and de.locator('[data-action="start"]').is_enabled() and de.locator('[data-action="retry"]').is_hidden(),
              "popup: the button stays after the refusal, no useless Retry")
        check(not any(p_.startswith("/dashnum/media/") for p_ in media_log["paths"][n_before:]), "popup: the refusal fetched no segment", str(media_log["paths"][n_before:][:5]))
    if st:
        se = entry(pp, st["id"])
        q = se.locator(".q-video")
        check(q.is_visible() and q.locator("option").count() == 2, "popup: quality picker with two qualities", str(q.locator("option").all_inner_texts()))
        check(se.locator(".q-audio").is_visible(), "popup: audio picker shown (rendition + none)")
        lo = next(i for i, x in enumerate(st["qualities"]["video"]) if "90p" in x)
        hi = 1 - lo
        q.select_option(str(hi))
        check(wait_for(lambda: api("get", st["id"])["selected"]["video"] == hi, 3), "popup: choosing a quality reaches the engine")
        q.select_option(str(lo))
        wait_for(lambda: api("get", st["id"])["selected"]["video"] == lo, 3)
    if shots:
        for scheme in ("light", "dark"):
            pp.emulate_media(color_scheme=scheme)
            pp.screenshot(path=os.path.join(shots, f"popup-all-{scheme}.png"), full_page=True)
    pp.emulate_media(color_scheme="dark")
    dark_bg = pp.evaluate("() => getComputedStyle(document.body).backgroundColor")
    pp.emulate_media(color_scheme="light")
    light_bg = pp.evaluate("() => getComputedStyle(document.body).backgroundColor")
    check(dark_bg != light_bg and light_bg == "rgb(244, 246, 249)", "popup: follows the system light/dark setting", f"{light_bg} / {dark_bg}")
    pp.close()
    en = json.load(open(os.path.join(args.ext, "_locales", "en", "messages.json")))
    de_ = json.load(open(os.path.join(args.ext, "_locales", "de", "messages.json")))
    check(set(en) == set(de_), "i18n: German has every English message", str(set(en) ^ set(de_)))

    print("\n=== options page")
    op = ctx.new_page()
    op.on("pageerror", lambda e: FAILURES.append("options page error: " + str(e)))
    op.goto(f"chrome-extension://{ext_id}/options.html")
    op.wait_for_selector("#subfolder")
    time.sleep(0.5)
    check(op.locator("#threads").input_value() == "4" and op.locator("#minFileSizeKiB").input_value() == "64", "options: defaults shown (4 threads, 64 KiB)")
    op.locator("#subfolder").fill("Segmentum Test")
    op.locator("#filenameTemplate").fill("{title}-{name}-x")
    op.locator("#maxDownloads").fill("1")
    op.locator("#threads").fill("2")
    op.locator("#filenameTemplate").press("Tab")   # Tab causes the change event.
    op.locator("#maxDownloads").dispatch_event("change")
    op.locator("#threads").dispatch_event("change")
    time.sleep(0.5)
    cfg = api("settings")
    check(cfg["subfolder"] == "Segmentum Test" and cfg["filenameTemplate"] == "{title}-{name}-x" and cfg["maxDownloads"] == 1 and cfg["threads"] == 2,
          "options: settings stored", str(cfg))
    check("Segmentum Test/" in op.locator("#example").inner_text(), "options: example file name shown", op.locator("#example").inner_text())
    pg = ctx.new_page()
    t2, got = det_page(pg, "plain", {"det/a.mp4"})
    a2 = got.get("det/a.mp4")
    if a2:
        check(a2["fileName"] == "OG_Plain_Title-a-x.mp4", "options: file name template applied", a2["fileName"])
        api("detect", M + "slow/" + BIG_URL, "application/x-mpegURL", ctl_tab, page_url)
        b2 = wait_for(lambda: next((i for i in listing() if i["url"] == M + "slow/" + BIG_URL and i["state"] == 1), None), 15)
        if b2:
            api("start", b2["id"])
            wait_state(b2["id"], "STARTED", 10_000)
            api("start", a2["id"])
            time.sleep(0.5)
            check(api("get", a2["id"])["state"] == 8, "options: with 1 download at a time the second one is QUEUED", str(api("get", a2["id"])["state"]))
            api("cancel", b2["id"])
            check(wait_state(a2["id"], "COMPLETED", 30_000), "queue: the queued download starts when the other one ends")
            check(scratch_empty() == [], "queue: no scratch left", str(api("scratch")))
            api("remove", b2["id"])
        dl = max(api("downloads"), key=lambda d: d["id"])
        check("/Segmentum Test/" in dl["filename"] or os.path.basename(os.path.dirname(dl["filename"])) == "Segmentum Test" or "Segmentum Test/OG_Plain_Title-a-x.mp4" in " ".join(api("logs", 300)),
              "options: saved into the subfolder", dl["filename"])
    pg.close()
    # plain.mp4 is smaller than 1000 KiB.
    op.locator("#minFileSizeKiB").fill("1000")
    op.locator("#minFileSizeKiB").dispatch_event("change")
    time.sleep(0.4)
    pg = ctx.new_page()
    det_page(pg, "plain", set())
    pg.close()
    op.locator("#reset").click()
    time.sleep(0.4)
    cfg = api("settings")
    check(cfg["subfolder"] == "" and cfg["minFileSize"] == 65536 and cfg["maxDownloads"] == 3 and cfg["filenameTemplate"] == "{title}_{name}", "options: restore defaults", str(cfg))
    if shots:
        op.screenshot(path=os.path.join(shots, "options.png"), full_page=True)
    op.close()

    print("\n=== single-page app navigation")
    pg = ctx.new_page()
    spa_tab, _ = det_page(pg, "spa", {"det/a.mp4"})
    pg.evaluate("go()")
    check(wait_for(lambda: set(tab_items(spa_tab)) == {"det/c.mp4"}, 10), "spa: pushState drops the old page's item, the new video is listed", str(sorted(tab_items(spa_tab))))
    time.sleep(2.5)
    check(set(tab_items(spa_tab)) == {"det/c.mp4"} and api("badge", spa_tab) == "1", "spa: list and badge stay right", f"{sorted(tab_items(spa_tab))} {api('badge', spa_tab)!r}")
    pg.evaluate("location.hash = 't=5'")
    time.sleep(2.5)
    check(set(tab_items(spa_tab)) == {"det/c.mp4"}, "spa: a fragment change is not a new page", str(sorted(tab_items(spa_tab))))
    # Firefox can send the main_frame event after the new page reported its media (test_firefox control 'quick').
    t0 = sw.evaluate("Date.now()")
    plain_tab, _ = det_page(pg, "plain", {"det/a.mp4"})
    api("pageStarted", plain_tab, t0)
    check(set(tab_items(plain_tab)) == {"det/a.mp4"}, "navigation: a late main_frame event keeps the items of its own page", str(sorted(tab_items(plain_tab))))
    api("pageStarted", plain_tab, sw.evaluate("Date.now()"))
    check(tab_items(plain_tab) == {}, "navigation: a later page start removes them", str(sorted(tab_items(plain_tab))))
    pg.close()
    ctl.close()

    logs5 = api("logs", 5000)
    errors = [l for l in logs5 if " - ERROR - " in l and "segment failed: " not in l]
    check(not errors, "usability: no ERROR lines in the trace log (besides the provoked segment failures)", "\n    " + "\n    ".join(e[:300] for e in errors[:8]))
    check(media_log["denied"] == denied0, "usability: no request refused by the media origin", str(media_log["denied_urls"][-3:]))

    print("\n=== DASH subtitles (embedded as tx3g) and live DASH")
    api("clearLogs")
    denied2 = media_log["denied"]

    ds = open_item("dashsubs", "dashsubs/manifest.mpd")
    if ds:
        check(ds["qualities"].get("subtitles") == ["en", "de", "fr", "es", "it", "pt", "sv [not supported]"] and ds["selected"].get("subtitle") == -1,
              "dashsubs: text AdaptationSets offered as subtitles (an unknown format marked not supported), none preselected", f"{ds['qualities']} {ds['selected']}")
        v, a = ds["selected"]["video"], ds["selected"]["audio"]
        for i, (lang, (fmt, texts)) in enumerate(DSUBS.items()):
            label = f"dashsubs {lang} ({fmt})"
            files = run_download(ds, label, (v, a, i))
            check(len(files) == 1, f"{label}: one file saved (no side .vtt)", str([os.path.basename(f) for f in files]))
            if files:
                if i == 0:
                    verify_media(files[0], "dashsubs (10 x 1 s: chunked remux, subtitle in the fragmented MP4)", 180, True, 9.5, 10.5)
                check_embedded_subs(files[0], label, DSUBS_LANG[lang],
                                    [(s, e, t) for (s, e, _), t in zip(SUBS_CUES, texts)])
        run_download(ds, "dashsubs sv (unknown format): start refused", (v, a, 6), "FAILED")
        err = next((i.get("error") for i in listing() if i["id"] == ds["id"]), "")
        check("application/x-foo" in err and "not supported" in err, "dashsubs sv (unknown format): the error names the unsupported format", err)

    for variant, label in (("live", "dashlive (SegmentTimeline, $Number$, window of 3)"),
                           ("num", "dashlive num (SegmentTemplate@duration from availabilityStartTime)")):
        it = open_item("dashlive_" + variant, f"dashlive/{variant}.mpd")
        if not it:
            continue
        check(it["type"] == "VIDEO_DASH_XML" and it.get("live") and all("[LIVE]" in q for q in it["qualities"]["video"]),
              f"{label}: MPD type=dynamic listed as live ([LIVE])", f"{it['type']} {it['qualities']}")
        dlive_state[variant] = time.time()
        files = run_download(it, f"{label}: recorded until the MPD became static")
        if files:
            verify_media(files[0], label, 180, True, DLIVE_SEGMENTS - 0.6, DLIVE_SEGMENTS + 0.6)
            verify_continuous(files[0], label, DLIVE_SEGMENTS * 25)

    it = open_item("dashlive_stop", "dashlive/stop.mpd")
    if it:
        dlive_state["stop"] = time.time()
        files = run_download(it, "dashlive stop (user stop of a live MPD)", state="STOPPED",
                             during=lambda: (time.sleep(4.5), api("stop", it["id"])))
        check(len(files) == 1, "dashlive stop: the recorded part is saved", str(files))
        if files:
            verify_media(files[0], "dashlive stop", 180, True, 3.5, DLIVE_STOP_SEGMENTS + 0.6)
        check(scratch_empty() == [], "dashlive stop: scratch removed")

    logs6 = api("logs", 5000)
    errors = [l for l in logs6 if " - ERROR - " in l]
    check(not errors, "dash subtitles/live: no ERROR lines in the trace log", "\n    " + "\n    ".join(e[:300] for e in errors[:8]))
    check(media_log["denied"] == denied2, "dash subtitles/live: no request refused by the media origin", str(media_log["denied_urls"][-3:]))

    streams3_sections()
    live_subs_sections()
    radio_sections()
    output_sections()
    separate_sections()
    new_sections()
    sites_sections()
    listing_sections()
    rules_sections()
    actions_sections()
    preview_sections()
    mobile_sections()
    ctx.close()

if not args.keep:
    shutil.rmtree(profile, ignore_errors=True)
    shutil.rmtree(dl_dir, ignore_errors=True)
else:
    print("kept:", profile, dl_dir)
print("\n" + ("ALL PASSED" if not FAILURES else f"{len(FAILURES)} FAILED:\n  - " + "\n  - ".join(FAILURES)))
sys.exit(1 if FAILURES else 0)
