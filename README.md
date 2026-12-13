# Reolink Enhanced ONVIF Proxy

An ONVIF proxy that unlocks advanced PTZ features for Reolink cameras in [Frigate](https://frigate.video) and other ONVIF clients.

## The Problem

Reolink PTZ cameras expose a minimal ONVIF implementation — only basic continuous pan/tilt/zoom. They don't support `RelativeMove`, `AbsoluteMove`, or position reporting via ONVIF, which means:

- **Autotracking doesn't work** — Frigate needs `RelativeMove` with FOV translation
- **Click-to-move doesn't work** — also requires `RelativeMove`
- **Absolute zoom doesn't work** — needs `AbsoluteMove`
- **No position feedback** — camera doesn't report where it's pointing

Reolink cameras *do* support all of this through their proprietary HTTP API — the gap is purely a protocol translation problem.

## The Solution

This proxy sits between Frigate and your Reolink camera. It presents itself as a fully-featured ONVIF PTZ device and translates commands to Reolink's HTTP API behind the scenes.

```
┌─────────┐    ONVIF     ┌─────────────┐   Reolink HTTP   ┌──────────┐
│ Frigate  │ ◄──────────► │   Proxy     │ ◄──────────────► │ Camera   │
│          │  port 8001   │             │    port 80       │          │
└─────────┘               └─────────────┘                  └──────────┘
                     Video (RTSP) goes direct ─────────────────►
```

The proxy handles only PTZ control. Video streams (RTSP) still go directly from the camera to Frigate.

## Features

- **RelativeMove with FOV** → re-centered with Reolink's `Set3DPos`, then an exact zoom step from a per-camera magnification curve
- **AbsoluteMove zoom** → translated to `StartZoomFocus`
- **ContinuousMove** → passed through to `PtzCtrl`
- **Position reporting** → real pan/tilt/zoom from `GetPtzCurPos` and `GetZoomFocus`
- **Presets** → passed through to camera
- **Multi-camera support** — one proxy instance handles multiple cameras
- **Credential pass-through** — no passwords stored in proxy config; credentials from Frigate's ONVIF config are forwarded to the camera

## Quick Start

### Docker (recommended)

1. Create a `config.yml`:

```yaml
cameras:
  - name: front_yard
    host: 192.168.1.10    # Camera IP
    port: 80              # Camera HTTP port
    listen_port: 8001     # ONVIF port for Frigate to connect to
  - name: back_yard
    host: 192.168.1.11
    port: 80
    listen_port: 8002
```

2. Run with Docker Compose:

```yaml
services:
  reolink-onvif-proxy:
    image: ghcr.io/rgregg/reolink-enhanced-onvif-proxy:main
    volumes:
      - ./config.yml:/config.yml:ro
    network_mode: host
    restart: unless-stopped
```

Or build from source:

```yaml
services:
  reolink-onvif-proxy:
    build: https://github.com/rgregg/reolink-enhanced-onvif-proxy.git
    volumes:
      - ./config.yml:/config.yml:ro
    network_mode: host
    restart: unless-stopped
```

### Without Docker

```bash
pip install .
reolink-onvif-proxy -c config.yml
```

## Frigate Configuration

Point each camera's ONVIF config at the proxy instead of the camera:

```yaml
cameras:
  front_yard:
    ffmpeg:
      inputs:
        - path: rtsp://192.168.1.10/h264Preview_01_main  # Direct to camera
    onvif:
      host: 192.168.1.100   # Proxy IP (or localhost if co-located)
      port: 8001             # Proxy listen_port from config.yml
      user: admin            # Camera credentials — passed through by proxy
      password: your_password
    autotracking:
      enabled: true
```

## How It Works

### RelativeMove Translation

Frigate's autotracker and click-to-move send ONVIF `RelativeMove` commands with normalized FOV offsets (e.g., "move 0.3 right and 0.2 up within the current field of view"). Drag-to-zoom adds a zoom value that is the drawn box's size as a fraction of the frame (positive = zoom in so the box fills the frame, negative = zoom out so the current view shrinks to the box).

On cameras with `Set3DPos` the proxy does this in two steps:

1. **Center** — `Set3DPos` with a frame-sized box centered on the target. The camera pans/tilts so the box center becomes the view center, accounting for its current zoom. The camera ignores boxes with a negative origin, so for targets left of or above center the box is shrunk until it fits (the camera zooms in a little as a side effect).
2. **Zoom** — the camera's own box-to-zoom mapping is far weaker than the box implies (a half-frame box gives about 1.3x), so the proxy sets the zoom step directly: target magnification = current / box fraction, converted to a step with the camera's `zoom_magnification` curve. Pan-only moves restore the starting zoom step.

The command returns immediately and `GetStatus` reports `MOVING` until both steps finish, so Frigate waits for the whole move.

#### Calibrating zoom

Magnification per zoom step is model-specific and non-linear. Measure it once (e.g. step through zoom positions, grab frames, and compare scale by feature matching) and set it per camera:

```yaml
    zoom_magnification: {0: 1.0, 8: 1.42, 16: 2.12, 24: 3.45, 32: 6.14, 41: 12.7}
```

Values between points are interpolated in log space. Without a curve the proxy assumes magnification grows geometrically from 1x to `max_zoom_magnification` (default 4.0) across the zoom range.

#### Cameras without `Set3DPos` (e.g. TrackMix)

These fall back to closed-loop `ContinuousMove`: each axis moves in turn while the proxy polls the position, then up to two correction passes. Set `fov_pan_units`/`fov_tilt_units` to the position units spanning the full view **at 1x zoom** (the proxy divides by the current magnification from `zoom_magnification`). Measure by nudging the camera and comparing frames: a TrackMix is about 805 pan / 900 tilt units.

Learned at runtime, per camera:
- **Counter direction** — lake_view's pan position counts down going right; a TrackMix counts up.
- **Overshoot** — polling lag plus coast after `Stop`, used as lead on later moves.
- **Minimum movement** — every command moves at least some fixed distance whatever the speed or pulse length (~20 units on a TrackMix, 7-11 on an RLC-823S1/S2), so the proxy stops once it is within half of that step instead of swinging back and forth across the target. That sets the accuracy floor (about +/-1.5% of the frame at 1x on a TrackMix). If you have measured it, set `min_step_units` so the very first moves after a restart already respect it.

The first move or two after a restart are less accurate while these are learned.

#### Frigate's stale zoom

Frigate seeds its `RelativeMove` request from the camera position at startup and, for cameras with autotracking zoom enabled, never clears the zoom field, so plain clicks carry a stale zoom value. The proxy only honors a zoom translation when the request also carries a zoom speed, which Frigate always sets for a real drag-to-zoom.

Some models (TrackMix) also aren't detected as zoom-capable by `reolink_aio`; the proxy then reads and sets zoom with raw `GetZoomFocus`/`StartZoomFocus`.

### Position Reporting

The proxy queries the camera's `GetPtzCurPos` and `GetZoomFocus` endpoints when Frigate polls `GetStatus`, providing real-time position and move status feedback needed for autotracking calibration.

### Capabilities Advertised

The proxy advertises these ONVIF capabilities that Frigate detects:

| Capability | Description |
|-----------|-------------|
| `pt-r-fov` | Relative pan/tilt within FOV (autotracking, click-to-move) |
| `zoom-a` | Absolute zoom positioning |
| `zoom-r` | Relative zoom |
| `pt` | Continuous pan/tilt |
| `zoom` | Continuous zoom |
| `focus` | Focus control |

## Supported Cameras

Tested with Reolink PTZ cameras that support the `Set3DPos` HTTP API command. Check if your camera supports it:

```bash
curl -s -X POST "http://CAMERA_IP/api.cgi?cmd=GetAbility&user=USER&password=PASS" \
  -H "Content-Type: application/json" \
  -d '[{"cmd":"GetAbility","action":0,"param":{"User":{"userName":"USER"}}}]' \
  | grep -o "supportPtz3DLocation.*"
```

If you see `supportPtz3DLocation` with a non-zero version, your camera is compatible.

## Configuration Reference

```yaml
cameras:
  - name: string          # Camera name (for logging)
    host: string          # Camera IP address
    port: int             # Camera HTTP API port (default: 80, use 443 for HTTPS)
    username: string      # Camera credentials
    password: string
    listen_port: int      # Port the proxy listens on for ONVIF connections
    # Optional: tune click-to-move precision per camera
    fov_pan_units: int    # Horizontal FOV in position units at full zoom-out (default: 170)
    fov_tilt_units: int   # Vertical FOV in position units at full zoom-out (default: 95)
    move_speed: int       # Movement speed for feedback moves, 1-64 (default: 15)
    min_step_units: float # Smallest distance one move command travels (default: 0 = learn it)
```

The `fov_pan_units` and `fov_tilt_units` values control how far the camera moves for click-to-move. Increase them if the camera doesn't move far enough, decrease if it overshoots. These values are automatically scaled by zoom level — when zoomed in, movements are proportionally smaller.

## License

MIT
