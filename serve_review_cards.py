#!/usr/bin/env python3
"""Serve an audio-first card review from an items JSON file.

One item fills the screen at a time, with narration audio generated per card.
Blocks until the reviewer sends, writes their comments to --out as JSON, then
exits. Run it in the background and read the output file when it exits.

Input and output JSON schemas are identical to serve_review.py:

Items JSON schema:
{
  "title": "Sheet title",
  "intro": "<p>Optional intro HTML</p>",
  "items": [
    {"id": "slug", "heading": "Item heading", "body": "<p>Item HTML</p>",
     "ask": "Optional explicit question for this item"}
  ]
}

Output JSON schema:
{"items": {"slug": {"verdict": "good|iterate|change|drop", "comment": "...",
                    "attachments": ["/abs/path.jpg"]}},  # unset sends as iterate; attachments only when present
 "general": "...", "general_attachments": ["/abs/path.jpg"], "submitted": true}

Images the reviewer attaches are stored in <out stem>.attachments/ beside the --out file.
"""
import argparse
import hashlib
import html
import json
import mimetypes
import os
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from string import Template

# --- TTS configuration -------------------------------------------------------
# Engine probe order on this Mac (2026-08): hyperframes/Kokoro not installed,
# no Premium/Enhanced `say` voices installed, edge-tts via uvx validated end to
# end. To swap engines: set TTS_ENGINE to "edge-tts" or "say". edge-tts is
# free but network-based (list voices: `uvx edge-tts --list-voices`); `say` is
# fully offline. Rate targets ~1.1x of engine default for focused listening.
TTS_ENGINE = os.environ.get("REVIEW_SHEET_TTS", "edge-tts")   # edge-tts, say, or browser (no recorded audio)
EDGE_VOICE = "en-GB-SoniaNeural"   # natural British female; try en-US-AriaNeural
EDGE_RATE = "+10%"                 # ~1.1x
SAY_VOICE = "Samantha"             # best stock voice when nothing Enhanced is installed
SAY_RATE = "195"                   # words/min, ~1.1x of the ~175 default
EDGE_TIMEOUT = 90                  # seconds per card before falling back to say

CACHE_DIR = Path(tempfile.gettempdir()) / "review-sheet-audio"
BOOT_ID = secrets.token_hex(6)     # one per server run; keys the page's saved state
TOKEN = secrets.token_urlsafe(18)  # every request from the page must carry it; kept across rounds of one sheet
MAX_FILES = 300                    # attachments per sheet
MAX_TOTAL = 1024 * 1024 * 1024     # bytes of attachments per sheet
MAX_UPLOAD = 50 * 1024 * 1024      # bytes per attached file
UPLOAD_TYPES = {                   # content type -> extension when the file name has none
    "image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/gif": ".gif",
    "image/heic": ".heic", "image/heif": ".heif", "application/pdf": ".pdf", "text/plain": ".txt",
}
mimetypes.add_type("image/heic", ".heic")
mimetypes.add_type("image/heif", ".heif")
mimetypes.add_type("image/webp", ".webp")
INLINE_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif", "image/heic", "image/heif"}


def attachment_name(card, original, ctype, existing):
    """A safe, readable, unique file name: <card>-<original name>.<ext>."""
    card = re.sub(r"[^A-Za-z0-9_-]+", "-", card).strip("-_")[:40] or "card"
    orig = Path(original or "")
    ext = re.sub(r"[^a-z0-9]", "", orig.suffix.lower())[:8]
    ext = "." + ext if ext else UPLOAD_TYPES.get(ctype, ".bin")
    if ext == ".jpeg":
        ext = ".jpg"
    stem = re.sub(r"[^A-Za-z0-9_-]+", "-", orig.stem).strip("-_")[:40] or "file"
    name = f"{card}-{stem}{ext}"
    n = 2
    while name in existing:
        name = f"{card}-{stem}-{n}{ext}"
        n += 1
    return name
TAILSCALE_BINS = ["tailscale", "/Applications/Tailscale.app/Contents/MacOS/Tailscale"]


def tailscale_address():
    """Return (ip, dns_name) for this machine on the tailnet, or None."""
    for exe in TAILSCALE_BINS:
        path = shutil.which(exe) or (exe if Path(exe).exists() else None)
        if not path:
            continue
        try:
            out = subprocess.run([path, "status", "--json"], capture_output=True, text=True, timeout=10)
            me = json.loads(out.stdout)["Self"]
            ips = [ip for ip in me.get("TailscaleIPs", []) if "." in ip]
            if ips:
                return ips[0], (me.get("DNSName") or "").rstrip(".") or ips[0]
        except Exception:
            continue
    return None


SESSION_KEY_LIFETIME = 24 * 3600   # seconds a sheet keeps the same link before it gets a fresh key


def session_dir():
    """A folder only this user can read, for the saved link of each sheet."""
    d = Path.home() / ".cache" / "review-sheet"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    if hasattr(os, "getuid"):
        st = d.stat()
        if st.st_uid != os.getuid() or st.st_mode & 0o077:
            os.chmod(d, 0o700)
    return d


def read_session(path):
    try:
        if hasattr(os, "getuid") and path.stat().st_uid != os.getuid():
            return {}
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def write_session(path, data):
    """Write the file privately and atomically, never following a planted link."""
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    try:
        fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass


def lan_address():
    """This computer's address on the local network (home Wi-Fi), or None."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))   # picks the outgoing interface; sends nothing
            ip = s.getsockname()[0]
    except OSError:
        return None
    return None if ip.startswith("127.") else ip


# QR codes, so a phone can open the sheet by pointing its camera at the computer screen.
def _gf_mul(x, y):
    z = 0
    for i in reversed(range(8)):
        z = (z << 1) ^ ((z >> 7) * 0x11D)
        z ^= ((y >> i) & 1) * x
    return z & 0xFF


def _rs_remainder(data, degree):
    div = [0] * (degree - 1) + [1]
    root = 1
    for _ in range(degree):
        for j in range(degree):
            div[j] = _gf_mul(div[j], root)
            if j + 1 < degree:
                div[j] ^= div[j + 1]
        root = _gf_mul(root, 0x02)
    res = [0] * degree
    for b in data:
        factor = b ^ res.pop(0)
        res.append(0)
        for i, coef in enumerate(div):
            res[i] ^= _gf_mul(coef, factor)
    return res


# Error correction level M, versions 1 to 10: (codewords per block, number of blocks)
_QR_M = {1: (10, 1), 2: (16, 1), 3: (26, 1), 4: (18, 2), 5: (24, 2),
         6: (16, 4), 7: (18, 4), 8: (22, 4), 9: (22, 5), 10: (26, 5)}


def _raw_codewords(ver):
    n = (16 * ver + 128) * ver + 64
    if ver >= 2:
        na = ver // 7 + 2
        n -= (25 * na - 10) * na - 55
        if ver >= 7:
            n -= 36
    return n // 8


def qr_matrix(text):
    """Encode text as a QR code (byte mode, level M). Returns a square list of rows of booleans."""
    data = text.encode("utf-8")
    for ver in range(1, 11):
        ecc_len, nblocks = _QR_M[ver]
        cap = _raw_codewords(ver) - ecc_len * nblocks
        cc_bits = 8 if ver < 10 else 16
        if 4 + cc_bits + 8 * len(data) <= cap * 8:
            break
    else:
        raise ValueError("text too long for a QR code")
    bits = [0, 1, 0, 0] + [(len(data) >> i) & 1 for i in reversed(range(cc_bits))]
    for b in data:
        bits += [(b >> i) & 1 for i in reversed(range(8))]
    bits += [0] * min(4, cap * 8 - len(bits))
    bits += [0] * (-len(bits) % 8)
    words = [int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8)]
    pad = 0xEC
    while len(words) < cap:
        words.append(pad)
        pad ^= 0xEC ^ 0x11
    raw = _raw_codewords(ver)
    nshort = nblocks - raw % nblocks
    short_len = raw // nblocks
    blocks, k = [], 0
    for i in range(nblocks):
        dlen = short_len - ecc_len + (0 if i < nshort else 1)
        dat = words[k:k + dlen]
        k += dlen
        ecc = _rs_remainder(dat, ecc_len)
        if i < nshort:
            dat = dat + [None]
        blocks.append(dat + ecc)
    stream = []
    for i in range(len(blocks[0])):
        for blk in blocks:
            if blk[i] is not None:
                stream.append(blk[i])

    size = ver * 4 + 17
    mod = [[False] * size for _ in range(size)]
    fn = [[False] * size for _ in range(size)]

    def put(x, y, dark):
        mod[y][x] = dark
        fn[y][x] = True

    for i in range(size):
        put(6, i, i % 2 == 0)
        put(i, 6, i % 2 == 0)
    for cx, cy in ((3, 3), (size - 4, 3), (3, size - 4)):
        for dy in range(-4, 5):
            for dx in range(-4, 5):
                x, y = cx + dx, cy + dy
                if 0 <= x < size and 0 <= y < size:
                    put(x, y, max(abs(dx), abs(dy)) not in (2, 4))
    if ver > 1:
        na = ver // 7 + 2
        step = (ver * 4 + na * 2 + 1) // (na * 2 - 2) * 2
        pos = sorted([size - 7 - i * step for i in range(na - 1)] + [6])
        for a in pos:
            for b in pos:
                if (a, b) in ((6, 6), (6, pos[-1]), (pos[-1], 6)):
                    continue
                for dy in range(-2, 3):
                    for dx in range(-2, 3):
                        put(a + dx, b + dy, max(abs(dx), abs(dy)) != 1)
    if ver >= 7:
        rem = ver
        for _ in range(12):
            rem = (rem << 1) ^ ((rem >> 11) * 0x1F25)
        vbits = ver << 12 | rem
        for i in range(18):
            bit = (vbits >> i) & 1 == 1
            a, b = size - 11 + i % 3, i // 3
            put(a, b, bit)
            put(b, a, bit)

    def draw_format(mask):
        d = (0 << 3) | mask  # level M has format bits 00
        rem = d
        for _ in range(10):
            rem = (rem << 1) ^ ((rem >> 9) * 0x537)
        f = (d << 10 | rem) ^ 0x5412
        g = lambda i: (f >> i) & 1 == 1
        for i in range(6):
            put(8, i, g(i))
        put(8, 7, g(6))
        put(8, 8, g(7))
        put(7, 8, g(8))
        for i in range(9, 15):
            put(14 - i, 8, g(i))
        for i in range(8):
            put(size - 1 - i, 8, g(i))
        for i in range(8, 15):
            put(8, size - 15 + i, g(i))
        put(8, size - 8, True)

    draw_format(0)  # reserve the format areas before placing data
    i, right = 0, size - 1
    while right >= 1:
        if right == 6:
            right = 5
        for vert in range(size):
            for j in range(2):
                x = right - j
                y = size - 1 - vert if ((right + 1) & 2) == 0 else vert
                if not fn[y][x] and i < len(stream) * 8:
                    mod[y][x] = (stream[i >> 3] >> (7 - (i & 7))) & 1 == 1
                    i += 1
        right -= 2

    masks = [
        lambda x, y: (x + y) % 2 == 0, lambda x, y: y % 2 == 0, lambda x, y: x % 3 == 0,
        lambda x, y: (x + y) % 3 == 0, lambda x, y: (x // 3 + y // 2) % 2 == 0,
        lambda x, y: x * y % 2 + x * y % 3 == 0, lambda x, y: (x * y % 2 + x * y % 3) % 2 == 0,
        lambda x, y: ((x + y) % 2 + x * y % 3) % 2 == 0,
    ]

    def apply(m):
        for y in range(size):
            for x in range(size):
                if not fn[y][x] and masks[m](x, y):
                    mod[y][x] = not mod[y][x]

    def penalty():
        p = 0
        for grid in (mod, [list(c) for c in zip(*mod)]):
            for row in grid:
                run, prev = 0, None
                for v in row + [None]:
                    if v == prev:
                        run += 1
                    else:
                        if run >= 5:
                            p += run - 2
                        run, prev = 1, v
        for y in range(size - 1):
            for x in range(size - 1):
                if mod[y][x] == mod[y][x + 1] == mod[y + 1][x] == mod[y + 1][x + 1]:
                    p += 3
        dark = sum(map(sum, mod))
        p += abs(dark * 20 - size * size * 10) // (size * size) * 10
        return p

    best = None
    for m in range(8):
        apply(m)
        draw_format(m)
        score = penalty()
        if best is None or score < best[0]:
            best = (score, m)
        apply(m)  # undo
    apply(best[1])
    draw_format(best[1])
    return mod


def qr_svg(text):
    """A QR code as a small standalone SVG, with the standard four-module quiet zone."""
    m = qr_matrix(text)
    n = len(m) + 8
    path = "".join(f"M{x + 4} {y + 4}h1v1h-1z" for y, row in enumerate(m) for x, v in enumerate(row) if v)
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {n} {n}" shape-rendering="crispEdges" '
            f'role="img" aria-label="QR code for this sheet"><rect width="{n}" height="{n}" fill="#fff"/>'
            f'<path d="{path}" fill="#000"/></svg>')


class _TextExtractor(HTMLParser):
    """Collect text content, skipping <style>/<script> blocks and any element
    carrying the no-audio class (evidence blocks: on screen, never narrated)."""
    SKIP = {"style", "script"}
    VOID = {"br", "img", "hr", "input", "meta", "link", "source", "wbr"}

    def __init__(self):
        super().__init__()
        self.parts = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if self._skip:
            if tag not in self.VOID:
                self._skip += 1
            return
        cls = dict(attrs).get("class") or ""
        if tag in self.SKIP or "no-audio" in cls.split():
            if tag not in self.VOID:
                self._skip += 1
            return
        if tag in {"p", "div", "br", "li", "h1", "h2", "h3", "tr"}:
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if self._skip and tag not in self.VOID:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def strip_html(markup):
    p = _TextExtractor()
    p.feed(markup)
    return re.sub(r"\s+", " ", "".join(p.parts)).strip()


def narration_for(item):
    parts = [item["heading"].strip().rstrip(".") + "."]
    body = strip_html(item.get("body", ""))
    if body:
        parts.append(body)
    ask = item.get("ask", "").strip()
    if ask:
        parts.append("The question: " + ask)
    return " ".join(parts)


BLOCK_RE = re.compile(r"<style\b.*?</style>|<p\b.*?</p>|<div\b.*?</div>|<h\d\b.*?</h\d>", re.S)


def _chunks(markup):
    """Split body HTML into top-level blocks. Assumes the authoring convention:
    flat top-level <p>/<div> blocks containing only inline elements."""
    out, pos = [], 0
    for m in BLOCK_RE.finditer(markup):
        if m.start() > pos:
            out.append(markup[pos:m.start()])
        out.append(m.group(0))
        pos = m.end()
    if pos < len(markup):
        out.append(markup[pos:])
    return out


def mark_body(new, old):
    """Wrap blocks that differ from the previous version in a highlight div."""
    if old == new:
        return new
    chunks = _chunks(new)
    if "".join(chunks) != new:
        return new  # chunking failed; serve unmarked rather than corrupt
    old_chunks = set(_chunks(old)) if old else set()
    parts = []
    for ch in chunks:
        if ch in old_chunks or not ch.strip() or ch.lstrip().startswith("<style"):
            parts.append(ch)
        else:
            parts.append('<div class="chg">' + ch + "</div>")
    return "".join(parts)


def mark_spec(spec, prev):
    """Return a copy of spec with edits since prev highlighted."""
    marked = json.loads(json.dumps(spec))
    if not prev:
        return marked
    prev_items = {i["id"]: i for i in prev.get("items", [])}
    if prev.get("intro") and spec.get("intro"):
        marked["intro"] = mark_body(spec["intro"], prev["intro"])
    for mi in marked["items"]:
        pi = prev_items.get(mi["id"])
        mi["body"] = mark_body(mi["body"], pi["body"] if pi else None)
        mi["_heading_changed"] = pi is None or pi.get("heading") != mi["heading"]
        mi["_ask_changed"] = pi is not None and pi.get("ask", "") != mi.get("ask", "")
    return marked


def cache_key(text):
    raw = "|".join([TTS_ENGINE, EDGE_VOICE, EDGE_RATE, SAY_VOICE, SAY_RATE, text])
    return hashlib.sha256(raw.encode()).hexdigest()[:24]


def _run_edge_tts(text, out_mp3):
    uvx = shutil.which("uvx")
    if not uvx:
        raise RuntimeError("uvx not on PATH")
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as tf:
        tf.write(text)
        txt_path = tf.name
    tmp = out_mp3.with_suffix(".part.mp3")
    try:
        subprocess.run(
            [uvx, "edge-tts", "--voice", EDGE_VOICE, "--rate=" + EDGE_RATE,
             "--file", txt_path, "--write-media", str(tmp)],
            check=True, capture_output=True, timeout=EDGE_TIMEOUT,
        )
        if not tmp.exists() or tmp.stat().st_size < 1000:
            raise RuntimeError("edge-tts produced no audio")
        tmp.rename(out_mp3)
    finally:
        Path(txt_path).unlink(missing_ok=True)
        tmp.unlink(missing_ok=True)


def _run_say(text, out_m4a):
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as tf:
        tf.write(text)
        txt_path = tf.name
    aiff = out_m4a.with_suffix(".part.aiff")
    tmp = out_m4a.with_suffix(".part.m4a")
    try:
        subprocess.run(
            ["say", "-v", SAY_VOICE, "-r", SAY_RATE, "-f", txt_path,
             "-o", str(aiff)],
            check=True, capture_output=True, timeout=120,
        )
        subprocess.run(
            ["afconvert", "-f", "m4af", "-d", "aac", str(aiff), str(tmp)],
            check=True, capture_output=True, timeout=60,
        )
        if not tmp.exists() or tmp.stat().st_size < 1000:
            raise RuntimeError("say produced no audio")
        tmp.rename(out_m4a)
    finally:
        Path(txt_path).unlink(missing_ok=True)
        aiff.unlink(missing_ok=True)
        tmp.unlink(missing_ok=True)


def generate_audio(text):
    """Return the path of a playable audio file for this narration text."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    key = cache_key(text)
    for suffix in (".mp3", ".m4a"):
        cached = CACHE_DIR / (key + suffix)
        if cached.exists() and cached.stat().st_size > 0:
            return cached
    if TTS_ENGINE == "browser":
        raise RuntimeError("recorded narration turned off; the page uses the browser voice")
    if TTS_ENGINE == "edge-tts":
        target = CACHE_DIR / (key + ".mp3")
        try:
            _run_edge_tts(text, target)
            return target
        except Exception:
            pass  # network down or uvx missing; fall through to say
    if not (shutil.which("say") and shutil.which("afconvert")):
        raise RuntimeError("no narration engine here; the page falls back to the browser voice")
    target = CACHE_DIR / (key + ".m4a")
    _run_say(text, target)
    return target


