# Review Sheet

Answer Claude one card at a time, on your phone or your computer, instead of replying to a wall of text.

[Try the demo on your phone](https://imaan.github.io/review-sheet/). It runs in your browser and nothing you do leaves it.

<p><img src="docs/demo.gif" width="320" alt="A phone going through review cards. A card is read aloud, Change is tapped, a note and a photo are added, and the answers are sent back to Claude."></p>

When Claude has several things it needs your reaction to (ideas, feedback, a plan, a draft with problems), it usually sends one long message and you reply with one long message back. Points get missed and it is hard work, especially on a phone. Review Sheet is a skill for Claude Code that turns those points into cards. Each card holds one point and is read aloud. You press a button only if you want something other than "carry on", add a note, a photo or a file if it helps, and swipe to the next. When you press Send, your answers go straight back to the Claude session.

<p>
<img src="docs/phone-card.png" width="260" alt="A card on a phone, with a storyboard and a Next button">
<img src="docs/phone-answer.png" width="260" alt="The bottom of a card with play controls, three answer buttons, a note and an attached photo and PDF">
<img src="docs/phone-edit.png" width="260" alt="The edit request panel open from the bottom of the screen">
</p>

## What it does

- One point per card, so you answer each one properly and nothing gets lost.
- Every card is read aloud in a natural voice, with play, pause, skip and speed controls.
- Three buttons, good, change and drop. Pressing nothing means keep going, so you only press when you want something else, and a line under the buttons says what your choice will do.
- Attach photos, screenshots or files to any card. On a phone that opens the camera or your photo library. On a computer you can paste a screenshot or drop a file.
- Ask for an edit to one card while you keep reviewing the others. Claude changes it while you read, the page updates in place, and the changed part is highlighted.
- Each sheet opens on a cover in its project's colour, so with several threads going you know which one this is. A reminder of where things stand is one tap away.
- Each new round shows only the cards that changed, at the same link. Leave the page open after you send and the next round appears by itself.
- To move to your phone, press Phone and point the camera at the QR code.
- Works on a phone with big buttons and swiping, and on a computer from the keyboard.
- Nothing leaves your machine. The page is served by a small Python script on your own computer, and your answers and files are saved next to the sheet.

![The same sheet on a computer, with the keyboard shortcuts along the bottom](docs/desktop.png)

## What you need

- [Claude Code](https://claude.com/claude-code).
- Python 3.9 or newer. Nothing else to install for the sheet itself.
- For the natural voice, [uv](https://docs.astral.sh/uv/) and a network connection (it runs edge-tts on demand). Without them it uses the Mac's built-in voice, and failing that, your browser's voice.
- To open sheets on your phone at home, nothing extra. The phone and the computer just need to be on the same Wi-Fi.
- To open them on your phone anywhere else, [Tailscale](https://tailscale.com) on both. It is free for personal use and keeps the page private to your own devices.

## Install

```sh
git clone https://github.com/imaan/review-sheet ~/.claude/skills/review-sheet
```

That is it. Claude Code picks up the skill in your next session. To update, run `git pull` in that folder.

## Use it

Ask for one, or let Claude reach for it whenever it has several things for you to react to.

> Give me five ideas for a two minute film about a morning commute. Use a review sheet.

> Here are the notes my producer sent. Take me through them in a review sheet.

Claude writes the cards, starts the sheet and gives you a link. Open it, go through the cards, press Send on the last one. Claude reads your answers, including any photos or files, and comes back with the next round.

If you read on your phone, add a line like this to your `~/.claude/CLAUDE.md` so Claude always gives you a link that works there.

```
I read on my phone. When you start a review sheet, launch it with --lan and give me the link.
```

To open sheets in a particular browser, for example to keep them apart from personal browsing, set `REVIEW_SHEET_BROWSER` to its name, such as `Google Chrome`.

Use `--phone` in place of `--lan` if you use Tailscale and want the link to work away from home too.

## The hub, one link for everything

Run several sessions at once and each one sends its own sheet. The hub collects them in one inbox at one link: every thread waiting for you, in its project's colour, with filtering, search across your past answers, and snoozing for later. Add it to your phone's home screen and it opens like an app.

```sh
python3 ~/.claude/skills/review-sheet/serve_review_cards.py --install-hub --lan
```

This starts the hub now and at every login (macOS). Use `--phone` in place of `--lan` to reach it over Tailscale, and add `--secure` to serve it on Tailscale's private HTTPS address, which a phone home screen app needs for notifications (turn on HTTPS certificates in the Tailscale admin console first). Sessions need no changes. When a hub is running, a sheet goes to the hub instead of starting its own server. `--uninstall-hub` stops it.

The install also adds Claude Code hooks to `~/.claude/settings.json`, next to any you already have. After every step a session tells the hub it is working, which shows on the waiting page with its checklist. When a session goes idle, a watcher waits for your notes and wakes it the moment one arrives. When a session has closed, the thread shows the command that picks it up again. So a thread is always working, idle and listening, or closed. `--install-hooks` and `--uninstall-hooks` add or remove just the hooks.

## The Claude app, Codex and other MCP clients

`mcp_server.py` lets any MCP client send sheets to the hub and read the answers, including the Claude desktop app, which has no terminal. It offers three tools: send a sheet, wait for the answers, and finish a review. Add it to the client's MCP settings, for example in the Claude desktop app's `claude_desktop_config.json`:

```json
{"mcpServers": {"review-sheet": {"command": "python3", "args": ["/Users/you/.claude/skills/review-sheet/mcp_server.py"]}}}
```

The hub must be running. Attachments come back as file paths on the computer running the hub.

## What the buttons mean

- Good as is. Done, leave it exactly as it is.
- Change. Keep the idea but make it fundamentally different.
- Drop. Get rid of it.
- No button. Keep going, Claude develops it further next round.

## Try it without Claude

```sh
python3 ~/.claude/skills/review-sheet/serve_review_cards.py \
  ~/.claude/skills/review-sheet/examples/commute-film.json --out /tmp/answers.json --open
```

Add `--lan` to open it on your phone over your Wi-Fi, or `--phone` to open it over Tailscale. Your answers land in `/tmp/answers.json` when you press Send.

## How it works

`serve_review_cards.py` is a single Python file with no dependencies. Claude writes a small JSON file of cards (a heading, an HTML body and an optional question each), and the script serves them as one page. Narration is generated per card in the background and cached. The page checks for changes to the JSON file every couple of seconds, so Claude can edit cards while you are reading them. When you press Send, the script writes your answers to a JSON file and exits, which tells Claude you are done. Attachments are saved in a folder beside that file and listed by path in your answers. The next round of the same sheet reuses the same port and private key, so the page you left open finds it and loads it.

`SKILL.md` is what Claude reads. It covers the round-by-round process, how to read the answers and how to write cards that are easy to listen to.

Run `python3 tests/smoke_test.py`, `python3 tests/hub_test.py` and `python3 tests/mcp_test.py` to check everything works on your machine. The web demo in `docs/` is the same page with a small stand-in for the server, built by `python3 tools/build_demo.py`.

## Privacy

The server listens only on your own computer by default (`127.0.0.1`). With `--phone` it listens on your Tailscale address, which only your own devices can reach. With `--lan` it listens on your home network, where other devices could reach it, so every link carries a private key and the page refuses to open without it. The connection is not encrypted, so use `--lan` on Wi-Fi you trust, not in a café. Never bind it to a public address.

## Licence

MIT
