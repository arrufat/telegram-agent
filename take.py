"""Records one demo take on an Android phone with no hands on the keyboard.

Starts the bot, records the phone with scrcpy, and types each STEPS message into Telegram over adb:
a marketplace search, a contact form with a confirmation, then a watch on the search. Every step
waits on the bot's own event log, not on a timer, and the take is rejected when a reply misses
what it should contain.
"""

import argparse
import json
import os
import queue
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

HERE = Path(__file__).parent
# (label, message, events that end the step, field to check, what it must match)
STEPS = [
    (
        "find",
        "Find me a used road bike for sale in San Francisco under $400 on Craigslist. "
        "Give me the 3 best, with price and link. Keep it short.",
        ("ask", "ask-fail"),
        "answer",
        r"\$\d+.*craigslist\.org",
    ),
    (
        "message",
        "Send the B&B at automationintesting.online a message through their contact form: "
        "we arrive around 11pm on December 18, is late check-in possible? "
        "I am Ada Lovelace, ada.lovelace@example.com, phone 060012345678.",
        ("ask", "ask-fail"),
        "answer",
        r"(?i)thanks for getting in touch",
    ),
    (
        "watch",
        "/watch the 3 newest road bikes under $400 in San Francisco on Craigslist, "
        "from the search results only, with price and link every=24h",
        ("watch", "watch-fail"),
        "now",
        r"craigslist\.org/view",
    ),
]
TELEGRAM_PACKAGES = ("org.telegram.messenger", "org.telegram.messenger.web")
SEND_WORDS = re.compile(r"^(send|enviar|envoyer|senden|invia|inviare|отправить)$", re.I)


def adb(*args: str, check: bool = True) -> str:
    return subprocess.run(["adb", *args], capture_output=True, text=True, check=check).stdout


def ui_nodes() -> list[ET.Element]:
    for _ in range(5):
        out = adb("exec-out", "uiautomator", "dump", "/dev/tty", check=False)
        start, end = out.find("<?xml"), out.rfind("</hierarchy>")
        if start >= 0 and end >= 0:
            return list(ET.fromstring(out[start : end + len("</hierarchy>")]).iter("node"))
        time.sleep(0.5)
    sys.exit("uiautomator dump failed: is the phone unlocked?")


def bounds(node: ET.Element) -> tuple[int, int, int, int]:
    x1, y1, x2, y2 = map(int, re.findall(r"\d+", node.get("bounds", "")))
    return x1, y1, x2, y2


def point(node: ET.Element, right: bool = False) -> tuple[int, int]:
    x1, y1, x2, y2 = bounds(node)
    x = x2 - (y2 - y1) // 2 if right else (x1 + x2) // 2
    return x, (y1 + y2) // 2


def tap(at: tuple[int, int]) -> None:
    adb("shell", "input", "tap", str(at[0]), str(at[1]))


def input_field() -> ET.Element:
    fields = [n for n in ui_nodes() if n.get("class") == "android.widget.EditText"]
    if not fields:
        sys.exit("no message field on screen: is the bot's chat open?")
    return max(fields, key=lambda n: bounds(n)[1])


def ensure_input() -> None:
    """Taps "Start Bot" when the chat is new or its history was cleared."""
    for _ in range(5):
        nodes = ui_nodes()
        if any(n.get("class") == "android.widget.EditText" for n in nodes):
            return
        start = [n for n in nodes if re.fullmatch(r"start( bot)?", n.get("text", ""), re.I)]
        if start:
            tap(point(start[0]))
        time.sleep(2)
    sys.exit("no message field and no Start button: is the bot's chat open?")


def send_button(field: ET.Element) -> ET.Element:
    nodes = ui_nodes()
    for n in nodes:
        if SEND_WORDS.match(n.get("content-desc", "").strip()):
            return n
    _, fy1, fx2, fy2 = bounds(field)
    row = [
        n
        for n in nodes
        if n.get("clickable") == "true"
        and bounds(n)[0] >= fx2 - 10
        and fy1 - 40 <= (bounds(n)[1] + bounds(n)[3]) // 2 <= fy2 + 40
    ]
    if not row:
        sys.exit("can't find Telegram's send button")
    return max(row, key=lambda n: bounds(n)[0])