PAGE_TEMPLATE = Template("""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover, interactive-widget=resizes-content">
<meta name="theme-color" content="#faf9f7">
<meta name="color-scheme" content="light">
<title>$title</title>
<script>
/* Touch devices (no hover, coarse pointer) get large buttons and swipe instead of keyboard hints. Set before first paint. */
/* ?touch=1 forces touch mode, for testing in a desktop browser at phone width. */
try {
  if (matchMedia('(hover: none) and (pointer: coarse)').matches || /[?&]touch=1/.test(location.search))
    document.documentElement.classList.add('touch');
} catch (err) {}
/* Keyboard shortcuts stay out of sight until asked for (the Keys button or ?). Remembered per browser. */
try { if (localStorage.getItem('rs-keys') === '1') document.documentElement.classList.add('keys-on'); } catch (err) {}
</script>
<style>
:root {
  --bg: #faf9f7; --fg: #1a1a1a; --muted: #6b6b6b; --card: #ffffff;
  --border: #e2e0dc; --accent: #2d5be3; --good: #1e7a46; --drop: #b3382c;
  --iter: #0E7C86; --focus: #1a1a1a;
  --fw-normal: 400; --fw-medium: 500; --fw-semibold: 600;
  --z-popover: 30; --z-backdrop: 39; --z-sheet: 40; --z-toast: 60;
  --ease-out: cubic-bezier(.2,.8,.2,1);
}
/* Forced light mode: review sheets are high-focus execution surfaces. Dark is reserved for long-duration background reading modes. Do not re-add a dark override. */
* { box-sizing: border-box; }
html, body { height: 100%; }
body {
  margin: 0; background: var(--bg); color: var(--fg);
  font: 16px/1.6 -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  display: flex; flex-direction: column;
  -webkit-font-smoothing: antialiased; -moz-osx-font-smoothing: grayscale;
}
h2 { text-wrap: balance; }
button, .verdicts label, .attach .addphoto {
  transition-property: color, background-color, border-color, transform, opacity;
  transition-duration: 150ms; transition-timing-function: ease-out;
}
button:active:not(:disabled), .verdicts label:active, .attach .addphoto:active { transform: scale(0.96); }
:focus-visible { outline: 2px solid var(--focus); outline-offset: 2px; }
.verdicts label:has(input:focus-visible) { outline: 2px solid var(--focus); outline-offset: 2px; }
header {
  display: flex; align-items: baseline; gap: 14px;
  padding: 14px 22px 10px; max-width: 860px; margin: 0 auto; width: 100%;
}
header .sheet-title {
  font-size: 14px; color: var(--muted); flex: 1;
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
}
header .progress { font-size: 14px; color: var(--muted); white-space: nowrap; font-variant-numeric: tabular-nums; }
#pbar { max-width: 816px; width: calc(100% - 44px); margin: 0 auto 12px; height: 3px; border-radius: 2px; background: var(--border); overflow: hidden; flex-shrink: 0; }
#pbar b { display: block; height: 100%; width: 0; background: var(--accent); border-radius: 2px; transition: width .3s var(--ease-out); }
@media (max-width: 640px) { #pbar { width: calc(100% - 20px); margin-bottom: 8px; } }
@keyframes cardIn { from { opacity: 0; transform: translateX(var(--from, 0)); } to { opacity: 1; transform: none; } }
.card.enter { animation: cardIn .2s var(--ease-out); }
.card.enter.from-r { --from: 14px; }
.card.enter.from-l { --from: -14px; }
@media (prefers-reduced-motion: reduce) {
  .card.enter, .done { animation: none; }
  #pbar b { transition: none; }
}
header .nav button {
  background: none; border: 1px solid var(--border); color: var(--muted);
  border-radius: 8px; padding: 3px 12px; font: inherit; font-size: 14px;
  cursor: pointer;
}
header .nav button:hover { color: var(--fg); }
.hubback[hidden] { display: none; }
.hubback { color: var(--muted); text-decoration: none; font-size: 14px; white-space: nowrap; min-height: 44px; display: inline-flex; align-items: center; padding-right: 6px; }
main {
  flex: 1; min-height: 0; width: 100%; max-width: 860px;
  margin: 0 auto; padding: 0 22px; display: flex;
}
.card { display: none; flex: 1; min-height: 0; flex-direction: column; }
.card.active { display: flex; }
.card-frame {
  flex: 1; min-height: 0; display: flex; flex-direction: column;
  background: var(--card); border: 1px solid var(--border);
  border-radius: 12px; padding: 26px 30px 18px; margin-bottom: 12px;
}
.card-scroll { flex: 1; min-height: 0; overflow-y: auto; padding-right: 6px; }
.card h2 { font-size: 22px; line-height: 1.3; margin: 0 0 12px; }
.card .body { margin-bottom: 14px; }
.card .ask { color: var(--accent); font-size: 15px; margin-bottom: 8px; }
.card-tools { padding-top: 14px; border-top: 1px solid var(--border); }
.audiorow {
  display: flex; align-items: center; gap: 10px; margin-bottom: 12px;
  min-height: 34px;
}
.audiorow button {
  background: none; border: 1px solid var(--border); color: var(--fg);
  border-radius: 8px; padding: 4px 12px; font: inherit; font-size: 14px;
  cursor: pointer; display: inline-flex; align-items: center; justify-content: center; gap: 6px;
  min-height: 34px;
}
.audiorow button:hover { border-color: #cfccc6; background: #f4f3f0; }
.audiorow svg { width: 16px; height: 16px; flex-shrink: 0; fill: currentColor; }
.audiorow button.play { min-width: 92px; padding-left: 12px; padding-right: 14px; }
.audiorow button.play .i-pause, .audiorow button.play.playing .i-play { display: none; }
.audiorow button.play.playing .i-pause { display: block; }
.audiorow button.play .i-play { margin-left: 2px; }   /* optical centring of the triangle */
.audiorow .ratebox { display: inline-flex; align-items: center; border: 1px solid var(--border); border-radius: 8px; }
.audiorow .ratebox button { border: 0; min-width: 34px; padding: 4px 8px; }
.audiorow .scrub { flex: 1; min-width: 120px; display: flex; align-items: center; gap: 10px; }
.audiorow .track {
  flex: 1; min-width: 60px; height: 34px; display: flex; align-items: center; cursor: pointer;
  touch-action: none;
}
.card.audio-pending .audiorow .scrub, .card.audio-failed .audiorow .scrub { display: none; }
.audiorow .track i { display: block; height: 4px; width: 100%; border-radius: 2px; background: var(--border); overflow: hidden; }
.audiorow .track b { display: block; height: 100%; width: 0; background: var(--fg); border-radius: 2px; }
.audiorow .time, .audiorow .rate { font-size: 13px; color: var(--muted); font-variant-numeric: tabular-nums; }
.audiorow .rate { min-width: 38px; text-align: center; }
.audiorow .gen { font-size: 13px; color: var(--muted); animation: pulse 1.6s ease-in-out infinite; }
.audiorow .failed { font-size: 13px; color: var(--drop); }
@keyframes pulse { 0%, 100% { opacity: 0.45; } 50% { opacity: 1; } }
.card.audio-pending .audiorow button,
.card.audio-pending .audiorow .time,
.card.audio-pending .audiorow .ratebox,
.card.audio-pending .audiorow .track,
.card.audio-failed .audiorow button,
.card.audio-failed .audiorow .ratebox,
.card.audio-failed .audiorow .track,
.card.audio-failed .audiorow .time { display: none; }
/* No recorded narration: the browser's own voice reads the card instead. */
.speech .card.audio-failed .audiorow button.play,
.speech .card.audio-failed .audiorow button.autoplay,
.speech .card.audio-failed .audiorow .ratebox { display: inline-flex; }
.speech .card.audio-failed .audiorow .ratebox button { display: inline-flex; }
.speech .card.audio-failed .audiorow .failed { display: none; }
.card.audio-ready .audiorow .gen, .card.audio-ready .audiorow .failed { display: none; }
.card.audio-pending .audiorow .failed { display: none; }
.card.audio-failed .audiorow .gen { display: none; }
.verdicts { display: flex; gap: 8px; margin-bottom: 12px; flex-wrap: wrap; align-items: center; }
.verdicts .vhint { flex-basis: 100%; contain: inline-size; font-size: 13.5px; color: var(--muted); min-height: 1.4em; margin-top: 2px; }
.verdicts label {
  border: 1px solid var(--border); border-radius: 999px; padding: 5px 14px;
  cursor: pointer; font-size: 14px; color: var(--muted); user-select: none;
  font-weight: var(--fw-medium); position: relative;
}
.verdicts label:hover { color: var(--fg); border-color: #cfccc6; }
.verdicts input { position: absolute; opacity: 0; width: 1px; height: 1px; pointer-events: none; }
.verdicts label:has(input:checked) { border-color: var(--accent); color: #fff; background: var(--accent); }
.verdicts label.v-good:has(input:checked) { border-color: var(--good); color: #fff; background: var(--good); }
.verdicts label.v-iter:has(input:checked) { border-color: var(--iter); color: var(--iter); background: #e7f3f3; }
.verdicts label.v-drop:has(input:checked) { border-color: var(--drop); color: #fff; background: var(--drop); }
textarea:disabled { opacity: 0.45; cursor: not-allowed; }
textarea {
  width: 100%; min-height: 128px; max-height: 50vh; border: 1px solid var(--border);
  border-radius: 8px; padding: 10px 12px; background: var(--bg);
  color: var(--fg); font: inherit; font-size: 15px; resize: vertical;
}
textarea:focus { outline: 2px solid var(--focus); outline-offset: 0; border-color: transparent; background: #fff; }
textarea::placeholder { color: #9a9894; }
.lookup { text-decoration: underline dotted; text-underline-offset: 3px; cursor: pointer; }
.card .evidence {
  font-size: 14px; line-height: 1.55; color: #4a4a4a; background: var(--bg);
  border: 1px solid var(--border); border-radius: 8px; padding: 10px 14px; margin: 12px 0;
}
.chg { background: #FFF3C4; box-shadow: -3px 0 0 0 #E0A82E; border-radius: 4px; padding: 3px 8px; margin: 3px -8px; }
h2.chg, .ask.chg { background: #FFF3C4; border-radius: 4px; padding: 2px 8px; margin-left: -8px; box-shadow: -3px 0 0 0 #E0A82E; }
.lockbar {
  display: none; background: #FDECEC; color: #8C2B22; border: 1px solid #E7B3AD;
  border-radius: 8px; padding: 8px 12px; font-size: 13.5px; margin-bottom: 12px;
  gap: 10px; align-items: center; justify-content: space-between;
}
.card.locked .lockbar { display: flex; }
.card.locked .card-tools { opacity: 0.45; pointer-events: none; }
.lockbar button {
  background: none; border: 1px solid #E7B3AD; border-radius: 6px; padding: 2px 10px;
  font: inherit; font-size: 12.5px; color: #8C2B22; cursor: pointer; flex-shrink: 0;
}
#editpanel {
  position: fixed; top: 0; right: -380px; width: 350px; height: 100%;
  background: var(--card); border-left: 1px solid var(--border);
  box-shadow: -8px 0 30px rgba(32,36,42,.10); padding: 20px 18px; z-index: var(--z-sheet);
  transition: right .18s ease; display: flex; flex-direction: column; gap: 10px;
}
@media (prefers-reduced-motion: reduce) { #editpanel { transition: none; } }
#editpanel.open { right: 0; }
#editpanel h3 { margin: 0; font-size: 15px; }
#editpanel .target { font-size: 12.5px; color: var(--muted); }
#editpanel textarea { min-height: 110px; }
#editpanel .row { display: flex; gap: 8px; justify-content: flex-end; }
#editpanel .row button {
  border: 1px solid var(--border); background: none; border-radius: 8px;
  padding: 6px 14px; font: inherit; font-size: 14px; cursor: pointer;
}
#editpanel .row button.primary { background: var(--accent); color: #fff; border-color: var(--accent); }
#editpanel .hint { font-size: 12px; color: var(--muted); line-height: 1.5; }
#lookuppop {
  position: fixed; z-index: var(--z-popover); max-width: 340px; background: var(--card);
  border: 1px solid var(--border); border-radius: 10px; padding: 12px 14px;
  font-size: 13px; line-height: 1.55; color: var(--fg);
  box-shadow: 0 8px 30px rgba(32,36,42,.14); display: none;
}
.summary-note { color: var(--muted); font-size: 15px; margin-bottom: 14px; }
.sendrow { margin-top: 16px; display: flex; justify-content: center; }
.sendrow button {
  background: var(--accent); color: #fff; border: 0; border-radius: 8px;
  padding: 12px 40px; font: inherit; font-size: 16px; cursor: pointer;
}
.sendrow button:disabled { opacity: 0.6; cursor: default; }
footer {
  border-top: 1px solid var(--border); background: var(--card);
  padding: 8px 22px; font-size: 12.5px; color: var(--muted);
  display: flex; flex-wrap: wrap; gap: 6px 16px; justify-content: center;
}
footer .k {
  display: inline-block; border: 1px solid var(--border); border-radius: 5px;
  padding: 0 6px; font-family: ui-monospace, Menlo, monospace; font-size: 11.5px;
  margin-right: 4px; min-width: 16px; text-align: center;
}
footer .k-note { color: #0E7C86; margin-left: 6px; }
footer#legend { display: none; }
/* Title card: a cover in the project's own colour, so the thread is recognisable at a glance.
   The reminder of where things stand stays folded away until asked for. */
.card[data-kind="intro"] .card-frame { background: var(--project); border-color: var(--project); color: #fff; padding: 0; overflow: hidden; }
.cover { flex: 1; min-height: 0; overflow-y: auto; display: flex; flex-direction: column; padding: clamp(28px, 6vh, 64px) clamp(24px, 6vw, 72px); }
.cover .eyebrow { font-size: 15px; opacity: .8; letter-spacing: .02em; }
.cover .eyebrow:empty { display: none; }
.cover .eyebrow b { font-weight: var(--fw-semibold); opacity: 1; }
.card .cover h2 { font-size: clamp(32px, 5.4vw, 60px); line-height: 1.08; letter-spacing: -.02em; text-wrap: balance; margin: auto 0 18px; max-width: 16em; }
.cover .count { font-size: 16px; opacity: .8; font-variant-numeric: tabular-nums; }
.cover .bottom { display: flex; align-items: flex-end; justify-content: space-between; gap: 16px; flex-wrap: wrap; margin-top: auto; padding-top: 28px; }
.cover details { max-width: 40em; }
.cover summary { cursor: pointer; list-style: none; font-size: 15px; opacity: .85; display: inline-flex; align-items: center; gap: 8px; min-height: 44px; }
.cover summary::-webkit-details-marker { display: none; }
.cover summary::before { content: ""; width: 22px; height: 22px; border-radius: 50%; border: 1px solid rgba(255,255,255,.55);
  background: linear-gradient(#fff, #fff) center / 10px 1.5px no-repeat, linear-gradient(#fff, #fff) center / 1.5px 10px no-repeat; }
.cover details[open] summary::before { background: linear-gradient(#fff, #fff) center / 10px 1.5px no-repeat; }
/* Changed text on the coloured cover: a light veil instead of the yellow used on white cards. */
.cover .chg, .cover h2.chg { background: rgba(255,255,255,.14); box-shadow: -3px 0 0 0 rgba(255,255,255,.75); color: inherit; }
.cover .recap * { color: inherit; border-color: rgba(255,255,255,.45); }
.cover .recap { font-size: 16px; line-height: 1.55; opacity: .92; padding: 4px 0 8px; }
.cover .recap a { color: #fff; }
.cover .start { background: #fff; color: var(--project); border: 0; border-radius: 10px; font: inherit; font-size: 17px; font-weight: var(--fw-semibold); min-height: 48px; padding: 0 30px; cursor: pointer; transition-property: transform; transition-duration: .15s; }
.touch .cover .start { display: none; }
.cover .start:focus-visible { outline: 2px solid #fff; outline-offset: 3px; }
#pbar b { background: var(--project, var(--accent)); }
/* Auto-play switch in the audio row. */
.audiorow .autoplay { font-size: 13px; color: var(--muted); }
.audiorow .autoplay[aria-pressed="true"] { color: var(--fg); }
.audiorow .autoplay i { display: inline-block; width: 22px; height: 13px; border-radius: 7px; background: #cfccc6; position: relative; vertical-align: -2px; margin-right: 6px; transition: background-color .15s; }
.audiorow .autoplay i::after { content: ""; position: absolute; top: 2px; left: 2px; width: 9px; height: 9px; border-radius: 50%; background: #fff; transition: transform .15s var(--ease-out); }
.audiorow .autoplay[aria-pressed="true"] i { background: var(--iter); }
.audiorow .autoplay[aria-pressed="true"] i::after { transform: translateX(9px); }
/* Waiting for the next round, and the finished state. */
.done .spinner { width: 18px; height: 18px; border-radius: 50%; border: 2px solid #d5e9ea; border-top-color: var(--iter); animation: spin .9s linear infinite; }
@keyframes spin { to { transform: rotate(360deg); } }
@media (prefers-reduced-motion: reduce) { .done .spinner { animation: pulse 1.6s ease-in-out infinite; } }
.done .tick.rest { background: var(--fg); }
.done .showsent { margin-top: 18px; background: var(--card); border: 1px solid var(--border); border-radius: 8px; min-height: 40px; padding: 0 16px; font: inherit; font-size: 15px; color: var(--fg); cursor: pointer; }
.sentlist { text-align: left; max-width: 34em; margin: 16px auto 0; display: grid; gap: 8px; }
.sentlist[hidden] { display: none; }
.sentnote { max-width: 34em; margin: 22px auto 0; text-align: left; display: grid; gap: 8px; }
.sentnote label { font-size: 15px; color: var(--fg); }
.sentnote textarea { min-height: 96px; }
.sentnote .row { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.sentnote .status { font-size: 14px; color: var(--muted); }
.sentnote button { background: var(--accent); color: #fff; border: 0; border-radius: 8px; min-height: 44px; padding: 0 18px; font: inherit; font-size: 15px; cursor: pointer; }
.sentrow { background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 10px 14px; display: grid; gap: 2px; }
.sentrow span { color: var(--muted); font-size: 14px; }
.sentrow p { margin: 4px 0 0; }
html.keys-on footer#legend { display: flex; }
#keysbtn[aria-pressed="true"] { color: var(--fg); background: var(--bg); }
.touch #keysbtn { display: none; }
.done { text-align: center; padding: 72px 20px; flex: 1; animation: cardIn .24s var(--ease-out); }
.done h2 { font-size: 24px; margin: 18px 0 6px; }
.done .tally { margin: 0 0 4px; }
.done .next { color: var(--muted); margin: 0 auto; max-width: 30em; }
.done pre.resume { margin: 12px auto; max-width: 34em; padding: 10px 12px; background: var(--card, #fff); border-radius: 8px; font-size: 13px; white-space: pre-wrap; word-break: break-all; user-select: all; text-align: left; }
.done ul.todo { list-style: none; margin: 16px auto 0; padding: 0; max-width: 30em; text-align: left; }
.done ul.todo li { padding: 4px 0; color: var(--muted); }
.done ul.todo li.in_progress { color: inherit; }
.done ul.todo li.completed { text-decoration: line-through; }
.done .waiting { display: inline-flex; align-items: center; gap: 10px; margin: 22px 0 8px; color: var(--fg); }
.done .waiting i { width: 8px; height: 8px; border-radius: 50%; background: var(--iter); animation: pulse 1.4s ease-in-out infinite; }
@keyframes pulse { 0%, 100% { opacity: .25; } 50% { opacity: 1; } }
@media (prefers-reduced-motion: reduce) { .done .waiting i { animation: none; } }

#phonedlg { border: 1px solid var(--border); border-radius: 14px; padding: 22px 24px 18px; max-width: 340px; width: calc(100% - 32px); background: var(--card); color: var(--fg); box-shadow: 0 20px 50px rgba(32,36,42,.18); text-align: center; }
#phonedlg::backdrop { background: rgba(26,26,26,.28); }
#phonedlg h3 { margin: 0 0 4px; font-size: 18px; font-weight: var(--fw-semibold); }
#phonedlg p { margin: 0; color: var(--muted); font-size: 14px; line-height: 1.5; }
#phonedlg .qr { width: 220px; height: 220px; margin: 16px auto 14px; }
#phonedlg .qr svg { width: 100%; height: 100%; display: block; }
#phonedlg .link { font-size: 12px; color: var(--muted); word-break: break-all; margin: 10px 0 14px; user-select: all; }
#phonedlg button { font: inherit; font-size: 15px; min-height: 40px; padding: 0 22px; border-radius: 8px; border: 1px solid var(--border); background: var(--card); color: var(--fg); cursor: pointer; transition-property: background-color, transform; transition-duration: .15s; }
#phonedlg button:hover { background: var(--bg); }
#phonedlg button:active { transform: scale(.96); }
#phonebtn svg { width: 14px; height: 14px; vertical-align: -2px; fill: none; stroke: currentColor; stroke-width: 1.8; }
.done .tick { width: 56px; height: 56px; margin: 0 auto; border-radius: 50%; background: var(--good); display: flex; align-items: center; justify-content: center; }
.done .tick svg { width: 28px; height: 28px; fill: none; stroke: #fff; stroke-width: 2.4; stroke-linecap: round; stroke-linejoin: round; }
.fallback {
  border: 1px solid var(--drop); border-radius: 10px; padding: 18px 20px;
  margin-top: 20px; background: var(--card); overflow-y: auto;
}
.fallback pre {
  overflow-x: auto; background: var(--bg); border-radius: 8px;
  padding: 12px; font-size: 13px;
}

/* Attachments: photos and screenshots the reviewer adds to a card, the summary or an edit request. */
.attach { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-top: 10px; }
.attach .thumbs { display: contents; }
.attach .addphoto {
  position: relative; display: inline-flex; align-items: center; gap: 6px;
  border: 1px dashed #c9c6c0; border-radius: 8px; padding: 6px 12px;
  font-size: 14px; color: var(--muted); cursor: pointer; user-select: none;
}
.attach .addphoto:hover { color: var(--fg); border-color: var(--muted); }
.attach .addphoto svg { width: 15px; height: 15px; fill: currentColor; flex-shrink: 0; }
.attach .attachhint { font-size: 12.5px; color: #9a9894; }
.touch .attach .attachhint { display: none; }
.thumb a { display: block; width: 100%; height: 100%; border-radius: 7px; overflow: hidden; color: inherit; text-decoration: none; }
.thumb.file { width: auto; min-width: 112px; max-width: 180px; }
.thumb.file a, .thumb.file.uploading { display: flex; flex-direction: column; justify-content: center; gap: 2px; padding: 6px 10px; }
.thumb .ext {
  align-self: flex-start; font-size: 10.5px; font-weight: var(--fw-semibold); letter-spacing: .04em;
  text-transform: uppercase; color: var(--muted); border: 1px solid var(--border); border-radius: 4px; padding: 0 4px;
}
.thumb .fname {
  font-size: 12.5px; line-height: 1.3; color: var(--fg); overflow: hidden; display: -webkit-box;
  -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow-wrap: anywhere;
}
.dropping .card-frame, #editpanel.dropping { outline: 2px dashed var(--accent); outline-offset: -6px; }
#toast {
  position: fixed; left: 50%; transform: translateX(-50%); z-index: var(--z-toast);
  bottom: calc(90px + env(safe-area-inset-bottom)); max-width: calc(100vw - 32px);
  background: #2a2a2a; color: #fff; padding: 10px 16px; border-radius: 10px; font-size: 14px;
  text-align: center; display: none; box-shadow: 0 8px 30px rgba(32,36,42,.2);
}
.attach .addphoto input {
  position: absolute; width: 1px; height: 1px; opacity: 0; overflow: hidden; pointer-events: none;
}
.attach.off { opacity: 0.45; pointer-events: none; }
.thumb {
  position: relative; width: 64px; height: 64px; border-radius: 8px;
  border: 1px solid var(--border); background: var(--bg); flex-shrink: 0;
}
.thumb img { width: 100%; height: 100%; object-fit: cover; border-radius: 7px; display: block; }
.thumb.uploading img { opacity: 0.4; }
.thumb.uploading::after {
  content: "Uploading"; position: absolute; inset: 0; display: flex; align-items: center;
  justify-content: center; font-size: 11px; color: var(--fg);
}
.thumb.failed { border-color: var(--drop); }
.thumb .rm {
  position: absolute; top: -8px; right: -8px; width: 26px; height: 26px; border-radius: 50%;
  border: 2px solid var(--card); background: #3a3a3a; color: #fff; font-size: 15px; line-height: 1;
  padding: 0; cursor: pointer; display: flex; align-items: center; justify-content: center;
}
.thumb .rm::before { content: ""; position: absolute; inset: -9px; }
#editbackdrop {
  display: none; position: fixed; inset: 0; background: rgba(26,26,26,.28); z-index: var(--z-backdrop);
}
#touchbar { display: none; }
header .nav .lbl { display: none; }

/* Wide screens: the attach control sits beside the verdicts so the card keeps its reading space. */
@media (min-width: 641px) {
  .card[data-kind="item"] .card-tools { display: grid; grid-template-columns: auto 1fr; column-gap: 16px; align-items: start; }
  .card[data-kind="item"] .card-tools .audiorow { grid-column: 1 / -1; grid-row: 1; }
  .card[data-kind="item"] .card-tools .verdicts { grid-column: 1; grid-row: 2; }
  .card[data-kind="item"] .card-tools .attach { grid-column: 2; grid-row: 2; justify-content: flex-end; margin-top: 0; margin-bottom: 12px; }
  .card[data-kind="item"] .card-tools textarea { grid-column: 1 / -1; grid-row: 3; }
  .card[data-kind="item"] .card-tools .attach .attachhint { order: -1; }
  .card[data-kind="item"] .card-tools .attach .thumbs {
    display: flex; flex-wrap: wrap; gap: 10px; order: 2; flex-basis: 100%; justify-content: flex-end;
  }
  .card[data-kind="item"] .card-tools .attach .thumbs:not(:empty) { margin-top: 6px; }
}

/* Safe areas (notch, home indicator). env() is 0 on desktop, so these are no-ops there. */
header {
  padding-top: max(14px, env(safe-area-inset-top));
  padding-left: max(22px, env(safe-area-inset-left));
  padding-right: max(22px, env(safe-area-inset-right));
}
@supports (height: 100dvh) { html, body { height: 100dvh; } }
button, label, a, .lookup { -webkit-tap-highlight-color: transparent; touch-action: manipulation; }

/* Touch devices: big Back and Next buttons replace the keyboard legend. */
.touch footer#legend { display: none; }
.touch #touchbar {
  display: flex; gap: 10px; background: var(--card); border-top: 1px solid var(--border);
  padding: 10px max(16px, env(safe-area-inset-right)) max(10px, env(safe-area-inset-bottom)) max(16px, env(safe-area-inset-left));
}
.touch #touchbar button {
  flex: 1; min-height: 48px; border-radius: 10px; border: 1px solid var(--border);
  background: none; color: var(--fg); font: inherit; font-size: 16px; cursor: pointer;
}
.touch #touchbar button.primary { flex: 2; background: var(--accent); border-color: var(--accent); color: #fff; }
.touch #touchbar button:disabled { opacity: 0.35; }
.touch header .nav #prev, .touch header .nav #next { display: none; }
.touch header .nav .lbl { display: inline; }
.touch header .nav button { min-height: 44px; padding: 0 14px; font-size: 15px; color: var(--fg); }
.touch textarea { font-size: 16px; }
.touch .attach .addphoto { min-height: 44px; padding: 8px 14px; font-size: 15px; }
.touch .thumb { width: 72px; height: 72px; }
.touch .sendrow { display: none; }   /* the bottom bar carries Send on touch */
.touch .lockbar button { min-height: 44px; padding: 0 14px; font-size: 14px; }

/* Narrow screens (phones): the whole card scrolls as one column and every control is thumb-sized. */
@media (max-width: 640px) {
  header {
    align-items: center; gap: 10px;
    padding: max(8px, env(safe-area-inset-top)) max(16px, env(safe-area-inset-right)) 8px max(16px, env(safe-area-inset-left));
  }
  header .sheet-title { font-size: 13px; }
  header .progress { font-size: 13px; }
  header .nav button { min-height: 44px; min-width: 44px; }
  main { padding: 0 max(10px, env(safe-area-inset-right)) 0 max(10px, env(safe-area-inset-left)); }
  .card-frame {
    padding: 18px 16px 16px; border-radius: 10px; margin-bottom: 10px;
    overflow-y: auto; overscroll-behavior: contain; -webkit-overflow-scrolling: touch;
  }
  .card-scroll { flex: none; overflow: visible; padding-right: 0; }
  .card h2 { font-size: 20px; }
  .card .body div { grid-template-columns: 1fr !important; }
  .card .body img, .card .body video { max-width: 100%; height: auto; }
  .card .body table { display: block; overflow-x: auto; }
  .card .body pre { overflow-x: auto; }
  .audiorow { flex-wrap: wrap; gap: 6px; }
  .audiorow button { min-height: 44px; min-width: 44px; padding: 0 10px; font-size: 15px; }
  .audiorow .play { min-width: 88px; }
  .audiorow .back, .audiorow .fwd { padding: 0 8px; }
  .audiorow .ratebox { margin-left: auto; }
  .audiorow .ratebox button { min-width: 40px; }
  .audiorow .rate { min-width: 32px; }
  .audiorow .scrub { order: 10; flex-basis: 100%; }
  .audiorow .track { height: 32px; }
  .verdicts label {
    flex: 1; min-height: 44px; display: flex; align-items: center; justify-content: center;
    padding: 8px 10px; font-size: 15px; text-align: center;
  }
  textarea { font-size: 16px; }
  .sendrow button { width: 100%; min-height: 50px; }
  .lockbar { flex-wrap: wrap; }
  #lookuppop { max-width: calc(100vw - 24px); font-size: 14px; }
  #editpanel {
    top: auto; right: 0; left: 0; bottom: 0; width: auto; height: auto; max-height: 85vh;
    border-left: 0; border-top: 1px solid var(--border); border-radius: 16px 16px 0 0;
    box-shadow: 0 -8px 30px rgba(32,36,42,.14);
    padding: 18px max(16px, env(safe-area-inset-right)) max(16px, env(safe-area-inset-bottom)) max(16px, env(safe-area-inset-left));
    transform: translateY(110%); transition: transform .22s cubic-bezier(.2,.8,.2,1);
    overflow-y: auto;
  }
  #editpanel.open { transform: none; }
  #editpanel h3 { font-size: 17px; }
  #editpanel .target { font-size: 14px; }
  #editpanel .row button { flex: 1; min-height: 46px; font-size: 16px; }
  #editpanel .hint { font-size: 13px; }
  #editpanel.open ~ #editbackdrop, #editbackdrop.open { display: block; }
}
@media (max-width: 640px) {
  .audiorow .time { font-size: 12px; }
}
@media (prefers-reduced-motion: reduce) { #editpanel { transition: none; } }
</style>
</head>
<body>
<header>
  <a id="hubback" class="hubback" hidden>&#8249; Threads</a>
  <div class="sheet-title">$title</div>
  <div class="progress" id="progress"></div>
  <div class="nav">
    <button id="phonebtn" type="button" title="Open on your phone" hidden><svg viewBox="0 0 16 16" aria-hidden="true"><rect x="4" y="1.5" width="8" height="13" rx="1.8"/><path d="M7 12.2h2"/></svg> Phone</button>
    <button id="keysbtn" type="button" title="Keyboard shortcuts (?)" aria-controls="legend" aria-pressed="false">Keys</button>
    <button id="editbtn" title="Request an edit (e)">&#9998;<span class="lbl"> Edit</span></button>
    <button id="prev" title="Previous card">&#8249;</button>
    <button id="next" title="Next card">&#8250;</button>
  </div>
</header>
<div id="pbar" aria-hidden="true"><b></b></div>
<dialog id="phonedlg" aria-labelledby="phonedlg-h">
  <h3 id="phonedlg-h">Open on your phone</h3>
  <p>Point your phone's camera at the code.</p>
  <div class="qr"></div>
  <p>Answers are kept in each browser separately, so pick one place to answer.</p>
  <div class="link"></div>
  <button type="button" id="phoneclose">Done</button>
</dialog>
<main id="main">
$cards_html
</main>
<footer id="legend">
  <span class="lg-audio"><span class="k">space</span>play / pause</span>
  <span class="lg-audio"><span class="k">a</span>back 5s</span>
  <span class="lg-audio"><span class="k">s</span>ahead 5s</span>
  <span class="lg-audio"><span class="k">, .</span>slower / faster</span>
  <span><span class="k">&#8592;&#8594;</span><span class="k">j k</span>cards</span>
  <span class="lg-verdict"><span class="k">g</span>good <span class="k">c</span>change <span class="k">d</span>drop <span class="k-note">same key again = keep going</span></span>
  <span class="lg-notes"><span class="k">n</span>notes</span>
  <span><span class="k">e</span>request edit</span>
  <span class="lg-notes"><span class="k">esc</span>leave notes</span>
  <span><span class="k">enter</span><span id="enterlabel">next card</span></span>
  <span><span class="k">?</span>hide these</span>
</footer>
<nav id="touchbar">
  <button id="tprev" type="button">Back</button>
  <button id="tnext" type="button" class="primary">Next</button>
</nav>
<script>
'use strict';
var TOUCH = document.documentElement.classList.contains('touch');
var BOOT_ID = $boot_id_json;
/* Every request carries this run's secret, so other web pages open in the same browser cannot post answers or files. */
var TOKEN = $token_json;
var BASE = $base_json;   /* "" for a sheet on its own, "/t/<id>" inside the hub */
var HUB = $hub_json;
function withT(u) { return BASE + u + (u.indexOf('?') < 0 ? '?' : '&') + 't=' + encodeURIComponent(TOKEN) + '&b=' + BOOT_ID; }
var cards = Array.prototype.slice.call(document.querySelectorAll('.card'));
var ITEM_IDS = $item_ids_json;
var NARR = $narr_json;
var ATTACH_TEMPLATE = $attach_json;
var itemCount = ITEM_IDS.length;
var idx = 0;
var audioState = {};
var player = new Audio();
var gestured = false;
var rate = 1;
var pageVersion = null;
try { rate = Math.max(0.5, Math.min(2.5, parseFloat(localStorage.getItem('reviewSheetRate')) || 1)); } catch (err) {}

function cardId(i) { return cards[i].getAttribute('data-id'); }
function cardKind(i) { return cards[i].getAttribute('data-kind'); }
function active() { return cards[idx]; }

function updateProgress() {
  var kind = cardKind(idx);
  var label;
  if (kind === 'intro') label = 'Overview';
  else if (kind === 'summary') label = 'Summary';
  else {
    var n = 0;
    for (var i = 0; i <= idx; i++) if (cardKind(i) === 'item') n++;
    label = 'Card ' + n + ' of ' + itemCount;
  }
  document.getElementById('progress').textContent = label;
  var bar = document.querySelector('#pbar b');
  if (bar) bar.style.width = (cards.length > 1 ? 100 * idx / (cards.length - 1) : 0) + '%';
}

function fmt(t) {
  if (!isFinite(t)) return '0:00';
  var m = Math.floor(t / 60), s = Math.floor(t % 60);
  return m + ':' + (s < 10 ? '0' : '') + s;
}

function updateAudioUI() {
  cards.forEach(function (c, i) {
    var id = cardId(i);
    var st = audioState[id] || 'pending';
    c.classList.remove('audio-pending', 'audio-ready', 'audio-failed');
    c.classList.add('audio-' + st);
  });
  var row = active().querySelector('.audiorow');
  if (!row) return;
  var btn = row.querySelector('.play');
  var playing = (player.src && !player.paused) || speaking;
  if (btn) {
    btn.classList.toggle('playing', !!playing);
    btn.querySelector('.plabel').textContent = playing ? 'Pause' : 'Play';
  }
  var time = row.querySelector('.time');
  if (time) time.textContent = fmt(player.currentTime) + ' / ' + fmt(player.duration);
  var fill = row.querySelector('.track b');
  if (fill) fill.style.width = (isFinite(player.duration) && player.duration > 0
    ? Math.min(100, 100 * player.currentTime / player.duration) : 0) + '%';
}

/* Browser voice fallback, for cards whose recorded narration could not be made (no network, no Mac voice). */
var SPEECH = 'speechSynthesis' in window && typeof SpeechSynthesisUtterance !== 'undefined';
var speaking = false;
var currentUtterance = null;
if (SPEECH) document.documentElement.classList.add('speech');
function stopSpeech() {
  currentUtterance = null;
  if (SPEECH && (speaking || window.speechSynthesis.speaking)) window.speechSynthesis.cancel();
  speaking = false;
}
function speakCard() {
  var text = NARR[cardId(idx)];
  if (!SPEECH || !text) return;
  stopSpeech();
  var u = new SpeechSynthesisUtterance(text);
  u.rate = Math.max(0.5, Math.min(2, rate));
  currentUtterance = u;
  u.onend = u.onerror = function () {
    if (currentUtterance !== u) return;   /* an older, cancelled utterance finishing late */
    speaking = false; updateAudioUI();
  };
  speaking = true;
  window.speechSynthesis.speak(u);
  updateAudioUI();
}

var AUTOPLAY = true;
try { AUTOPLAY = localStorage.getItem('rs-autoplay') !== '0'; } catch (err) {}
function syncAutoplay() {
  Array.prototype.forEach.call(document.querySelectorAll('.audiorow .autoplay'), function (b) {
    b.setAttribute('aria-pressed', AUTOPLAY ? 'true' : 'false');
  });
}
function loadAudio(autoplay) {
  autoplay = autoplay && AUTOPLAY;
  player.pause();
  player.removeAttribute('src');
  stopSpeech();
  var id = cardId(idx);
  if (audioState[id] === 'ready') {
    player.src = withT('/audio/' + encodeURIComponent(id));
    if (autoplay && gestured) player.play().catch(function () {});
  } else if (audioState[id] === 'failed' && autoplay && gestured) {
    speakCard();
  }
  updateAudioUI();
}

function updateLegend() {
  var legend = document.getElementById('legend');
  if (!legend) return;
  var card = active();
  var vis = {
    'lg-audio': !!card.querySelector('.audiorow'),
    'lg-verdict': !!card.querySelector('.verdicts'),
    'lg-notes': !!card.querySelector('textarea')
  };
  Object.keys(vis).forEach(function (cls) {
    Array.prototype.forEach.call(legend.getElementsByClassName(cls), function (el) {
      el.style.display = vis[cls] ? '' : 'none';
    });
  });
  var enterLabel = document.getElementById('enterlabel');
  if (enterLabel) enterLabel.textContent = (cardKind(idx) === 'summary') ? 'send everything' : 'next card';
  var tprev = document.getElementById('tprev'), tnext = document.getElementById('tnext');
  if (tprev) tprev.disabled = idx === 0;
  if (tnext) tnext.textContent = (cardKind(idx) === 'summary') ? 'Send to Claude' : 'Next';
}

function show(i, autoplay) {
  if (i < 0 || i >= cards.length) return;
  if (editPanel.classList.contains('open') && i !== idx) closeEditPanel();
  var prev = idx;
  idx = i;
  cards.forEach(function (c, k) { c.classList.toggle('active', k === idx); });
  var card = active();
  card.classList.remove('enter', 'from-r', 'from-l');
  if (i !== prev) {
    void card.offsetWidth;   /* restart the entrance animation */
    card.classList.add('enter', i > prev ? 'from-r' : 'from-l');
  }
  var frame = active().querySelector('.card-frame');
  if (frame) frame.scrollTop = 0;
  saveState();
  updateProgress();
  updateLegend();
  loadAudio(autoplay);
}

function togglePlay() {
  var id = cardId(idx);
  if (audioState[id] === 'failed' && SPEECH) {
    if (speaking) { stopSpeech(); updateAudioUI(); } else speakCard();
    return;
  }
  if (audioState[id] !== 'ready') return;
  if (!player.src) { player.src = withT('/audio/' + encodeURIComponent(id)); }
  if (player.paused) player.play().catch(function () {});
  else player.pause();
}

function seek(delta) {
  if (!player.src || !isFinite(player.duration)) return;
  player.currentTime = Math.max(0, Math.min(player.duration, player.currentTime + delta));
  updateAudioUI();
}

function applyRate() { player.playbackRate = rate; }

function updateRateUI() {
  var label = (Math.round(rate * 100) / 100) + 'x';
  Array.prototype.forEach.call(document.querySelectorAll('.audiorow .rate'), function (el) { el.textContent = label; });
}

function changeRate(delta) {
  rate = Math.max(0.5, Math.min(2.5, Math.round((rate + delta) * 100) / 100));
  try { localStorage.setItem('reviewSheetRate', String(rate)); } catch (err) {}
  applyRate();
  updateRateUI();
}

var pendingIds = [];
var audioCtx = null;

function ding() {
  try {
    if (!audioCtx) audioCtx = new (window.AudioContext || window.webkitAudioContext)();
    if (audioCtx.state === 'suspended') audioCtx.resume();
    var t = audioCtx.currentTime;
    [880, 1318.5].forEach(function (f, i) {
      var o = audioCtx.createOscillator(), g = audioCtx.createGain();
      o.type = 'sine'; o.frequency.value = f;
      g.gain.setValueAtTime(0.0001, t + i * 0.09);
      g.gain.exponentialRampToValueAtTime(0.12, t + i * 0.09 + 0.02);
      g.gain.exponentialRampToValueAtTime(0.0001, t + i * 0.09 + 0.35);
      o.connect(g); g.connect(audioCtx.destination);
      o.start(t + i * 0.09); o.stop(t + i * 0.09 + 0.4);
    });
  } catch (err) {}
}

var editPanel = document.createElement('div');
editPanel.id = 'editpanel';
editPanel.innerHTML = '<h3>Ask for an edit</h3><div class="target"></div>' +
  '<textarea id="editreq" placeholder="What should change? Plain words, like a text message."></textarea>' +
  ATTACH_HTML('__edit') +
  '<div class="row"><button type="button" id="editcancel">Cancel</button>' +
  '<button type="button" class="primary" id="editsend">Send request</button></div>' +
  '<div class="hint">The request goes straight to the Claude session. This card locks while it regenerates. Keep reviewing the other cards, and a ding plays when the update lands.' +
  (TOUCH ? '' : ' Cmd+Enter sends, Esc closes.') + '</div>';
document.body.appendChild(editPanel);
var editBackdrop = document.createElement('div');
editBackdrop.id = 'editbackdrop';
document.body.appendChild(editBackdrop);
editBackdrop.addEventListener('click', function () { closeEditPanel(); });

function ATTACH_HTML(key) { return ATTACH_TEMPLATE.split('__KEY__').join(key); }

/* Keep the edit sheet above the iPhone keyboard, which covers fixed elements otherwise. */
function fitEditPanel() {
  var vv = window.visualViewport;
  if (!vv || !editPanel.classList.contains('open') || window.innerWidth > 640) { editPanel.style.bottom = ''; return; }
  var covered = window.innerHeight - vv.height - vv.offsetTop;
  editPanel.style.bottom = (covered > 0 ? covered : 0) + 'px';
}
if (window.visualViewport) {
  window.visualViewport.addEventListener('resize', fitEditPanel);
  window.visualViewport.addEventListener('scroll', fitEditPanel);
}

var editTarget = '__general';
function openEditPanel() {
  var kind = cardKind(idx);
  editTarget = kind === 'item' ? cardId(idx) : '__general';
  var target = editPanel.querySelector('.target');
  if (kind === 'item') {
    var h = active().querySelector('h2');
    target.textContent = 'This card: ' + (h ? h.textContent : cardId(idx));
  } else {
    target.textContent = 'Whole sheet (general request)';
  }
  editPanel.classList.add('open');
  editBackdrop.classList.add('open');
  if (!TOUCH) setTimeout(function () { var ta = document.getElementById('editreq'); if (ta) ta.focus(); }, 60);
}

function closeEditPanel() {
  editPanel.classList.remove('open');
  editBackdrop.classList.remove('open');
  editPanel.style.bottom = '';
  var ta = document.getElementById('editreq');
  if (ta) ta.blur();
}

function applyLocks() {
  cards.forEach(function (c) {
    c.classList.toggle('locked', pendingIds.indexOf(c.getAttribute('data-id')) >= 0);
  });
}

function sendEditRequest() {
  var ta = document.getElementById('editreq');
  var text = ta ? ta.value.trim() : '';
  var paths = attachPaths('__edit');
  if (!text && !paths.length) { closeEditPanel(); return; }
  if (isUploading('__edit')) { alertSoft('Wait for the photo to finish uploading, then send.'); return; }
  var id = editTarget;
  fetch(withT('/request-edit'), {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ card_id: id, text: text, attachments: paths })
  }).then(function (r) {
    if (!r.ok) throw new Error('bad status');
    ta.value = '';
    attachments['__edit'] = [];
    renderAttach('__edit');
    saveState();
    closeEditPanel();
    if (id !== '__general' && pendingIds.indexOf(id) < 0) { pendingIds.push(id); applyLocks(); }
    var fr = active().querySelector('.card-frame');
    if (fr && id !== '__general' && cardId(idx) === id) fr.scrollTop = 0;   /* phones: bring the lock banner into view */
  }).catch(function () {
    alertSoft('The sheet has stopped, so this request was not sent. Copy it into the Claude session instead.');
  });
}

function dismissLock(id) {
  fetch(withT('/request-edit'), {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ card_id: id, dismiss: true })
  }).catch(function () {});
  pendingIds = pendingIds.filter(function (x) { return x !== id; });
  applyLocks();
}

/* Attachments. Each key (an item id, __general for the summary card, __edit for the edit panel)
   holds a list of {path, name} for files already stored by the server beside the answers file. */
var attachments = {};
var uploadingCount = {};
var toastTimer = null;

function alertSoft(msg) {
  var t = document.getElementById('toast');
  if (!t) {
    t = document.createElement('div'); t.id = 'toast';
    t.setAttribute('role', 'status');
    document.body.appendChild(t);
  }
  t.textContent = msg; t.style.display = 'block';
  clearTimeout(toastTimer);
  toastTimer = setTimeout(function () { t.style.display = 'none'; }, 3200);
}

function attachBox(key) { return document.querySelector('.attach[data-key="' + CSS.escape(key) + '"]'); }
function attachPaths(key) { return (attachments[key] || []).map(function (a) { return a.path; }); }
function isUploading(key) { return (uploadingCount[key] || 0) > 0; }

function renderAttach(key) {
  var box = attachBox(key);
  if (!box) return;
  var thumbs = box.querySelector('.thumbs');
  Array.prototype.forEach.call(thumbs.querySelectorAll('.thumb:not(.uploading)'), function (el) { el.remove(); });
  (attachments[key] || []).forEach(function (a) {
    var el = document.createElement('div');
    var url = withT('/attachment/' + encodeURIComponent(a.name));
    var label = a.label || a.name;
    el.className = 'thumb';
    el.innerHTML = '<a target="_blank" rel="noopener"></a><button type="button" class="rm">&#215;</button>';
    var link = el.querySelector('a');
    link.href = url;
    link.title = label;
    var asFile = function () {
      el.classList.add('file');
      link.innerHTML = '<span class="ext"></span><span class="fname"></span>';
      link.querySelector('.ext').textContent = (label.split('.').pop() || 'file').slice(0, 5);
      link.querySelector('.fname').textContent = label;
    };
    if (/\.(jpe?g|png|webp|gif|heic|heif)$$/i.test(a.name)) {
      var img = document.createElement('img');
      img.alt = label;
      img.onerror = asFile;
      img.src = url;
      link.appendChild(img);
    } else {
      asFile();
    }
    var rm = el.querySelector('.rm');
    rm.setAttribute('data-name', a.name);
    rm.setAttribute('aria-label', 'Remove ' + label);
    thumbs.insertBefore(el, thumbs.querySelector('.thumb.uploading'));
  });
}

function shrinkImage(file) {
  /* Phone photos are large. Downscale to 2000 px on the long edge as JPEG. Anything that cannot be decoded
     here (for example HEIC on a desktop browser) is uploaded as the original file. */
  return new Promise(function (resolve) {
    if (!/^image\//.test(file.type) || file.type === 'image/gif') { resolve(file); return; }
    var url = URL.createObjectURL(file);
    var img = new Image();
    img.onload = function () {
      var w = img.naturalWidth, h = img.naturalHeight;
      var scale = Math.min(1, 2000 / Math.max(w, h));
      var webSafe = /^image\/(jpeg|png|webp)$$/.test(file.type);
      if (scale === 1 && webSafe && file.size < 4e6) { URL.revokeObjectURL(url); resolve(file); return; }
      var c = document.createElement('canvas');
      c.width = Math.round(w * scale); c.height = Math.round(h * scale);
      var ctx = c.getContext('2d');
      ctx.fillStyle = '#ffffff'; ctx.fillRect(0, 0, c.width, c.height);
      ctx.drawImage(img, 0, 0, c.width, c.height);
      URL.revokeObjectURL(url);
      c.toBlob(function (b) { resolve(b || file); }, 'image/jpeg', 0.86);
    };
    img.onerror = function () { URL.revokeObjectURL(url); resolve(file); };
    img.src = url;
  });
}

var MAX_UPLOAD = 50 * 1024 * 1024;
function uploadFile(key, file) {
  var box = attachBox(key);
  if (!box || box.classList.contains('off')) return;
  if (file.size > MAX_UPLOAD && !/^image\//.test(file.type)) {
    alertSoft((file.name || 'That file') + ' is over 50 MB, so it was not attached.');
    return;
  }
  var thumbs = box.querySelector('.thumbs');
  var temp = document.createElement('div');
  temp.className = 'thumb uploading';
  var preview = URL.createObjectURL(file);
  if (/^image\//.test(file.type)) {
    temp.innerHTML = '<img alt="">';
    temp.querySelector('img').src = preview;
  } else {
    temp.classList.add('file');
    temp.innerHTML = '<span class="fname"></span>';
    temp.querySelector('.fname').textContent = file.name || 'file';
  }
  thumbs.appendChild(temp);
  uploadingCount[key] = (uploadingCount[key] || 0) + 1;
  var done = function () {
    uploadingCount[key] -= 1;
    temp.remove();
    URL.revokeObjectURL(preview);
  };
  shrinkImage(file).then(function (blob) {
    var name = (blob === file) ? (file.name || 'image') : ((file.name || 'image').replace(/\.[^.]*$$/, '') + '.jpg');
    return fetch(withT('/upload?card=' + encodeURIComponent(key) + '&name=' + encodeURIComponent(name)), {
      method: 'POST', headers: { 'Content-Type': blob.type || 'application/octet-stream' }, body: blob
    });
  }).then(function (r) {
    if (!r.ok) throw new Error('bad status');
    return r.json();
  }).then(function (j) {
    done();
    (attachments[key] = attachments[key] || []).push({ path: j.path, name: j.name, label: file.name || j.name });
    renderAttach(key);
    saveState();
  }).catch(function () {
    done();
    alertSoft((file.name || 'That file') + ' could not be uploaded. It may be too large (50 MB at most), or the sheet has stopped.');
  });
}

function removeAttachment(key, name) {
  attachments[key] = (attachments[key] || []).filter(function (a) { return a.name !== name; });
  renderAttach(key);
  saveState();
  fetch(withT('/upload-remove'), {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ name: name })
  }).catch(function () {});
}

document.addEventListener('change', function (e) {
  var input = e.target;
  if (!input || input.type !== 'file') return;
  var box = input.closest('.attach');
  if (!box) return;
  var key = box.getAttribute('data-key');
  Array.prototype.forEach.call(input.files || [], function (f) { uploadFile(key, f); });
  input.value = '';
});

/* Which attachment list a text box or drop target feeds: its card, the summary, or the edit panel. */
function attachKeyFor(el) {
  if (!el || !el.closest) return null;
  if (el.closest('#editpanel')) return '__edit';
  var card = el.closest('.card');
  if (!card) return null;
  var kind = card.getAttribute('data-kind');
  if (kind === 'item') return card.getAttribute('data-id');
  if (kind === 'summary') return '__general';
  return null;
}

/* Paste a screenshot (or any copied file) straight into a notes box. Plain text pastes as normal. */
document.addEventListener('paste', function (e) {
  var key = attachKeyFor(e.target);
  if (!key || !e.clipboardData) return;
  var files = Array.prototype.slice.call(e.clipboardData.files || []);
  if (!files.length) return;
  if ((e.clipboardData.getData('text/plain') || '').trim()) return;   /* text with a picture of itself: paste the text */
  var box = attachBox(key);
  if (!box || box.classList.contains('off')) return;
  e.preventDefault();
  files.forEach(function (f, i) {
    if (!f.name || f.name === 'image.png') {
      try { f = new File([f], 'pasted-' + (i + 1) + '.' + ((f.type.split('/')[1] || 'png').replace('jpeg', 'jpg')), { type: f.type }); } catch (err) {}
    }
    uploadFile(key, f);
  });
  alertSoft(files.length === 1 ? 'Attached the pasted image.' : 'Attached ' + files.length + ' pasted files.');
});

/* Drop files anywhere on a card or the edit panel. */
var dropDepth = 0;
function dropTarget(e) { return editPanel.classList.contains('open') ? editPanel : active(); }
document.addEventListener('dragenter', function (e) {
  if (!e.dataTransfer || Array.prototype.indexOf.call(e.dataTransfer.types || [], 'Files') < 0) return;
  dropDepth++;
  var t = dropTarget(e);
  if (attachKeyFor(t.querySelector('.attach') || t)) t.classList.add('dropping');
});
document.addEventListener('dragleave', function () {
  dropDepth = Math.max(0, dropDepth - 1);
  if (!dropDepth) Array.prototype.forEach.call(document.querySelectorAll('.dropping'), function (el) { el.classList.remove('dropping'); });
});
document.addEventListener('dragover', function (e) {
  if (e.dataTransfer && Array.prototype.indexOf.call(e.dataTransfer.types || [], 'Files') >= 0) e.preventDefault();
});
document.addEventListener('drop', function (e) {
  if (!e.dataTransfer || !e.dataTransfer.files || !e.dataTransfer.files.length) return;
  e.preventDefault();
  dropDepth = 0;
  Array.prototype.forEach.call(document.querySelectorAll('.dropping'), function (el) { el.classList.remove('dropping'); });
  var t = dropTarget(e);
  var box = t.querySelector('.attach');
  var key = box ? box.getAttribute('data-key') : null;
  if (!key) { alertSoft('Files can be attached on the cards, the last card, or an edit request.'); return; }
  Array.prototype.forEach.call(e.dataTransfer.files, function (f) { uploadFile(key, f); });
});

document.addEventListener('click', function (e) {
  var rm = e.target && e.target.closest ? e.target.closest('.thumb .rm') : null;
  if (!rm) return;
  var box = rm.closest('.attach');
  removeAttachment(box.getAttribute('data-key'), rm.getAttribute('data-name'));
});

/* Swipe left or right on a card to move between cards. Text boxes, buttons and sideways-scrolling
   blocks keep their own gestures. Starts at the very left edge are left to the browser. */
function inSidewaysScroller(el) {
  var main = document.getElementById('main');
  while (el && el !== main && el.nodeType === 1) {
    if (el.scrollWidth > el.clientWidth + 2) {
      var ox = getComputedStyle(el).overflowX;
      if (ox === 'auto' || ox === 'scroll') return true;
    }
    el = el.parentNode;
  }
  return false;
}
var swipe = null;
document.getElementById('main').addEventListener('touchstart', function (e) {
  swipe = null;
  if (e.touches.length !== 1) return;
  var t = e.target, p = e.touches[0];
  if (p.clientX < 24) return;
  if (t.closest && t.closest('textarea, input, button, label, select, .attach, .track')) return;
  if (inSidewaysScroller(t)) return;
  swipe = { x: p.clientX, y: p.clientY, t: Date.now() };
}, { passive: true });
document.getElementById('main').addEventListener('touchend', function (e) {
  if (!swipe) return;
  var p = e.changedTouches[0];
  var dx = p.clientX - swipe.x, dy = p.clientY - swipe.y, dt = Date.now() - swipe.t;
  swipe = null;
  if (Math.abs(dx) < 60 || Math.abs(dx) < 1.6 * Math.abs(dy) || dt > 900) return;
  if (editPanel.classList.contains('open')) return;
  gestured = true;
  hideLookup();
  show(idx + (dx < 0 ? 1 : -1), true);
}, { passive: true });

var lookupPop = document.createElement('div');
lookupPop.id = 'lookuppop';
document.body.appendChild(lookupPop);

function hideLookup() { lookupPop.style.display = 'none'; }

document.addEventListener('click', function (e) {
  var t = e.target && e.target.closest ? e.target.closest('.lookup') : null;
  if (t && t.getAttribute('data-info')) {
    var r = t.getBoundingClientRect();
    lookupPop.textContent = t.getAttribute('data-info');
    lookupPop.style.display = 'block';
    lookupPop.style.left = Math.max(12, Math.min(r.left, window.innerWidth - 360)) + 'px';
    lookupPop.style.top = Math.min(r.bottom + 8, window.innerHeight - 140) + 'px';
    e.stopPropagation();
  } else if (!lookupPop.contains(e.target)) {
    hideLookup();
  }
});

function setVerdict(value) {
  var card = active();
  if (card.getAttribute('data-kind') !== 'item') return;
  var input = card.querySelector('input[value="' + value + '"]');
  if (!input) return;
  input.checked = !input.checked;
  syncNotes();
  saveState();
}

var VERDICT_HINTS = {
  iterate: '',
  good: 'Done. Claude leaves it exactly as it is. Tap again to undo.',
  change: 'Claude keeps the idea but makes it very different. Tap again to undo.',
  drop: 'Claude removes it. Tap again to undo.'
};
function syncNotes() {
  cards.forEach(function (c) {
    if (c.getAttribute('data-kind') !== 'item') return;
    var id = c.getAttribute('data-id');
    var ta = document.getElementById('comment-' + id);
    if (!ta) return;
    var good = c.querySelector('input[value="good"]:checked');
    ta.disabled = !!good;
    var picked = c.querySelector('.verdicts input:checked');
    var hint = c.querySelector('.vhint');
    if (hint) hint.textContent = VERDICT_HINTS[picked ? picked.value : 'iterate'] || '';
    var box = c.querySelector('.attach');
    if (box) {
      box.classList.toggle('off', !!good);
      var fi = box.querySelector('input[type="file"]');
      if (fi) fi.disabled = !!good;
    }
  });
}

function focusNotes() {
  var ta = active().querySelector('textarea');
  if (ta && !ta.disabled) { ta.focus(); return true; }
  return false;
}

var sent = false;
function poll() {
  if (sent) return;
  fetch(withT('/status')).then(function (r) { return r.json(); }).then(function (st) {
    if (st.boot && st.boot !== BOOT_ID) { if (st.finished) showFinished(); else openNextRound(); return; }   /* this round was sent from another device */
    if (st.submitted && !sent) { showSentElsewhere(); return; }
    for (var id in st.audio) audioState[id] = st.audio[id];
    if (audioState[cardId(idx)] === 'ready' && !player.src) loadAudio(false);
    updateAudioUI();
    if (st.pending) { pendingIds = st.pending; applyLocks(); }
    if (st.version) {
      if (pageVersion === null) pageVersion = st.version;
      else if (st.version !== pageVersion) { pageVersion = st.version; ding(); refreshCards(); }
    }
    setTimeout(poll, 1500);
  }).catch(function () { setTimeout(poll, 2500); });
}

function refreshCards() {
  fetch(withT('/cards')).then(function (r) { return r.json(); }).then(function (data) {
    if (data.narrations) NARR = data.narrations;
    var newIds = data.items.map(function (i) { return i.id; });
    var hadIntro = !!document.querySelector('.card[data-kind="intro"]');
    if (JSON.stringify(newIds) !== JSON.stringify(ITEM_IDS) || (typeof data.has_intro === 'boolean' && data.has_intro !== hadIntro)) {
      saveState();
      location.reload();
      return;
    }
    data.items.forEach(function (it) {
      var card = document.querySelector('.card[data-id="' + CSS.escape(it.id) + '"]');
      if (!card) return;
      var h = card.querySelector('h2');
      if (h) { h.textContent = it.heading; h.classList.toggle('chg', !!it.heading_changed); }
      var b = card.querySelector('.body'); if (b) b.innerHTML = it.body;
      var askEl = card.querySelector('.ask');
      if (it.ask) {
        if (!askEl) {
          askEl = document.createElement('div'); askEl.className = 'ask';
          card.querySelector('.card-scroll').appendChild(askEl);
        }
        askEl.textContent = it.ask;
        askEl.classList.toggle('chg', !!it.ask_changed);
      } else if (askEl) { askEl.remove(); }
    });
    var introCard = document.querySelector('.card[data-kind="intro"]');
    if (introCard) {
      var ih = introCard.querySelector('h2'); if (ih) ih.textContent = data.title;
      var ib = introCard.querySelector('.recap'); if (ib) ib.innerHTML = (data.recap || '') + (data.intro || '');
    }
    hideLookup();
    updateLegend();
    updateAudioUI();
  }).catch(function () {});
}

/* State is saved on every change, keyed by this server run, so a phone that drops the tab in the
   background (common after using the camera), or a closed and reopened tab, comes back to the same
   card with nothing lost. */
var STATE_KEY = 'rs-live-' + BOOT_ID;

function saveState() {
  if (sent) return;   /* answers already went to Claude; nothing left to restore */
  var s = { idx: idx, card: cardId(idx), saved: Date.now(), general: '', items: {}, attachments: attachments };
  ITEM_IDS.forEach(function (id) {
    var v = document.querySelector('input[name="verdict-' + CSS.escape(id) + '"]:checked');
    var ta = document.getElementById('comment-' + id);
    s.items[id] = { verdict: v ? v.value : '', comment: ta ? ta.value : '' };
  });
  var g = document.getElementById('general');
  if (g) s.general = g.value;
  try { localStorage.setItem(STATE_KEY, JSON.stringify(s)); } catch (err) {}
}

function restoreState() {
  var raw = null;
  try {
    raw = localStorage.getItem(STATE_KEY);
    /* Keep only the newest few sheets' saved state. */
    var old = [];
    for (var i = 0; i < localStorage.length; i++) {
      var k = localStorage.key(i);
      if (!k || k.indexOf('rs-live-') !== 0 || k === STATE_KEY) continue;
      var when = 0;
      try { when = JSON.parse(localStorage.getItem(k)).saved || 0; } catch (err) {}
      old.push({ k: k, when: when });
    }
    old.sort(function (a, b) { return b.when - a.when; });
    old.slice(8).forEach(function (o) { localStorage.removeItem(o.k); });
  } catch (err) {}
  if (!raw) return;
  try {
    var s = JSON.parse(raw);
    var att = s.attachments || {};
    Object.keys(att).forEach(function (k) {
      if (Array.isArray(att[k]) && att[k].length) { attachments[k] = att[k]; renderAttach(k); }
    });
    Object.keys(s.items || {}).forEach(function (id) {
      var it = s.items[id];
      if (it.verdict) {
        var input = document.querySelector('input[name="verdict-' + CSS.escape(id) + '"][value="' + CSS.escape(it.verdict) + '"]');
        if (input) input.checked = true;
      }
      var ta = document.getElementById('comment-' + id);
      if (ta && it.comment) ta.value = it.comment;
    });
    var g = document.getElementById('general');
    if (g && s.general) g.value = s.general;
    var byId = -1;
    cards.forEach(function (c, k) { if (s.card && c.getAttribute('data-id') === s.card) byId = k; });
    if (byId >= 0) idx = byId;
    else if (typeof s.idx === 'number' && s.idx >= 0 && s.idx < cards.length) idx = s.idx;
  } catch (err) {}
}

function send() {
  var btn = document.getElementById('send');
  for (var k in uploadingCount) {
    if (uploadingCount[k] > 0) { alertSoft('A photo is still uploading. Send again in a moment.'); return; }
  }
  btn.disabled = true; btn.textContent = 'Sending…';
  var tnext = document.getElementById('tnext');
  if (tnext) { tnext.disabled = true; tnext.textContent = 'Sending…'; }
  var items = {};
  ITEM_IDS.forEach(function (id) {
    var v = document.querySelector('input[name="verdict-' + CSS.escape(id) + '"]:checked');
    var ta = document.getElementById('comment-' + id);
    items[id] = { verdict: v ? v.value : 'iterate', comment: ta ? ta.value.trim() : '' };
    var paths = attachPaths(id);
    if (paths.length && !(v && v.value === 'good')) items[id].attachments = paths;
  });
  var payload = {
    items: items,
    general: document.getElementById('general').value.trim(),
    submitted: true
  };
  var gpaths = attachPaths('__general');
  if (gpaths.length) payload.general_attachments = gpaths;
  fetch(withT('/submit'), {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload)
  }).then(function (res) {
    if (res.status === 409) { openNextRound(); return new Promise(function () {}); }
    if (!res.ok) throw new Error('bad status');
    player.pause();
    var counts = { good: 0, change: 0, drop: 0, iterate: 0 }, files = gpaths.length;
    ITEM_IDS.forEach(function (id) {
      counts[items[id].verdict] = (counts[items[id].verdict] || 0) + 1;
      files += (items[id].attachments || []).length;
    });
    var parts = [];
    if (counts.good) parts.push(counts.good + ' good as is');
    if (counts.change) parts.push(counts.change + ' to change');
    if (counts.drop) parts.push(counts.drop + ' to drop');
    if (counts.iterate) parts.push(counts.iterate + ' to develop further');
    var line = parts.join(', ') + (files ? ', with ' + files + (files === 1 ? ' file' : ' files') : '') + '.';
    document.getElementById('main').innerHTML =
      '<div class="done"><div class="tick" aria-hidden="true"><svg viewBox="0 0 24 24"><path d="M5 12.5l4.5 4.5L19 7.5"/></svg></div>' +
      '<h2>Sent to Claude</h2><p class="tally"></p>' +
      '<div class="waiting" role="status"><span class="spinner" aria-hidden="true"></span><span>Claude is working on the next round</span></div>' +
      '<p class="next">Keep this page open and the next round appears here by itself. If Claude has finished, you can close it.</p></div>';
    sent = true;
    addSentAnswers();
    if (typeof window.onReviewSent === 'function') window.onReviewSent(payload);
    else waitForNextRound();
    document.querySelector('.done .tally').textContent = line.charAt(0).toUpperCase() + line.slice(1);
    var pb = document.getElementById('pbar'); if (pb) pb.querySelector('b').style.width = '100%';
    var nav = document.querySelector('header .nav'); if (nav) nav.style.visibility = 'hidden';
    document.getElementById('progress').textContent = 'Done';
    closeEditPanel();
    document.getElementById('legend').remove();
    var tb = document.getElementById('touchbar'); if (tb) tb.remove();
    try { localStorage.removeItem(STATE_KEY); } catch (err) {}
  }).catch(function () {
    if (tnext) { tnext.disabled = false; tnext.textContent = 'Send to Claude (retry)'; }
    var text = JSON.stringify(payload, null, 2);
    var finish = function (copied) {
      var panel = document.getElementById('fallback');
      if (!panel) {
        panel = document.createElement('div');
        panel.id = 'fallback';
        panel.className = 'fallback';
        active().querySelector('.card-frame').appendChild(panel);
      }
      panel.innerHTML = '<p>' + (copied
        ? 'The local server behind this page is gone, so your comments were copied to the clipboard instead. Paste them into the Claude session and nothing is lost.'
        : 'The local server behind this page is gone. Copy the block below and paste it into the Claude session; nothing is lost.')
        + '</p><pre></pre>';
      panel.querySelector('pre').textContent = text;
      panel.scrollIntoView({ behavior: 'smooth' });
      btn.disabled = false; btn.textContent = 'Send to Claude (retry)';
    };
    try {
      if (!navigator.clipboard || !window.isSecureContext) throw new Error('no clipboard');
      navigator.clipboard.writeText(text).then(function () { finish(true); }, function () { finish(false); });
    } catch (err) { finish(false); }
  });
}

/* After Send, the next round is served at this same address. Watch for a new server and open it. */
var waitStarted = 0, waitTimer = null, waitBusy = false;
/* A button under the spinner that lists what was sent this round. */
function addSentAnswers() {
  if (!HUB) return;   /* a sheet on its own stops its server after Send, so there is nothing to ask */
  var done = document.querySelector('.done');
  if (!done || done.querySelector('.showsent')) return;
  var btn = document.createElement('button');
  btn.type = 'button'; btn.className = 'showsent'; btn.textContent = 'Show what you sent';
  var list = document.createElement('div'); list.className = 'sentlist'; list.hidden = true;
  btn.addEventListener('click', function () {
    if (!list.hidden) { list.hidden = true; btn.textContent = 'Show what you sent'; return; }
    fetch(withT('/answers')).then(function (r) { return r.json(); }).then(function (a) {
      var label = { good: 'Good as is', change: 'Change', drop: 'Drop', iterate: 'Keep going' };
      list.innerHTML = '';
      (a.items || []).forEach(function (it) {
        var row = document.createElement('div'); row.className = 'sentrow';
        var h = document.createElement('b'); h.textContent = it.heading;
        var v = document.createElement('span'); v.textContent = (label[it.verdict] || it.verdict) + (it.files ? ', ' + it.files + (it.files === 1 ? ' file' : ' files') : '');
        row.appendChild(h); row.appendChild(v);
        if (it.comment) { var c = document.createElement('p'); c.textContent = it.comment; row.appendChild(c); }
        list.appendChild(row);
      });
      if (a.general) { var g = document.createElement('div'); g.className = 'sentrow'; var gb = document.createElement('b'); gb.textContent = 'Anything else'; var gp = document.createElement('p'); gp.textContent = a.general; g.appendChild(gb); g.appendChild(gp); list.appendChild(g); }
      if (!list.children.length) list.textContent = 'Nothing to show yet.';
      list.hidden = false; btn.textContent = 'Hide what you sent';
    }).catch(function () { list.textContent = 'Could not load your answers.'; list.hidden = false; });
  });
  done.appendChild(btn); done.appendChild(list);
  if (window.onReviewSent) return;   /* the web demo has no session to talk to */
  done.appendChild(noteForm('Anything to add while Claude works?', 'Send to Claude', null));
}

/* A box for telling Claude more about this thread at any time. */
var lastStatus = {};
function noteForm(label, button, after) {
  var form = document.createElement('form'); form.className = 'sentnote';
  if (lastStatus.session_closed) {
    form.innerHTML = '<p class="status">The session that sent this has closed, so nothing can reach it. ' +
      (lastStatus.resume ? 'To carry on where it stopped, run this in a terminal:</p><pre class="resume"></pre>' : 'Start it again from the terminal to continue.</p>');
    if (lastStatus.resume) form.querySelector('pre').textContent = lastStatus.resume;
    return form;
  }
  form.innerHTML = '<label for="sentnote-text"></label><textarea id="sentnote-text" placeholder="Extra context, a correction, something you forgot"></textarea>' +
    '<div class="row"><span class="status" role="status"></span><button type="submit"></button></div>';
  form.querySelector('label').textContent = label;
  form.querySelector('button').textContent = button;
  form.addEventListener('submit', function (e) {
    e.preventDefault();
    var ta = form.querySelector('textarea'), st = form.querySelector('.status'), text = ta.value.trim();
    if (!text) return;
    fetch(withT('/request-edit'), { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ card_id: '__note', text: text }) }).then(function (r) {
      if (!r.ok) throw new Error();
      ta.value = ''; st.textContent = 'Sent. Claude has it now.';
      if (after) after();
    }).catch(function () { st.textContent = 'Could not send. The session may have stopped.'; });
  });
  return form;
}

/* This round was already sent, from another tab or device. Lock it and wait for the next round. */
function showSentElsewhere() {
  sent = true;
  player.pause(); stopSpeech(); closeEditPanel();
  document.getElementById('main').innerHTML =
    '<div class="done"><div class="tick" aria-hidden="true"><svg viewBox="0 0 24 24"><path d="M5 12.5l4.5 4.5L19 7.5"/></svg></div>' +
    '<h2>Sent to Claude</h2>' +
    '<div class="waiting" role="status"><span class="spinner" aria-hidden="true"></span><span>Claude is working on the next round</span></div>' +
    '<p class="next">Take five minutes. The next round appears here, and in your inbox, when it is ready.</p></div>';
  addSentAnswers();
  var nav = document.querySelector('header .nav'); if (nav) nav.style.visibility = 'hidden';
  document.getElementById('progress').textContent = 'Sent';
  var lg = document.getElementById('legend'); if (lg) lg.remove();
  var tb = document.getElementById('touchbar'); if (tb) tb.remove();
  try { localStorage.removeItem(STATE_KEY); } catch (err) {}
  waitForNextRound();
}
function openNextRound() {
  try { sessionStorage.setItem('rs-next-round', '1'); } catch (err) {}
  location.reload();
}
/* Say plainly when the next round is late, what that means and how to get things moving. */
function escText(s) { var d = document.createElement('div'); d.textContent = s == null ? '' : String(s); return d.innerHTML.replace(/"/g, '&quot;'); }
function showStall(st) {
  var label = document.querySelector('.done .waiting span:last-child'), next = document.querySelector('.done .next');
  if (!label || !next) return;
  var mins = Math.round((st.since_sent || 0) / 60);
  var steps = st.steps || [], last = steps.length ? steps[steps.length - 1].text : '';
  if (st.session_closed) {
    label.textContent = 'The session has closed';
    next.textContent = st.resume ? 'The Claude session that sent this has closed. To carry on where it stopped, run this in a terminal:' :
      'The Claude session that sent this has closed, so nothing here can reach it. Start it again from its terminal to carry on.';
    if (st.resume && !document.getElementById('resume-cmd')) {
      var pre = document.createElement('pre'); pre.id = 'resume-cmd'; pre.className = 'resume'; pre.textContent = st.resume;
      next.parentNode.insertBefore(pre, next.nextSibling);
    }
  } else if (st.busy) {
    label.textContent = 'Claude is working on it';
    next.textContent = last ? 'Last step: ' + last : 'Take five minutes. The next round appears here when it is ready.';
  } else if (st.listening) {
    label.textContent = 'Claude is idle and listening';
    next.textContent = 'It has stopped without sending a new round. Write below and it picks your note up straight away.';
  } else if (mins >= 20) {
    label.textContent = 'Stalled: no reply for ' + mins + ' min';
    next.textContent = 'You answered ' + mins + ' minutes ago and the next round has not arrived. This session is not connected to the hub, so a note may not reach it. Check its terminal.';
  }
  if (st.busy || st.listening || st.session_closed) next.setAttribute('data-long', '1');
  var todos = st.todos || [], box = document.getElementById('todo');
  if (todos.length) {
    if (!box) { box = document.createElement('ul'); box.id = 'todo'; box.className = 'todo'; next.parentNode.insertBefore(box, next.nextSibling); }
    box.innerHTML = todos.map(function (t) {
      return '<li class="' + escText(t.status) + '"><span aria-hidden="true">' + (t.status === 'completed' ? '&#10003;' : t.status === 'in_progress' ? '&#9679;' : '&#9675;') + '</span> ' + escText(t.text) + '</li>';
    }).join('');
  }
}
function waitForNextRound() {
  if (waitBusy || finished) return;
  if (!waitStarted) waitStarted = Date.now();
  clearTimeout(waitTimer);
  waitBusy = true;
  var ctl = window.AbortController ? new AbortController() : null;
  var giveUp = setTimeout(function () { if (ctl) ctl.abort(); }, 8000);
  fetch(withT('/status'), { cache: 'no-store', signal: ctl ? ctl.signal : undefined }).then(function (r) {
    if (!r.ok) throw new Error('not yet');
    return r.json();
  }).then(function (st) {
    lastStatus = st;
    if (st.finished) { if (!finished) showFinished(); return; }
    if (st.boot && st.boot !== BOOT_ID) { openNextRound(); return; }
    showStall(st);
    throw new Error('same round');
  }).catch(function () {
    var waited = Date.now() - waitStarted;
    var next = document.querySelector('.done .next');
    if (waited > 10 * 60 * 1000 && next && !next.getAttribute('data-long')) {
      next.setAttribute('data-long', '1');
      next.textContent = 'Still waiting. If Claude has finished, you can close this page. If it gave you a new link, open that instead.';
    }
    if (!finished) waitTimer = setTimeout(waitForNextRound, waited > 30 * 60 * 1000 ? 15000 : 2500);
  }).then(function () { clearTimeout(giveUp); waitBusy = false; });
}
document.addEventListener('visibilitychange', function () {
  if (sent && !window.onReviewSent && document.visibilityState === 'visible') waitForNextRound();
});
(function () {
  var arrived = false;
  try { arrived = sessionStorage.getItem('rs-next-round') === '1'; sessionStorage.removeItem('rs-next-round'); } catch (err) {}
  if (arrived) { alertSoft('The next round is here.'); ding(); }
})();

document.getElementById('main').addEventListener('click', function (e) {
  var b = e.target.closest ? e.target.closest('.audiorow .autoplay') : null;
  if (b) {
    AUTOPLAY = !AUTOPLAY;
    try { localStorage.setItem('rs-autoplay', AUTOPLAY ? '1' : '0'); } catch (err) {}
    syncAutoplay();
    return;
  }
  if (e.target.closest && e.target.closest('.cover .start')) { gestured = true; show(idx + 1, true); }
});
syncAutoplay();
syncNotes();

/* Claude ran --finish: there is no next round. */
var finished = false;
function showFinished() {
  sent = true; finished = true;
  clearTimeout(waitTimer);
  player.pause(); stopSpeech();
  closeEditPanel();
  document.getElementById('main').innerHTML =
    '<div class="done"><div class="tick rest" aria-hidden="true"><svg viewBox="0 0 24 24"><path d="M5 12.5l4.5 4.5L19 7.5"/></svg></div>' +
    '<h2>That’s everything</h2><p class="next">Claude has finished this review. You can close this page.</p></div>';
  /* Not done after all? A note reopens the thread and goes straight to the session. */
  if (HUB) document.querySelector('.done').appendChild(noteForm('Not done? Continue this thread', 'Continue', function () {
    finished = false; showSentElsewhere();
  }));
  var pb = document.getElementById('pbar'); if (pb) pb.querySelector('b').style.width = '100%';
  var nav = document.querySelector('header .nav'); if (nav) nav.style.visibility = 'hidden';
  document.getElementById('progress').textContent = 'Finished';
  var lg = document.getElementById('legend'); if (lg) lg.remove();
  var tb = document.getElementById('touchbar'); if (tb) tb.remove();
  try { localStorage.removeItem(STATE_KEY); } catch (err) {}
}

document.getElementById('main').addEventListener('input', function (e) {
  var ta = e.target;
  if (!ta || ta.tagName !== 'TEXTAREA') return;
  ta.style.height = 'auto';
  ta.style.height = Math.min(ta.scrollHeight + 2, window.innerHeight * 0.5) + 'px';
});

if (HUB && window.top === window) { var hb = document.getElementById('hubback'); hb.href = '/?t=' + encodeURIComponent(TOKEN); hb.hidden = false; }

/* Keyboard shortcuts: hidden by default so a first-time reader sees only the card. */
function toggleKeys(force) {
  var on = typeof force === 'boolean' ? force : !document.documentElement.classList.contains('keys-on');
  document.documentElement.classList.toggle('keys-on', on);
  document.getElementById('keysbtn').setAttribute('aria-pressed', on ? 'true' : 'false');
  try { localStorage.setItem('rs-keys', on ? '1' : '0'); } catch (err) {}
}
document.getElementById('keysbtn').addEventListener('click', function () { toggleKeys(); });
toggleKeys(document.documentElement.classList.contains('keys-on'));

/* Open on phone: shown only when this page was opened at an address a phone can reach. */
(function () {
  var btn = document.getElementById('phonebtn'), dlg = document.getElementById('phonedlg');
  if (TOUCH || !btn || !dlg || typeof dlg.showModal !== 'function') return;
  fetch(withT('/phone')).then(function (r) { return r.json(); }).then(function (ph) {
    if (!ph.url) return;
    dlg.querySelector('.qr').innerHTML = ph.svg;
    dlg.querySelector('.link').textContent = ph.url;
    btn.hidden = false;
  }).catch(function () {});
  btn.addEventListener('click', function () { player.pause(); dlg.showModal(); });
  document.getElementById('phoneclose').addEventListener('click', function () { dlg.close(); });
  dlg.addEventListener('click', function (e) { if (e.target === dlg) dlg.close(); });
})();

document.addEventListener('keydown', function (e) {
  if (document.getElementById('phonedlg').open) return;
  var inField = e.target && (e.target.tagName === 'TEXTAREA' ||
    (e.target.tagName === 'INPUT' && !/^(radio|checkbox|file|button)$$/.test(e.target.type)));
  if (inField) {
    if (e.key === 'Escape') {
      if (e.target.id === 'editreq') closeEditPanel();
      e.target.blur(); e.preventDefault();
    } else if (e.key === 'Enter' && (e.metaKey || e.ctrlKey) && e.target.id === 'editreq') {
      e.preventDefault(); sendEditRequest();
    }
    return;
  }
  if (e.metaKey || e.ctrlKey || e.altKey) return;
  gestured = true;
  switch (e.key) {
    case 'Escape': hideLookup(); closeEditPanel(); break;
    case '?': toggleKeys(); break;
    case 'e': e.preventDefault(); openEditPanel(); break;
    case ' ': e.preventDefault(); togglePlay(); break;
    case 's': seek(5); break;
    case 'a': seek(-5); break;
    case ',': case '<': changeRate(-0.25); break;
    case '.': case '>': changeRate(0.25); break;
    case 'n': e.preventDefault(); focusNotes(); break;
    case 'ArrowRight': case 'j': show(idx + 1, true); break;
    case 'ArrowLeft': case 'k': show(idx - 1, true); break;
    case 'g': setVerdict('good'); break;
    case 'c': setVerdict('change'); break;
    case 'd': setVerdict('drop'); break;
    case 'Enter':
      e.preventDefault();
      if (cardKind(idx) === 'summary') send();
      else show(idx + 1, true);
      break;
  }
});

document.getElementById('prev').addEventListener('click', function () { gestured = true; show(idx - 1, true); });
document.getElementById('next').addEventListener('click', function () { gestured = true; show(idx + 1, true); });
document.getElementById('send').addEventListener('click', send);
document.getElementById('editbtn').addEventListener('click', function () { gestured = true; openEditPanel(); });
document.getElementById('tprev').addEventListener('click', function () { gestured = true; show(idx - 1, true); });
document.getElementById('tnext').addEventListener('click', function () {
  gestured = true;
  if (cardKind(idx) === 'summary') send();
  else show(idx + 1, true);
});
document.addEventListener('input', function (e) {
  if (e.target && e.target.tagName === 'TEXTAREA' && e.target.id !== 'editreq') saveState();
});
window.addEventListener('pagehide', saveState);
document.getElementById('editcancel').addEventListener('click', closeEditPanel);
document.getElementById('editsend').addEventListener('click', sendEditRequest);
document.getElementById('main').addEventListener('click', function (e) {
  var t = e.target && e.target.closest ? e.target.closest('button') : null;
  if (!t) return;
  gestured = true;
  if (t.classList.contains('dismisslock')) dismissLock(cardId(idx));
  else if (t.classList.contains('play')) togglePlay();
  else if (t.classList.contains('fwd')) seek(5);
  else if (t.classList.contains('back')) seek(-5);
  else if (t.classList.contains('slower')) changeRate(-0.25);
  else if (t.classList.contains('faster')) changeRate(0.25);
});
document.getElementById('main').addEventListener('change', function (e) {
  if (e.target && e.target.name && e.target.name.indexOf('verdict-') === 0) { syncNotes(); saveState(); }
});
/* Tapping a chosen verdict again unsets it, matching the keyboard (same key again unsets). */
document.getElementById('main').addEventListener('click', function (e) {
  if (!e.target || e.target.tagName === 'INPUT') return;
  var label = e.target.closest ? e.target.closest('.verdicts label') : null;
  if (!label) return;
  var input = label.querySelector('input');
  if (input && input.checked) {
    e.preventDefault();
    input.checked = false;
    syncNotes(); saveState();
  }
});
player.addEventListener('timeupdate', updateAudioUI);
/* Tap or drag on the track to jump to that point in the narration. */
document.getElementById('main').addEventListener('pointerdown', function (e) {
  var track = e.target && e.target.closest ? e.target.closest('.audiorow .track') : null;
  if (!track || !player.src || !isFinite(player.duration)) return;
  var seekTo = function (ev) {
    var r = track.getBoundingClientRect();
    var f = Math.max(0, Math.min(1, (ev.clientX - r.left) / r.width));
    player.currentTime = f * player.duration;
    updateAudioUI();
  };
  seekTo(e);
  track.setPointerCapture(e.pointerId);
  var move = function (ev) { seekTo(ev); };
  var up = function () { track.removeEventListener('pointermove', move); track.removeEventListener('pointerup', up); track.removeEventListener('pointercancel', up); };
  track.addEventListener('pointermove', move);
  track.addEventListener('pointerup', up);
  track.addEventListener('pointercancel', up);
});
player.addEventListener('play', updateAudioUI);
player.addEventListener('pause', updateAudioUI);
player.addEventListener('loadedmetadata', updateAudioUI);
player.addEventListener('play', applyRate);
player.addEventListener('loadedmetadata', applyRate);

if (TOUCH) {
  Array.prototype.forEach.call(document.querySelectorAll('[data-touch-placeholder]'), function (el) {
    el.setAttribute('placeholder', el.getAttribute('data-touch-placeholder'));
  });
  Array.prototype.forEach.call(document.querySelectorAll('.addlbl'), function (el) { el.textContent = 'Add photo or file'; });
}
restoreState();
syncNotes();
show(idx, false);
updateRateUI();
poll();
</script>
</body>
</html>
""")

