#!/usr/bin/env python3
"""Review Sheet as an MCP server, so the Claude desktop app, Claude Code or Codex can send sheets to the hub.

It speaks MCP over stdin and stdout and needs the hub to be running
(serve_review_cards.py --install-hub). Standard library only, Python 3.9 or newer.

    {"mcpServers": {"review-sheet": {"command": "python3", "args": ["/path/to/review-sheet/mcp_server.py"]}}}
"""
import importlib.util
import json
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("serve_review_cards", HERE / "serve_review_cards.py")
rs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rs)

PROTOCOL = "2025-06-18"

ITEM_SCHEMA = {
    "type": "object",
    "properties": {
        "id": {"type": "string", "description": "Short stable id, the same across rounds for the same point."},
        "heading": {"type": "string", "description": "One plain sentence stating the point."},
        "body": {"type": "string", "description": "HTML. Plain statement first. Put dense detail in <div class=\"evidence no-audio\">."},
        "ask": {"type": "string", "description": "Optional. One short question for the user."},
    },
    "required": ["id", "heading", "body"],
}

TOOLS = [
    {
        "name": "send_review_sheet",
        "description": (
            "Send the user a review sheet: one card per point, read aloud, each answered with good, change, drop "
            "or nothing (keep going), plus notes and files. Use it whenever you have two or more things that need "
            "the user's reaction, instead of a long message. It lands in the user's Review Sheet inbox on their "
            "phone and computer. Send the next round with the same thread to replace the cards; include only the "
            "cards that changed. Then call wait_for_answers."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "thread": {"type": "string", "description": "Short name for this review, kept across rounds, e.g. pricing-page."},
                "title": {"type": "string", "description": "Title on the sheet's cover."},
                "items": {"type": "array", "items": ITEM_SCHEMA, "minItems": 1},
                "source": {"type": "string", "description": "Project name shown on the cover and in the inbox. Keep it the same for one project."},
                "recap": {"type": "string", "description": "Optional HTML, two or three sentences: where things stand and what changed since last round."},
                "color": {"type": "string", "description": "Optional #rrggbb colour for the project."},
            },
            "required": ["thread", "title", "items"],
        },
    },
    {
        "name": "wait_for_answers",
        "description": (
            "Wait for the user to answer a sheet sent with send_review_sheet. Returns their answers as JSON once they "
            "press Send, or says it is still waiting after the timeout, in which case call it again. Each item has a "
            "verdict (good, change, drop, or iterate meaning keep developing it) and a comment. Act on every comment."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "thread": {"type": "string"},
                "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 600, "default": 50},
            },
            "required": ["thread"],
        },
    },
    {
        "name": "finish_review",
        "description": "Tell the user's open sheet that the review is over and no more rounds are coming.",
        "inputSchema": {"type": "object", "properties": {"thread": {"type": "string"}}, "required": ["thread"]},
    },
]


def thread_dir(name):
    slug = re.sub(r"[^A-Za-z0-9_-]+", "-", name).strip("-")[:60] or "thread"
    d = rs.session_dir() / "mcp" / slug
    d.mkdir(parents=True, exist_ok=True)
    return d


def hub():
    info = rs.read_hub_info()
    if not info:
        raise RuntimeError("The Review Sheet hub is not running. Ask the user to run: "
                           "python3 <review-sheet folder>/serve_review_cards.py --install-hub --lan")
    return info


def send_sheet(args):
    info = hub()
    d = thread_dir(args["thread"])
    state_path = d / "state.json"
    state = json.loads(state_path.read_text()) if state_path.exists() else {"round": 0}
    state["round"] += 1
    spec = {"title": args["title"], "items": args["items"]}
    for k in ("source", "recap", "color"):
        if args.get(k):
            spec[k] = args[k]
    spec.setdefault("source", args["thread"])
    ids = [str(i.get("id", "")) for i in spec["items"]]
    if len(set(ids)) != len(ids) or not all(ids):
        raise ValueError("every item needs its own id")
    items = d / "items.json"
    items.write_text(json.dumps(spec))
    out = d / f"round{state['round']}.json"
    if out.exists():
        out.unlink()
    res = rs.hub_request(info, "POST", "/api/admin/post",
                         {"items_file": str(items), "out": str(out), "cwd": str(d)}, timeout=30)
    if "error" in res:
        raise RuntimeError(res["error"])
    state.update(id=res["id"], boot=res["boot"], out=str(out), url=res["url"])
    state_path.write_text(json.dumps(state))
    return (f"Sent round {state['round']} of '{args['thread']}' to the user's Review Sheet inbox. "
            f"Link: {res['url']}\nNow call wait_for_answers with thread '{args['thread']}'.")


def wait_answers(args):
    d = thread_dir(args["thread"])
    state_path = d / "state.json"
    if not state_path.exists():
        raise ValueError("no sheet has been sent for this thread")
    state = json.loads(state_path.read_text())
    out = Path(state["out"])
    deadline = time.time() + min(int(args.get("timeout_seconds") or 50), 600)
    while time.time() < deadline:
        if out.exists():
            try:
                answers = json.loads(out.read_text())
                return "The user answered round %d:\n%s" % (state["round"], json.dumps(answers, indent=2))
            except ValueError:
                pass
        time.sleep(1)
    return "Still waiting for the user to answer. Call wait_for_answers again to keep waiting."


def finish(args):
    d = thread_dir(args["thread"])
    ok = rs.hub_request(hub(), "POST", "/api/admin/finish", {"items_file": str(d / "items.json")}).get("ok")
    return "Marked the review finished." if ok else "No open review with that thread name."


HANDLERS = {"send_review_sheet": send_sheet, "wait_for_answers": wait_answers, "finish_review": finish}


def reply(msg_id, result=None, error=None):
    msg = {"jsonrpc": "2.0", "id": msg_id}
    if error:
        msg["error"] = error
    else:
        msg["result"] = result
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        method, msg_id = msg.get("method"), msg.get("id")
        if msg_id is None:
            continue   # notifications need no answer
        if method == "initialize":
            asked = (msg.get("params") or {}).get("protocolVersion") or PROTOCOL
            reply(msg_id, {"protocolVersion": asked, "capabilities": {"tools": {}},
                           "serverInfo": {"name": "review-sheet", "version": "1.0"}})
        elif method == "ping":
            reply(msg_id, {})
        elif method == "tools/list":
            reply(msg_id, {"tools": TOOLS})
        elif method == "tools/call":
            params = msg.get("params") or {}
            fn = HANDLERS.get(params.get("name"))
            if not fn:
                reply(msg_id, error={"code": -32602, "message": "unknown tool"})
                continue
            try:
                text, is_error = fn(params.get("arguments") or {}), False
            except Exception as e:
                text, is_error = f"Error: {e}", True
            reply(msg_id, {"content": [{"type": "text", "text": text}], "isError": is_error})
        else:
            reply(msg_id, error={"code": -32601, "message": "method not found"})


if __name__ == "__main__":
    main()
