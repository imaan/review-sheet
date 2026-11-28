#!/usr/bin/env python3
"""End-to-end check of card mode with no browser and no network.

Starts the server on the example sheet, uploads an image and a PDF, sends an
edit request, submits answers and checks what lands on disk.

    python3 tests/smoke_test.py
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PNG_1PX = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
    "1f15c4890000000d4944415478da63f8cfc0f01f0005000201a0e2b0a2"
    "0000000049454e44ae426082"
)


TOKEN = ""
BOOT = ""


def call(url, data=None, ctype="application/json", token=True, headers=None):
    if token and TOKEN:
        url += ("&" if "?" in url else "?") + "t=" + TOKEN + "&b=" + BOOT
    h = dict(headers or {})
    if data is not None:
        h["Content-Type"] = ctype
    req = urllib.request.Request(url, data=data, headers=h)
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.status, r.read()


def status_of(*a, **kw):
    try:
        return call(*a, **kw)[0]
    except urllib.error.HTTPError as e:
        return e.code


def main():
    work = Path(tempfile.mkdtemp(prefix="review-sheet-test-"))
    items = work / "items.json"
    items.write_text((ROOT / "examples" / "commute-film.json").read_text())
    out = work / "round1.json"
    env = dict(os.environ, REVIEW_SHEET_TTS="browser", HOME=str(work))   # never reach a real hub
    def start(out_file):
        p = subprocess.Popen(
            [sys.executable, str(ROOT / "serve_review_cards.py"), str(items), "--out", str(out_file)],
            stdout=subprocess.PIPE, text=True, env=env,
        )
        line = p.stdout.readline()
        m = re.search(r"(http://\S+/)\?t=(\S+)", line)
        assert m, f"no URL printed: {line!r}"
        return p, m.group(1), m.group(2)

    proc, base, token = start(out)
    proc2 = None
    try:
        global TOKEN
        TOKEN = token
        status, page = call(base)
        assert status == 200 and b"Morning commute film" in page, "page did not render"
        assert b"$" + b"narr_json" not in page, "template left a placeholder"
        assert TOKEN.encode() in page
        if shutil.which("node"):   # catch a broken page script before a browser does
            js = re.findall(rb"<script>(.*?)</script>", page, re.S)[-1]
            check = subprocess.run(["node", "-e", "new Function(require('fs').readFileSync(0, 'utf8'))"],
                                   input=js, capture_output=True)
            assert check.returncode == 0, "page script has a syntax error: " + check.stderr.decode()[:300]

        assert status_of(base, token=False) == 403, "page served without the token"
        assert status_of(base + "status", token=False) == 403, "status served without the token"
        assert status_of(base + "submit", b"{}", token=False) == 403, "submit accepted without the token"
        assert status_of(base + "status", headers={"Host": "evil.example"}) == 421, "wrong Host accepted"
        assert status_of(base + "status") == 200
        _, raw = call(base + "phone")
        assert json.loads(raw)["url"] is None, "offered a phone link for a local-only address"
        global BOOT
        BOOT = boot1 = json.loads(call(base + "status")[1])["boot"]
        BOOT = "earlier-round"
        assert status_of(base + "upload?card=x&name=y.png", PNG_1PX, "image/png") == 409, "write from another round accepted"
        BOOT = boot1

        _, raw = call(base + "upload?card=opening&name=frame.png", PNG_1PX, "image/png")
        img = json.loads(raw)
        _, raw = call(base + "upload?card=opening&name=shot%20list.pdf", b"%PDF-1.4 test", "application/pdf")
        pdf = json.loads(raw)
        assert Path(img["path"]).read_bytes() == PNG_1PX, "image not stored"
        assert pdf["name"] == "opening-shot-list.pdf", pdf["name"]

        _, raw = call(base + "upload?card=..%2F..%2Fescape&name=..%2F..%2Fx.png", PNG_1PX, "image/png")
        escaped = Path(json.loads(raw)["path"])
        assert escaped.parent == out.with_name("round1.attachments").resolve(), "upload escaped its folder"

        assert status_of(base + "attachment/..%2Fitems.json") == 404, "attachment route left its folder"
        assert status_of(base + "upload-remove", b"not json") == 400

        call(base + "request-edit", json.dumps({"card_id": "voice", "text": "Shorter", "attachments": [img["path"]]}).encode())
        req_line = json.loads((work / "items.edit-requests.jsonl").read_text().splitlines()[-1])
        assert req_line["card_id"] == "voice" and req_line["attachments"] == [img["path"]]

        answers = {
            "items": {"opening": {"verdict": "change", "comment": "See photo",
                                  "attachments": [img["path"], pdf["path"], str(items)]},
                      "not-a-card": {"verdict": "drop", "comment": "injected"}},
            "general": "", "general_attachments": ["/etc/hosts"], "submitted": True,
        }
        call(base + "submit", json.dumps(answers).encode())
        proc.wait(timeout=10)
        saved = json.loads(out.read_text())
        assert saved["items"]["opening"]["attachments"] == [img["path"], pdf["path"]], "outside path kept"
        assert "general_attachments" not in saved, "outside path kept"
        assert "not-a-card" not in saved["items"], "unknown card kept"

        # The next round comes back at the same link, so a page left open can find it.
        proc2, base2, token2 = start(work / "round2.json")
        assert (base2, token2) == (base, token), "next round moved to a new link"
        boot2 = json.loads(call(base + "status")[1])["boot"]
        assert boot2 != boot1
        assert status_of(base + "submit", json.dumps(answers).encode()) == 409, "stale page could submit to the next round"

        # When Claude is done, --finish tells the waiting page at the same link.
        proc2.kill(); proc2.wait()
        proc2 = subprocess.Popen([sys.executable, str(ROOT / "serve_review_cards.py"), str(items), "--finish"],
                                 stdout=subprocess.PIPE, text=True, env=env)
        assert "finished" in proc2.stdout.readline()
        assert json.loads(call(base + "status")[1]).get("finished") is True, "finish not announced"
        print(f"ok  (files in {work})")
    finally:
        for p in (proc, proc2):
            if p and p.poll() is None:
                p.kill()


if __name__ == "__main__":
    main()