AUDIO_ROW = """<div class="audiorow">
<button class="play" type="button"><svg class="i-play" viewBox="0 0 16 16" aria-hidden="true"><path d="M4 2.5v11a.5.5 0 0 0 .76.43l9-5.5a.5.5 0 0 0 0-.86l-9-5.5A.5.5 0 0 0 4 2.5z"/></svg><svg class="i-pause" viewBox="0 0 16 16" aria-hidden="true"><rect x="3.5" y="2.5" width="3" height="11" rx="1"/><rect x="9.5" y="2.5" width="3" height="11" rx="1"/></svg><span class="plabel">Play</span></button>
<button class="back" type="button" aria-label="Back 5 seconds" title="Back 5 seconds (a)"><svg viewBox="0 0 16 16" aria-hidden="true"><path d="M8 3V1L4.5 3.75 8 6.5V4.5a4 4 0 1 1-4 4H2.5A5.5 5.5 0 1 0 8 3z"/></svg>5</button>
<button class="fwd" type="button" aria-label="Ahead 5 seconds" title="Ahead 5 seconds (s)">5<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M8 3V1l3.5 2.75L8 6.5V4.5a4 4 0 1 0 4 4h1.5A5.5 5.5 0 1 1 8 3z"/></svg></button>
<span class="scrub"><span class="track" aria-hidden="true"><i><b></b></i></span><span class="time">0:00 / 0:00</span></span>
<button class="autoplay" type="button" aria-pressed="true" title="Play each card as you reach it"><i aria-hidden="true"></i>Auto-play</button>
<span class="ratebox"><button class="slower" type="button" aria-label="Slower" title="Slower (comma)">&#8722;</button><span class="rate">1x</span><button class="faster" type="button" aria-label="Faster" title="Faster (full stop)">+</button></span>
<span class="gen">Generating audio&#8230;</span>
<span class="failed">Audio unavailable for this card</span>
</div>"""