# The field and the Send arrow stay put between messages; a uiautomator dump costs 1-2 s.
SPOTS: dict[str, tuple[int, int]] = {}
SCREEN = (0, 0)
# Below Telegram's chat header, which covers the top of the message list.
HEADER_BOTTOM = 0


def locate_controls() -> None:
    """Finds the field and the Send arrow before recording, so the first message isn't slow."""
    global SCREEN, HEADER_BOTTOM
    w, h = map(int, re.findall(r"\d+", adb("shell", "wm", "size"))[-2:])
    SCREEN = (w, h)
    back = [n for n in ui_nodes() if n.get("content-desc") == "Go back"]
    HEADER_BOTTOM = bounds(back[0])[3] if back else h // 8
    SPOTS["field"] = point(input_field())
    tap(SPOTS["field"])
    time.sleep(0.6)
    adb("shell", "input", "text", "x")
    time.sleep(0.4)
    # Telegram's Send view overlaps the field; its arrow sits at the right end.
    SPOTS["send"] = point(send_button(input_field()), right=True)
    adb("shell", "input", "keyevent", "67")
    adb("shell", "input", "keyevent", "4")
    time.sleep(0.6)


def type_message(text: str) -> None:
    tap(SPOTS["field"])
    time.sleep(0.4)
    adb("shell", "input", "keycombination", "113", "29")
    adb("shell", "input", "keyevent", "67")
    assert "'" not in text, "adb input text can't type an apostrophe inside single quotes"
    # In one go: the keyboard pushes the last reply up under the header for as
    # long as it is open.
    adb("shell", "input", "text", "'" + text.replace(" ", "%s") + "'")
    time.sleep(0.4)
    tap(SPOTS["send"])
    time.sleep(0.3)
    adb("shell", "input", "keyevent", "4")  # BACK hides the keyboard


def telegram(method: str, **params) -> dict:
    url = f"https://api.telegram.org/bot{os.environ['TELEGRAM_BOT_TOKEN']}/{method}"
    req = urllib.request.Request(
        url, json.dumps(params).encode(), {"content-type": "application/json"}
    )
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.load(r)["result"]
        except (urllib.error.URLError, ConnectionError, TimeoutError):
            if attempt == 2:
                raise
            time.sleep(2)


def clear_chat(chat_id: str, back: int = 2000) -> None:
    """Deletes both sides of the bot's chat, so the take starts on an empty screen.

    Bots may delete any message under 48 h old in a private chat, and ids there count up from 1,
    so a probe message gives the newest id and everything below it goes in batches of 100.
    """
    newest = telegram("sendMessage", chat_id=chat_id, text="·")["message_id"]
    ids = list(range(max(1, newest - back), newest + 1))
    for i in range(0, len(ids), 100):
        telegram("deleteMessages", chat_id=chat_id, message_ids=ids[i : i + 100])


