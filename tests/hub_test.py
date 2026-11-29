#!/usr/bin/env python3
"""End-to-end check of the hub with no browser and no network.

Starts a hub in a throwaway home folder, posts two rounds of a sheet through the normal command,
answers them over HTTP, then checks the inbox, history, snooze and finish.

    python3 tests/hub_test.py
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = str(ROOT / "serve_review_cards.py")


def get(url, data=None, ctype="application/json"):
    req = urllib.request.Request(url, data=data, headers={"Content-Type": ctype} if data is not None else {})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


COLOUR_CHECK = """
import subprocess, sys, tempfile
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import serve_review_cards as s
repo = Path(tempfile.mkdtemp()) / "core-context"
repo.mkdir()
git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(repo)]
subprocess.run(git[:-2] + ["init", "-q", str(repo)], check=True)
subprocess.run(git + ["commit", "-q", "--allow-empty", "-m", "x"], check=True)
subprocess.run(git + ["worktree", "add", "-q", str(repo.parent / "link-inbox-processing")], check=True)
assert s.project_name(repo.parent / "link-inbox-processing") == "link-inbox-processing", "worktree not named after its folder"
assert s.project_name(repo) == "core-context"
hub = s.Hub("t", "a", None)
names = ["review-sheet", "core-context", "link-inbox-processing", "karakeep", "a", "b", "c", "d"]
colours = []
for i, n in enumerate(names):
    colours.append(hub.colour_for(n))
    hub.threads[str(i)] = {"source": n}