ATTACH_HTML = ('<div class="attach" data-key="__KEY__"><div class="thumbs"></div>'
               '<label class="addphoto"><input type="file" multiple>'
               '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M10.6 3.2 5 8.8a1.6 1.6 0 0 0 2.3 2.3l5.3-5.3a3 3 0 0 0-4.3-4.3L2.9 6.9a4.4 4.4 0 0 0 6.2 6.2l4.2-4.2-1-1-4.2 4.2a3 3 0 0 1-4.2-4.2l5.4-5.4a1.6 1.6 0 0 1 2.3 2.3L6.3 10.1a.2.2 0 0 1-.3-.3l5.6-5.6-1-1z"/></svg><span class="addlbl">Attach a file</span></label>'
               '<span class="attachhint">or paste a screenshot, or drop a file on the card</span></div>')

INTRO_CARD_TEMPLATE = """<section class="card" data-id="__intro" data-kind="intro">
<div class="card-frame">
<div class="cover">
<div class="eyebrow">{eyebrow}</div>
<h2>{title}</h2>
<div class="count">{meta}</div>
<div class="bottom">
{recap_html}
<button class="start" type="button">Start</button>
</div>
</div>
</div>
</section>
"""

ITEM_CARD_TEMPLATE = """<section class="card" data-id="{id}" data-kind="item">
<div class="card-frame">
<div class="lockbar"><span>Edit requested. Claude is regenerating this card; keep reviewing the others, a ding plays when it lands.</span><button class="dismisslock" type="button">Dismiss</button></div>
<div class="card-scroll">
<h2{hclass}>{heading}</h2>
<div class="body">{body}</div>
{ask_html}
</div>
<div class="card-tools">
{audio_row}
<div class="verdicts" role="radiogroup" aria-label="Your answer">
<label class="v-good"><input type="radio" name="verdict-{id}" value="good">Good as is</label>
<label><input type="radio" name="verdict-{id}" value="change">Change</label>
<label class="v-drop"><input type="radio" name="verdict-{id}" value="drop">Drop</label>
<div class="vhint" aria-live="polite"></div>
</div>
<textarea id="comment-{id}" placeholder="Your reaction (n to focus, esc to leave)" data-touch-placeholder="Your reaction"></textarea>
{attach_html}
</div>
</div>
</section>
"""

