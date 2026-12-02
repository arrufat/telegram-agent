"""A Telegram bot that relays messages to `lightpanda agent` and replays watches with `run`.

A plain message is one `agent --task` run. `/watch <goal>` records the run as a script once, then
replays it on a timer with no model call and reports only when its output changes.
"""

import asyncio
import html
import json
import logging
import os
import re
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from telegram import LinkPreviewOptions, Update
from telegram.constants import ParseMode
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
OWNER = int(os.environ["TELEGRAM_OWNER_ID"])
BIN = os.environ["LIGHTPANDA_BIN"]
PROVIDER = os.environ.get("LP_PROVIDER")
MODEL = os.environ.get("LP_MODEL")
EFFORT = os.environ.get("LP_EFFORT")
COOKIES = os.environ.get("LP_COOKIES")
ALLOW = [c for c in os.environ.get("LP_ALLOW_CIDRS", "").split(",") if c]
WATCHES = Path(os.environ.get("WATCH_DIR", Path(__file__).parent / "watches"))
AGENT_TIMEOUT = 300
RUN_TIMEOUT = 60
DEFAULT_EVERY = 600
MIN_EVERY = int(os.environ.get("WATCH_MIN_EVERY", 60))
MAX_FAILS = 3
TG_LIMIT = 4000
PROGRESS_EVERY = 0.8
PROGRESS_LINES = 8

log = logging.getLogger("telegram-agent")


async def run_lp(args: list[str], timeout: int) -> tuple[int, str, str, float]:
    cmd = [BIN, *args, "--block-private-networks"]
    for cidr in ALLOW:
        cmd += ["--block-cidrs", f"-{cidr}"]
    if COOKIES:
        if Path(COOKIES).exists():
            cmd += ["--cookie", COOKIES]
        cmd += ["--cookie-jar", COOKIES]
    start = time.monotonic()
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return -1, "", f"timed out after {timeout} s", time.monotonic() - start
    return proc.returncode, out.decode().strip(), err.decode().strip(), time.monotonic() - start


def agent_args(task: str) -> list[str]:
    args = ["agent", "--task", task, "--verbosity", "low"]
    if PROVIDER:
        args += ["--provider", PROVIDER]
    if MODEL:
        args += ["--model", MODEL]
    if EFFORT:
        args += ["--effort", EFFORT]
    return args


def field_name(selector: str) -> str:
    """A CSS selector as the word a person would use: `#contact-email` is "contact email".

    Quoted text and ids name a field; class names are often styling noise, so a selector with only
    those is just "field".
    """
    if quoted := re.findall(r"[\"']([^\"']+)[\"']", selector):
        return quoted[-1]
    if ids := re.findall(r"#([A-Za-z][\w-]*)", selector):
        word = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", ids[-1])
        return re.sub(r"[-_]+", " ", word).lower()
    if tags := re.findall(r"(?:^|[\s>+~])([a-z]+)(?![\w-])", selector):
        return {"input": "field", "a": "link"}.get(tags[-1], tags[-1])
    return "field" if selector else ""


def step_line(ev: dict) -> str | None:
    """One trace tool call as a short line for the live draft, or None to leave it out.

    Selectors are named, not quoted, so the chat shows no code.
    """
    name, args = ev.get("name"), ev.get("args") or {}
    target = field_name(args.get("selector", ""))
    if url := args.get("url"):
        u = urlsplit(url)
        line = f"open {u.netloc}{u.path if u.path != '/' else ''}"
    elif name == "fill":
        line = f"fill {target}: {str(args.get('value', ''))[:40]}"
    elif name in ("click", "press", "selectOption", "setChecked"):
        line = f"{re.sub(r'(?<=[a-z])(?=[A-Z])', ' ', name).lower()} {target}".strip()
    elif name == "search":
        line = f"search {args.get('query', '')}"
    elif name == "extract":
        line = "extract"
    elif name == "evaluate":
        line = "run page JS"
    elif name in ("tree", "markdown", "html", "findElement", "detectForms", "interactiveElements"):
        line = "read page"
    else:
        return None
    return line + (" ✗" if ev.get("error") else "")


async def stream_progress(bot, chat_id: int, trace: Path, header: str) -> None:
    """Streams the run's browser steps from its live trace into a Telegram draft until cancelled."""
    draft_id = uuid.uuid4().int % 2**31 or 1
    lines: list[str] = []
    seen = 0
    sent, sent_at = None, 0.0
    while True:
        try:
            rows = trace.read_text().splitlines()
        except OSError:
            rows = []
        for row in rows[seen:]:
            try:
                ev = json.loads(row)
            except ValueError:
                break
            seen += 1
            if ev.get("type") == "tool" and (line := step_line(ev)) and line != (lines or [""])[-1]:
                lines.append(line)
        text = header + "".join(f"\n› {line}" for line in lines[-PROGRESS_LINES:])
        # A draft is a 30 s preview, so refresh it even when nothing changed.
        if text != sent or time.monotonic() - sent_at > 20:
            try:
                await bot.send_message_draft(chat_id, draft_id, text)
            except Exception as e:  # drafts are a nicety; never fail the run over one
                log.info("event=draft-fail err=%s", e)
                return
            sent, sent_at = text, time.monotonic()
        await asyncio.sleep(PROGRESS_EVERY)


