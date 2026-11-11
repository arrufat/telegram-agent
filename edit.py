"""Turns a phone take into a 1080p video: the phone beside a panel of the three steps.

  uv run edit.py results/take-<stamp>.mp4

The panel follows the take's `.marks.txt`, which `take.py` writes from the bot's own event log:
each step is highlighted while it runs, with a clock counting the agent's own time, and the
stretches where only the agent works play faster. The clocks are drawn on the recording's
timeline before any speed change, so they count real seconds at any playback speed.
"""

import argparse
import re
import subprocess
import tempfile
from pathlib import Path

W, H, FPS = 1920, 1080, 30
BG, INK, MUTED, BLUE, GREEN = "#1c1c1c", "#f7f7ef", "#8a8a8a", "#6cc7e2", "#5fb872"
PHONE_H, PHONE_X, PHONE_Y = 1000, 250, 40
PANEL_X = 860
SPEED = 3
# Kept at normal speed at each end of an agent's run: the first draft line, the reply landing.
LEAD_IN, LEAD_OUT = 1.5, 1.0
HOLD = 4

# (label in the marks, title, what it runs, what it ends with)
STEPS = [
    (
        "find",
        "search",
        "lightpanda agent --task, on Craigslist",
        "● 3 listings with price and link",
    ),
    (
        "message",
        "message",
        "fills and submits the B&B's contact form",
        "● sent, the site confirmed",
    ),
    (
        "watch",
        "watch",
        "--save records the run as a script",
        "● replays in {replay} s, no model call",
    ),
]
TITLE = "Text your browser"
SUBTITLE = "a Telegram bot in front of lightpanda agent · Claude Haiku 5.5"
PUNCHLINE = (
    "The model runs once.",
    "Every check after that is a {replay} s replay, no model call.",
)


