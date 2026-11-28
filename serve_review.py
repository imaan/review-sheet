#!/usr/bin/env python3
"""Serve a commentable review sheet from an items JSON file.

Blocks until the reviewer hits Send, writes their comments to --out as JSON,
then exits. Run it in the background and read the output file when it exits.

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
{"items": {"slug": {"verdict": "good|change|drop|", "comment": "..."}},
 "general": "...", "submitted": true}
"""
import argparse
import html
import json
import socket
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PAGE_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
:root {{
  --bg: #faf9f7; --fg: #1a1a1a; --muted: #6b6b6b; --card: #ffffff;
  --border: #e2e0dc; --accent: #2d5be3; --good: #1e7a46; --drop: #b3382c;
}}
/* Forced light mode: review sheets are high-focus execution surfaces. Dark is reserved for long-duration background reading modes. Do not re-add a dark override. */
* {{ box-sizing: border-box; }}
body {{
  margin: 0; background: var(--bg); color: var(--fg);
  font: 16px/1.6 -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
}}
main {{ max-width: 760px; margin: 0 auto; padding: 40px 20px 120px; }}
h1 {{ font-size: 26px; line-height: 1.3; margin: 0 0 8px; }}
.intro {{ color: var(--muted); margin-bottom: 32px; }}
.item {{
  background: var(--card); border: 1px solid var(--border);
  border-radius: 10px; padding: 22px 24px; margin-bottom: 22px;
}}
.item h2 {{ font-size: 18px; margin: 0 0 10px; }}
.item .body {{ margin-bottom: 14px; }}
.item .ask {{
  color: var(--accent); font-size: 15px; margin-bottom: 14px;
}}
.verdicts {{ display: flex; gap: 8px; margin-bottom: 12px; flex-wrap: wrap; }}
.verdicts label {{
  border: 1px solid var(--border); border-radius: 999px; padding: 5px 14px;
  cursor: pointer; font-size: 14px; color: var(--muted); user-select: none;
}}
.verdicts input {{ display: none; }}
.verdicts label:has(input:checked) {{ border-color: var(--accent); color: var(--accent); }}
.verdicts label.v-good:has(input:checked) {{ border-color: var(--good); color: var(--good); }}
.verdicts label.v-drop:has(input:checked) {{ border-color: var(--drop); color: var(--drop); }}
textarea {{
  width: 100%; min-height: 64px; border: 1px solid var(--border);
  border-radius: 8px; padding: 10px 12px; background: var(--bg);
  color: var(--fg); font: inherit; font-size: 15px; resize: vertical;
}}
textarea:focus {{ outline: 2px solid var(--accent); border-color: transparent; }}
.general {{ margin-top: 34px; }}
.general h2 {{ font-size: 18px; margin-bottom: 10px; }}
.sendbar {{
  position: fixed; bottom: 0; left: 0; right: 0;
  background: var(--card); border-top: 1px solid var(--border);
  padding: 14px 20px; display: flex; justify-content: center;
}}
button {{
  background: var(--accent); color: #fff; border: 0; border-radius: 8px;
  padding: 12px 40px; font: inherit; font-size: 16px; cursor: pointer;
}}
button:disabled {{ opacity: 0.6; cursor: default; }}
.done {{ text-align: center; padding: 80px 20px; font-size: 20px; }}
.fallback {{
  border: 1px solid var(--drop); border-radius: 10px; padding: 18px 20px;
  margin-top: 26px; background: var(--card);
}}
.fallback pre {{
  overflow-x: auto; background: var(--bg); border-radius: 8px;
  padding: 12px; font-size: 13px;
}}
</style>
</head>
<body>
<main id="main">
<h1>{title}</h1>
<div class="intro">{intro}</div>
{items_html}
<div class="general">
<h2>Anything else</h2>
<textarea id="general" placeholder="General comments, things the items missed"></textarea>
</div>
</main>
<div class="sendbar"><button id="send">Send to Claude</button></div>
<script>
const ITEM_IDS = {item_ids_json};
document.getElementById('send').addEventListener('click', async () => {{
  const btn = document.getElementById('send');
  btn.disabled = true; btn.textContent = 'Sending…';
  const items = {{}};
  for (const id of ITEM_IDS) {{
    const v = document.querySelector(`input[name="verdict-${{id}}"]:checked`);
    items[id] = {{
      verdict: v ? v.value : '',
      comment: document.getElementById(`comment-${{id}}`).value.trim()
    }};
  }}
  const payload = {{ items, general: document.getElementById('general').value.trim(), submitted: true }};
  try {{
    const res = await fetch('/submit', {{
      method: 'POST', headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify(payload)
    }});
    if (!res.ok) throw new Error('bad status');
    document.getElementById('main').innerHTML =
      '<div class="done">Sent. You can close this tab and go back to the session.</div>';
    document.querySelector('.sendbar').remove();
  }} catch (e) {{
    const text = JSON.stringify(payload, null, 2);
    let copied = false;
    try {{ await navigator.clipboard.writeText(text); copied = true; }} catch (_) {{}}
    let panel = document.getElementById('fallback');
    if (!panel) {{
      panel = document.createElement('div');
      panel.id = 'fallback';
      panel.className = 'fallback';
      document.getElementById('main').appendChild(panel);
    }}
    panel.innerHTML = '<p>' + (copied
      ? 'The local server behind this page is gone, so your comments were copied to the clipboard instead. Paste them into the Claude session and nothing is lost.'
      : 'The local server behind this page is gone. Copy the block below and paste it into the Claude session; nothing is lost.')
      + '</p><pre></pre>';
    panel.querySelector('pre').textContent = text;
    panel.scrollIntoView({{behavior: 'smooth'}});
    btn.disabled = false; btn.textContent = 'Send to Claude (retry)';
  }}
}});
</script>
</body>
</html>
"""

ITEM_TEMPLATE = """<section class="item">
<h2>{heading}</h2>
<div class="body">{body}</div>
{ask_html}
<div class="verdicts">
<label class="v-good"><input type="radio" name="verdict-{id}" value="good">Good as is</label>
<label><input type="radio" name="verdict-{id}" value="change">Change</label>
<label class="v-drop"><input type="radio" name="verdict-{id}" value="drop">Drop</label>
</div>
<textarea id="comment-{id}" placeholder="Your reaction"></textarea>
</section>
"""


def build_page(spec):
    items_html = []
    for item in spec["items"]:
        ask = item.get("ask", "")
        ask_html = f'<div class="ask">{html.escape(ask)}</div>' if ask else ""
        items_html.append(ITEM_TEMPLATE.format(
            id=html.escape(item["id"]),
            heading=html.escape(item["heading"]),
            body=item["body"],
            ask_html=ask_html,
        ))
    return PAGE_TEMPLATE.format(
        title=html.escape(spec["title"]),
        intro=spec.get("intro", ""),
        items_html="\n".join(items_html),
        item_ids_json=json.dumps([i["id"] for i in spec["items"]]),
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("items_file", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--port", type=int, default=0, help="0 = pick a free port")
    parser.add_argument("--open", action="store_true", help="open the browser")
    args = parser.parse_args()

    spec = json.loads(args.items_file.read_text())
    page = build_page(spec).encode()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)

        def do_POST(self):
            if self.path != "/submit":
                self.send_response(404)
                self.end_headers()
                return
            length = int(self.headers.get("Content-Length", 0))
            data = json.loads(self.rfile.read(length))
            args.out.write_text(json.dumps(data, indent=2))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok": true}')
            threading.Timer(0.5, server.shutdown).start()

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    print(f"Review sheet at {url}", flush=True)
    if args.open:
        webbrowser.open(url)
    server.serve_forever()
    print(f"Comments written to {args.out}", flush=True)


if __name__ == "__main__":
    main()
