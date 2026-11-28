#!/usr/bin/env python3
"""Build the browser-only demo in docs/ from the example sheet.

The demo is the real card page with a small stand-in for the local server, so
anyone can try a sheet on their phone without installing anything. Narration
is recorded once here with edge-tts and shipped as mp3 files.

    python3 tools/build_demo.py
"""
import importlib.util
import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"
REPO = "https://github.com/imaan/review-sheet"

spec_obj = importlib.util.spec_from_file_location("rs", ROOT / "serve_review_cards.py")
rs = importlib.util.module_from_spec(spec_obj)
spec_obj.loader.exec_module(rs)

DEMO_NOTE = ("<p class=\"no-audio\" style=\"color:var(--muted);font-size:14px\">This is a demo running in your browser. "
             "Nothing you type or attach leaves it. In real use, Claude writes the cards and gets your answers back.</p>")

SHIM = r"""
<script>
/* Demo stand-in for the local server. Everything stays in this browser. */
(function () {
  var realFetch = window.fetch.bind(window);
  var blobs = {}, pending = [], AUDIO = __AUDIO__;
  function json(x) { return Promise.resolve(new Response(JSON.stringify(x), { status: 200, headers: { 'Content-Type': 'application/json' } })); }
  window.demoUrl = function (u) {
    if (u.indexOf('/audio/') === 0) return 'audio/' + u.slice(7) + '.mp3';
    if (u.indexOf('/attachment/') === 0) return blobs[decodeURIComponent(u.slice(12))] || '#';
    return u;
  };
  window.fetch = function (u, opts) {
    if (typeof u !== 'string' || u.charAt(0) !== '/') return realFetch(u, opts);
    var path = u.split('?')[0], q = new URLSearchParams(u.split('?')[1] || '');
    var body = opts && opts.body;
    if (path === '/status') return json({ audio: AUDIO, version: 1, pending: pending.slice(), boot: 'demo' });
    if (path === '/phone') return json({ url: null });
    if (path === '/upload') {
      var name = (q.get('card') || 'card') + '-' + (q.get('name') || 'file');
      blobs[name] = URL.createObjectURL(body);
      return json({ ok: true, name: name, path: '/your/sheet/round1.attachments/' + name });
    }
    if (path === '/upload-remove') return json({ ok: true });
    if (path === '/request-edit') {
      var req = JSON.parse(body || '{}');
      if (req.dismiss) { pending = pending.filter(function (x) { return x !== req.card_id; }); return json({ ok: true }); }
      if (req.card_id !== '__general') pending.push(req.card_id);
      setTimeout(function () {
        pending = pending.filter(function (x) { return x !== req.card_id; });
        alertSoft('In real use, Claude now edits the card while you carry on, and the change shows up highlighted.');
      }, 4000);
      return json({ ok: true });
    }
    if (path === '/submit') return json({ ok: true });
    return realFetch(u, opts);
  };
  window.onReviewSent = function (payload) {
    var done = document.querySelector('.done');
    done.querySelector('.waiting').remove();
    done.querySelector('.next').textContent = 'In real use, this goes straight back to Claude, which reads every answer and file and comes back with the next round. This is what it receives.';
    var pre = document.createElement('pre');
    pre.className = 'demo-json';
    pre.textContent = JSON.stringify(payload, null, 2);
    done.appendChild(pre);
    var row = document.createElement('p');
    row.className = 'demo-links';
    row.innerHTML = '<a href="__REPO__">Get it for Claude Code</a> <button type="button">Start again</button>';
    row.querySelector('button').addEventListener('click', function () {
      try { Object.keys(localStorage).forEach(function (k) { if (k.indexOf('rs-') === 0) localStorage.removeItem(k); }); } catch (err) {}
      location.reload();
    });
    done.appendChild(row);
  };
})();
</script>
<style>
.done { overflow-y: auto; min-height: 0; }
.demo-json { white-space: pre-wrap; overflow-wrap: anywhere; text-align: left; max-width: 34em; margin: 20px auto 0; max-height: 40vh; overflow: auto; background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 12px 14px; font-size: 12.5px; line-height: 1.5; }
.demo-links { margin: 18px 0 0; display: flex; gap: 12px; justify-content: center; align-items: center; flex-wrap: wrap; }
.demo-links a, .demo-links button { font: inherit; font-size: 15px; min-height: 44px; padding: 0 18px; border-radius: 8px; display: inline-flex; align-items: center; text-decoration: none; cursor: pointer; }
.demo-links a { background: var(--fg); color: #fff; }
.demo-links button { background: var(--card); color: var(--fg); border: 1px solid var(--border); }
</style>
"""

META = """<meta property="og:title" content="Review Sheet demo">
<meta property="og:description" content="Answer Claude one card at a time, on your phone or computer. Try a sheet in your browser.">
<meta property="og:image" content="https://imaan.github.io/review-sheet/phone-card.png">
<meta name="description" content="Answer Claude one card at a time, on your phone or computer. Try a sheet in your browser.">
"""


def main():
    spec = json.loads((ROOT / "examples" / "commute-film.json").read_text())
    spec["intro"] = spec.get("intro", "") + DEMO_NOTE
    intro_text = rs.strip_html(spec["intro"])
    narr = {"__intro": spec["title"].strip().rstrip(".") + ". " + intro_text}
    for item in spec["items"]:
        narr[item["id"]] = rs.narration_for(item)
    narr["__summary"] = "Last card. Anything else on your mind, then send it all back."

    audio_dir = DOCS / "audio"
    if audio_dir.exists():
        shutil.rmtree(audio_dir)
    audio_dir.mkdir(parents=True)
    status = {}
    for cid, text in narr.items():
        path = rs.generate_audio(text)
        if path.suffix != ".mp3":
            sys.exit(f"{cid}: edge-tts is needed for the demo narration (got {path.suffix})")
        shutil.copy(path, audio_dir / f"{cid}.mp3")
        status[cid] = "ready"
        print(f"narrated {cid}")

    rs.BOOT_ID = "demo"
    rs.TOKEN = ""
    page = rs.build_page(rs.mark_spec(spec, None), True, narr, {"source": "Review Sheet demo", "round": ""})
    real_with_t = "function withT(u) { return BASE + u + (u.indexOf('?') < 0 ? '?' : '&') + 't=' + encodeURIComponent(TOKEN) + '&b=' + BOOT_ID; }"
    assert page.count(real_with_t) == 1, "withT changed; update the demo builder"
    page = page.replace(real_with_t, "function withT(u) { return window.demoUrl(u); }")
    shim = SHIM.replace("__AUDIO__", json.dumps(status)).replace("__REPO__", REPO)
    assert page.count("<body>") == 1
    page = page.replace("<body>", "<body>" + shim, 1)
    page = page.replace("</head>", META + "</head>", 1)
    (DOCS / "index.html").write_text(page)
    (DOCS / ".nojekyll").write_text("")
    print(f"wrote {DOCS / 'index.html'}")


if __name__ == "__main__":
    main()