assert len(set(colours)) == len(names), "two threads share a colour"
assert hub.colour_for("review-sheet") == colours[0], "a thread's colour changed"
fresh = s.Hub("t", "a", None)
fresh.threads = {"x": {"source": "review-sheet"}}
s.write_session(s.hub_dir() / "colours.json", {"review-sheet": 1})
first = s.Hub.HUES[1]
second = s.Hub.HUES[int(s.read_session(s.hub_dir() / "colours.json").get("other", -1))] if fresh.colour_for("other") else 0
assert min(abs(first - second), 360 - abs(first - second)) >= 150, "a second thread got a colour close to the first"
"""


def main():
    work = Path(tempfile.mkdtemp(prefix="review-hub-test-"))
    env = dict(os.environ, HOME=str(work), REVIEW_SHEET_TTS="browser")
    env.pop("REVIEW_SHEET_BROWSER", None)
    env.pop("CLAUDE_CONFIG_DIR", None)
    items = work / "items.json"
    items.write_text((ROOT / "examples" / "commute-film.json").read_text())
    procs = []
    try:
        hub = subprocess.Popen([sys.executable, SCRIPT, "--hub"], stdout=subprocess.PIPE, text=True, env=env, cwd=work)
        procs.append(hub)
        m = re.search(r"(http://\S+?)/\?t=(\S+)", hub.stdout.readline())
        assert m, "hub printed no link"
        base, token = m.group(1), m.group(2)

        status, page = get(base + "/")
        assert status == 200 and b"Open the full link once" in page, "home screen start page missing"
        status, page = get(f"{base}/?t={token}")
        assert status == 200 and b"Waiting for you" in page, "inbox did not render"
        if shutil.which("node"):   # catch a broken inbox or service worker script before a browser does
            for js in (re.findall(rb"<script>(.*?)</script>", page, re.S)[-1], get(f"{base}/sw.js?t={token}")[1]):
                chk = subprocess.run(["node", "-e", "new Function(require('fs').readFileSync(0, 'utf8'))"], input=js, capture_output=True)
                assert chk.returncode == 0, "hub script has a syntax error: " + chk.stderr.decode()[:300]
        assert get(f"{base}/api/threads")[0] == 403, "thread list served without the key"
        assert get(f"{base}/manifest.webmanifest")[0] == 403, "manifest served without the key"
        bad = {"subscription": {"endpoint": "https://192.168.1.1/admin"}}
        assert get(f"{base}/api/push/subscribe?t={token}", json.dumps(bad).encode())[0] == 400, "non-push address accepted"
        ok = {"subscription": {"endpoint": "https://web.push.apple.com/abc"}}
        assert get(f"{base}/api/push/subscribe?t={token}", json.dumps(ok).encode())[0] == 200, "real push service refused"
        man = json.loads(get(f"{base}/manifest.webmanifest?t={token}")[1])
        assert man["start_url"] == f"/?t={token}", "home screen app would open without its key"
        assert get(f"{base}/api/admin/post", b"{}")[0] == 403, "admin API open without the admin key"

        def post_round(n):
            out = work / f"round{n}.json"
            p = subprocess.Popen([sys.executable, SCRIPT, str(items), "--out", str(out)],
                                 stdout=subprocess.PIPE, text=True, env=dict(env, REVIEW_SHEET_SESSION_PID=str(os.getpid())), cwd=work)
            procs.append(p)
            line = p.stdout.readline()
            mm = re.search(r"(http://\S+/t/([0-9a-f]{10}))/\?t=", line)
            assert mm, f"client printed no thread link: {line!r}"
            return p, out, mm.group(1), mm.group(2)

        p1, out1, turl, tid = post_round(1)
        # Hooks: the session reports in, and a watcher wakes it with the user's notes.
        hooks = [sys.executable, str(ROOT / "hub_hooks.py")]
        hook_env = dict(env, REVIEW_SHEET_SESSION_PID=str(os.getpid()))
        st = json.loads(get(f"{turl}/status?t={token}")[1])
        assert not st.get("busy") and not st.get("listening"), "a quiet session looked busy"
        subprocess.run(hooks + ["beat"], input=json.dumps({"hook_event_name": "PostToolUse", "session_id": "abc-123-def",
                       "cwd": str(work), "tool_name": "TodoWrite", "tool_input": {"todos": [{"content": "Fix the clock", "status": "in_progress"}]}}),
                       text=True, env=hook_env, check=True)
        st = json.loads(get(f"{turl}/status?t={token}")[1])
        assert st["busy"] and st["todos"][0]["text"] == "Fix the clock", "a step did not show the session as busy"
        assert "claude --resume abc-123-def" in st.get("resume", ""), "no restart command"
        watcher = subprocess.Popen(hooks + ["watch"], stdin=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=hook_env)
        procs.append(watcher)
        watcher.stdin.write(json.dumps({"hook_event_name": "Stop", "session_id": "abc-123-def"})); watcher.stdin.close()
        import time as _t0
        for _ in range(50):
            st = json.loads(get(f"{turl}/status?t={token}")[1])
            if st.get("listening"):
                break
            _t0.sleep(0.2)
        assert st.get("listening") and not st.get("busy"), "an idle session with a watcher did not show as listening"
        second = subprocess.run(hooks + ["watch"], input="{}", text=True, env=hook_env, timeout=10)
        assert second.returncode == 0, "a second watcher did not leave it to the first"
        boot0 = st["boot"]
        assert get(f"{turl}/request-edit?t={token}&b={boot0}", json.dumps({"card_id": "opening", "text": "Shorter opening"}).encode())[0] == 200
        assert watcher.wait(timeout=15) == 2, "the watcher did not wake the session"
        assert "Shorter opening" in watcher.stderr.read(), "the wake message lacks the note"
        assert turl.startswith(base), "the thread is not on the hub"
        status, page = get(f"{turl}/?t={token}")
        assert status == 200 and b"Morning commute film" in page
        assert f'var BASE = "/t/{tid}"'.encode() in page, "sheet page does not know its path"
        threads = json.loads(get(f"{base}/api/threads?t={token}")[1])["threads"]
        assert threads[0]["state"] == "waiting" and threads[0]["id"] == tid

        boot1 = json.loads(get(f"{turl}/status?t={token}")[1])["boot"]
        answers = {"items": {"opening": {"verdict": "change", "comment": "Start on the platform clock"}},
                   "general": "Nice", "submitted": True}
        status, _ = get(f"{turl}/submit?t={token}&b={boot1}", json.dumps(answers).encode())
        assert status == 200
        assert "Comments written" in p1.stdout.read(), "client did not finish after Send"
        assert get(f"{turl}/request-edit?t={token}&b={boot1}", json.dumps({"card_id": "__note", "text": "Also check the clock"}).encode())[0] == 200
        assert "Also check the clock" in (work / "items.edit-requests.jsonl").read_text(), "note after Send did not reach the session"
        sent = json.loads(get(f"{turl}/answers?t={token}")[1])
        assert sent["sent"] and sent["items"][0]["comment"] == "Start on the platform clock", "sent answers not shown"
        assert json.loads(out1.read_text())["items"]["opening"]["verdict"] == "change"
        t = json.loads(get(f"{base}/api/threads?t={token}")[1])["threads"][0]
        assert t["state"] == "working" and t["history"][-1]["answers"][0]["comment"] == "Start on the platform clock"
        assert "platform clock" in t["text"], "answers are not searchable"

        # Second round: same thread, new round id, so a waiting page reloads into it.
        p2, out2, turl2, tid2 = post_round(2)
        assert tid2 == tid, "next round opened a new thread"
        boot2 = json.loads(get(f"{turl}/status?t={token}")[1])["boot"]
        assert boot2 != boot1
        assert "platform clock" in json.loads(get(f"{base}/api/threads?t={token}")[1])["threads"][0]["text"], "a new round lost the searchable answers"
        assert get(f"{turl}/submit?t={token}&b={boot1}", b"{}")[0] == 409, "stale page could submit"

        import time as _t
        assert json.loads(get(f"{base}/api/snooze?t={token}", json.dumps({"id": tid, "until": _t.time() + 3600}).encode())[1])["ok"]
        assert get(f"{base}/api/snooze?t={token}", json.dumps({"id": tid, "until": "soon"}).encode())[0] == 400, "bad snooze accepted"
        assert json.loads(get(f"{base}/api/threads?t={token}")[1])["threads"][0]["snoozed_until"] > 0

        p2.kill()
        fin = subprocess.run([sys.executable, SCRIPT, str(items), "--finish"], capture_output=True, text=True, env=env, cwd=work)
        assert "finished" in fin.stdout, fin.stdout + fin.stderr
        assert json.loads(get(f"{turl}/status?t={token}")[1]).get("finished") is True
        boot_f = json.loads(get(f"{turl}/status?t={token}")[1])["boot"]
        assert get(f"{turl}/request-edit?t={token}&b={boot_f}", json.dumps({"card_id": "__note", "text": "Not done yet"}).encode())[0] == 200
        assert json.loads(get(f"{turl}/status?t={token}")[1]).get("finished") is None, "a note did not reopen the thread"
        assert json.loads(get(f"{base}/api/threads?t={token}")[1])["threads"][0]["state"] == "working"
        # A restarted hub comes back on the same port, so phones and open pages find it again.
        hub.kill(); hub.wait()
        hub2 = subprocess.Popen([sys.executable, SCRIPT, "--hub"], stdout=subprocess.PIPE, text=True, env=env, cwd=work)
        procs.append(hub2)
        assert re.search(r"(http://\S+?)/\?t=", hub2.stdout.readline()).group(1) == base, "hub moved to a new port"
        threads = json.loads(get(f"{base}/api/threads?t={token}")[1])["threads"]
        assert threads[0]["history"], "history lost across a restart"
        # Thread names come from the worktree folder, and no two threads share a colour.
        check = subprocess.run([sys.executable, "-c", COLOUR_CHECK, str(ROOT)], capture_output=True, text=True, env=env, cwd=work)
        assert check.returncode == 0, "naming or colour check failed: " + check.stderr[-600:]
        # Installing the hooks keeps other tools' hooks and never adds ours twice.
        cfg = work / ".claude" / "settings.json"
        cfg.parent.mkdir(exist_ok=True)
        cfg.write_text(json.dumps({"model": "x", "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "other-tool"}]}]}}))
        for _ in range(2):
            subprocess.run([sys.executable, SCRIPT, "--install-hooks"], capture_output=True, text=True, env=env, check=True)
        conf = json.loads(cfg.read_text())
        stop = [h["command"] for g in conf["hooks"]["Stop"] for h in g["hooks"]]
        assert "other-tool" in stop and sum("hub_hooks.py" in c for c in stop) == 1 and conf["model"] == "x", stop
        assert any(h.get("asyncRewake") for g in conf["hooks"]["SessionStart"] for h in g["hooks"])
        subprocess.run([sys.executable, SCRIPT, "--uninstall-hooks"], capture_output=True, text=True, env=env, check=True)
        conf = json.loads(cfg.read_text())
        assert conf["hooks"] == {"Stop": [{"hooks": [{"type": "command", "command": "other-tool"}]}]}, conf
        print(f"ok  (files in {work})")
    finally:
        for p in procs:
            if p.poll() is None:
                p.kill()


if __name__ == "__main__":
    main()