SUMMARY_CARD_TEMPLATE = """<section class="card" data-id="__summary" data-kind="summary">
<div class="card-frame">
<div class="card-scroll">
<h2>Anything else</h2>
<div class="summary-note">Last card. General comments below, then send everything back to the session.</div>
<textarea id="general" placeholder="General comments, things the items missed"></textarea>
{attach_html}
<div class="sendrow"><button id="send" type="button">Send to Claude</button></div>
</div>
</div>
</section>
"""


REFUSED_PAGE = (
    "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
    "<title>Review sheet</title><body style='font:17px/1.5 -apple-system,system-ui,sans-serif;"
    "background:#f7f6f3;color:#1a1a1a;max-width:34em;margin:15vh auto;padding:0 20px'>"
    "<h1 style='font-size:22px'>This link is missing its key</h1>"
    "<p>Each review sheet link ends in a private key, so only you can open it. "
    "Open the full link Claude gave you, including everything after the question mark.</p>"
).encode()


def script_json(value):
    """JSON that is safe to place inside a <script> element."""
    return json.dumps(value).replace("</", "<\\/")


_PROJECT_NAMES = {}


def project_name(cwd):
    """A readable name for the work a session does: the folder of its git worktree, so two worktrees of one
    repository (two pieces of work) get different names. Outside git, the folder's own name."""
    cwd = Path(cwd)
    if cwd == Path.home():
        return ""
    if cwd not in _PROJECT_NAMES:
        name = cwd.name
        try:
            out = subprocess.run(["git", "-C", str(cwd), "rev-parse", "--show-toplevel"],
                                 capture_output=True, text=True, timeout=5)
            if out.returncode == 0 and out.stdout.strip():
                name = Path(out.stdout.strip()).name
        except Exception:
            pass
        _PROJECT_NAMES[cwd] = name
    return _PROJECT_NAMES[cwd]


def project_colour(spec, source=""):
    """The sheet's colour: spec "color" if it is a #rrggbb value, else one derived from the thread's name,
    so every sheet from the same project looks the same."""
    import colorsys
    c = str(spec.get("color") or "")
    if re.fullmatch(r"#[0-9a-fA-F]{6}", c):
        return c
    name = source or spec.get("source") or spec.get("title", "")
    hue = int(hashlib.sha256(name.encode()).hexdigest()[:4], 16) / 65536
    r, g, b = colorsys.hls_to_rgb(hue, 0.33, 0.48)
    return "#%02x%02x%02x" % (round(r * 255), round(g * 255), round(b * 255))




HUB_ICON = (b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 180 180"><rect width="180" height="180" rx="40" fill="#1b1c1f"/>'
            b'<rect x="42" y="50" width="96" height="16" rx="8" fill="#5b8def"/><rect x="42" y="82" width="96" height="16" rx="8" fill="#e9e7e2"/>'
            b'<rect x="42" y="114" width="60" height="16" rx="8" fill="#e9e7e2"/></svg>')

HUB_MANIFEST = json.dumps({
    "name": "Review Sheet", "short_name": "Review", "start_url": "/", "display": "standalone",
    "background_color": "#f6f5f2", "theme_color": "#f6f5f2",
    "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml"}],
}).encode()

# The home screen icon opens "/" without the key. This page has no secrets: it finds the key this
# browser saved when the full link was first opened, and goes there.
HUB_BOOT_PAGE = b"""<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>Review Sheet</title>
<body style="font:17px/1.5 -apple-system,system-ui,sans-serif;background:#f6f5f2;color:#1b1c1f;max-width:34em;margin:15vh auto;padding:0 20px">
<script>
try { var k = localStorage.getItem('rs-hub-key'); if (k) location.replace('/?t=' + encodeURIComponent(k)); } catch (e) {}
</script>
<h1 style="font-size:22px">Open the full link once</h1>
<p>This page needs the private link from your computer, the one that ends in a key. Paste it here and it is remembered on this device.</p>
<form id="f"><input id="u" type="url" placeholder="Paste the hub link" aria-label="Hub link" style="width:100%;font:inherit;font-size:16px;padding:10px 12px;border:1px solid #e3e1dc;border-radius:10px">
<button style="margin-top:10px;font:inherit;min-height:44px;padding:0 20px;border:0;border-radius:10px;background:#1b1c1f;color:#fff">Open</button></form>
<script>
document.getElementById('f').addEventListener('submit', function (e) {
  e.preventDefault();
  var m = /[?&]t=([^&#\s]+)/.exec(document.getElementById('u').value);
  if (m) { try { localStorage.setItem('rs-hub-key', decodeURIComponent(m[1])); } catch (x) {} location.replace('/?t=' + m[1]); }
});
</script>
"""

