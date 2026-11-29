#!/usr/bin/env python3
"""Claude Code hooks that keep the Review Sheet hub in touch with every session, whatever the model remembers.

    hub_hooks.py beat    after each step: tell the hub this session is busy, and what it just did
    hub_hooks.py watch   when a session starts or goes idle: wait for the user's notes and wake the session

`watch` runs as an asyncRewake hook. Claude Code keeps it in the background, and when it exits with code 2
its message wakes the session, even one that is sitting idle. A new watcher starts every time the session
goes idle again, so listening never lapses. Only one watcher runs per session.

Both are installed by `serve_review_cards.py --install-hooks` (and `--install-hub`). They do nothing when no
hub is running, and never block or fail a session.
"""
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

HUB = Path.home() / ".cache" / "review-sheet" / "hub"
LIFETIME = 23 * 3600   # a watcher refreshes itself once a day, inside the hook's 24 hour limit


def session_pid():
    """The Claude Code process this hook runs under, or 0."""
    if os.environ.get("REVIEW_SHEET_SESSION_PID"):   # for tests
        return int(os.environ["REVIEW_SHEET_SESSION_PID"])
    pid = os.getppid()
    for _ in range(12):
        try:
            out = subprocess.run(["ps", "-o", "ppid=,comm=", "-p", str(pid)], capture_output=True, text=True, timeout=5).stdout.strip()
            ppid, comm = out.split(None, 1)
        except Exception:
            return 0
        if re.search(r"(^|/)(claude|codex)\b", comm, re.I):
            return pid
        pid = int(ppid)
        if pid <= 1:
            return 0
    return 0


def hub_post(path, payload, timeout=3):
    try:
        info = json.loads((HUB / "hub.json").read_text())
        req = urllib.request.Request(f"http://{info['host']}:{info['port']}{path}", data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json", "X-Review-Admin": info["admin"]})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read() or b"{}")
    except Exception:
        return None


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return True


def summary(event):
    """A short line about the step just taken, for the waiting page."""
    tool = str(event.get("tool_name") or "")
    inp = event.get("tool_input") or {}
    if not isinstance(inp, dict):
        inp = {}
    detail = inp.get("description") or inp.get("file_path") or inp.get("command") or inp.get("pattern") or inp.get("url") or ""
    detail = str(detail).replace(str(Path.home()), "~").splitlines()[0] if detail else ""
    return (tool + (": " + detail if detail else ""))[:140]


def beat(event):
    pid = session_pid()
    if not pid:
        return
    name = event.get("hook_event_name") or ""
    payload = {"pid": pid, "session_id": event.get("session_id"), "cwd": event.get("cwd"),
               "event": "stop" if name == "Stop" else "busy"}
    if name == "PostToolUse":
        payload["step"] = summary(event)
        inp = event.get("tool_input") or {}
        if event.get("tool_name") == "TodoWrite" and isinstance(inp, dict) and isinstance(inp.get("todos"), list):
            payload["todos"] = [{"text": str(t.get("content") or t.get("activeForm") or "")[:160],
                                 "status": str(t.get("status") or "")} for t in inp["todos"][:30] if isinstance(t, dict)]
    hub_post("/api/admin/beat", payload)


def line_count(path):
    try:
        with open(path, "rb") as f:
            return sum(1 for _ in f)
    except OSError:
        return 0


def watch(event):
    pid = session_pid()
    if not pid:
        return 0
    if event.get("hook_event_name") == "Stop":
        hub_post("/api/admin/beat", {"pid": pid, "session_id": event.get("session_id"), "event": "stop"})
    HUB.mkdir(parents=True, exist_ok=True)
    lock = HUB / f"watch-{pid}.pid"
    try:   # one watcher per session: leave it to the one already running
        other = int(lock.read_text())
        if other != os.getpid() and alive(other):
            return 0
    except (OSError, ValueError):
        pass
    lock.write_text(str(os.getpid()))
    start = time.time()
    try:
        while alive(pid) and time.time() - start < LIFETIME:
            if lock.read_text().strip() != str(os.getpid()):
                return 0
            res = hub_post("/api/admin/listen", {"pid": pid, "session_id": event.get("session_id")})
            threads = (res or {}).get("threads", [])
            for t in threads:
                req = t.get("requests")
                if not req:
                    continue
                mark = Path(req + ".delivered")
                count = line_count(req)
                try:
                    done = int(mark.read_text())
                except (OSError, ValueError):
                    # First look at this thread: deliver what came after the hub took the round. For a thread
                    # older than the hooks that is unknown, so start from now rather than replay old notes.
                    seen = t.get("requests_seen")
                    done = count if seen is None else int(seen)
                    mark.write_text(str(done))
                if count > done:
                    with open(req, encoding="utf-8", errors="replace") as f:
                        new = f.read().splitlines()[done:count]
                    mark.write_text(str(count))
                    notes = []
                    for line in new:
                        try:
                            r = json.loads(line)
                        except ValueError:
                            continue
                        where = "a note after Send" if r.get("card_id") == "__note" else f"an edit request on card {r.get('card_id')}"
                        notes.append(f"- {where}: {r.get('text', '')}")
                    if notes:
                        sys.stderr.write(
                            f"Review Sheet: the user wrote in the thread \"{t.get('title', '')}\" (items file {t.get('items_file')}).\n"
                            + "\n".join(notes)
                            + "\nHandle this as the review-sheet skill says: apply edit requests to the open sheet, and answer a note "
                              "after Send or after --finish with a new round in the same items file, not in chat. A listener for the "
                              "next note starts by itself, so do not start one.\n")
                        return 2
            time.sleep(2 if threads else 10)
        if alive(pid):   # a day has passed with nothing new: wake briefly so the next watcher takes over
            sys.stderr.write("Review Sheet: the note listener refreshed itself. Nothing is new. End this turn without a reply.\n")
            return 2
        return 0
    finally:
        try:
            if lock.read_text().strip() == str(os.getpid()):
                lock.unlink()
        except OSError:
            pass


def main():
    try:
        event = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        event = {}
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    try:
        if mode == "beat":
            beat(event)
        elif mode == "watch":
            return watch(event)
    except Exception:
        pass   # a hook must never break the session
    return 0


if __name__ == "__main__":
    sys.exit(main())
