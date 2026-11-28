#!/usr/bin/env python3
"""End-to-end check of card mode with no browser and no network.

Starts the server on the example sheet, uploads an image and a PDF, sends an
edit request, submits answers and checks what lands on disk.

    python3 tests/smoke_test.py
"""
import json
import os
import re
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


def call(url, data=None, ctype="application/json", token=True, headers=None):
    if token and TOKEN:
        url += ("&" if "?" in url else "?") + "t=" + TOKEN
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
    env = dict(os.environ, REVIEW_SHEET_TTS="browser")
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "serve_review_cards.py"), str(items), "--out", str(out)],
        stdout=subprocess.PIPE, text=True, env=env,
    )
    try:
        line = proc.stdout.readline()
        m = re.search(r"(http://\S+/)", line)
        assert m, f"no URL printed: {line!r}"
        base = m.group(1)

        global TOKEN
        status, page = call(base)
        assert status == 200 and b"Morning commute film" in page, "page did not render"
        assert b"$" + b"narr_json" not in page, "template left a placeholder"
        TOKEN = re.search(rb'var TOKEN = "([^"]+)"', page).group(1).decode()

        assert status_of(base + "status", token=False) == 403, "status served without the token"
        assert status_of(base + "submit", b"{}", token=False) == 403, "submit accepted without the token"
        assert status_of(base + "status", headers={"Host": "evil.example"}) == 421, "wrong Host accepted"
        assert status_of(base + "status") == 200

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
                                  "attachments": [img["path"], pdf["path"], str(items)]}},
            "general": "", "general_attachments": ["/etc/hosts"], "submitted": True,
        }
        call(base + "submit", json.dumps(answers).encode())
        proc.wait(timeout=10)
        saved = json.loads(out.read_text())
        assert saved["items"]["opening"]["attachments"] == [img["path"], pdf["path"]], "outside path kept"
        assert "general_attachments" not in saved, "outside path kept"
        print(f"ok  (files in {work})")
    finally:
        if proc.poll() is None:
            proc.kill()


if __name__ == "__main__":
    main()
