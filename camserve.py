#!/usr/bin/env python3
"""
Pi Camera web server with manual + auto snapshots.

Endpoints:
    /                live view + capture button + gallery
    /stream.mjpg     raw MJPEG stream
    /snapshot.jpg    single current frame (not saved)
    /capture         POST: save current frame as a manual snapshot
    /snapshots/list  JSON list of saved snapshots (newest first)
    /snapshots/<f>   serve a saved snapshot

Auto-snapshot rule:
    Whenever the scene transitions from "all black" to "not all black",
    schedule a snapshot AUTO_DELAY_SEC later. Only the AUTO_MAX_KEEP
    most recent auto snapshots are retained.

Usage:
    python3 camserve.py            # listens on 0.0.0.0:8000
    python3 camserve.py 8080       # custom port
"""

import io
import json
import re
import socketserver
import sys
import threading
import time
from datetime import datetime
from http import server
from pathlib import Path
from threading import Condition

from picamera2 import Picamera2
from picamera2.encoders import MJPEGEncoder
from picamera2.outputs import FileOutput

# ---- config ----
MAIN_SIZE = (960, 540)
LORES_SIZE = (320, 180)           # used only for brightness sampling
FRAME_RATE = 10                   # cap stream fps; raise for smoother live view
BLACK_THRESHOLD = 10              # mean Y-plane value below this counts as black
AUTO_DELAY_SEC = 10               # delay after black->light transition
AUTO_MAX_KEEP = 100               # retention cap on auto snapshots
BRIGHTNESS_POLL_SEC = 1.0

SCRIPT_DIR = Path(__file__).resolve().parent
SNAPSHOT_DIR = SCRIPT_DIR / "snapshots"
SNAPSHOT_DIR.mkdir(exist_ok=True)

SAFE_NAME = re.compile(
    r"^(auto|manual)_\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}-\d{3}\.jpg$"
)

PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Pi Camera</title>
<style>
  body { margin:0; background:#111; color:#eee; font-family:sans-serif; }
  header { padding:10px 14px; display:flex; gap:12px; align-items:center; flex-wrap:wrap; }
  header h2 { margin:0; font-size:18px; }
  button { padding:8px 14px; font-size:14px; cursor:pointer;
           background:#333; color:#eee; border:1px solid #555; border-radius:4px; }
  button:hover { background:#444; }
  .live { display:block; max-width:100%; margin:0 auto; }
  h3 { padding:0 14px; margin:14px 0 6px; font-size:13px; color:#aaa;
       text-transform:uppercase; letter-spacing:1px; }
  h3 .legend { color:#666; text-transform:none; letter-spacing:0; font-weight:normal; }
  .gallery { display:grid; grid-template-columns:repeat(auto-fill,minmax(180px,1fr));
             gap:6px; padding:6px 14px 14px; }
  .cell { background:#1a1a1a; border-radius:3px; overflow:hidden; }
  .cell.auto   { border-left:3px solid #6cf; }
  .cell.manual { border-left:3px solid #fc6; }
  .cell img { width:100%; height:130px; object-fit:cover; display:block; }
  .cell .label { font-size:11px; color:#999; padding:4px 6px; word-break:break-all; }
  #status { color:#9c9; font-size:13px; }
  .empty { padding:8px 14px; color:#666; font-size:13px; }
</style>
</head>
<body>
<header>
  <h2>Pi Camera</h2>
  <button id="cap">Take snapshot</button>
  <span id="status"></span>
</header>
<img class="live" src="/stream.mjpg" alt="live stream">
<h3>Snapshots <span class="legend">(blue = auto, orange = manual)</span></h3>
<div class="gallery" id="g"></div>
<script>
const g = document.getElementById('g');
const status = document.getElementById('status');
async function load() {
  try {
    const r = await fetch('/snapshots/list');
    const items = await r.json();
    if (!items.length) {
      g.innerHTML = '<div class="empty">no snapshots yet</div>';
      return;
    }
    g.innerHTML = items.map(f => {
      const cls = f.startsWith('auto_') ? 'auto' : 'manual';
      return `<div class="cell ${cls}">
        <a href="/snapshots/${f}" target="_blank"><img src="/snapshots/${f}" loading="lazy"></a>
        <div class="label">${f}</div>
      </div>`;
    }).join('');
  } catch (e) {
    status.textContent = 'gallery load failed';
  }
}
document.getElementById('cap').onclick = async () => {
  status.textContent = 'capturing...';
  try {
    const r = await fetch('/capture', { method: 'POST' });
    const j = await r.json();
    status.textContent = j.ok ? 'saved ' + j.name : 'capture failed';
  } catch (e) {
    status.textContent = 'capture error';
  }
  load();
  setTimeout(() => { status.textContent = ''; }, 4000);
};
load();
setInterval(load, 5000);
</script>
</body>
</html>
"""

picam2 = None
output = None


class StreamingOutput(io.BufferedIOBase):
    def __init__(self):
        self.frame = None
        self.condition = Condition()

    def write(self, buf):
        with self.condition:
            self.frame = buf
            self.condition.notify_all()


def latest_frame(timeout=2.0):
    with output.condition:
        output.condition.wait(timeout=timeout)
        return output.frame


def save_snapshot(kind):
    frame = latest_frame()
    if frame is None:
        return None
    ts = datetime.now().strftime("%Y-%m-%d_%H-%M-%S-%f")[:-3]
    name = f"{kind}_{ts}.jpg"
    (SNAPSHOT_DIR / name).write_bytes(frame)
    return name


def prune_auto():
    files = sorted(
        SNAPSHOT_DIR.glob("auto_*.jpg"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for old in files[AUTO_MAX_KEEP:]:
        try:
            old.unlink()
        except OSError:
            pass


def brightness_watcher():
    was_black = False
    pending_at = None
    while True:
        time.sleep(BRIGHTNESS_POLL_SEC)
        try:
            arr = picam2.capture_array("lores")
            mean = float(arr[: LORES_SIZE[1]].mean())  # Y plane only
        except Exception as e:
            print(f"brightness sample failed: {e}", file=sys.stderr)
            continue
        now = time.time()
        now_black = mean < BLACK_THRESHOLD

        if pending_at is not None and now >= pending_at:
            name = save_snapshot("auto")
            if name:
                print(f"auto snapshot saved: {name}")
                prune_auto()
            pending_at = None

        if was_black and not now_black and pending_at is None:
            pending_at = now + AUTO_DELAY_SEC
            print(
                f"black->light transition (mean={mean:.1f}); "
                f"auto snapshot scheduled in {AUTO_DELAY_SEC}s"
            )

        was_black = now_black


class Handler(server.BaseHTTPRequestHandler):
    def _send(self, body, content_type, status=200, extra=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?", 1)[0]

        if path == "/":
            self._send(PAGE.encode("utf-8"), "text/html; charset=utf-8")
            return

        if path == "/snapshot.jpg":
            f = latest_frame()
            if not f:
                self.send_error(503, "no frame yet")
                return
            self._send(f, "image/jpeg", extra={"Cache-Control": "no-store"})
            return

        if path == "/stream.mjpg":
            self.send_response(200)
            self.send_header("Age", "0")
            self.send_header("Cache-Control", "no-cache, private")
            self.send_header("Pragma", "no-cache")
            self.send_header(
                "Content-Type", "multipart/x-mixed-replace; boundary=FRAME"
            )
            self.end_headers()
            try:
                while True:
                    with output.condition:
                        output.condition.wait()
                        frame = output.frame
                    self.wfile.write(b"--FRAME\r\n")
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Content-Length", str(len(frame)))
                    self.end_headers()
                    self.wfile.write(frame)
                    self.wfile.write(b"\r\n")
            except (BrokenPipeError, ConnectionResetError):
                pass
            return

        if path == "/snapshots/list":
            files = sorted(
                SNAPSHOT_DIR.glob("*.jpg"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            body = json.dumps([p.name for p in files]).encode("utf-8")
            self._send(body, "application/json")
            return

        if path.startswith("/snapshots/"):
            name = path[len("/snapshots/"):]
            if not SAFE_NAME.match(name):
                self.send_error(404)
                return
            p = SNAPSHOT_DIR / name
            if not p.is_file():
                self.send_error(404)
                return
            try:
                data = p.read_bytes()
            except OSError:
                self.send_error(404)
                return
            self._send(
                data, "image/jpeg", extra={"Cache-Control": "public, max-age=60"}
            )
            return

        self.send_error(404)

    def do_POST(self):
        if self.path == "/capture":
            name = save_snapshot("manual")
            body = json.dumps({"ok": bool(name), "name": name}).encode("utf-8")
            self._send(body, "application/json", status=200 if name else 503)
            return
        self.send_error(404)


class ThreadedServer(socketserver.ThreadingMixIn, server.HTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def main():
    global picam2, output
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8000

    picam2 = Picamera2()
    config = picam2.create_video_configuration(
        main={"size": MAIN_SIZE},
        lores={"size": LORES_SIZE, "format": "YUV420"},
        encode="main",
        controls={"FrameRate": FRAME_RATE},
    )
    picam2.configure(config)
    output = StreamingOutput()
    picam2.start_recording(MJPEGEncoder(), FileOutput(output))

    threading.Thread(target=brightness_watcher, daemon=True).start()

    try:
        addr = ("0.0.0.0", port)
        print(f"Serving on http://{addr[0]}:{addr[1]}/")
        print(f"Snapshots dir: {SNAPSHOT_DIR}")
        ThreadedServer(addr, Handler).serve_forever()
    finally:
        picam2.stop_recording()


if __name__ == "__main__":
    main()
