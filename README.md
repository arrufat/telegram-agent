# telegram-agent

A Telegram bot that hands each message to [Lightpanda](https://github.com/lightpanda-io/browser)'s
built-in agent. The bot has no browser loop and no tool definitions of its own: it starts
`lightpanda agent` and relays the answer. It was inspired by
[Instonct](https://github.com/LdwS123/Instonct), a self-hosted assistant that drives
`lightpanda mcp` from its own Python agent loop.

The bot does two things:

- **Ask.** A plain message runs `lightpanda agent --task "<message>"`. While it works, the chat
  shows a live draft of the browser's steps (`open sfbay.craigslist.org/search/bia`,
  `fill #email: ada@example.com`, `click …`), read from the run's `--trace` file. The answer
  replaces it when the run ends.
- **Watch.** `/watch <goal>` runs the agent once with `--save`, which writes the run as a short
  replayable script. A timer then replays it with `lightpanda run`, which needs no model and no API
  key, and the bot messages you only when the output changes.

```console
you> Find me a used road bike for sale in San Francisco under $400 on Craigslist.
     Give me the 3 best, with price and link.
bot> 1. 56cm Trek Alpha 1000, "as new", 24-speed: $350
        https://www.craigslist.org/view/d/san-francisco-56cm-trek-alpha-1000-as/…
     ...
     (19.0 s)
you> Send the B&B at automationintesting.online a message through their contact form: we
     arrive around 11pm on December 18, is late check-in possible? I am Ada Lovelace, …
bot> Your message was sent. The site now shows "Thanks for getting in touch Ada Lovelace!" …
you> /watch the 3 newest road bikes under $400 in San Francisco on Craigslist every=24h
bot> const page = new Page();
     await page.goto("https://sfbay.craigslist.org/search/bia?query=road+bike&max_price=400…");
     ...
bot> Recorded in 30.3 s (5 model calls, 144,713 tokens).
     Replay: 5512 ms, no model call.
     Now: [{"title": "Bridgestone \"Altair\" road bike, 53cm", "price": 275, …}, …]
     Checking every 1440 min, I'll tell you when it changes.
```

The timings are from `claude-haiku-5-5` runs on 2026-11-11.

## Run it

1. Create a bot with [@BotFather](https://t.me/BotFather) and copy its token.
2. Get your numeric user id, for example from [@userinfobot](https://t.me/userinfobot). The bot
   ignores every other user.
3. Build Lightpanda (`make build` in the browser repo) and copy the binary somewhere it won't be
   rebuilt underneath you.
4. Then:

```console
export TELEGRAM_BOT_TOKEN=... TELEGRAM_OWNER_ID=... LIGHTPANDA_BIN=/path/to/lightpanda
export ANTHROPIC_API_KEY=...            # or any provider `lightpanda agent` auto-detects
uv run bot.py
```

Commands: a plain message, `/watch <goal> [every=10m]` (`s`/`m`/`h`, at least 1 minute),
`/watches`, `/unwatch <id>`. Watches are stored in `watches/` and reload when the bot restarts.

| var | default | |
| --- | --- | --- |
| `TELEGRAM_BOT_TOKEN` | required | from BotFather |
| `TELEGRAM_OWNER_ID` | required | the only user the bot answers |
| `LIGHTPANDA_BIN` | required | the Lightpanda binary |
| `LP_PROVIDER` / `LP_MODEL` | auto-detected | passed as `--provider` / `--model`; set `LP_PROVIDER` when several keys are in the environment |
| `LP_COOKIES` | off | a cookie file loaded and saved on every run, so a login done in a chat carries over to watches |
| `LP_ALLOW_CIDRS` | none | comma-separated ranges exempted from `--block-private-networks`, e.g. `127.0.0.1/32` for a local test page |
| `WATCH_MIN_EVERY` | `60` | shortest allowed interval in seconds |
| `WATCH_DIR` | `./watches` | scripts, traces and watch state |

Every run passes `--block-private-networks`, so a message can't point the browser at your LAN or
the machine itself unless you exempt a range with `LP_ALLOW_CIDRS`.

## Recording a take

`take.py` records the demo on an Android phone, with nobody touching it:

```console
LP_PROVIDER=anthropic LP_MODEL=claude-haiku-5-5 uv run take.py
```

It needs `adb` and `scrcpy`, one phone plugged in with USB debugging allowed, Telegram installed,
and the phone unlocked. The rest it does itself:

- deletes the whole chat with the bot through the Bot API (bots may delete both sides of a private
  chat for 48 hours), restarts Telegram so the phone redraws it, and taps Start, so the take opens
  on `/start` and the bot's one-line intro;
- keeps the screen on and turns on Do Not Disturb, then restores both settings afterwards;
- records with `scrcpy --record` while it types each message over `adb`: the Craigslist search,
  the B&B contact form, then `/watch` on the search.

Each step waits for the bot's `event=` log line, not a timer, and the take is rejected when a
reply misses what it must contain: `$` prices with Craigslist links, the site's "Thanks for
getting in touch", a watch whose replay returns listings. A rejected take is retried from a
cleared chat, up to `--tries` times (default 3). The video lands in `results/take-<stamp>.mp4`,
next to a `.marks.txt` timeline for editing. `--only find message` runs a subset, and `--hold`
sets how long each reply stays on screen. Messages can't contain an apostrophe, which
`adb shell input text` can't type.

Expect each step to take 15 to 40 s with `claude-haiku-5-5`. Two steps fail now and then, and
neither failure is the browser's:

- On the B&B page, the agent sometimes clicks the date search's button instead of the contact
  form's Submit, because it guessed a selector that matches both. Filling the form through Lightpanda's tools and
  clicking Submit once gets the confirmation.
- The watch can record a script that replays to an empty list. Craigslist serves its results in
  more than one shape, and the agent writes its filter code against fields the replayed page
  doesn't have. The bot refuses such a watch and shows the script instead of saving it. `--save`
  doesn't replay the script before writing it, which is the real gap.

## Caveats

- The watch fires on any change to the replayed output, not on a condition. "Tell me when it
  drops below $300" records a script that reads the listings, and you get every change.
- A replay is only as stable as the selectors the agent picked. When the site changes shape, the
  script fails; after three failures in a row the bot pauses the watch and says so. Re-record it
  with `/unwatch` and `/watch`.
- Recorded scripts can contain `evaluate(...)` calls that run JavaScript in the page. They are
  shown in the chat when a watch is created; read them.
- One user, Telegram only. Each message starts a fresh browser process, so pages and logins don't
  persist between messages unless `LP_COOKIES` is set.
