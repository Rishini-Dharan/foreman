"""Record docs/demo.gif: drive the keyless demo in Chromium, assemble frames with Pillow.

Run from the repo root with ``playwright`` and ``pillow`` installed:

    python bench/record_demo_gif.py

Starts ``foreman demo`` on a free port in a throwaway home, settles the write a crash
cut off, approves the two waiting writes in the dashboard, opens the finished plan run, and writes a GIF.
Nothing is committed; review the result before adding it to the README.
"""

from __future__ import annotations

import argparse
import io
import os
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]

CURSOR_JS = """
() => {
  if (document.getElementById('gif-cursor')) return;
  const d = document.createElement('div');
  d.id = 'gif-cursor';
  d.style.cssText = 'position:fixed;left:0;top:0;width:22px;height:22px;'
    + 'z-index:2147483647;pointer-events:none;transition:transform 60ms linear;'
    + 'filter:drop-shadow(0 1px 2px rgba(0,0,0,.45))';
  d.innerHTML = '<svg width="22" height="22" viewBox="0 0 24 24">'
    + '<path d="M4 2l16 10.5-7.2 1.6L9.5 21z" fill="#fff" stroke="#111" stroke-width="1.5"/></svg>';
  document.body.appendChild(d);
  window.addEventListener('mousemove', e => {
    d.style.transform = `translate(${e.clientX - 2}px, ${e.clientY - 2}px)`;
  }, {passive: true});
}
"""


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def wait_healthy(port: int, proc: subprocess.Popen) -> None:
    for _ in range(150):
        if proc.poll() is not None:
            raise RuntimeError(f"demo exited early:\n{proc.stdout.read() if proc.stdout else ''}")
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/healthz", timeout=1) as response:
                if response.read() == b"ok":
                    return
        except OSError:
            time.sleep(0.1)
    raise RuntimeError("demo did not become healthy")


def stop_demo(proc: subprocess.Popen) -> None:
    proc.terminate()
    try:
        proc.wait(10)
    except subprocess.TimeoutExpired:
        proc.kill()
    if proc.stdout:
        proc.stdout.close()


def plan_run_id(db: Path) -> str:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)
    try:
        row = con.execute(
            "SELECT id FROM runs2 WHERE agent='plan' ORDER BY created DESC LIMIT 1").fetchone()
    finally:
        con.close()
    if not row:
        raise RuntimeError("demo seeded no plan run")
    return row[0]


class Recorder:
    def __init__(self, page, fps: int):
        self.page, self.fps, self.frames = page, fps, []

    def grab(self) -> None:
        png = self.page.screenshot()
        self.frames.append(Image.open(io.BytesIO(png)).convert("RGB"))

    def capture(self, seconds: float) -> None:
        end, period = time.monotonic() + seconds, 1 / self.fps
        while time.monotonic() < end:
            t0 = time.monotonic()
            self.grab()
            rest = period - (time.monotonic() - t0)
            if rest > 0:
                time.sleep(rest)

    def glide(self, x0: float, y0: float, x1: float, y1: float, seconds: float) -> None:
        steps = max(2, int(seconds * self.fps))
        for i in range(1, steps + 1):
            self.page.mouse.move(x0 + (x1 - x0) * i / steps, y0 + (y1 - y0) * i / steps)
            time.sleep(1 / self.fps)
            self.grab()


def centre(page, locator) -> tuple[float, float]:
    box = locator.bounding_box()
    if not box:
        raise RuntimeError("element has no box")
    return box["x"] + box["width"] / 2, box["y"] + box["height"] / 2


