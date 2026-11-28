#!/usr/bin/env python3
"""Check the MCP server against a throwaway hub: list tools, send a sheet, answer it, read the answers, finish.

    python3 tests/mcp_test.py
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def main():
    work = Path(tempfile.mkdtemp(prefix="review-mcp-test-"))
    env = dict(os.environ, HOME=str(work), REVIEW_SHEET_TTS="browser")
    hub = subprocess.Popen([sys.executable, str(ROOT / "serve_review_cards.py"), "--hub"],
                           stdout=subprocess.PIPE, text=True, env=env, cwd=work)
    mcp = subprocess.Popen([sys.executable, str(ROOT / "mcp_server.py")], stdin=subprocess.PIPE,
                           stdout=subprocess.PIPE, text=True, env=env)
    try:
        token = re.search(r"/\?t=(\S+)", hub.stdout.readline()).group(1)
        n = [0]

        def call(method, params=None):
            n[0] += 1
            mcp.stdin.write(json.dumps({"jsonrpc": "2.0", "id": n[0], "method": method, "params": params or {}}) + "\n")
            mcp.stdin.flush()
            return json.loads(mcp.stdout.readline())

        init = call("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test"}})
        assert init["result"]["capabilities"]["tools"] == {}
        mcp.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        names = [t["name"] for t in call("tools/list")["result"]["tools"]]
        assert names == ["send_review_sheet", "wait_for_answers", "finish_review"], names

        sent = call("tools/call", {"name": "send_review_sheet", "arguments": {
            "thread": "pricing page", "title": "Two layouts", "source": "pricing",
            "items": [{"id": "a", "heading": "Monthly first", "body": "<p>Lead with the monthly price.</p>"},
                      {"id": "b", "heading": "Yearly first", "body": "<p>Lead with the yearly saving.</p>"}]}})["result"]
        assert not sent["isError"], sent
        url = re.search(r"Link: (\S+)", sent["content"][0]["text"]).group(1)
        base = url.split("/?t=")[0]

        waiting = call("tools/call", {"name": "wait_for_answers", "arguments": {"thread": "pricing page", "timeout_seconds": 1}})
        assert "Still waiting" in waiting["result"]["content"][0]["text"]

        with urllib.request.urlopen(f"{base}/status?t={token}") as r:
            boot = json.loads(r.read())["boot"]
        answers = {"items": {"a": {"verdict": "good", "comment": ""}, "b": {"verdict": "drop", "comment": "Too busy"}},
                   "general": "", "submitted": True}
        req = urllib.request.Request(f"{base}/submit?t={token}&b={boot}", data=json.dumps(answers).encode(),
                                     headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req).read()

        got = call("tools/call", {"name": "wait_for_answers", "arguments": {"thread": "pricing page", "timeout_seconds": 5}})
        text = got["result"]["content"][0]["text"]
        assert "Too busy" in text and '"drop"' in text, text

        again = call("tools/call", {"name": "send_review_sheet", "arguments": {
            "thread": "pricing page", "title": "Monthly layout, round 2",
            "items": [{"id": "a", "heading": "Monthly first", "body": "<p>Tightened.</p>"}]}})["result"]
        assert "round 2" in again["content"][0]["text"]
        done = call("tools/call", {"name": "finish_review", "arguments": {"thread": "pricing page"}})["result"]
        assert "finished" in done["content"][0]["text"]
        bad = call("tools/call", {"name": "send_review_sheet", "arguments": {"thread": "x", "title": "x",
                                                                            "items": [{"id": "a", "heading": "h", "body": ""},
                                                                                      {"id": "a", "heading": "h", "body": ""}]}})["result"]
        assert bad["isError"], "duplicate ids accepted"
        print(f"ok  (files in {work})")
    finally:
        for p in (mcp, hub):
            if p.poll() is None:
                p.kill()


if __name__ == "__main__":
    main()
