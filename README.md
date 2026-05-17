# Pi Camera Web Server

A small single-file Python server that exposes a Raspberry Pi camera over the
local network: live MJPEG stream, manual snapshot button, browsable gallery,
and an automatic snapshot whenever the scene transitions from "all black" to
"not black".

## Features

- **Live view** at `http://<pi-ip>:8000/` (auto-updating MJPEG).
- **Manual snapshot** button on the page. Saved with a millisecond datestamp.
- **Auto snapshot**: every time the camera goes from a fully-black frame to a
  non-black frame, one snapshot is captured 10 seconds later. Useful for
  catching whatever activity caused the lights to come on.
- **Gallery** of saved snapshots, newest first, with auto/manual color tags.
- **Retention**: the 100 most recent auto snapshots are kept; older ones are
  deleted. Manual snapshots are never auto-deleted.

Files:

| File | Purpose |
|---|---|
| `camserve.py` | The server itself. Snapshots go to `./snapshots/` next to it. |
| `camserve.service` | Templated systemd unit so it starts on boot. |

## Prerequisites

- Raspberry Pi OS Bookworm or Bullseye (current builds ship with `picamera2`).
- Camera module connected and enabled (`sudo raspi-config` → Interface Options
  → Camera, then reboot).
- Verify the camera is detected:
  ```bash
  rpicam-hello --list-cameras
  ```
- Verify `picamera2` is importable:
  ```bash
  python3 -c "import picamera2"
  # if it fails: sudo apt install -y python3-picamera2
  ```

## Quick start (no auto-start)

1. Copy the script to the Pi from your workstation:
   ```bash
   scp camserve.py pi@<pi-ip>:~/
   ```
2. SSH in and run it:
   ```bash
   python3 ~/camserve.py            # default port 8000
   python3 ~/camserve.py 8080       # custom port
   ```
3. Open `http://<pi-ip>:8000/` in any browser on the same network.

Stop with `Ctrl+C`.

## Install as a systemd service (starts on boot)

The unit file uses an `@` template, so `%i` gets filled in with whichever
username you enable it for. It assumes the script lives in `/home/<user>/`.
If you put it elsewhere, see [Installing at a custom location](#installing-at-a-custom-location).

1. Copy both files to the Pi:
   ```bash
   scp camserve.py camserve.service pi@<pi-ip>:~/
   ```
2. SSH into the Pi and install:
   ```bash
   sudo mv ~/camserve.service /etc/systemd/system/camserve@.service
   sudo systemctl daemon-reload
   sudo systemctl enable --now camserve@$(whoami).service
   ```
3. Verify it's running:
   ```bash
   systemctl status camserve@$(whoami).service
   journalctl -u camserve@$(whoami).service -f    # live logs
   ```
4. Open `http://<pi-ip>:8000/`.

### Installing at a custom location

If your `camserve.py` lives somewhere other than `/home/<user>/` (e.g. you
cloned the repo into `/var/www/html/raspi-camera` or `/opt/raspi-camera`),
patch the unit's paths before reloading. Replace `INSTALL_DIR` with your
actual path:

```bash
INSTALL_DIR=/var/www/html/raspi-camera
sudo sed -i "s|/home/%i|$INSTALL_DIR|g" /etc/systemd/system/camserve@.service
sudo chown -R $USER:$USER "$INSTALL_DIR"      # so snapshots/ is writable
sudo systemctl daemon-reload
sudo systemctl restart camserve@$(whoami).service
```

If the service was already in a crash-restart loop with the wrong path, run
`sudo systemctl stop camserve@$(whoami).service` before the `sed`.

Common commands:

```bash
sudo systemctl restart camserve@$(whoami).service   # restart after editing camserve.py
sudo systemctl stop    camserve@$(whoami).service   # stop
sudo systemctl disable camserve@$(whoami).service   # don't start on boot
```

## How auto snapshots work

A background thread samples a low-resolution version of the video stream once
per second and computes the mean brightness of the Y (luma) channel.

- If the mean is below `BLACK_THRESHOLD` (default `10` on a 0-255 scale), the
  frame is considered "all black".
- When the state flips from black to not-black, a snapshot is scheduled for
  `AUTO_DELAY_SEC` (default `10`) seconds later.
- The trigger only re-arms after the scene goes black again. So a single
  black→light transition produces exactly one snapshot, regardless of what
  the light level does afterward.

After saving, the script trims the `auto_*.jpg` set to at most
`AUTO_MAX_KEEP` (default `100`) files, oldest deleted first.

## Tuning

The tunables are at the top of `camserve.py`:

```python
MAIN_SIZE = (1280, 720)       # stream + snapshot resolution
LORES_SIZE = (320, 180)       # cheap stream used only for brightness sampling
BLACK_THRESHOLD = 10          # raise if dim scenes are being treated as black
AUTO_DELAY_SEC = 10
AUTO_MAX_KEEP = 100
BRIGHTNESS_POLL_SEC = 1.0
```

After editing, restart the service:
```bash
sudo systemctl restart camserve@$(whoami).service
```

## File layout on the Pi

```
/home/<user>/
├── camserve.py
└── snapshots/
    ├── auto_2026-05-17_14-23-05-123.jpg
    ├── manual_2026-05-17_14-25-10-001.jpg
    └── ...
```

To wipe history: `rm /home/<user>/snapshots/*.jpg`.

## HTTP endpoints

| Path | Method | Description |
|---|---|---|
| `/` | GET | HTML page (live view + capture button + gallery) |
| `/stream.mjpg` | GET | Raw MJPEG stream |
| `/snapshot.jpg` | GET | Single current frame, not saved |
| `/capture` | POST | Save current frame as a manual snapshot. Returns JSON. |
| `/snapshots/list` | GET | JSON array of saved snapshot filenames, newest first |
| `/snapshots/<name>` | GET | Serve a saved snapshot |

Example: snapshot from a script every minute via cron on another machine:
```bash
curl -X POST http://<pi-ip>:8000/capture
```

## Security note

There's no authentication — anyone on the network can view the camera and
trigger snapshots. Run it only on a trusted LAN, or put it behind a reverse
proxy with auth (nginx + basic auth is the easiest add-on).

## Troubleshooting

- **"No cameras available"** — ribbon cable seating, or camera not enabled in
  `raspi-config`. Reboot after enabling.
- **Service starts then immediately fails** — `journalctl -u camserve@$(whoami)
  -n 50` shows the traceback. The most common cause is `picamera2` missing in
  the system Python; install with `sudo apt install python3-picamera2`.
- **Port already in use** — something else is bound to 8000. Either stop it
  or change the port in `camserve.service` (`ExecStart=... camserve.py 8080`)
  and `daemon-reload` + `restart`.
- **Auto snapshots never fire** — your "dark" scene probably isn't actually
  below the threshold. Watch the logs: `journalctl -u camserve@$(whoami) -f`
  prints the mean value on every transition. Raise `BLACK_THRESHOLD` if dim
  scenes are reading >10.