def font(style: str) -> str:
    return subprocess.run(
        ["fc-match", "-f", "%{file}", f"Fira Code:style={style}"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def read_marks(path: Path) -> dict[str, dict[str, float]]:
    """{step: {"sent": t, "done": t, "took": agent seconds, "replay": seconds?}}."""
    steps: dict[str, dict[str, float]] = {}
    for line in path.read_text().splitlines():
        t, label = line.split("\t", 1)
        name, _, what = label.partition(": ")
        step = steps.setdefault(name, {})
        if what == "sent":
            step["sent"] = float(t)
        elif m := re.match(r"done in ([\d.]+) s", what):
            step["done"], step["took"] = float(t), float(m[1])
            if r := re.search(r"replay (\d+) ms", what):
                step["replay"] = int(r[1]) / 1000
    return steps


def clock(start: float, seconds: float) -> str:
    e = f"clip(t-{start:.3f}\\,0\\,{seconds:.3f})"
    return f"%{{eif\\:trunc({e})\\:d}}.%{{eif\\:trunc(mod({e}*100\\,100))\\:d\\:2}}s"


class Panel:
    def __init__(self, work: Path):
        self.work, self.n, self.filters = work, 0, []
        self.regular, self.medium = font("Regular"), font("Medium")

    def text(self, text, x, y, size, colour, medium=False, when=None):
        """Static text goes through a file, so it needs no filter escaping."""
        self.n += 1
        path = self.work / f"text{self.n}.txt"
        path.write_text(text)
        self.draw(f"textfile={path}", x, y, size, colour, medium, when)

    def draw(self, source, x, y, size, colour, medium=False, when=None):
        f = self.medium if medium else self.regular
        enable = f":enable='{when}'" if when else ""
        self.filters.append(
            f"drawtext=fontfile={f}:{source}:fontsize={size}:fontcolor={colour}:x={x}:y={y}{enable}"
        )


def between(a: float, b: float) -> str:
    return f"between(t\\,{a:.3f}\\,{b:.3f})"


def build(video: Path, out: Path, replay_ms: int | None) -> None:
    marks = read_marks(video.with_suffix(".marks.txt"))
    watch = marks["watch"]
    replay = watch.get("replay") or (replay_ms / 1000 if replay_ms else None)
    if replay is None:
        raise SystemExit("the marks have no replay time for the watch: pass --replay-ms")
    duration = float(
        subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", video],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
    )

    work = Path(tempfile.mkdtemp(prefix="telegram-agent-edit-"))
    p = Panel(work)
    p.text(TITLE, PANEL_X, 100, 56, INK, medium=True)
    p.text(SUBTITLE, PANEL_X, 178, 24, MUTED)

    fast = []
    y = 290
    for i, (label, title, detail, done_text) in enumerate(STEPS, 1):
        s = marks[label]
        # The bot's clock starts when it gets the message, after the typing on screen.
        start, done = s["done"] - s["took"], s["done"]
        heading = f"{i}  {title}"
        p.text(heading, PANEL_X, y, 40, MUTED, medium=True, when=f"lt(t\\,{start:.3f})")
        p.text(heading, PANEL_X, y, 40, INK, medium=True, when=f"gte(t\\,{start:.3f})")
        p.text(detail, PANEL_X + 4, y + 56, 24, MUTED)
        digits = f"text='{clock(start, s['took'])}'"
        p.draw(digits, PANEL_X, y + 100, 60, BLUE, medium=True, when=between(start, done))
        p.draw(digits, PANEL_X, y + 100, 60, INK, medium=True, when=f"gt(t\\,{done:.3f})")
        p.text(
            done_text.format(replay=f"{replay:.1f}"),
            PANEL_X + 290,
            y + 122,
            26,
            GREEN,
            when=f"gt(t\\,{done:.3f})",
        )
        if done - LEAD_OUT > start + LEAD_IN:
            fast.append((start + LEAD_IN, done - LEAD_OUT))
        y += 215

    for k, line in enumerate(PUNCHLINE):
        p.text(
            line.format(replay=f"{replay:.1f}"),
            PANEL_X,
            925 + k * 44,
            28,
            INK,
            medium=True,
            when=f"gte(t\\,{watch['done'] + 2:.3f})",
        )
    badge = "+".join(between(a, b) for a, b in fast)
    p.text(f"▶▶ {SPEED}×", PHONE_X + 448 + 30, PHONE_Y + 10, 28, MUTED, medium=True, when=badge)

    # Normal and fast stretches, in order, over the whole recording.
    cuts, t = [], 0.0
    for a, b in fast:
        cuts += [(t, a, 1), (a, b, SPEED)]
        t = b
    cuts.append((t, duration, 1))

    graph = [
        f"color=c={BG}:s={W}x{H}:r={FPS}:d={duration:.3f}[bg]",
        f"[0:v]fps={FPS},scale=-2:{PHONE_H}:flags=lanczos[phone]",
        f"[bg][phone]overlay={PHONE_X}:{PHONE_Y}:shortest=1,"
        + ",".join(p.filters)
        + f",split={len(cuts)}"
        + "".join(f"[c{i}]" for i in range(len(cuts))),
    ]
    for i, (a, b, speed) in enumerate(cuts):
        graph.append(f"[c{i}]trim=start={a:.3f}:end={b:.3f},setpts=(PTS-STARTPTS)/{speed}[s{i}]")
    graph.append(
        "".join(f"[s{i}]" for i in range(len(cuts)))
        + f"concat=n={len(cuts)}:v=1,fps={FPS},tpad=stop_mode=clone:stop_duration={HOLD}[v]"
    )
    script = work / "graph.txt"
    script.write_text(";\n".join(graph))
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-i",
            video,
            "-/filter_complex",
            script,
            "-map",
            "[v]",
            "-c:v",
            "libx264",
            "-crf",
            "18",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            out,
        ],
        check=True,
    )
    saved = sum(b - a for a, b in fast) * (1 - 1 / SPEED)
    print(f"→ {out} ({duration - saved + HOLD:.0f} s from {duration:.0f} s)")


def main() -> None:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("video", type=Path)
    ap.add_argument("--out", type=Path)
    ap.add_argument(
        "--replay-ms", type=int, help="the watch's replay time, for takes whose marks lack it"
    )
    args = ap.parse_args()
    build(
        args.video, args.out or args.video.with_name(args.video.stem + "-edit.mp4"), args.replay_ms
    )


if __name__ == "__main__":
    main()