async def with_progress(update: Update, trace: Path, header: str, run):
    chat = update.message.chat_id
    task = asyncio.create_task(stream_progress(update.get_bot(), chat, trace, header))
    try:
        return await run
    finally:
        task.cancel()


def failure(code: int, err: str) -> str:
    err = re.sub(r"\x1b\[[0-9;]*m", "", err)
    tail = "\n".join(err.splitlines()[-5:]) or "(no stderr)"
    return f"lightpanda failed (exit {code}):\n{tail}"


def markdown_html(text: str) -> str:
    """The subset of markdown agents write in answers, as Telegram HTML."""
    text = html.escape(text)
    text = re.sub(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)", r'<a href="\2">\1</a>', text)
    text = re.sub(r"\*\*([^*\n]+)\*\*", r"<b>\1</b>", text)
    # Inline code reads as plain text in a chat.
    return re.sub(r"`([^`\n]+)`", r"\1", text)


def value_block(out: str) -> str:
    """A replayed value as a Telegram code block, pretty-printed when it is JSON."""
    try:
        out, lang = json.dumps(json.loads(out), indent=2, ensure_ascii=False), "json"
    except ValueError:
        lang = "text"
    return f'<pre><code class="language-{lang}">{html.escape(out)}</code></pre>'


async def reply(update: Update, text: str, pre: bool = False, md: bool = False) -> None:
    chunks = [text[i : i + TG_LIMIT] for i in range(0, len(text), TG_LIMIT)] or ["(empty)"]
    for chunk in chunks:
        if pre:
            await update.message.reply_text(
                f"<pre>{html.escape(chunk)}</pre>", parse_mode=ParseMode.HTML
            )
        elif md:
            await update.message.reply_text(
                markdown_html(chunk),
                parse_mode=ParseMode.HTML,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        else:
            await update.message.reply_text(chunk)


def parse_every(words: list[str]) -> tuple[list[str], int]:
    if words and (m := re.fullmatch(r"every=(\d+)([smh]?)", words[-1])):
        seconds = int(m[1]) * {"": 60, "s": 1, "m": 60, "h": 3600}[m[2]]
        return words[:-1], max(MIN_EVERY, seconds)
    return words, DEFAULT_EVERY


def trace_summary(path: Path) -> tuple[str, float | None]:
    """The recording's cost, and how long its closing replay took in seconds.

    `--save` replays the script it writes once with no model, and that replay
    is what runs after the last model call.
    """
    try:
        events = [json.loads(line) for line in path.read_text().splitlines()]
    except (OSError, ValueError):
        return "", None
    if not events or events[-1].get("type") != "end":
        return "", None
    end = events[-1]
    tokens = end.get("tokens", {})
    total = tokens.get("input", 0) + tokens.get("output", 0)
    models = [e for e in events if e.get("type") == "model"]
    replay = (end["t"] - models[-1]["t"]) / 1000 if models else None
    return f"{end.get('model_calls', 0)} model calls, {total:,} tokens", replay


def interval(seconds: int) -> str:
    return f"{seconds // 60} min" if seconds % 60 == 0 else f"{seconds} s"


def save_watch(w: dict) -> None:
    (WATCHES / f"{w['id']}.json").write_text(json.dumps(w, ensure_ascii=False, indent=2))


def schedule(app: Application, w: dict) -> None:
    app.job_queue.run_repeating(tick, interval=w["every"], first=w["every"], name=w["id"], data=w)


async def tick(context: ContextTypes.DEFAULT_TYPE) -> None:
    w = context.job.data
    code, out, err, elapsed = await run_lp(["run", w["script"]], RUN_TIMEOUT)
    if code != 0:
        w["fails"] += 1
        log.info("event=tick-fail id=%s fails=%d", w["id"], w["fails"])
        if w["fails"] >= MAX_FAILS:
            w["paused"] = True
            context.job.schedule_removal()
            await context.bot.send_message(
                w["chat"],
                f"Watch {w['id']} failed {MAX_FAILS} times in a row, paused. The page may have "
                f"changed shape: /unwatch {w['id']} and /watch again to re-record.\n"
                + failure(code, err),
            )
        save_watch(w)
        return
    w["fails"] = 0
    if out != w["last"]:
        await context.bot.send_message(
            w["chat"],
            f"Watch {w['id']} changed ({elapsed * 1000:.0f} ms, no model call)\n"
            f"{html.escape(w['goal'])}\n\nBefore:{value_block(w['last'])}Now:{value_block(out)}",
            parse_mode=ParseMode.HTML,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
        log.info("event=changed id=%s ms=%.0f now=%s", w["id"], elapsed * 1000, out)
        w["last"] = out
    save_watch(w)


async def ask(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    trace = WATCHES / f".ask-{uuid.uuid4().hex[:6]}.trace.jsonl"
    args = [*agent_args(update.message.text), "--trace", str(trace)]
    try:
        code, out, err, elapsed = await with_progress(
            update, trace, "Browsing…", run_lp(args, AGENT_TIMEOUT)
        )
    finally:
        trace.unlink(missing_ok=True)
    if code != 0:
        log.info("event=ask-fail code=%d err=%s", code, json.dumps(failure(code, err)))
        await reply(update, failure(code, err))
        return
    await reply(update, f"{out}\n\n({elapsed:.1f} s)", md=True)
    log.info("event=ask s=%.1f answer=%s", elapsed, json.dumps(out, ensure_ascii=False))


async def watch(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    words, every = parse_every(context.args)
    goal = " ".join(words)
    if not goal:
        await reply(update, "Usage: /watch <what to check> [every=10m]")
        return
    wid = uuid.uuid4().hex[:6]
    script = WATCHES / f"{wid}.js"
    trace = WATCHES / f"{wid}.trace.jsonl"
    args = [*agent_args(goal), "--save", str(script), "--trace", str(trace)]
    code, saved_out, err, rec_s = await with_progress(
        update, trace, f"Recording watch {wid}…", run_lp(args, AGENT_TIMEOUT)
    )
    if code != 0 or not script.exists():
        log.info("event=watch-fail code=%d err=%s", code, json.dumps(failure(code, err)))
        await reply(update, failure(code, err))
        return
    cost, run_s = trace_summary(trace)
    if saved_out:
        # `--save` already replayed the script and printed what it returned.
        out = saved_out
    else:
        code, out, err, run_s = await run_lp(["run", str(script)], RUN_TIMEOUT)
    if code != 0:
        log.info("event=watch-fail code=%d err=%s", code, json.dumps(failure(code, err)))
        await reply(update, "The recorded script does not replay.\n" + failure(code, err))
        return
    if out.strip() in ("", "[]", "{}", "null"):
        log.info("event=watch-fail code=0 err=empty")
        await reply(update, "The recorded script replays to nothing, so there is nothing to watch.")
        await reply(update, script.read_text(), pre=True)
        return
    w = {
        "id": wid,
        "chat": update.message.chat_id,
        "goal": goal,
        "every": every,
        "script": str(script),
        "last": out,
        "fails": 0,
        "paused": False,
    }
    save_watch(w)
    schedule(context.application, w)
    await reply(update, script.read_text(), pre=True)
    replay = f"Replay: {run_s * 1000:.0f} ms, no model call.\n" if run_s is not None else ""
    await update.message.reply_text(
        f"Recorded in {rec_s:.1f} s ({cost}).\n{replay}\n"
        f"Now:{value_block(out)}Checking every {interval(every)}, I'll tell you when it changes.",
        parse_mode=ParseMode.HTML,
    )
    run_ms = run_s * 1000 if run_s is not None else -1
    log.info("event=watch id=%s rec_s=%.1f run_ms=%.0f now=%s", wid, rec_s, run_ms, out)


async def list_watches(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    lines = []
    for path in sorted(WATCHES.glob("*.json")):
        w = json.loads(path.read_text())
        state = "paused" if w["paused"] else f"every {interval(w['every'])}"
        lines.append(f"{w['id']} ({state}): {w['goal']}\n  last: {w['last']}")
    await reply(update, "\n\n".join(lines) or "No watches.")


async def unwatch(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    wid = context.args[0] if context.args else ""
    files = [p for p in WATCHES.glob(f"{wid}.*")] if re.fullmatch(r"[0-9a-f]{6}", wid) else []
    if not files:
        await reply(update, "Usage: /unwatch <id> (see /watches)")
        return
    for job in context.job_queue.get_jobs_by_name(wid):
        job.schedule_removal()
    for p in files:
        p.unlink()
    await reply(update, f"Watch {wid} removed.")
    log.info("event=unwatch id=%s", wid)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await reply(
        update,
        "Tell me what to do on the web and I'll do it in a browser.",
    )


async def ready(app: Application) -> None:
    log.info("event=ready")


def main() -> None:
    logging.basicConfig(format="%(asctime)s %(message)s", level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    WATCHES.mkdir(exist_ok=True)
    app = Application.builder().token(TOKEN).post_init(ready).build()
    owner = filters.User(user_id=OWNER)
    app.add_handler(CommandHandler("start", start, filters=owner))
    app.add_handler(CommandHandler("watch", watch, filters=owner, block=False))
    app.add_handler(CommandHandler("watches", list_watches, filters=owner))
    app.add_handler(CommandHandler("unwatch", unwatch, filters=owner))
    app.add_handler(MessageHandler(owner & filters.TEXT & ~filters.COMMAND, ask, block=False))
    for path in WATCHES.glob("*.json"):
        w = json.loads(path.read_text())
        if not w["paused"]:
            schedule(app, w)
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