def record(port: int, db: Path, fps: int) -> list[Image.Image]:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch()
        try:
            page = browser.new_page(viewport={"width": 1100, "height": 740})
            page.goto(f"http://127.0.0.1:{port}/")
            page.wait_for_selector("text=jira_create_issue")
            page.wait_for_function(
                "() => document.querySelector('#t-pending .v')?.textContent === '2'")
            page.evaluate(CURSOR_JS)
            view = page.viewport_size
            x, y = view["width"] / 2, view["height"] - 50   # below the approvals card
            page.mouse.move(x, y)
            rec = Recorder(page, fps)

            rec.capture(1.5)
            send = page.get_by_role("button", name="Send it now")
            sx, sy = centre(page, send)
            rec.glide(x, y, sx, sy, 0.6)
            rec.capture(0.6)
            send.click()
            page.wait_for_selector("#interrupted", state="hidden")
            rec.capture(1.2)                      # settled: the card is gone
            x, y = sx, sy

            ax, ay = centre(page, page.get_by_role("button", name="Approve").first)
            rec.glide(x, y, ax, ay, 0.6)
            page.get_by_role("button", name="Approve").first.click()
            page.wait_for_function(                # fail loudly if the flow changed
                "() => document.querySelector('#t-pending .v')?.textContent === '1'")
            rec.capture(2.0)                      # tile 2 -> 1, next approval row appears

            page.wait_for_selector("text=kb_save")
            bx, by = centre(page, page.get_by_role("button", name="Approve").first)
            rec.glide(ax, ay, bx, by, 0.4)
            page.get_by_role("button", name="Approve").first.click()
            page.wait_for_function(
                "() => document.querySelector('#t-pending .v')?.textContent === '0'")
            rec.capture(2.2)                      # tile -> 0, "Nothing waiting", runs update

            pid = plan_run_id(db)
            row = page.locator("tr").filter(has=page.get_by_text(pid, exact=True))
            row.scroll_into_view_if_needed()
            page.wait_for_selector(f"tr:has(td:text-is('{pid}')) >> text=done", timeout=15000)
            rec.capture(0.6)
            rx, ry = centre(page, row)
            rec.glide(bx, by, rx, ry, 0.7)
            row.click()
            page.wait_for_selector("dialog[open]")
            rec.capture(2.4)                      # journaled steps of the finished plan
            return rec.frames
        finally:
            browser.close()


def build_gif(frames: list[Image.Image], out: Path, width: int, fps: int) -> None:
    height = round(frames[0].height * width / frames[0].width)
    small = [f.resize((width, height), Image.LANCZOS) for f in frames]
    palette = small[len(small) // 3].quantize(colors=256, method=Image.MEDIANCUT)
    try:
        dither = Image.Dither.NONE
    except AttributeError:                    # Pillow < 9.1
        dither = Image.NONE
    quantized = [f.quantize(palette=palette, dither=dither) for f in small]
    out.parent.mkdir(parents=True, exist_ok=True)
    quantized[0].save(out, save_all=True, append_images=quantized[1:],
                      duration=round(1000 / fps), loop=0, optimize=True, disposal=2)


def _force_remove(func, path, _exc) -> None:
    """Windows refuses to unlink read-only files (the demo's git objects are 0444)."""
    try:
        os.chmod(path, stat.S_IWRITE)
    except OSError:
        pass
    func(path)


def remove_tree(path: Path) -> None:
    """Delete the throwaway demo home, retrying briefly in case a handle is held."""
    for _ in range(5):
        if not path.exists():
            return
        try:
            if sys.version_info >= (3, 12):
                shutil.rmtree(path, onexc=_force_remove)
            else:
                shutil.rmtree(path, onerror=lambda f, p, e: _force_remove(f, p, e))
        except OSError:
            time.sleep(0.2)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", type=Path, default=ROOT / "docs" / "demo.gif")
    ap.add_argument("--width", type=int, default=1000)
    ap.add_argument("--fps", type=int, default=10)
    args = ap.parse_args()

    home = Path(tempfile.mkdtemp(prefix="foreman-gif-")) / "demo"
    env = {**os.environ, "OPENROUTER_API_KEY": "", "GROQ_API_KEY": "", "OPENAI_API_KEY": "",
           "PYTHONIOENCODING": "utf-8", "PYTHONPATH": str(ROOT)}
    proc = None
    try:
        # free_port() closes its socket before the demo binds it, so retry a taken port
        for _ in range(3):
            port = free_port()
            proc = subprocess.Popen(
                [sys.executable, "-m", "foreman.cli", "demo", "--home", str(home),
                 "--port", str(port)],
                cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            try:
                wait_healthy(port, proc)
                break
            except RuntimeError:
                stop_demo(proc)
                proc = None
        if proc is None:
            raise RuntimeError("demo could not start (the port kept getting taken)")
        frames = record(port, home / "foreman.db", args.fps)
        build_gif(frames, args.out, args.width, args.fps)
        print(f"wrote {args.out} ({len(frames)} frames)")
        return 0
    finally:
        if proc is not None:
            stop_demo(proc)
        remove_tree(home.parent)


if __name__ == "__main__":
    raise SystemExit(main())