HUB_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="Review">
<meta name="theme-color" content="#f6f5f2">
<link rel="manifest" href="/manifest.webmanifest?t=__KEY__">
<link rel="apple-touch-icon" href="/icon.svg">
<title>Review Sheet</title>
<style>
:root { --bg: #f6f5f2; --surface: #fff; --ink: #1b1c1f; --muted: #6a6c72; --line: #e3e1dc; --accent: #2d5be3;
  --good: #1e7a46; --warn: #9a6a12; --warn-bg: #fbf3e3; color-scheme: light; }
* { box-sizing: border-box; }
body { margin: 0; background: var(--bg); color: var(--ink); font: 16px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; -webkit-font-smoothing: antialiased; }
.wrap { max-width: 760px; margin: 0 auto; padding: calc(18px + env(safe-area-inset-top, 0px)) max(16px, env(safe-area-inset-right, 0px)) 40px max(16px, env(safe-area-inset-left, 0px)); }
button, input { font: inherit; }
button { cursor: pointer; }
button:focus-visible, input:focus-visible, a:focus-visible { outline: 2px solid var(--ink); outline-offset: 2px; }
.top { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
h1 { font-size: 28px; line-height: 1.1; letter-spacing: -.01em; margin: 0; }
.conn { font-size: 13px; color: var(--good); display: inline-flex; align-items: center; gap: 6px; white-space: nowrap; }
.conn i { width: 8px; height: 8px; border-radius: 50%; background: currentColor; }
.conn.off { color: var(--warn); }
.sub { color: var(--muted); font-size: 14px; margin: 6px 0 14px; }
.offline { display: none; background: var(--warn-bg); border: 1px solid #ecd9b0; color: #5e4310; border-radius: 12px; padding: 10px 12px; font-size: 14px; margin-bottom: 12px; }
.offline.show { display: block; }
.notify { background: var(--surface); border: 1px solid var(--line); border-radius: 12px; padding: 10px 12px; font-size: 14px; color: var(--muted); margin-bottom: 12px; display: flex; flex-wrap: wrap; gap: 8px; align-items: center; justify-content: space-between; }
.notify[hidden] { display: none; }
.notify button { border: 0; background: var(--ink); color: #fff; border-radius: 10px; min-height: 40px; padding: 0 14px; font-size: 14px; }
.tools { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 16px; }
.tools input { flex: 1 1 200px; min-height: 40px; border: 1px solid var(--line); border-radius: 10px; padding: 0 12px; background: var(--surface); font-size: 16px; }
.chip { border: 1px solid var(--line); background: var(--surface); color: var(--muted); border-radius: 999px; min-height: 36px; padding: 0 12px; font-size: 14px; display: inline-flex; align-items: center; gap: 6px; }
.chip[aria-pressed="true"] { color: var(--ink); border-color: var(--ink); }
.chip i { width: 10px; height: 10px; border-radius: 3px; background: var(--c, var(--muted)); }
.group { margin: 0 0 22px; }
.group h2 { font-size: 12px; letter-spacing: .08em; text-transform: uppercase; color: var(--muted); margin: 0 0 10px; font-weight: 600; }
.row { position: relative; display: grid; grid-template-columns: 10px 1fr auto; gap: 12px; background: var(--surface); border: 1px solid var(--line); border-radius: 14px; padding: 12px 14px 12px 12px; margin-bottom: 8px; }
.row .bar { border-radius: 6px; background: var(--c); }
.row a.open { position: absolute; inset: 0; border-radius: 14px; }
.row .what { min-width: 0; }
.row .proj { font-size: 13px; color: var(--muted); }
.row .title { font-weight: 600; line-height: 1.3; margin: 2px 0 3px; overflow-wrap: anywhere; }
.row .meta { font-size: 13px; color: var(--muted); font-variant-numeric: tabular-nums; }
.row .side { display: flex; flex-direction: column; align-items: flex-end; justify-content: space-between; gap: 6px; font-size: 12px; color: var(--muted); font-variant-numeric: tabular-nums; }
.badge { background: var(--accent); color: #fff; border-radius: 999px; font-size: 12px; font-weight: 600; padding: 1px 8px; }
.row.working, .row.finished { opacity: .8; }
.row.sel { outline: 2px solid var(--ink); outline-offset: 2px; }
.row.interrupted { background: var(--warn-bg); border-color: #ecd9b0; }
.spin { width: 12px; height: 12px; border-radius: 50%; border: 2px solid var(--line); border-top-color: var(--muted); display: inline-block; vertical-align: -1px; animation: spin .9s linear infinite; }
@keyframes spin { to { transform: rotate(360deg); } }
@media (prefers-reduced-motion: reduce) { .spin { animation: none; } }
.later { position: relative; z-index: 1; border: 1px solid var(--line); background: var(--surface); color: var(--muted); border-radius: 8px; font-size: 12px; min-height: 28px; padding: 0 8px; }
.menu { position: absolute; right: 8px; top: 100%; z-index: 5; background: var(--surface); border: 1px solid var(--line); border-radius: 10px; box-shadow: 0 10px 30px rgba(20,20,30,.12); padding: 4px; display: grid; min-width: 170px; }
.menu button { text-align: left; background: none; border: 0; border-radius: 6px; padding: 9px 10px; font-size: 14px; color: var(--ink); }
.menu button:hover { background: var(--bg); }
.empty { color: var(--muted); background: var(--surface); border: 1px dashed var(--line); border-radius: 14px; padding: 22px; text-align: center; }
/* Computers: open threads sit side by side next to a narrow inbox. Phones open one thread at a time. */
#panes { display: none; }
@media (min-width: 1100px) and (hover: hover) {
  body.has-panes { height: 100vh; overflow: hidden; display: flex; }
  body.has-panes .wrap { flex: 0 0 340px; max-width: 340px; margin: 0; height: 100vh; overflow-y: auto; border-right: 1px solid var(--line); }
  body.has-panes h1 { font-size: 22px; }
  body.has-panes #panes { display: flex; flex: 1; min-width: 0; gap: 10px; padding: 10px; }
  .rest { display: none; }
  body.has-panes.resting .rest { display: flex; flex: 1; flex-direction: column; align-items: center; justify-content: center; text-align: center; color: var(--muted); }
  .rest h2 { font-size: 26px; color: var(--ink); margin: 0 0 8px; letter-spacing: -.01em; }
  .rest p { margin: 0; max-width: 28em; }
  .pane { flex: 1 1 0; min-width: 0; display: flex; flex-direction: column; background: var(--surface); border: 1px solid var(--line); border-top: 5px solid var(--c); border-radius: 12px; overflow: hidden; }
  .pane .ph { display: flex; align-items: center; gap: 8px; padding: 6px 8px 6px 12px; border-bottom: 1px solid var(--line); font-size: 13px; color: var(--muted); }
  .pane .ph b { color: var(--ink); font-weight: 600; flex: 1; min-width: 0; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .pane .ph button { border: 0; background: none; color: var(--muted); width: 32px; height: 32px; border-radius: 8px; font-size: 18px; line-height: 1; }
  .pane .ph button:hover { background: var(--bg); color: var(--ink); }
  .pane iframe { flex: 1; width: 100%; border: 0; background: var(--bg); }
  .row.shown { box-shadow: 0 0 0 2px var(--c); }
}
</style>
</head>
<body>
<div class="wrap">
  <div class="top"><h1>Waiting for you</h1><span class="conn" id="conn"><i></i><span>Mac connected</span></span></div>
  <p class="sub"><span id="sub"></span> <button type="button" id="practice" class="chip" style="margin-left:6px">Try a practice thread</button></p>
  <div class="notify" id="notify" hidden><span id="notify-text"></span> <button type="button" id="notify-on">Turn on notifications</button></div>
  <div class="offline" id="offline">Can't reach the Mac. It may be asleep or off Wi-Fi. Threads come back as soon as it is reachable, and nothing you answered is lost.</div>
  <div class="tools">
    <input id="q" type="search" placeholder="Search threads and your answers" aria-label="Search threads and your answers">
  </div>
  <div class="tools" id="projects" aria-label="Filter by project"></div>
  <div id="list"></div>
</div>
<div id="panes" aria-label="Open threads"><div class="rest" id="rest"><h2 id="rest-h"></h2><p id="rest-p"></p></div></div>
<script>
'use strict';
var TOKEN = __TOKEN__;
try { localStorage.setItem('rs-hub-key', TOKEN); } catch (e) {}
var VERSION = "__VERSION__";
var threads = [], now = Date.now() / 1000, project = '', showSnoozed = false, openMenu = null;
function q(u) { return u + (u.indexOf('?') < 0 ? '?' : '&') + 't=' + encodeURIComponent(TOKEN); }
function esc(s) { return String(s == null ? '' : s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;'); }
function ago(t) {
  var s = Math.max(0, now - t);
  if (s < 60) return 'now'; if (s < 3600) return Math.round(s / 60) + ' min';
  if (s < 86400) return Math.round(s / 3600) + ' h'; return Math.round(s / 86400) + ' d';
}
function load() {
  fetch(q('/api/threads'), { cache: 'no-store' }).then(function (r) { if (!r.ok) throw 0; return r.json(); }).then(function (d) {
    if (d.version && d.version !== VERSION) { location.reload(); return; }   /* the hub was updated */
    threads = d.threads; now = d.now; setConn(true); render();
  }).catch(function () { setConn(false); });
}
function setConn(ok) {
  var c = document.getElementById('conn');
  c.classList.toggle('off', !ok); c.querySelector('span').textContent = ok ? 'Mac connected' : 'Mac offline';
  document.getElementById('offline').classList.toggle('show', !ok);
}
function row(t) {
  var snoozed = t.snoozed_until > now;
  var badge = snoozed ? '<span>snoozed</span>'
    : t.state === 'working' && t.session_closed ? '<span class="badge" style="background:var(--warn)">closed</span>'
    : t.state === 'working' && t.listening && !t.busy ? '<span>idle</span>'
    : t.state === 'working' && !t.busy && now - t.updated > 20 * 60 ? '<span class="badge" style="background:var(--warn)">stalled</span>'
    : t.state === 'working' ? '<span><span class="spin" aria-hidden="true"></span> working</span>'
    : t.state === 'finished' ? '<span>finished</span>'
    : t.state === 'interrupted' ? '<span class="badge" style="background:var(--warn)">reconnecting</span>'
    : '<span class="badge">' + t.cards + '</span>';
  var quiet = t.state === 'working' && !t.session_closed && !t.busy && !t.listening && now - t.updated > 20 * 60;
  var lastStep = t.steps && t.steps.length ? t.steps[t.steps.length - 1].text : '';
  var meta = t.state === 'working' && t.session_closed ? 'The session has closed. Open to see how to restart it.'
    : quiet ? 'No reply for ' + ago(t.updated) + '. Not connected, so check its terminal.'
    : t.state === 'working' && t.busy ? (lastStep ? 'Working: ' + esc(lastStep) : 'Claude is on the next round')
    : t.state === 'working' && t.listening ? 'Idle and listening. A note wakes it.'
    : t.state === 'working' ? 'Claude is on the next round'
    : t.state === 'finished' ? 'Review finished' + (t.history && t.history.length ? ', ' + t.history.length + (t.history.length === 1 ? ' round' : ' rounds') : '')
    : t.state === 'interrupted' ? 'The hub restarted. Its session will send it again.'
    : t.cards + (t.cards === 1 ? ' card' : ' cards') + (t.round ? ', ' + esc(t.round) : '');
  var later = (t.state === 'waiting' && !snoozed) ? '<button class="later" data-later="' + t.id + '" aria-haspopup="true">Later</button>'
    : snoozed ? '<button class="later" data-wake="' + t.id + '">Bring back</button>'
    : '<button class="later" data-forget="' + t.id + '" title="Remove from the hub">Remove</button>';
  return '<div class="row ' + t.state + '" style="--c:' + esc(t.colour) + '"><a class="open" href="' + q('/t/' + t.id + '/') + '" aria-label="Open ' + esc(t.title) + '"></a>' +
    '<span class="bar" aria-hidden="true"></span><span class="what"><span class="proj">' + esc(t.source || 'thread') + '</span>' +
    '<div class="title">' + esc(t.title) + '</div><span class="meta">' + meta + '</span></span>' +
    '<span class="side"><span>' + ago(t.updated) + '</span>' + badge + later + '</span></div>';
}
function render() {
  var text = document.getElementById('q').value.trim().toLowerCase();
  var shown = threads.filter(function (t) {
    if (project && t.source !== project) return false;
    if (text && (t.title + ' ' + t.source + ' ' + (t.text || '')).toLowerCase().indexOf(text) < 0) return false;
    return true;
  });
  var snoozed = shown.filter(function (t) { return t.snoozed_until > now && t.state === 'waiting'; });
  var waiting = shown.filter(function (t) { return (t.state === 'waiting' || t.state === 'interrupted') && !(t.snoozed_until > now); });
  var working = shown.filter(function (t) { return t.state === 'working'; });
  var finished = shown.filter(function (t) { return t.state === 'finished'; });
  document.getElementById('sub').textContent = waiting.length === 0 ? 'Nothing needs you right now.'
    : waiting.length === 1 ? 'One thread needs you.' : waiting.length + ' threads need you.';
  var sources = {};
  threads.forEach(function (t) { if (t.source) sources[t.source] = t.colour; });
  var pj = document.getElementById('projects');
  var names = Object.keys(sources).sort();
  pj.innerHTML = names.length > 1 ? '<button class="chip" data-project="" aria-pressed="' + (!project) + '">All projects</button>' +
    names.map(function (n) { return '<button class="chip" data-project="' + esc(n) + '" aria-pressed="' + (project === n) + '" style="--c:' + esc(sources[n]) + '"><i></i>' + esc(n) + '</button>'; }).join('') : '';
  var html = '';
  html += waiting.length ? '<div class="group">' + waiting.map(row).join('') + '</div>'
    : '<div class="group"><div class="empty">' + (text || project ? 'No threads match.' : 'When a session sends you a sheet, it shows up here.') + '</div></div>';
  if (working.length) html += '<div class="group"><h2>Claude is working</h2>' + working.map(row).join('') + '</div>';
  if (snoozed.length) html += '<div class="group"><button class="chip" id="togglesnoozed">' + (showSnoozed ? 'Hide snoozed' : 'Show ' + snoozed.length + ' snoozed') + '</button>' +
    (showSnoozed ? '<div style="margin-top:10px">' + snoozed.map(row).join('') + '</div>' : '') + '</div>';
  if (finished.length) html += '<div class="group"><h2>Finished</h2>' + finished.map(row).join('') + '</div>';
  document.getElementById('list').innerHTML = html;
  Array.prototype.forEach.call(document.querySelectorAll('.row'), function (r) {
    var a = r.querySelector('a.open'); if (a && panes.indexOf(a.getAttribute('href').split('/')[2]) >= 0) r.classList.add('shown');
  });
  drawPanes();
  if (typeof markSel === 'function') markSel();
}
function snooze(id, until) {
  fetch(q('/api/snooze'), { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ id: id, until: until }) })
    .then(load).catch(function () { setConn(false); });
}
document.addEventListener('click', function (e) {
  var b = e.target.closest('button');
  if (openMenu && (!b || !b.closest('.menu'))) { openMenu.remove(); openMenu = null; if (b && b.dataset.later) return; }
  if (!b) return;
  if (b.dataset.project !== undefined) { project = b.dataset.project; render(); return; }
  if (b.id === 'practice') {
    b.disabled = true; b.textContent = 'Practice thread on its way';
    fetch(q('/api/practice'), { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' })
      .then(function () { setTimeout(load, 1500); setTimeout(function () { b.disabled = false; b.textContent = 'Try a practice thread'; }, 6000); });
    return;
  }
  if (b.id === 'togglesnoozed') { showSnoozed = !showSnoozed; render(); return; }
  if (b.dataset.wake) { snooze(b.dataset.wake, 0); return; }
  if (b.dataset.forget) {
    fetch(q('/api/forget'), { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ id: b.dataset.forget }) })
      .then(load).catch(function () { setConn(false); });
    return;
  }
  if (b.dataset.later) {
    e.preventDefault();
    var d = new Date(), eve = new Date(), morn = new Date();
    eve.setHours(18, 0, 0, 0); if (eve <= d) eve.setDate(eve.getDate() + 1);
    morn.setDate(morn.getDate() + 1); morn.setHours(9, 0, 0, 0);
    var m = document.createElement('div'); m.className = 'menu'; m.setAttribute('role', 'menu');
    [['In an hour', Date.now() / 1000 + 3600], ['This evening', eve / 1000], ['Tomorrow morning', morn / 1000]].forEach(function (o) {
      var x = document.createElement('button'); x.textContent = o[0]; x.setAttribute('role', 'menuitem');
      x.addEventListener('click', function () { snooze(b.dataset.later, o[1]); });
      m.appendChild(x);
    });
    b.parentNode.style.position = 'relative'; b.parentNode.appendChild(m); openMenu = m;
  }
});
/* Side-by-side threads on a computer. How many fit depends on the window width. */
var panes = [], closing = {}, seen = {};
try { panes = JSON.parse(localStorage.getItem('rs-hub-panes') || '[]'); } catch (e) {}
function wide() { return matchMedia('(min-width: 1100px) and (hover: hover)').matches; }
function maxPanes() { return Math.max(1, Math.min(4, Math.floor((innerWidth - 350) / 380))); }
function savePanes() { try { localStorage.setItem('rs-hub-panes', JSON.stringify(panes)); } catch (e) {} }
function drawPanes() {
  var box = document.getElementById('panes');
  panes = panes.filter(function (id) { return threads.length === 0 || threads.some(function (t) { return t.id === id; }); }).slice(-maxPanes());
  /* A thread that was sent, or is finished, closes a moment later. It comes back under Waiting when the next round arrives. */
  panes.forEach(function (id) {
    var t = threads.filter(function (x) { return x.id === id; })[0];
    var was = seen[id]; if (t) seen[id] = t.state;
    /* Close only when this pane's thread has just been sent. Reopening a thread Claude is working on keeps it open. */
    if (t && was === 'waiting' && t.state !== 'waiting' && t.state !== 'interrupted' && !closing[id]) {
      closing[id] = setTimeout(function () { delete closing[id]; panes = panes.filter(function (x) { return x !== id; }); savePanes(); drawPanes(); render(); }, 2500);
    }
  });
  /* On a computer the right side is never empty: open threads, or a calm screen saying what is going on. */
  document.body.classList.toggle('has-panes', wide());
  document.body.classList.toggle('resting', panes.length === 0);
  var waitingN = threads.filter(function (t) { return t.state === 'waiting' && !(t.snoozed_until > now); }).length;
  var workingN = threads.filter(function (t) { return t.state === 'working' && !t.session_closed && (t.busy || now - t.updated <= 20 * 60); }).length;
  document.getElementById('rest-h').textContent = waitingN ? 'Pick a thread on the left' : 'Nothing needs you right now';
  document.getElementById('rest-p').textContent = waitingN ? (waitingN === 1 ? 'One thread is waiting for you.' : waitingN + ' threads are waiting for you.')
    : workingN ? 'Claude is working on ' + (workingN === 1 ? 'one thread' : workingN + ' threads') + '. Go and take five minutes. It will appear on the left, and buzz your phone, when it needs you.'
    : 'Go and take five minutes. New threads appear on the left, and buzz your phone.';
  Array.prototype.forEach.call(box.querySelectorAll('.pane'), function (el) { if (panes.indexOf(el.dataset.id) < 0) el.remove(); });
  panes.forEach(function (id) {
    var t = threads.filter(function (x) { return x.id === id; })[0] || { id: id, title: '', source: '', colour: '#888' };
    var el = box.querySelector('.pane[data-id="' + id + '"]');
    if (!el) {
      el = document.createElement('section'); el.className = 'pane'; el.dataset.id = id;
      el.innerHTML = '<div class="ph"><span class="src"></span><b></b><button type="button" class="close" aria-label="Close">&#215;</button></div><iframe title="Thread"></iframe>';
      el.querySelector('iframe').src = q('/t/' + id + '/');
      el.querySelector('.close').addEventListener('click', function () { panes = panes.filter(function (x) { return x !== id; }); savePanes(); drawPanes(); render(); });
      box.appendChild(el);
    }
    el.style.setProperty('--c', t.colour);
    el.querySelector('.src').textContent = t.source || '';
    el.querySelector('b').textContent = t.title;
  });
  savePanes();
}
document.getElementById('list').addEventListener('click', function (e) {
  var a = e.target.closest('a.open');
  if (!a || !wide()) return;
  e.preventDefault();
  var id = a.getAttribute('href').split('/')[2];
  if (panes.indexOf(id) < 0) panes.push(id);
  drawPanes(); render();
});
addEventListener('resize', drawPanes);
/* Keys on a computer: J and K move through the list, Enter opens the selected thread, Escape closes the last pane. */
var selIdx = -1;
function markSel() {
  var rows = document.querySelectorAll('#list .row');
  Array.prototype.forEach.call(rows, function (r, i) { r.classList.toggle('sel', i === selIdx); });
  if (rows[selIdx]) rows[selIdx].scrollIntoView({ block: 'nearest' });
}
document.addEventListener('keydown', function (e) {
  if (e.metaKey || e.ctrlKey || e.altKey) return;
  var tag = e.target && e.target.tagName;
  if (tag === 'INPUT' || tag === 'TEXTAREA') { if (e.key === 'Escape') e.target.blur(); return; }
  var rows = document.querySelectorAll('#list .row');
  if (e.key === 'j' || e.key === 'ArrowDown') { selIdx = Math.min(rows.length - 1, selIdx + 1); markSel(); e.preventDefault(); }
  else if (e.key === 'k' || e.key === 'ArrowUp') { selIdx = Math.max(0, selIdx - 1); markSel(); e.preventDefault(); }
  else if (e.key === 'Enter' && rows[selIdx]) { rows[selIdx].querySelector('a.open').click(); e.preventDefault(); }
  else if (e.key === 'Escape' && panes.length) { panes.pop(); savePanes(); drawPanes(); render(); }
  else if (e.key === '/') { document.getElementById('q').focus(); e.preventDefault(); }
});
/* Phone notifications: need the secure (https) address, and on an iPhone the home screen app. */
(function () {
  var box = document.getElementById('notify'), txt = document.getElementById('notify-text'), btn = document.getElementById('notify-on');
  var ios = /iPhone|iPad/.test(navigator.userAgent), standalone = navigator.standalone || matchMedia('(display-mode: standalone)').matches;
  if (location.protocol !== 'https:') return;
  if (ios && !standalone) { txt.textContent = 'For notifications, tap Share, then Add to Home Screen, and open it from there.'; btn.hidden = true; box.hidden = false; return; }
  if (!('serviceWorker' in navigator) || !('PushManager' in window) || !('Notification' in window)) return;
  function b64(s) { s = s.replace(/-/g, '+').replace(/_/g, '/'); while (s.length % 4) s += '='; var raw = atob(s), out = new Uint8Array(raw.length); for (var i = 0; i < raw.length; i++) out[i] = raw.charCodeAt(i); return out; }
  navigator.serviceWorker.register(q('/sw.js'), { scope: '/' }).then(function (reg) {
    return reg.pushManager.getSubscription().then(function (sub) {
      if (sub && Notification.permission === 'granted') return;
      txt.textContent = 'Get a buzz when a thread is waiting for you.'; box.hidden = false;
      btn.addEventListener('click', function () {
        btn.disabled = true;
        Notification.requestPermission().then(function (perm) {
          if (perm !== 'granted') throw new Error('Notifications are blocked in this browser’s settings.');
          return fetch(q('/api/push/key')).then(function (r) { return r.json(); });
        }).then(function (k) {
          return reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: b64(k.key) });
        }).then(function (sub) {
          return fetch(q('/api/push/subscribe'), { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ subscription: sub.toJSON() }) });
        }).then(function () { txt.textContent = 'Notifications are on.'; btn.hidden = true; setTimeout(function () { box.hidden = true; }, 4000); })
          .catch(function (e) { txt.textContent = e.message || 'Could not turn on notifications.'; btn.disabled = false; });
      });
    });
  }).catch(function () {});
})();

document.getElementById('q').addEventListener('input', render);
document.addEventListener('visibilitychange', function () { if (document.visibilityState === 'visible') load(); });
load();
setInterval(load, 3000);
</script>
</body>
</html>
"""

THREAD_GONE_PAGE = """<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>Review thread</title>
<body style="font:16px/1.55 -apple-system,system-ui,sans-serif;background:#f6f5f2;color:#1b1c1f;max-width:40em;margin:0 auto;padding:24px 18px">
<p><a href="/" id="back" style="color:#6a6c72;text-decoration:none">&#8249; All threads</a></p>
<h1 id="h" style="font-size:24px;line-height:1.2;margin:8px 0 6px"></h1>
<p id="s" style="color:#6a6c72;margin:0 0 22px"></p>
<form id="cont" style="margin:0 0 22px;display:none">
<label for="cont-t" style="display:block;margin-bottom:6px">Not done? Continue this thread</label>
<textarea id="cont-t" style="width:100%;min-height:96px;font:inherit;font-size:16px;padding:10px 12px;border:1px solid #e3e1dc;border-radius:10px"></textarea>
<div style="display:flex;justify-content:space-between;align-items:center;margin-top:8px"><span id="cont-s" style="color:#6a6c72;font-size:14px"></span>
<button style="font:inherit;min-height:44px;padding:0 18px;border:0;border-radius:8px;background:#2d5be3;color:#fff">Continue</button></div></form>
<div id="hist"></div>
<script>
var TOKEN = "__TOKEN__", id = location.pathname.split('/')[2];
document.getElementById('back').href = '/?t=' + encodeURIComponent(TOKEN);
function esc(s) { return String(s == null ? '' : s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;'); }
var label = { good: 'Good as is', change: 'Change', drop: 'Drop', iterate: 'Keep going' };
function load() {
  fetch('/api/threads?t=' + encodeURIComponent(TOKEN), { cache: 'no-store' }).then(function (r) { return r.json(); }).then(function (d) {
    var t = d.threads.filter(function (x) { return x.id === id; })[0];
    if (!t) { document.getElementById('h').textContent = 'This thread is gone'; return; }
    if (t.live) { location.reload(); return; }
    document.getElementById('h').textContent = t.title;
    var cont = document.getElementById('cont');
    cont.style.display = t.session_closed ? 'none' : 'block';
    if (t.session_closed) document.getElementById('cont-s').textContent = '';
    var mins = Math.round((d.now - t.updated) / 60);
    if (t.state === 'working') document.querySelector('#cont label').textContent = 'Nudge its session';
    document.getElementById('s').textContent = t.session_closed ? 'The session that sent this has closed. Here is what you answered.'
      : t.state === 'working' ? 'You answered this ' + mins + ' min ago and the next round has not arrived. Its session may still be busy, or it may have moved on without telling the hub. Write below to nudge it, or check its terminal.'
      : t.state === 'finished' ? 'This review is finished. Here is what you answered.'
      : 'Waiting for its session to send it again. This page opens it when it arrives.';
    document.getElementById('hist').innerHTML = (t.history || []).slice().reverse().map(function (h) {
      return '<section style="background:#fff;border:1px solid #e3e1dc;border-radius:14px;padding:14px 16px;margin-bottom:12px;border-top:5px solid ' + esc(t.colour) + '">' +
        '<div style="font-size:13px;color:#6a6c72">' + esc(h.round || '') + ' ' + new Date(h.at * 1000).toLocaleString() + '</div>' +
        h.answers.map(function (a) { return '<p style="margin:10px 0 0"><b>' + esc(a.heading) + '</b><br><span style="color:#6a6c72">' + esc(label[a.verdict] || a.verdict) + '</span>' + (a.comment ? '. ' + esc(a.comment) : '') + '</p>'; }).join('') +
        (h.general ? '<p style="margin:10px 0 0"><b>Anything else</b><br>' + esc(h.general) + '</p>' : '') + '</section>';
    }).join('');
  }).catch(function () { document.getElementById('s').textContent = "Can't reach the Mac right now."; });
}
document.getElementById('cont').addEventListener('submit', function (e) {
  e.preventDefault();
  var ta = document.getElementById('cont-t'), text = ta.value.trim(); if (!text) return;
  fetch('/api/continue?t=' + encodeURIComponent(TOKEN), { method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ id: id, text: text }) }).then(function (r) { if (!r.ok) throw 0;
    ta.value = ''; document.getElementById('cont-s').textContent = 'Sent. Claude has it now.'; })
    .catch(function () { document.getElementById('cont-s').textContent = 'Could not send.'; });
});
load(); setInterval(load, 3000);
</script>
"""


def build_page(spec, has_intro, narr=None, label=None, boot=None, token=None, base="", hub=False):
    label = label or {"source": "", "round": ""}
    cards_html = []
    if has_intro:
        n = len(spec["items"])
        words = sum(len(t.split()) for t in (narr or {}).values())
        minutes = max(1, round(words / 150 + n * 0.3))
        parts = [f"<b>{html.escape(label['source'])}</b>"] if label["source"] else []
        if label["round"]:
            parts.append(html.escape(label["round"]))
        recap = "".join(x for x in (spec.get("recap", ""), spec.get("intro", "")) if x)
        colour = label.get("colour") or project_colour(spec, label["source"])
        cards_html.append(f'<style>:root {{ --project: {colour}; }}</style>')
        cards_html.append(INTRO_CARD_TEMPLATE.format(
            eyebrow=" &middot; ".join(parts),
            title=html.escape(spec["title"]),
            meta=f"{n} {'card' if n == 1 else 'cards'} &middot; about {minutes} min to go through",
            recap_html=(f'<details><summary>Where we left off</summary><div class="recap body">{recap}</div></details>'
                        if recap else "<span></span>"),
        ))
    for item in spec["items"]:
        ask = item.get("ask", "")
        ask_cls = "ask chg" if item.get("_ask_changed") else "ask"
        ask_html = f'<div class="{ask_cls}">{html.escape(ask)}</div>' if ask else ""
        cards_html.append(ITEM_CARD_TEMPLATE.format(
            id=html.escape(item["id"]),
            heading=html.escape(item["heading"]),
            hclass=' class="chg"' if item.get("_heading_changed") else "",
            body=item["body"],
            ask_html=ask_html,
            audio_row=AUDIO_ROW,
            attach_html=ATTACH_HTML.replace("__KEY__", html.escape(item["id"])),
        ))
    cards_html.append(SUMMARY_CARD_TEMPLATE.format(attach_html=ATTACH_HTML.replace("__KEY__", "__general")))
    return PAGE_TEMPLATE.substitute(
        title=html.escape(spec["title"]),
        cards_html="\n".join(cards_html),
        item_ids_json=script_json([i["id"] for i in spec["items"]]),
        narr_json=script_json(narr or {}),
        attach_json=script_json(ATTACH_HTML),
        boot_id_json=json.dumps(boot or BOOT_ID),
        token_json=json.dumps(token or TOKEN),
        base_json=json.dumps(base),
        hub_json=json.dumps(bool(hub)),
    )


def session_file(items_file):
    return session_dir() / (
        "session-" + hashlib.sha256(str(items_file.resolve()).encode()).hexdigest()[:16] + ".json"
    )


def serve_finished(args):
    """Answer at this sheet's usual link that the review is over, so a waiting page says so.

    Uses the address the sheet was opened on, so the flags do not need to match. Keeps answering
    while any page is still asking, and exits three minutes after the last one, or after fifteen."""
    session = read_session(session_file(args.items_file))
    token, port, host = session.get("token"), session.get("port"), session.get("host")
    if not token or not isinstance(port, int) or not host:
        print("No open review at this link; nothing to tell.", flush=True)
        return
    started, seen = time.time(), []

    class FinishedHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            from urllib.parse import urlparse, parse_qs
            route = urlparse(self.path)
            supplied = (parse_qs(route.query).get("t") or [""])[0]
            if not secrets.compare_digest(supplied, token):
                self.send_response(403); self.end_headers(); return
            if route.path == "/status":
                body = json.dumps({"boot": BOOT_ID, "finished": True}).encode()
                ctype = "application/json"
                seen.append(time.time())
            else:
                body = FINISHED_PAGE
                ctype = "text/html; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    server = None
    for _ in range(20):
        try:
            server = ThreadingHTTPServer((host, port), FinishedHandler)
            break
        except OSError:
            time.sleep(0.25)
    if server is None:
        print(f"Could not reopen {host}:{port} (taken, or this computer's address changed); the open page will keep waiting.", flush=True)
        return
    server.timeout = 1
    print("Told the open page the review is finished.", flush=True)
    while time.time() - started < 15 * 60 and not (seen and time.time() - seen[-1] > 180):
        server.handle_request()
    server.server_close()


FINISHED_PAGE = (
    "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
    "<title>Review finished</title><body style='font:17px/1.5 -apple-system,system-ui,sans-serif;"
    "background:#faf9f7;color:#1a1a1a;max-width:34em;margin:15vh auto;padding:0 20px;text-align:center'>"
    "<h1 style='font-size:24px'>That's everything</h1>"
    "<p style='color:#6b6b6b'>Claude has finished this review. You can close this page.</p>"
).encode()


def open_in_browser(url):
    """Open the sheet in REVIEW_SHEET_BROWSER if set (an app name such as "Google Chrome"), else the default browser.
    Handy for keeping sheets apart from personal browsing."""
    app = os.environ.get("REVIEW_SHEET_BROWSER", "").strip()
    if app:
        try:
            if sys.platform == "darwin":
                subprocess.Popen(["open", "-a", app, url])
                return
            if webbrowser.get(app).open(url):
                return
        except Exception:
            pass
    webbrowser.open(url)


def _host_name(host_header):
    host = (host_header or "").strip()
    return host.rsplit(":", 1)[0] if not host.endswith("]") else host


class Sheet:
    """One review sheet: its cards, narration, attachments, edit requests and answers.

    A standalone server holds one Sheet at "/". The hub holds one per thread at "/t/<id>"."""

    def __init__(self, items_file, out, cwd, executor, token, base="", hub=False, on_submit=None, on_note=None,
                 session_alive=None, colour_for=None, session_info=None):
        self.colour_for = colour_for
        self.session_info = session_info
        self.items_file = Path(items_file)
        self.out = Path(out)
        self.cwd = Path(cwd)
        self.executor = executor
        self.token = token
        self.base = base
        self.hub = hub
        self.on_submit = on_submit
        self.on_note = on_note
        self.session_alive = session_alive
        self.boot = secrets.token_hex(6)
        self.finished = False
        self.submitted = False
        self.submitted_at = 0
        self.attach_dir = self.out.with_name(self.out.stem + ".attachments")
        self.requests_path = self.items_file.with_name(self.items_file.stem + ".edit-requests.jsonl")
        m = re.search(r"round[-_ ]?(\d+)", self.out.stem, re.I)
        self.round = f"Round {m.group(1)}" if m else ""
        self.audio_lock = threading.Lock()
        self.pending_lock = threading.Lock()
        self.reload_lock = threading.Lock()
        self.upload_lock = threading.Lock()
        self.submit_lock = threading.Lock()
        self.audio_files = {}   # id -> Path
        self.pending = {}       # card_id -> requested edit text; "__general" is recorded but never locks a card
        spec, narr = self.load_spec()
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        self.snap_path = CACHE_DIR / (
            "prev-" + hashlib.sha256(str(self.items_file.resolve()).encode()).hexdigest()[:16] + ".json"
        )
        prev = None
        if self.snap_path.exists():
            try:
                prev = json.loads(self.snap_path.read_text())
            except Exception:
                prev = None
        marked = mark_spec(spec, prev)
        self.snap_path.write_text(json.dumps(spec))
        self.audio_status = {cid: "pending" for cid in narr}
        self.state = {
            "spec": spec, "narrations": narr, "marked": marked,
            "page": self.build(marked, narr),
            "mtime": self.items_file.stat().st_mtime, "version": 1,
        }
        for cid, text in narr.items():
            executor.submit(self.worker, cid, text)

    # ----- content -----
    def source(self, spec=None):
        spec = spec if spec is not None else self.state["spec"]
        return str(spec.get("source") or project_name(self.cwd))

    def colour(self, spec=None):
        spec = spec if spec is not None else self.state["spec"]
        if self.colour_for and not re.fullmatch(r"#[0-9a-fA-F]{6}", str(spec.get("color") or "")):
            return self.colour_for(self.source(spec))
        return project_colour(spec, self.source(spec))

    def build(self, marked, narr):
        label = {"source": self.source(marked), "round": self.round, "colour": self.colour(marked)}
        return build_page(marked, True, narr, label, self.boot, self.token, self.base, self.hub).encode()

    def load_spec(self):
        spec = json.loads(self.items_file.read_text())
        narr = {item["id"]: narration_for(item) for item in spec["items"]}
        narr["__summary"] = "Last card. Anything else on your mind, then send it all back."
        return spec, narr

    def worker(self, cid, text):
        try:
            path = generate_audio(text)
            with self.audio_lock:
                if self.state["narrations"].get(cid) == text:
                    self.audio_files[cid] = path
                    self.audio_status[cid] = "ready"
        except Exception:
            with self.audio_lock:
                if self.state["narrations"].get(cid) == text:
                    self.audio_status[cid] = "failed"

    def maybe_reload(self):
        """Live reload: pick up edits to the items file while the sheet is open."""
        with self.reload_lock:
            try:
                mtime = self.items_file.stat().st_mtime
            except OSError:
                return
            if mtime == self.state["mtime"]:
                return
            try:
                new_spec, new_narr = self.load_spec()
            except Exception:
                return  # mid-write or invalid JSON; retried on the next poll
            with self.audio_lock:
                for cid, text in new_narr.items():
                    if self.state["narrations"].get(cid) != text:
                        self.audio_status[cid] = "pending"
                        self.audio_files.pop(cid, None)
                        self.executor.submit(self.worker, cid, text)
                for cid in list(self.audio_status):
                    if cid not in new_narr:
                        self.audio_status.pop(cid, None)
                        self.audio_files.pop(cid, None)
                self.state["narrations"] = new_narr
            old_items = {i["id"]: i for i in self.state["spec"].get("items", [])}
            changed_ids = set()
            for it in new_spec.get("items", []):
                pi = old_items.get(it["id"])
                if (pi is None or pi.get("heading") != it.get("heading")
                        or pi.get("body") != it.get("body")
                        or pi.get("ask", "") != it.get("ask", "")):
                    changed_ids.add(it["id"])
            with self.pending_lock:
                for cid in list(self.pending):
                    if cid in changed_ids or cid in ("__general", "__note"):
                        self.pending.pop(cid)
            new_marked = mark_spec(new_spec, self.state["spec"])
            self.state.update(spec=new_spec, marked=new_marked, page=self.build(new_marked, new_narr),
                              mtime=mtime, version=self.state["version"] + 1)
            try:
                self.snap_path.write_text(json.dumps(new_spec))
            except OSError:
                pass

    def own_attachment(self, p):
        """The absolute path if p names a file inside the attachments folder, else None."""
        if not isinstance(p, str) or not p:
            return None
        try:
            target = Path(p).resolve()
            if target.parent == self.attach_dir.resolve() and target.is_file():
                return str(target)
        except (OSError, ValueError):
            pass
        return None

    def clean_answers(self, data):
        """Keep the answers file to the expected shape, with attachments limited to our own folder."""
        items = data.get("items") if isinstance(data.get("items"), dict) else {}
        out = {"items": {}, "general": str(data.get("general") or ""), "submitted": True}
        known = {str(i["id"]) for i in self.state["spec"]["items"]}
        for cid, it in items.items():
            if not isinstance(it, dict) or str(cid) not in known:
                continue
            entry = {"verdict": str(it.get("verdict") or "iterate"), "comment": str(it.get("comment") or "")}
            files = [f for f in (self.own_attachment(x) for x in (it.get("attachments") or [])) if f]
            if files:
                entry["attachments"] = files
            out["items"][str(cid)] = entry
        general_files = [f for f in (self.own_attachment(x) for x in (data.get("general_attachments") or [])) if f]
        if general_files:
            out["general_attachments"] = general_files
        return out

    # ----- HTTP -----
    def get(self, h, path, query):
        from urllib.parse import unquote
        if path in ("", "/", "/index.html"):
            h._send(200, "text/html; charset=utf-8", self.state["page"], {"Cache-Control": "no-store"})
        elif path == "/status":
            self.maybe_reload()
            with self.pending_lock:
                locked = [cid for cid in self.pending if cid != "__general"]
            with self.audio_lock:
                body = {"audio": dict(self.audio_status), "version": self.state["version"],
                        "pending": locked, "boot": self.boot, "submitted": self.submitted}
            if self.finished:
                body["finished"] = True
            if self.session_alive and not self.session_alive():
                body["session_closed"] = True
            if self.session_info:
                body.update(self.session_info())
            if self.submitted:
                body["since_sent"] = int(time.time() - self.submitted_at)
            h._send(200, "application/json", json.dumps(body).encode())
        elif path == "/answers":
            body = {"sent": False}
            if self.submitted and self.out.exists():
                try:
                    ans = json.loads(self.out.read_text())
                    heads = {i["id"]: i.get("heading", "") for i in self.state["spec"]["items"]}
                    body = {"sent": True, "general": ans.get("general", ""),
                            "items": [{"heading": heads.get(cid, cid), "verdict": a.get("verdict"),
                                       "comment": a.get("comment", ""), "files": len(a.get("attachments") or [])}
                                      for cid, a in ans.get("items", {}).items()]}
                except (OSError, ValueError):
                    pass
            h._send(200, "application/json", json.dumps(body).encode())
        elif path == "/cards":
            spec_now = self.state["marked"]
            body = json.dumps({
                "version": self.state["version"],
                "title": spec_now["title"],
                "has_intro": True,
                "narrations": self.state["narrations"],
                "intro": spec_now.get("intro", ""),
                "recap": spec_now.get("recap", ""),
                "items": [
                    {"id": i["id"], "heading": i["heading"], "body": i["body"], "ask": i.get("ask", ""),
                     "heading_changed": bool(i.get("_heading_changed")),
                     "ask_changed": bool(i.get("_ask_changed"))}
                    for i in spec_now["items"]
                ],
            }).encode()
            h._send(200, "application/json", body)
        elif path.startswith("/attachment/"):
            name = unquote(path[len("/attachment/"):])
            target = self.attach_dir / name
            if "/" in name or "\\" in name or name.startswith(".") or not target.is_file():
                h._send(404, "text/plain", b"no such attachment")
                return
            ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            extra = {"Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff"}
            if not (ctype in INLINE_TYPES or ctype == "application/pdf" or ctype.startswith("text/plain")):
                extra["Content-Disposition"] = "attachment"   # never render uploaded HTML or SVG in this page's origin
            h._send(200, ctype, target.read_bytes(), extra)
        elif path.startswith("/audio/"):
            cid = unquote(path[len("/audio/"):])
            with self.audio_lock:
                apath = self.audio_files.get(cid)
            if not apath or not apath.exists():
                h._send(404, "text/plain", b"not ready")
                return
            data = apath.read_bytes()
            size = len(data)
            ctype = "audio/mpeg" if apath.suffix == ".mp3" else "audio/mp4"
            m = re.fullmatch(r"bytes=(\d*)-(\d*)", (h.headers.get("Range") or "").strip())
            if m and (m.group(1) or m.group(2)):
                if m.group(1):
                    start = int(m.group(1))
                    end = min(int(m.group(2)) if m.group(2) else size - 1, size - 1)
                else:   # suffix range: the last N bytes
                    start = max(0, size - int(m.group(2)))
                    end = size - 1
                if start >= size or start > end:
                    h._send(416, "text/plain", b"", {"Content-Range": f"bytes */{size}"})
                    return
                h._send(206, ctype, data[start:end + 1], {"Content-Range": f"bytes {start}-{end}/{size}",
                                                           "Accept-Ranges": "bytes"})
            else:
                h._send(200, ctype, data, {"Accept-Ranges": "bytes"})
        else:
            h._send(404, "text/plain", b"not found")

    def post(self, h, path, query):
        from urllib.parse import parse_qs
        q = parse_qs(query)
        if (q.get("b") or [""])[0] != self.boot:
            # The page belongs to an earlier round at this same link. Never let it write here.
            h._send(409, "text/plain", b"this page is from an earlier round")
            return
        if path == "/upload":
            raw = h._body(MAX_UPLOAD)
            if not raw:
                h._send(413, "text/plain", b"file too large or empty")
                return
            ctype = (h.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            with self.upload_lock:
                self.attach_dir.mkdir(parents=True, exist_ok=True)
                files = [p for p in self.attach_dir.iterdir() if p.is_file()]
                if len(files) >= MAX_FILES or sum(p.stat().st_size for p in files) + len(raw) > MAX_TOTAL:
                    h._send(507, "text/plain", b"too many attachments for one sheet")
                    return
                name = attachment_name((q.get("card") or ["card"])[0], (q.get("name") or [""])[0],
                                       ctype, {p.name for p in files})
                target = self.attach_dir / name
                target.write_bytes(raw)
            h._send(200, "application/json", json.dumps({"path": str(target.resolve()), "name": target.name}).encode())
            return
        raw = h._body(1024 * 1024)
        try:
            data = json.loads(raw) if raw else None
        except ValueError:
            data = None
        if not isinstance(data, dict):
            h._send(400, "text/plain", b"expected a JSON object")
            return
        if path == "/upload-remove":
            name = data.get("name")
            if isinstance(name, str) and name and "/" not in name and "\\" not in name and not name.startswith("."):
                target = self.attach_dir / name
                if target.is_file():
                    target.unlink()
            h._send(200, "application/json", b'{"ok": true}')
        elif path == "/request-edit":
            cid = str(data.get("card_id") or "__general").strip() or "__general"
            if data.get("dismiss"):
                with self.pending_lock:
                    self.pending.pop(cid, None)
                h._send(200, "application/json", b'{"ok": true}')
                return
            text = str(data.get("text") or "").strip()
            shots = [f for f in (self.own_attachment(x) for x in (data.get("attachments") or [])) if f]
            if not text and not shots:
                h._send(400, "text/plain", b"empty request")
                return
            if cid != "__note":   # a note to Claude after sending locks nothing
                with self.pending_lock:
                    self.pending[cid] = text or "(attachments only)"
            record = {"ts": time.time(), "card_id": cid, "text": text}
            if shots:
                record["attachments"] = shots
            try:
                with open(self.requests_path, "a") as f:
                    f.write(json.dumps(record) + "\n")
            except OSError:
                h._send(500, "text/plain", b"could not record request")
                return
            h._send(200, "application/json", b'{"ok": true}')
            if cid == "__note":
                self.finished = False   # a note on a finished review reopens it
                if self.on_note:
                    self.on_note(self)
        elif path == "/submit":
            with self.submit_lock:
                if self.submitted:
                    h._send(409, "text/plain", b"already sent")
                    return
                answers = self.clean_answers(data)
                self.out.write_text(json.dumps(answers, indent=2))
                self.submitted = True
                self.submitted_at = time.time()
            h._send(200, "application/json", b'{"ok": true}')
            if self.on_submit:
                self.on_submit(self, answers)
        else:
            h._send(404, "text/plain", b"")


def make_handler(cfg):
    """An HTTP handler for one standalone sheet or for the hub.

    cfg.route(path) returns (sheet, subpath, base) for a sheet route, or None. cfg.hub_get and cfg.hub_post
    handle the hub's own pages and API and return False when a path is not theirs."""

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def _send(self, code, ctype, body, extra=None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Referrer-Policy", "no-referrer")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _host_ok(self):
            """Refuse requests addressed to a name we do not serve (blocks DNS rebinding)."""
            if cfg.host in ("0.0.0.0", "::", ""):
                return True
            return _host_name(self.headers.get("Host")) in cfg.allowed_hosts

        def _token_ok(self, query):
            from urllib.parse import parse_qs
            supplied = (parse_qs(query).get("t") or [""])[0] or self.headers.get("X-Review-Token", "")
            return secrets.compare_digest(supplied, cfg.token)

        def _body(self, limit):
            try:
                length = int(self.headers.get("Content-Length", 0))
            except ValueError:
                length = -1
            if length < 0 or length > limit:
                return None
            return self.rfile.read(length)

        def _phone(self, base):
            # The link and QR code for opening this page on a phone, built from the address it was opened at.
            # Nothing is offered when that address only works on this computer.
            host = (self.headers.get("Host") or "").strip()
            if _host_name(host).strip("[]") in ("localhost", "127.0.0.1", "::1") or cfg.host.startswith("127."):
                body = {"url": None}
            else:
                scheme = "http" if ":" in host.rsplit("]", 1)[-1] else cfg.scheme   # an address with a port is plain http
                link = f"{scheme}://{host}{base}/?t={cfg.token}"
                body = {"url": link, "svg": qr_svg(link)}
            self._send(200, "application/json", json.dumps(body).encode())

        def do_GET(self):
            from urllib.parse import urlparse
            route = urlparse(self.path)
            if not self._host_ok():
                self._send(421, "text/plain", b"wrong host")
                return
            if route.path == "/favicon.ico":
                self._send(204, "text/plain", b"")
                return
            if cfg.public_get and cfg.public_get(self, route):
                return
            if not self._token_ok(route.query):
                if route.path.endswith("/") or route.path == "/index.html":
                    self._send(403, "text/html; charset=utf-8", REFUSED_PAGE)
                else:
                    self._send(403, "text/plain", b"missing or wrong token")
                return
            found = cfg.route(route.path)
            if found:
                sheet, sub, base = found
                if sub == "/phone":
                    self._phone(base)
                else:
                    sheet.get(self, sub, route.query)
                return
            if cfg.hub_get and cfg.hub_get(self, route):
                return
            self._send(404, "text/plain", b"not found")

        def do_POST(self):
            from urllib.parse import urlparse
            route = urlparse(self.path)
            if not self._host_ok():
                self._send(421, "text/plain", b"wrong host")
                return
            if cfg.hub_admin and cfg.hub_admin(self, route):
                return
            if not self._token_ok(route.query):
                self._send(403, "text/plain", b"missing or wrong token")
                return
            found = cfg.route(route.path)
            if found:
                sheet, sub, _ = found
                sheet.post(self, sub, route.query)
                return
            if cfg.hub_post and cfg.hub_post(self, route):
                return
            self._send(404, "text/plain", b"")

        def log_message(self, *_):
            pass

    return Handler


class _Cfg:
    def __init__(self, **kw):
        self.scheme = "http"
        self.public_get = self.hub_get = self.hub_post = self.hub_admin = None
        self.__dict__.update(kw)


def allowed_hosts_for(host, public_host):
    hosts = {h for h in (host, public_host, "localhost", "127.0.0.1", "[::1]", "::1") if h}
    if public_host:
        hosts.add(public_host.split(".")[0])   # the short Tailscale name works too
    return hosts


def resolve_host(args, parser):
    if getattr(args, "phone", False):
        found = tailscale_address()
        if not found:
            parser.error("--phone needs Tailscale running; none found")
        args.host, ts_name = found
        args.public_host = args.public_host or ts_name
    elif getattr(args, "lan", False):
        ip = lan_address()
        if not ip:
            parser.error("--lan needs a network connection; no local address found")
        args.host = ip


# ---------------------------------------------------------------- the hub
# One long-running server for every thread. Sessions keep running the same command; when a hub is
# running, the command posts its sheet to the hub and waits for the answers instead of serving it.

def hub_dir():
    d = session_dir() / "hub"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    return d


def read_hub_info():
    """The running hub's address and keys, or None."""
    info = read_session(hub_dir() / "hub.json")
    if not info.get("port") or not info.get("admin"):
        return None
    try:
        os.kill(int(info.get("pid", 0)), 0)
    except (OSError, ValueError):
        return None
    return info


def hub_request(info, method, path, payload=None, timeout=5):
    import urllib.request
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(f"http://{info['host']}:{info['port']}{path}", data=data, method=method,
                                 headers={"Content-Type": "application/json", "X-Review-Admin": info["admin"]})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


# ---------------------------------------------------------------- phone notifications (Web Push)
# A push service only needs a signed note saying the message comes from this hub (VAPID, RFC 8292).
# The push carries no content; the hub's service worker asks the hub what is new and shows that.
# Python's standard library has no elliptic-curve signing, so ES256 (ECDSA on P-256) is done here.

_P256_P = 2 ** 256 - 2 ** 224 + 2 ** 192 + 2 ** 96 - 1
_P256_N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
_P256_G = (0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296,
           0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5)


def _ec_add(a, b):
    if a is None:
        return b
    if b is None:
        return a
    p = _P256_P
    if a[0] == b[0]:
        if (a[1] + b[1]) % p == 0:
            return None
        lam = (3 * a[0] * a[0] - 3) * pow(2 * a[1], p - 2, p) % p
    else:
        lam = (b[1] - a[1]) * pow(b[0] - a[0], p - 2, p) % p
    x = (lam * lam - a[0] - b[0]) % p
    return x, (lam * (a[0] - x) - a[1]) % p


def _ec_mul(k, point):
    result = None
    while k:
        if k & 1:
            result = _ec_add(result, point)
        point = _ec_add(point, point)
        k >>= 1
    return result


def _b64url(data):
    import base64
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def vapid_keys():
    """This hub's signing key, made once and kept with its other keys."""
    path = hub_dir() / "vapid.json"
    saved = read_session(path)
    if not saved.get("d"):
        d = secrets.randbelow(_P256_N - 1) + 1
        x, y = _ec_mul(d, _P256_G)
        saved = {"d": str(d), "public": _b64url(b"\x04" + x.to_bytes(32, "big") + y.to_bytes(32, "big"))}
        write_session(path, saved)
    return int(saved["d"]), saved["public"]


def es256_sign(d, message):
    z = int.from_bytes(hashlib.sha256(message).digest(), "big")
    while True:
        k = secrets.randbelow(_P256_N - 1) + 1
        r = _ec_mul(k, _P256_G)[0] % _P256_N
        s = pow(k, _P256_N - 2, _P256_N) * (z + r * d) % _P256_N
        if r and s:
            return r.to_bytes(32, "big") + s.to_bytes(32, "big")


def send_push(subscription, d, public):
    """Wake one subscribed device. Returns the push service's HTTP status (201 means delivered)."""
    import urllib.request
    from urllib.parse import urlparse
    endpoint = subscription["endpoint"]
    u = urlparse(endpoint)
    header = _b64url(json.dumps({"typ": "JWT", "alg": "ES256"}).encode())
    claims = _b64url(json.dumps({"aud": f"{u.scheme}://{u.netloc}", "exp": int(time.time()) + 12 * 3600,
                                 "sub": "https://github.com/imaan/review-sheet"}).encode())
    signing_input = f"{header}.{claims}".encode()
    jwt = f"{header}.{claims}.{_b64url(es256_sign(d, signing_input))}"
    req = urllib.request.Request(endpoint, data=b"", method="POST", headers={
        "Authorization": f"vapid t={jwt}, k={public}", "TTL": "86400", "Urgency": "high", "Content-Length": "0"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception:
        return 0


HUB_SW = """'use strict';
// Review Sheet hub service worker: shows a notification when the hub says a thread is waiting.
var KEY = new URL(self.location).searchParams.get('t') || '';
self.addEventListener('install', function () { self.skipWaiting(); });
self.addEventListener('activate', function (e) { e.waitUntil(self.clients.claim()); });
self.addEventListener('push', function (e) {
  e.waitUntil(fetch('/api/threads?t=' + encodeURIComponent(KEY), { cache: 'no-store' }).then(function (r) { return r.json(); }).then(function (d) {
    var now = d.now, waiting = d.threads.filter(function (t) { return t.state === 'waiting' && !(t.snoozed_until > now); });
    if (!waiting.length) return self.registration.showNotification('Review Sheet', { body: 'Notifications are on.', tag: 'review-sheet' });
    var t = waiting[0];
    var more = waiting.length > 1 ? ' ' + (waiting.length - 1) + ' more waiting.' : '';
    return self.registration.showNotification((t.source ? t.source + ': ' : '') + t.title, {
      body: t.cards + (t.cards === 1 ? ' card' : ' cards') + ' waiting for you.' + more, tag: 'thread-' + t.id,
      data: { url: '/t/' + t.id + '/?t=' + encodeURIComponent(KEY) } });
  }).catch(function () {
    return self.registration.showNotification('Review Sheet', { body: 'A thread is waiting for you.', tag: 'review-sheet' });
  }));
});
self.addEventListener('notificationclick', function (e) {
  e.notification.close();
  var url = (e.notification.data && e.notification.data.url) || '/?t=' + encodeURIComponent(KEY);
  e.waitUntil(self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then(function (list) {
    for (var i = 0; i < list.length; i++) { if ('navigate' in list[i]) return list[i].navigate(url).then(function (c) { return c && c.focus(); }); }
    return self.clients.openWindow(url);
  }));
});
""".encode()


class Hub:
    def __init__(self, token, admin, executor):
        self.token = token
        self.admin = admin
        self.executor = executor
        self.lock = threading.Lock()
        self.colour_lock = threading.Lock()
        self.sessions = {}   # Claude process id -> what its hooks last reported (busy, idle, listening, steps)
        self.path = hub_dir() / "threads.json"
        self.threads = {}    # id -> metadata, saved to disk
        self.sheets = {}     # id -> Sheet for the current round
        try:
            saved = json.loads(self.path.read_text())
            if isinstance(saved, dict):
                self.threads = saved
        except Exception:
            pass
        for t in self.threads.values():
            if t.get("state") == "waiting":
                t["state"] = "interrupted"   # its session will post it again when it notices
        self.push_path = hub_dir() / "push.json"
        self.subs = read_session(self.push_path).get("subs", [])

    PUSH_HOSTS = re.compile(r"^(fcm\.googleapis\.com|([a-z0-9-]+\.)*push\.apple\.com|([a-z0-9-]+\.)*push\.services\.mozilla\.com|"
                            r"([a-z0-9-]+\.)*notify\.windows\.com)$")

    def subscribe(self, sub):
        from urllib.parse import urlparse
        endpoint = str((sub or {}).get("endpoint", "")) if isinstance(sub, dict) else ""
        u = urlparse(endpoint)
        if u.scheme != "https" or not self.PUSH_HOSTS.match(u.hostname or "") or len(endpoint) > 2000:
            return False   # only real push services, never an arbitrary address
        with self.lock:
            self.subs = ([s for s in self.subs if s.get("endpoint") != endpoint] + [{"endpoint": endpoint}])[-10:]
            write_session(self.push_path, {"subs": self.subs})
        return True

    def notify(self):
        """Wake every subscribed phone or browser. Runs in the background; drops subscriptions that are gone."""
        def run():
            if not self.subs:
                return
            d, public = vapid_keys()
            subs = list(self.subs)
            with ThreadPoolExecutor(max_workers=max(1, len(subs))) as pool:
                codes = list(pool.map(lambda sub: send_push(sub, d, public), subs))
            dead = [sub["endpoint"] for sub, code in zip(subs, codes) if code in (401, 403, 404, 410)]
            if dead:
                with self.lock:
                    self.subs = [s for s in self.subs if s["endpoint"] not in dead]
                    write_session(self.push_path, {"subs": self.subs})
        threading.Thread(target=run, daemon=True).start()

    # Twelve evenly spaced hues. Each thread name keeps its colour for good, and a new name takes the hue
    # furthest from the ones other threads in the inbox already have, so two threads never look alike.
    HUES = list(range(0, 360, 30))

    def colour_for(self, name):
        import colorsys
        with self.colour_lock:
            path = hub_dir() / "colours.json"
            saved = read_session(path)
            if name not in saved:
                taken = {saved.get(t.get("source")) for t in list(self.threads.values()) if t.get("source") != name}
                taken = {int(i) for i in taken if i is not None}
                start = int(hashlib.sha256(name.encode()).hexdigest()[:4], 16) % len(self.HUES)
                order = [(start + i) % len(self.HUES) for i in range(len(self.HUES))]

                def gap(i):   # how far this hue sits from the nearest one already in the inbox
                    return min((min(abs(self.HUES[i] - self.HUES[j]), 360 - abs(self.HUES[i] - self.HUES[j]))
                                for j in taken), default=360)
                saved[name] = max(order, key=gap)
                write_session(path, saved)
            hue = self.HUES[int(saved[name]) % len(self.HUES)] / 360
        r, g, b = colorsys.hls_to_rgb(hue, 0.36, 0.5)
        return "#%02x%02x%02x" % (round(r * 255), round(g * 255), round(b * 255))

    @staticmethod
    def thread_id(items_file):
        return hashlib.sha256(str(Path(items_file).resolve()).encode()).hexdigest()[:10]

    def save(self):
        tmp = self.path.with_name("threads.json.tmp")
        tmp.write_text(json.dumps(self.threads))
        os.replace(tmp, self.path)

    def post(self, items_file, out, cwd, session=0):
        tid = self.thread_id(items_file)
        sheet = Sheet(items_file, out, cwd, self.executor, self.token, base=f"/t/{tid}", hub=True,
                      on_submit=self.answered, on_note=self.noted, session_alive=lambda: self.session_alive(tid),
                      session_info=lambda: self.session_info(tid),
                      colour_for=self.colour_for)
        spec = sheet.state["spec"]
        with self.lock:
            prior = self.threads.get(tid) or {}
            repost = prior.get("out") == str(Path(out).resolve()) and prior.get("state") in ("interrupted", "waiting")
            t = self.threads.setdefault(tid, {"id": tid, "created": time.time(), "history": []})
            t.update(items_file=str(Path(items_file).resolve()), out=str(Path(out).resolve()),
                     title=spec.get("title", ""), source=sheet.source(), colour=sheet.colour(),
                     round=sheet.round, cards=len(spec["items"]), state="waiting", updated=time.time(),
                     boot=sheet.boot, snoozed_until=0, session_pid=int(session or 0),
                     own_colour=bool(re.fullmatch(r"#[0-9a-fA-F]{6}", str(spec.get("color") or ""))))
            try:   # the hooks deliver only notes written after this round arrived
                with open(sheet.requests_path, "rb") as f:
                    t["requests_seen"] = sum(1 for _ in f)
            except OSError:
                t["requests_seen"] = 0
            t["requests"] = str(sheet.requests_path)
            t["text"] = " ".join([spec.get("title", ""), strip_html(spec.get("recap", ""))] +
                                 [" ".join((i.get("heading", ""), i.get("ask", ""), strip_html(i.get("body", ""))))
                                  for i in spec["items"]])[:12000]
            self.sheets[tid] = sheet
            self.save()
        if not repost:   # the same round posted again after a restart is not news
            self.notify()
        return tid, sheet

    def answered(self, sheet, answers):
        tid = self.thread_id(sheet.items_file)
        with self.lock:
            t = self.threads.get(tid)
            if not t:
                return
            spec = sheet.state["spec"]
            headings = {i["id"]: i.get("heading", "") for i in spec["items"]}
            t["history"] = (t.get("history") or [])[-30:] + [{
                "round": sheet.round, "title": spec.get("title", ""), "at": time.time(),
                "answers": [{"heading": headings.get(cid, cid), "verdict": a["verdict"], "comment": a["comment"]}
                            for cid, a in answers["items"].items()],
                "general": answers.get("general", ""),
            }]
            notes = " ".join(a["comment"] for a in answers["items"].values()) + " " + answers.get("general", "")
            t["notes"] = (t.get("notes", "") + " " + notes)[-8000:]
            t.update(state="working", updated=time.time(), answered_boot=sheet.boot)
            self.save()

    def session_alive(self, tid):
        pid = (self.threads.get(tid) or {}).get("session_pid") or 0
        if not pid:
            return True   # unknown, so assume it is there
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except OSError:
            pass
        return True

    def beat(self, data):
        """A session's hooks report in: busy after each step, idle when its turn ends."""
        pid = int(data.get("pid") or 0)
        if not pid:
            return
        with self.lock:
            s = self.sessions.setdefault(pid, {"steps": []})
            s["session_id"] = data.get("session_id") or s.get("session_id")
            s["cwd"] = data.get("cwd") or s.get("cwd")
            if data.get("event") == "stop":
                s["idle"] = True
            else:
                s["idle"] = False
                s["beat"] = time.time()
            if data.get("step"):
                s["steps"] = (s["steps"] + [{"at": time.time(), "text": str(data["step"])[:140]}])[-8:]
            if isinstance(data.get("todos"), list):
                s["todos"] = data["todos"][:30]
            for t in self.threads.values():
                if t.get("session_pid") == pid:
                    if s.get("session_id"):
                        t["session_id"] = s["session_id"]
                    if s.get("cwd"):
                        t["session_cwd"] = s["cwd"]

    def listen(self, data):
        """A session's watcher asks what to watch. Doing so marks the session as listening."""
        pid = int(data.get("pid") or 0)
        with self.lock:
            s = self.sessions.setdefault(pid, {"steps": []})
            s["listen"] = time.time()
            if data.get("session_id"):
                s["session_id"] = data["session_id"]
            out = []
            for t in self.threads.values():
                if not pid or t.get("session_pid") != pid or not t.get("items_file"):
                    continue
                items = Path(t["items_file"])   # threads from before the hooks don't record their notes file
                out.append({"id": t["id"], "title": t.get("title", ""), "items_file": t["items_file"],
                            "requests": t.get("requests") or str(items.with_name(items.stem + ".edit-requests.jsonl")),
                            "requests_seen": t.get("requests_seen")})
            return out

    def session_info(self, tid):
        """Is the session behind this thread working, idle and listening, or neither? Hooks report it."""
        t = self.threads.get(tid) or {}
        s = self.sessions.get(t.get("session_pid") or 0) or {}
        now = time.time()
        info = {"busy": bool(s.get("beat") and not s.get("idle") and now - s["beat"] < 180),
                "listening": bool(s.get("listen") and now - s["listen"] < 30),
                "steps": s.get("steps", [])[-5:], "todos": s.get("todos", [])}
        sid = t.get("session_id")
        if sid and re.fullmatch(r"[0-9a-fA-F-]{8,64}", str(sid)):
            info["resume"] = f"cd {shlex.quote(t.get('session_cwd') or str(Path.home()))} && claude --resume {sid}"
        return info

    def noted(self, sheet):
        """A note from the user: a finished thread goes back to Claude."""
        tid = self.thread_id(sheet.items_file)
        with self.lock:
            t = self.threads.get(tid)
            if t and t.get("state") == "finished":
                t.update(state="working", updated=time.time())
                self.save()

    def continue_thread(self, tid, text):
        """A note on a thread whose sheet is no longer loaded (after a hub restart).
        Returns None when its session has closed or its files are gone."""
        if not self.session_alive(tid):
            return None
        with self.lock:
            t = self.threads.get(tid)
            if not t or not t.get("items_file"):
                return False
            items = Path(t["items_file"])
            try:
                with open(items.with_name(items.stem + ".edit-requests.jsonl"), "a") as f:
                    f.write(json.dumps({"ts": time.time(), "card_id": "__note", "text": text}) + "\n")
            except OSError:
                return None
            if t.get("state") == "finished":
                t.update(state="working", updated=time.time())
            self.save()
        return True

    def finish(self, items_file):
        tid = self.thread_id(items_file)
        with self.lock:
            t = self.threads.get(tid)
            if not t:
                return False
            t.update(state="finished", updated=time.time())
            sheet = self.sheets.get(tid)
            if sheet:
                sheet.finished = True
            self.save()
        return True

    def snooze(self, tid, until):
        import math
        try:
            until = float(until or 0)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(until) or until < 0 or until > time.time() + 366 * 86400:
            return None
        with self.lock:
            t = self.threads.get(tid)
            if not t:
                return False
            t["snoozed_until"] = float(until or 0)
            self.save()
        return True

    def forget(self, tid):
        with self.lock:
            self.threads.pop(tid, None)
            self.sheets.pop(tid, None)
            self.save()

    def listing(self):
        with self.lock:
            out = []
            for t in self.threads.values():
                row = {k: t.get(k) for k in ("id", "title", "source", "colour", "round", "cards", "state",
                                             "updated", "snoozed_until", "text")}
                row["text"] = (t.get("text") or "") + " " + (t.get("notes") or "")
                if t.get("source") and not t.get("own_colour"):
                    row["colour"] = self.colour_for(t["source"])   # the hub's pick, even before its next round
                pid = t.get("session_pid") or 0
                alive = True
                if pid:
                    try:
                        os.kill(pid, 0)
                    except ProcessLookupError:
                        alive = False
                    except OSError:
                        pass
                row["session_closed"] = not alive
                row.update(self.session_info(t["id"]))
                row["live"] = t["id"] in self.sheets
                row["history"] = t.get("history", [])[-5:]
                out.append(row)
        out.sort(key=lambda r: -(r.get("updated") or 0))
        return out


def run_hub(args, parser):
    resolve_host(args, parser)
    info_old = read_hub_info()
    if info_old:
        print(f"A hub is already running at {info_old.get('url')}", flush=True)
        return   # a clean exit, so a login item does not keep relaunching
    saved = read_session(hub_dir() / "keys.json")
    token = saved.get("token") if len(saved.get("token", "")) >= 16 else secrets.token_urlsafe(18)
    admin = saved.get("admin") if len(saved.get("admin", "")) >= 16 else secrets.token_urlsafe(24)
    port = args.port or saved.get("port") or 0
    executor = ThreadPoolExecutor(max_workers=3)
    vapid_keys()   # made once here, so two first notifications cannot race to create it
    hub = Hub(token, admin, executor)
    cfg = _Cfg(host=args.host, token=token, allowed_hosts=allowed_hosts_for(args.host, args.public_host))

    def route(path):
        m = re.match(r"^/t/([0-9a-f]{10})(/.*)?$", path)
        if not m:
            return None
        sheet = hub.sheets.get(m.group(1))
        if not sheet:
            return None
        return sheet, m.group(2) or "/", f"/t/{m.group(1)}"

    def public_get(h, route_):
        if route_.path == "/" and not h._token_ok(route_.query):
            h._send(200, "text/html; charset=utf-8", HUB_BOOT_PAGE, {"Cache-Control": "no-store"})
            return True
        if route_.path == "/icon.svg":
            h._send(200, "image/svg+xml", HUB_ICON, {"Cache-Control": "max-age=86400"})
            return True
        return False

    def hub_get(h, route_):
        if route_.path in ("/", "/index.html"):
            h._send(200, "text/html; charset=utf-8",
                    HUB_PAGE.replace("__TOKEN__", json.dumps(token)).replace("__KEY__", token)
                    .replace("__VERSION__", HUB_VERSION).encode(),
                    {"Cache-Control": "no-store"})
            return True
        if route_.path == "/manifest.webmanifest":
            # Behind the key, so the home screen icon can open straight into the inbox with it.
            # A home screen app on an iPhone keeps its own storage, apart from Safari's.
            man = json.loads(HUB_MANIFEST)
            man["start_url"] = "/?t=" + token
            h._send(200, "application/manifest+json", json.dumps(man).encode())
            return True
        if route_.path == "/sw.js":
            h._send(200, "text/javascript; charset=utf-8", HUB_SW, {"Cache-Control": "no-store", "Service-Worker-Allowed": "/"})
            return True
        if route_.path == "/api/push/key":
            h._send(200, "application/json", json.dumps({"key": vapid_keys()[1]}).encode())
            return True
        if route_.path == "/api/threads":
            h._send(200, "application/json", json.dumps({"threads": hub.listing(), "now": time.time(),
                                                         "version": HUB_VERSION}).encode(),
                    {"Cache-Control": "no-store"})
            return True
        if route_.path == "/phone":
            h._phone("")
            return True
        m = re.match(r"^/t/([0-9a-f]{10})(/.*)?$", route_.path)
        if m and m.group(1) in hub.threads:
            # A thread whose sheet is not loaded (the hub restarted, or the review finished long ago).
            t = hub.threads[m.group(1)]
            if (m.group(2) or "/") == "/status":
                body = {"boot": "none", "finished": t.get("state") == "finished"}
                h._send(200, "application/json", json.dumps(body).encode())
            else:
                h._send(200, "text/html; charset=utf-8", THREAD_GONE_PAGE.replace("__TOKEN__", token).encode())
            return True
        return False

    practice = {"proc": None}

    def hub_post(h, route_):
        raw = h._body(64 * 1024)
        try:
            data = json.loads(raw) if raw else {}
        except ValueError:
            data = {}
        if route_.path == "/api/snooze":
            ok = hub.snooze(str(data.get("id", "")), data.get("until", 0))
            h._send(400 if ok is None else 200 if ok else 404, "application/json", json.dumps({"ok": bool(ok)}).encode())
            return True
        if route_.path == "/api/push/subscribe":
            ok = hub.subscribe(data.get("subscription"))
            if ok:
                hub.notify()   # a first notification confirms it works
            h._send(200 if ok else 400, "application/json", json.dumps({"ok": ok}).encode())
            return True
        if route_.path == "/api/practice":
            # Start a pretend session that sends a practice thread, unless one is already running.
            if practice["proc"] is None or practice["proc"].poll() is not None:
                practice["proc"] = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--practice"],
                                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                                    cwd=str(hub_dir()))
            h._send(200, "application/json", b'{"ok": true}')
            return True
        if route_.path == "/api/continue":
            text = str(data.get("text") or "").strip()[:20000]
            ok = hub.continue_thread(str(data.get("id", "")), text) if text else False
            if ok is None:
                h._send(410, "application/json", json.dumps({"ok": False, "error": "That session has closed, so nothing can reach it. Start it again from its terminal."}).encode())
            else:
                h._send(200 if ok else 400, "application/json", json.dumps({"ok": ok}).encode())
            return True
        if route_.path == "/api/forget":
            hub.forget(str(data.get("id", "")))
            h._send(200, "application/json", b'{"ok": true}')
            return True
        return False

    def hub_admin(h, route_):
        """Sessions on this computer post sheets here. Needs the admin key, which only this user can read."""
        if not route_.path.startswith("/api/admin/"):
            return False
        if not secrets.compare_digest(h.headers.get("X-Review-Admin", ""), admin):
            h._send(403, "text/plain", b"admin key needed")
            return True
        raw = h._body(64 * 1024)
        try:
            data = json.loads(raw) if raw else {}
        except ValueError:
            data = {}
        try:
            if route_.path == "/api/admin/ping":
                h._send(200, "application/json", b'{"ok": true}')
            elif route_.path == "/api/admin/post":
                tid, sheet = hub.post(data["items_file"], data["out"], data.get("cwd") or str(Path.home()),
                                      data.get("session_pid") or 0)
                body = {"id": tid, "url": f"{base_url}/t/{tid}/?t={token}", "boot": sheet.boot,
                        "requests": str(sheet.requests_path), "attachments": str(sheet.attach_dir)}
                h._send(200, "application/json", json.dumps(body).encode())
            elif route_.path == "/api/admin/thread":
                tid = str(data.get("id", ""))
                t = hub.threads.get(tid)
                sheet = hub.sheets.get(tid)
                body = {"exists": bool(t), "boot": sheet.boot if sheet else None,
                        "submitted": bool(sheet and sheet.submitted and sheet.boot == data.get("boot"))}
                h._send(200, "application/json", json.dumps(body).encode())
            elif route_.path == "/api/admin/beat":
                hub.beat(data)
                h._send(200, "application/json", b'{"ok": true}')
            elif route_.path == "/api/admin/listen":
                h._send(200, "application/json", json.dumps({"threads": hub.listen(data)}).encode())
            elif route_.path == "/api/admin/finish":
                ok = hub.finish(data["items_file"])
                h._send(200, "application/json", json.dumps({"ok": ok}).encode())
            else:
                h._send(404, "text/plain", b"")
        except Exception as e:   # a bad items file must not take the hub down
            h._send(400, "application/json", json.dumps({"error": str(e)[:300]}).encode())
        return True

    cfg.route, cfg.public_get, cfg.hub_get, cfg.hub_post, cfg.hub_admin = route, public_get, hub_get, hub_post, hub_admin
    server = None
    for _ in range(40):   # keep the same port across restarts, so phones and open pages find it again
        try:
            server = ThreadingHTTPServer((args.host, port), make_handler(cfg))
            break
        except OSError:
            if not port:
                raise
            time.sleep(0.25)
    if server is None:
        if args.secure:   # Tailscale forwards to this exact port; moving would break the secure link silently
            sys.exit(f"Port {port} is busy, so the hub cannot start on the address Tailscale forwards to.")
        server = ThreadingHTTPServer((args.host, 0), make_handler(cfg))
    server.daemon_threads = True
    port = server.server_address[1]
    write_session(hub_dir() / "keys.json", {"token": token, "admin": admin, "port": port})
    base_url = f"http://{args.public_host or args.host}:{port}"
    if args.secure:
        # Tailscale's private HTTPS (tailscale serve) forwards only to this computer's own address,
        # so listen there too, then publish the hub at https://<this computer's Tailscale name>/.
        if args.host not in ("127.0.0.1", "localhost"):
            local = None
            for _ in range(40):
                try:
                    local = ThreadingHTTPServer(("127.0.0.1", port), make_handler(cfg))
                    break
                except OSError:
                    time.sleep(0.25)
            if local is None:
                sys.exit(f"Port {port} is busy on this computer's own address, which Tailscale HTTPS forwards to.")
            local.daemon_threads = True
            threading.Thread(target=local.serve_forever, daemon=True).start()
        # --install-hub sets up `tailscale serve`; it persists, and it cannot be set up from a login item.
        if args.public_host:
            base_url = f"https://{args.public_host}"
            cfg.scheme = "https"
    url = f"{base_url}/?t={token}"
    write_session(hub_dir() / "hub.json", {"host": args.host, "port": port, "admin": admin, "token": token,
                                           "pid": os.getpid(), "url": url, "base": base_url})
    print(f"Review Sheet hub at {url}", flush=True)
    if args.open:
        open_in_browser(url)
    try:
        server.serve_forever()
    finally:
        try:
            (hub_dir() / "hub.json").unlink()
        except OSError:
            pass


def session_pid():
    """The process id of the agent session (Claude Code, Codex) this command runs under, or 0.
    The hub uses it to tell a thread Claude is working on from one whose session has closed."""
    if os.environ.get("REVIEW_SHEET_SESSION_PID"):   # for tests
        return int(os.environ["REVIEW_SHEET_SESSION_PID"])
    pid = os.getppid()
    for _ in range(12):
        try:
            out = subprocess.run(["ps", "-o", "ppid=,comm=", "-p", str(pid)], capture_output=True, text=True, timeout=5).stdout.strip()
        except Exception:
            return 0
        if not out:
            return 0
        ppid, comm = out.split(None, 1)
        if re.search(r"(^|/)(claude|codex)\b", comm, re.I):
            return pid
        pid = int(ppid)
        if pid <= 1:
            return 0
    return 0


def process_cwd(pid):
    """The working folder of a process (macOS and Linux), or None."""
    if not pid:
        return None
    try:
        link = Path(f"/proc/{pid}/cwd")
        if link.exists():
            return str(link.resolve())
        out = subprocess.run(["lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"], capture_output=True, text=True, timeout=5).stdout
        for line in out.splitlines():
            if line.startswith("n/"):
                return line[1:]
    except Exception:
        pass
    return None


def post_to_hub(info, args):
    """Client mode: hand this sheet to the running hub and wait for the answers, like a standalone server would."""
    spid = session_pid()
    # Name the thread after the folder the agent session works in, not the scratch folder the sheet sits in.
    payload = {"items_file": str(args.items_file.resolve()), "out": str(args.out.resolve()),
               "cwd": process_cwd(spid) or str(Path.cwd()), "session_pid": spid}
    before = args.out.stat().st_mtime if args.out.exists() else 0
    res = hub_request(info, "POST", "/api/admin/post", payload, timeout=30)
    if "error" in res:
        raise RuntimeError(res["error"])
    print(f"Review cards at {res['url']}", flush=True)
    print(f"Edit requests land in {res['requests']}", flush=True)
    try:
        hooked = "hub_hooks.py" in hook_settings_path().read_text()
    except OSError:
        hooked = False
    if hooked:
        print("Notes and edit requests wake this session by themselves, so no listener is needed.", flush=True)
    print(f"Attachments land in {res['attachments']}", flush=True)
    if args.open:
        open_in_browser(res["url"])
    tid, boot, misses = res["id"], res["boot"], 0

    def answered():
        return args.out.exists() and args.out.stat().st_mtime > before

    while True:
        time.sleep(1.5)
        if answered():
            break
        try:
            st = hub_request(info, "POST", "/api/admin/thread", {"id": tid, "boot": boot})
            misses = 0
        except Exception:
            misses += 1
            new = read_hub_info()
            if new:
                info = new
            elif misses >= 40:   # about a minute with no hub at all
                sys.exit("The Review Sheet hub stopped and did not come back. Run the same command again to serve "
                         "the sheet on its own.")
            if misses % 20 == 1:
                print("Lost the connection to the hub; waiting for it to come back.", flush=True)
            continue
        if st.get("submitted"):
            break
        if st.get("boot") is None:
            # The hub restarted and lost the sheet; post it again so the user still sees it.
            res = hub_request(info, "POST", "/api/admin/post", payload, timeout=30)
            boot = res["boot"]
        elif st.get("boot") != boot:
            sys.exit("Another run of this sheet replaced this one; that run will collect the answers.")
    print(f"Comments written to {args.out}", flush=True)


HUB_VERSION = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()[:12]

PRACTICE_ROUNDS = [
    {"title": "Practice thread", "source": "practice", "color": "#5b6470",
     "recap": "<p>A pretend session sent this so you can try the hub. Nothing here is real or kept.</p>",
     "items": [
         {"id": "answer", "heading": "This is a practice card",
          "body": "<p>Nothing here is real. Press any answer, add a note or a photo if you like, then move on.</p>",
          "ask": "Pick any answer."},
         {"id": "send", "heading": "Then send it",
          "body": "<p>On the last card, press Send. The thread locks, and on a computer its pane closes. A few seconds later the pretend session sends round 2, and your phone buzzes if notifications are on.</p>"},
     ]},
    {"title": "Practice thread, round 2", "source": "practice", "color": "#5b6470",
     "recap": "<p>You sent round 1, and the pretend session made this round a few seconds later. Send it and the thread finishes.</p>",
     "items": [
         {"id": "answer", "heading": "This card changed since round 1",
          "body": "<p>Text that changed since your last round is highlighted, so you only need to read what is new.</p>",
          "ask": "Send this round to finish the practice."},
     ]},
]


def run_practice():
    """A pretend session: sends a practice thread to the hub, waits for each answer, then finishes."""
    import types
    d = hub_dir() / "practice"
    d.mkdir(parents=True, exist_ok=True)
    items = d / "items.json"
    for n, spec in enumerate(PRACTICE_ROUNDS, 1):
        info = read_hub_info()
        if not info:
            return
        items.write_text(json.dumps(spec))
        out = d / f"round{n}.json"
        if out.exists():
            out.unlink()
        post_to_hub(info, types.SimpleNamespace(items_file=items, out=out, open=False))
        time.sleep(6)   # "Claude is working"
    info = read_hub_info()
    if info:
        hub_request(info, "POST", "/api/admin/finish", {"items_file": str(items.resolve())})


def install_hub(args):
    """Start the hub now and at every login (macOS launch agent)."""
    if sys.platform != "darwin":
        print("Automatic start is only set up on macOS. Run serve_review_cards.py --hub yourself instead.")
        return
    label = "co.review-sheet.hub"
    plist = Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"
    argv = [sys.executable, str(Path(__file__).resolve()), "--hub"]
    if args.lan:
        argv.append("--lan")
    if args.phone:
        # Look the Tailscale address up now. It stays the same for this computer, and the Tailscale command
        # does not always answer from a login item. Until Tailscale is up the hub fails and launchd retries.
        found = tailscale_address()
        if not found:
            print("Tailscale is not running, so --phone cannot be set up. Start Tailscale and try again.")
            return
        argv += ["--host", found[0], "--public-host", found[1]]
    if not (args.lan or args.phone) and args.host != "127.0.0.1":
        argv += ["--host", args.host]
    if args.public_host:
        argv += ["--public-host", args.public_host]
    if args.port:
        argv += ["--port", str(args.port)]
    if args.secure:
        argv.append("--secure")
    log = Path.home() / "Library" / "Logs" / "review-sheet-hub.log"
    port = args.port or read_session(hub_dir() / "keys.json").get("port")
    if args.secure and not port:
        port = 0
        with socket.socket() as probe:   # choose the port now, so Tailscale can forward to it
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        argv += ["--port", str(port)]
    if args.secure:
        ts = shutil.which("tailscale") or "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
        res = subprocess.run([ts, "serve", "--bg", f"http://127.0.0.1:{port}"], capture_output=True, text=True, timeout=30)
        if res.returncode != 0:
            print("Could not set up Tailscale HTTPS: " + (res.stderr or res.stdout).strip()[:300])
    import plistlib
    plist.parent.mkdir(parents=True, exist_ok=True)
    with open(plist, "wb") as f:
        plistlib.dump({"Label": label, "ProgramArguments": argv, "RunAtLoad": True,
                       "KeepAlive": {"SuccessfulExit": False}, "StandardOutPath": str(log),
                       "StandardErrorPath": str(log), "EnvironmentVariables": {"PATH": os.environ.get("PATH", "")}}, f)
    uid = os.getuid()
    old = read_hub_info()
    subprocess.run(["launchctl", "bootout", f"gui/{uid}/{label}"], capture_output=True)
    for _ in range(40):   # wait until the old copy has fully stopped
        if subprocess.run(["launchctl", "print", f"gui/{uid}/{label}"], capture_output=True).returncode != 0:
            break
        time.sleep(0.25)
    subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(plist)], check=False)
    for _ in range(40):
        info = read_hub_info()
        if info and (not old or info.get("pid") != old.get("pid")):
            print(f"The hub is running and starts at every login. Open it at {info['url']}")
            return
        time.sleep(0.25)
    print(f"The hub did not start; see {log}")


HOOK_SCRIPT = Path(__file__).resolve().with_name("hub_hooks.py")


def hook_settings_path():
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "settings.json"


def _without_our_hooks(hooks):
    """The settings' hooks with this tool's entries taken out, leaving every other tool's alone."""
    out = {}
    for event, groups in (hooks or {}).items():
        kept = []
        for g in groups if isinstance(groups, list) else []:
            inner = [h for h in g.get("hooks", []) if "hub_hooks.py" not in str(h.get("command", ""))]
            if inner:
                kept.append(dict(g, hooks=inner))
            elif not g.get("hooks"):
                kept.append(g)
        if kept:
            out[event] = kept
    return out


def install_hooks(quiet=False):
    """Add the hub's hooks to Claude Code's user settings, so every session reports in and hears notes."""
    path = hook_settings_path()
    try:
        settings = json.loads(path.read_text()) if path.exists() else {}
    except ValueError:
        print(f"Could not read {path}, so the hooks were not added. Fix the file and run --install-hooks again.")
        return False
    py = shlex.quote(sys.executable)
    script = shlex.quote(str(HOOK_SCRIPT))
    beat = {"type": "command", "command": f"{py} {script} beat", "async": True, "timeout": 10}
    watch = {"type": "command", "command": f"{py} {script} watch", "async": True, "asyncRewake": True, "timeout": 86400}
    hooks = _without_our_hooks(settings.get("hooks"))
    hooks.setdefault("PostToolUse", []).append({"matcher": "*", "hooks": [beat]})
    hooks.setdefault("UserPromptSubmit", []).append({"hooks": [beat]})
    hooks.setdefault("SessionStart", []).append({"hooks": [watch]})
    hooks.setdefault("Stop", []).append({"hooks": [watch]})
    settings["hooks"] = hooks
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        shutil.copy2(path, path.with_name(path.name + ".before-review-sheet"))
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(settings, indent=2) + "\n")
    os.replace(tmp, path)
    if not quiet:
        print(f"Hooks added to {path}. Every Claude Code session now tells the hub when it is working, and wakes up for your notes.")
    return True


def uninstall_hooks():
    path = hook_settings_path()
    try:
        settings = json.loads(path.read_text())
    except (OSError, ValueError):
        return
    settings["hooks"] = _without_our_hooks(settings.get("hooks"))
    if not settings["hooks"]:
        settings.pop("hooks")
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(settings, indent=2) + "\n")
    os.replace(tmp, path)
    print(f"Hooks removed from {path}.")


def uninstall_hub():
    label = "co.review-sheet.hub"
    plist = Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"
    subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{label}"], capture_output=True)
    if plist.exists():
        plist.unlink()
    print("The hub is stopped and no longer starts at login.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("items_file", type=Path, nargs="?")
    parser.add_argument("--out", type=Path, help="where the answers are written when the user presses Send")
    parser.add_argument("--finish", action="store_true",
                        help="tell a page left open on this sheet that there are no more rounds, then exit")
    parser.add_argument("--port", type=int, default=0, help="0 = pick a free port")
    parser.add_argument("--open", action="store_true", help="open the browser")
    parser.add_argument("--host", default="127.0.0.1", help="address to listen on, e.g. the Tailscale IP so a phone can open the sheet")
    parser.add_argument("--public-host", default=None, help="hostname to print in the URL, e.g. the Tailscale machine name")
    parser.add_argument("--lan", action="store_true",
                        help="listen on this computer's home network address so a phone on the same Wi-Fi can open the sheet")
    parser.add_argument("--phone", action="store_true",
                        help="listen on this Mac's Tailscale address and print its Tailscale name, so one link works on the Mac and the phone")
    parser.add_argument("--hub", action="store_true", help="run the hub: one link for every thread")
    parser.add_argument("--install-hub", action="store_true", help="start the hub now and at every login (macOS)")
    parser.add_argument("--uninstall-hub", action="store_true", help="stop the hub and remove it from login")
    parser.add_argument("--install-hooks", action="store_true",
                        help="add Claude Code hooks so sessions report to the hub and wake for notes (done by --install-hub)")
    parser.add_argument("--uninstall-hooks", action="store_true", help="remove those hooks")
    parser.add_argument("--standalone", action="store_true", help="serve this sheet on its own even when a hub is running")
    parser.add_argument("--practice", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--secure", action="store_true",
                        help="with --hub and --phone, also serve the hub on Tailscale's private HTTPS (needed for phone notifications)")
    args = parser.parse_args()
    if args.install_hub:
        install_hub(args)
        install_hooks()
        return
    if args.install_hooks:
        install_hooks()
        return
    if args.uninstall_hooks:
        uninstall_hooks()
        return
    if args.uninstall_hub:
        uninstall_hub()
        uninstall_hooks()
        return
    if args.hub:
        run_hub(args, parser)
        return
    if args.practice:
        run_practice()
        return
    if not args.items_file:
        parser.error("an items file is needed")
    info = None if args.standalone else read_hub_info()
    plist = Path.home() / "Library" / "LaunchAgents" / "co.review-sheet.hub.plist"
    if info is None and not args.standalone and plist.exists():
        # The hub is installed but not answering yet (restarting, or the computer just woke). Give it a moment.
        for _ in range(60):
            time.sleep(0.25)
            info = read_hub_info()
            if info:
                break
    if args.finish:
        if info:
            ok = hub_request(info, "POST", "/api/admin/finish", {"items_file": str(args.items_file.resolve())}).get("ok")
            print("Told the open page the review is finished." if ok else "No open review at this link; nothing to tell.", flush=True)
            return
        serve_finished(args)
        return
    if not args.out:
        parser.error("--out is required")
    if info:
        try:
            post_to_hub(info, args)
            return
        except Exception as e:
            print(f"The hub did not take the sheet ({e}); serving it on its own instead.", flush=True)
    resolve_host(args, parser)

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    # Every round of one sheet reuses the same port and key, so the link never changes and a page
    # left open after Send can load the next round by itself.
    global TOKEN
    session_path = session_file(args.items_file)
    session = read_session(session_path)
    if time.time() - session.get("created", 0) < SESSION_KEY_LIFETIME and len(session.get("token", "")) >= 16:
        TOKEN = session["token"]
    else:
        session = {"created": time.time()}

    executor = ThreadPoolExecutor(max_workers=3)
    done = threading.Event()
    sheet = Sheet(args.items_file, args.out, Path.cwd(), executor, TOKEN,
                  on_submit=lambda s, a: done.set())
    cfg = _Cfg(host=args.host, token=TOKEN, allowed_hosts=allowed_hosts_for(args.host, args.public_host),
               route=lambda path: (sheet, path, ""))

    server = None
    saved_port = session.get("port") if session.get("host") == args.host else None
    if args.port == 0 and isinstance(saved_port, int):
        for _ in range(20):   # the previous round's server may still be closing
            try:
                server = ThreadingHTTPServer((args.host, saved_port), make_handler(cfg))
                break
            except OSError:
                time.sleep(0.25)
    if server is None:
        server = ThreadingHTTPServer((args.host, args.port), make_handler(cfg))
    write_session(session_path, {"token": TOKEN, "port": server.server_address[1], "host": args.host,
                                 "created": session.get("created", time.time())})
    url = f"http://{args.public_host or args.host}:{server.server_address[1]}/?t={TOKEN}"
    print(f"Review cards at {url}", flush=True)
    print(f"Edit requests land in {sheet.requests_path}", flush=True)
    print(f"Attachments land in {sheet.attach_dir}", flush=True)
    if args.open:
        open_in_browser(url)
    threading.Thread(target=lambda: (done.wait(), time.sleep(0.5), server.shutdown()), daemon=True).start()
    server.serve_forever()
    executor.shutdown(wait=False)
    print(f"Comments written to {args.out}", flush=True)


if __name__ == "__main__":
    main()