def swipe(frm: float, to: float, ms: int) -> None:
    """A vertical swipe through the middle of the screen, as fractions of its height."""
    w, h = SCREEN
    x = str(w // 2)
    adb("shell", "input", "swipe", x, str(int(h * frm)), x, str(int(h * to)), str(ms))


def read_script() -> None:
    """Scrolls back to the recorded script, then down through it at reading pace.

    The script and the watch's result arrive together, and Telegram leaves the
    view at the result, so the script would only fly past. Messages are
    text-bearing ViewGroups whose bounds stop at the screen edge: the script's
    first line shows once its top is below the header, and the end is reached
    once the newest message ends above the message field.
    """
    for _ in range(12):
        nodes = ui_nodes()
        script = [n for n in nodes if "new Page()" in n.get("text", "")]
        if script and bounds(script[-1])[1] > HEADER_BOTTOM:
            break
        swipe(0.3, 0.75, 500)
        time.sleep(0.3)
    time.sleep(3)
    for _ in range(15):
        nodes = ui_nodes()
        field_top = min(bounds(n)[1] for n in nodes if n.get("class") == "android.widget.EditText")
        messages = [n for n in nodes if n.get("text") and n.get("class").endswith(".ViewGroup")]
        if not messages or max(bounds(n)[3] for n in messages) <= field_top:
            return
        swipe(0.7, 0.4, 1500)
        time.sleep(1.5)


class Bot:
    def __init__(self, env: dict[str, str]):
        self.events: queue.Queue[dict[str, str]] = queue.Queue()
        self.proc = subprocess.Popen(
            [sys.executable, str(HERE / "bot.py")], env=env, stderr=subprocess.PIPE, text=True
        )
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        for line in self.proc.stderr:
            sys.stderr.write("  bot | " + line)
            if m := re.search(r"event=(\S+)(.*)", line):
                fields = dict(re.findall(r"(\w+)=(\S+)", m[2]))
                for key in ("now", "answer"):
                    rest = re.search(rf"{key}=(.*)$", line)
                    fields[key] = rest[1].strip() if rest else ""
                self.events.put({"event": m[1], **fields})

    def wait(self, *names: str, timeout: float) -> dict[str, str]:
        end = time.monotonic() + timeout
        while (left := end - time.monotonic()) > 0:
            try:
                ev = self.events.get(timeout=left)
            except queue.Empty:
                break
            if ev["event"] in names:
                return ev
        raise TimeoutError(f"no {'/'.join(names)} from the bot in {timeout:.0f} s")

    def drain(self) -> None:
        while not self.events.empty():
            self.events.get_nowait()

    def stop(self) -> None:
        self.proc.send_signal(signal.SIGINT)
        try:
            self.proc.wait(10)
        except subprocess.TimeoutExpired:
            self.proc.kill()


def preflight() -> tuple[str, str, str]:
    for var in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_OWNER_ID", "LIGHTPANDA_BIN"):
        if not os.environ.get(var):
            sys.exit(f"{var} is not set")
    devices = [line for line in adb("devices").splitlines()[1:] if line.endswith("\tdevice")]
    if len(devices) != 1:
        sys.exit("connect exactly one phone with USB debugging allowed (adb devices)")
    if subprocess.run(["pgrep", "-f", r"[b]ot\.py"], capture_output=True).stdout:
        sys.exit("another bot.py is polling this token: stop it first")
    adb("shell", "input", "keyevent", "224")  # WAKEUP
    if "isKeyguardShowing=true" in adb("shell", "dumpsys", "window"):
        sys.exit("the phone is locked: unlock it and run again")
    stay_on = adb("shell", "settings", "get", "global", "stay_on_while_plugged_in").strip()
    adb("shell", "svc", "power", "stayon", "usb")
    packages = adb("shell", "pm", "list", "packages", "org.telegram")
    pkg = next((p for p in TELEGRAM_PACKAGES if f"package:{p}\n" in packages + "\n"), None)
    if not pkg:
        sys.exit("Telegram isn't installed on the phone")
    username = telegram("getMe")["username"]
    return pkg, username, stay_on


def notification_keys() -> list[str]:
    """Keys of the apps' notifications on screen; the system's (user -1) stay."""
    out = adb("shell", "dumpsys", "notification", "--noredact")
    keys = re.findall(r"NotificationRecord\(0x[0-9a-f]+: pkg=\S+ .*? key=(0\|[^ ]+?):?\)?\s", out)
    return sorted(set(keys))


def quiet_phone():
    """Keeps notifications out of the take, and returns what undoes it.

    Do Not Disturb alone only mutes sound by default, so an app's pop-up still
    lands on screen: pop-ups are turned off too. The notifications already
    posted are snoozed, which takes their icons off the status bar, and
    unsnoozed afterwards.
    """
    heads_up = adb("shell", "settings", "get", "global", "heads_up_notifications_enabled").strip()
    zen_mode = adb("shell", "settings", "get", "global", "zen_mode").strip()
    adb("shell", "cmd", "notification", "set_dnd", "priority")
    adb("shell", "settings", "put", "global", "heads_up_notifications_enabled", "0")
    snoozed = notification_keys()
    for key in snoozed:
        adb("shell", "cmd", "notification", "snooze", "--for", "1800000", f"'{key}'", check=False)

    def restore() -> None:
        for key in snoozed:
            adb("shell", "cmd", "notification", "unsnooze", f"'{key}'", check=False)
        setting = ("global", "heads_up_notifications_enabled")
        if heads_up == "null":
            adb("shell", "settings", "delete", *setting, check=False)
        else:
            adb("shell", "settings", "put", *setting, heads_up, check=False)
        if zen_mode == "0":
            adb("shell", "cmd", "notification", "set_dnd", "off", check=False)

    return restore


def record(args: argparse.Namespace, bot: Bot, pkg: str, username: str) -> None:
    clear_chat(os.environ["TELEGRAM_OWNER_ID"])
    # An open chat keeps showing messages deleted through the API until it is reopened.
    adb("shell", "am", "force-stop", pkg)
    adb(
        "shell",
        "am",
        "start",
        "-a",
        "android.intent.action.VIEW",
        "-d",
        f"tg://resolve?domain={username}",
        pkg,
    )
    time.sleep(2.5)
    ensure_input()
    locate_controls()

    restore = quiet_phone()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    rec = subprocess.Popen(
        [
            "scrcpy",
            "--no-audio",
            "--no-control",
            "--max-size=1600",
            f"--record={args.out}",
            "--window-title=telegram-agent take",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    t0 = time.monotonic()
    marks = []

    def mark(label: str) -> None:
        marks.append((time.monotonic() - t0, label))
        print(f"[{marks[-1][0]:6.1f}s] {label}")

    ok = False
    try:
        time.sleep(2)
        for label, message, events, field, expect in STEPS:
            if args.only and label not in args.only:
                continue
            mark(f"{label}: sent")
            type_message(message)
            ev = bot.wait(*events, timeout=args.step_timeout)
            if ev["event"] != events[0]:
                raise RuntimeError(f"{label} failed, see the bot log above")
            if not re.search(expect, ev[field], re.S):
                raise RuntimeError(f"bad take: {label} {field} doesn't match {expect!r}")
            took = ev.get("s") or ev.get("rec_s")
            replay = f", replay {ev['run_ms']} ms" if ev.get("run_ms", "-1") != "-1" else ""
            mark(f"{label}: done in {took} s{replay}")
            if label == "watch":
                time.sleep(2)
                read_script()
            time.sleep(args.hold)
        ok = True
    finally:
        rec.send_signal(signal.SIGINT)
        rec.wait(15)
        restore()
        marks_file = args.out.with_suffix(".marks.txt")
        marks_file.write_text("".join(f"{t:.1f}\t{label}\n" for t, label in marks))
        print(("take saved: " if ok else "take FAILED, partial video: ") + str(args.out))
        print("timeline: " + str(marks_file))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--out", type=Path, default=HERE / "results" / f"take-{time.strftime('%Y%m%d-%H%M%S')}.mp4"
    )
    ap.add_argument("--hold", type=float, default=5, help="seconds to linger on each reply")
    ap.add_argument("--step-timeout", type=float, default=240)
    ap.add_argument("--tries", type=int, default=3, help="attempts before giving up")
    ap.add_argument("--only", nargs="+", choices=[s[0] for s in STEPS], help="run only these steps")
    args = ap.parse_args()

    pkg, username, stay_on = preflight()
    work = Path(tempfile.mkdtemp(prefix="telegram-agent-take-"))
    env = {**os.environ, "WATCH_DIR": str(work / "watches"), "PYTHONUNBUFFERED": "1"}

    bot = None
    try:
        bot = Bot(env)
        bot.wait("ready", timeout=30)
        for attempt in range(1, args.tries + 1):
            bot.drain()
            try:
                record(args, bot, pkg, username)
                break
            except (RuntimeError, TimeoutError) as e:
                print(f"attempt {attempt}/{args.tries} failed: {e}")
                if attempt == args.tries:
                    raise
                args.out.unlink(missing_ok=True)
    finally:
        if bot:
            bot.stop()
        adb("shell", "settings", "put", "global", "stay_on_while_plugged_in", stay_on, check=False)


if __name__ == "__main__":
    main()
