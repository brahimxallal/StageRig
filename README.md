<p align="center">
  <img src="docs/banner.svg" alt="StageRig — Wireless Instrument Switcher and Mixer for Ableton Live" width="100%" />
</p>

<p align="center">
  <a href="https://github.com/brahimxallal/StageRig/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/brahimxallal/StageRig/ci.yml?style=flat-square&label=audit%20%26%20ci&color=22C55E" alt="CI Status" /></a>
  <a href="https://github.com/brahimxallal/StageRig/releases"><img src="https://img.shields.io/github/v/release/brahimxallal/StageRig?style=flat-square&label=download&color=F5B700" alt="Latest Release" /></a>
  <img src="https://img.shields.io/badge/Ableton_Live-11_%7C_12_%7C_13-181A1D?style=flat-square" alt="Ableton Live 11 12 13" />
  <img src="https://img.shields.io/badge/Python-stdlib_only-181A1D?style=flat-square" alt="Python stdlib only" />
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-181A1D?style=flat-square" alt="MIT License" /></a>
</p>

> **What happens when a working live keyboardist and a systems programmer refuse to touch a laptop mid-song.**

**StageRig** turns any iPhone or Android phone resting on your keyboard stand into a dedicated, zero-maintenance hardware patch switcher, mixer, and setlist controller for **Ableton Live**. Open any `.als` project and StageRig automatically discovers every MIDI controller bus, channel split, track color, send, and Instrument Rack macro — with zero manual MIDI mapping, zero cloud services, and zero venue Wi-Fi required.

---

## Why This Exists

Playing live two-tier keys on Ableton Live usually breaks down in three places: reaching for a mouse between songs, losing a venue Wi-Fi router five minutes before downbeat, or cutting off a held Rhodes sustain chord when switching tracks.

StageRig solves the stage problem from both sides:

| Built for the Keyboardist | Engineered by a Programmer |
| :--- | :--- |
| **Sustain-safe patch switching:** Arms the incoming track *before* disarming siblings on that bus so held chords and reverb tails never chop. | **Push-first OSC engine:** Eliminates Ableton's 100 ms Control Surface tick-starvation trap with a single-flight burst sync, native OSC listeners, and a dedicated UDP reader thread. |
| **Zero-hardcode auto-mapping:** Groups pads automatically by each track's live `MIDI From` keyboard (and splits multi-channel controllers into separate buses). | **Sub-2 ms HTTP & SSE state stream:** Serves `/api/state` from memory and pushes live updates over Server-Sent Events (`/api/events`) with zero socket `TimeWait` buildup. |
| **No-router gig transports:** Connects over **Bluetooth PAN** (default), **Mobile Hotspot**, **USB cable**, or **Wi-Fi** via offline scannable QR codes. | **Zero external runtime dependencies:** Raw binary OSC 1.0/1.1 codec, pure-Python ISO/IEC 18004 QR SVG encoder, and offline fonts packaged into a single 8 MB `StageRig.exe`. |
| **Stage-grade touch ergonomics:** Dark Console & Daylight Aluminum themes, vertical faders with `0.0 dB` unity detent, double-tap reset, Wake Lock, Layer mode, and one-tap **Panic**. | **Universal phone & CI quality gate:** Strict ES2017 client JS (runs on old iOS/Android with Safari sleep/wake SSE recovery) verified by an automated WCAG 2.1 AA/AAA audit (`tests/audit_ui.py`). |

---

## Interface & Polarity System

Designed around an industrial hardware aesthetic (Braun / Teenage Engineering / Ableton Push 3): flush shared-edge `1px` hairline grids, zero nested cards, zero neon blur, offline **Space Grotesk + IBM Plex Mono** typography, and calibrated Dark/Daylight contrast tokens documented in [`DESIGN.md`](DESIGN.md).

<p align="center">
  <img src="docs/ui-preview.svg" alt="StageRig Dark Console Mixer and Daylight Aluminum Setlist Views" width="100%" />
</p>

- **Perform:** Auto-mapped controller bus columns, live track colors from Ableton, dB meters, **Solo** (exclusive per bus) vs. **Layer** (multi-arm stacking), inline pad/bus renaming, and quick **Scenes**.
- **Mixer:** Custom pointer-captured vertical faders (`0.0 dB` unity line, double-tap to reset), Reverb A / Delay B sends (auto-hidden if a set has 0 return tracks), and auto-discovered **Instrument Rack / Device Macros**.
- **Setlist:** Song list with Key + BPM metadata, 1-tap snapshot capture (`Intro`, `Verse`, `Chorus`, `Bridge`, `Solo`) bound by track name so reordering tracks in Live never breaks your setlist, plus oversized **Previous / Next part** stage paddles.

---

## System Architecture

<p align="center">
  <img src="docs/architecture.svg" alt="StageRig Push-First Architecture Diagram" width="100%" />
</p>

1. **Startup & Auto-Discovery:** `RigController` binds UDP `11001`, sends a pipelined burst to `AbletonOSC` (`11000`), and subscribes to Live's native property listeners (`arm`, `mute`, `solo`, `volume`, `name`, `color`, `tempo`, `is_playing`).
2. **Automatic `.als` Project Switching:** A lightweight 1-packet `/live/song/get/track_names` signature check every 3 seconds detects opening a new project, adding/deleting tracks, or reassigning keyboards — remapping every connected phone automatically with zero restarts.
3. **Observability & Error Resilience:** Captures `/live/error` packets from AbletonOSC, persists structured decision logs to `runtime/events.jsonl` and crash state to `runtime/last-error.json`, and exposes `/api/health` for instant soundcheck diagnostics.

---

## Quick Start

### Option 1: Portable Windows Executable (Zero Python Required)

1. Download **`StageRig.exe`** from [Releases](https://github.com/brahimxallal/StageRig/releases).
2. Double-click **`StageRig.exe` before opening Ableton Live** — it silently installs the bundled `AbletonOSC` script into your Ableton `User Library/Remote Scripts`, opens Windows Firewall TCP `8765`, and launches the pairing hub.
3. In Ableton Live: **Settings -> Tempo & MIDI -> Control Surface** -> select **`AbletonOSC`** *(Input/Output: None)*.
4. Scan the QR code with any iPhone or Android camera and tap **Install** / **Add to Home Screen**.

### Option 2: Run from Source (Windows / macOS / Linux — Python 3.9+)

```bash
git clone https://github.com/brahimxallal/StageRig.git
cd StageRig
python setup.py --install
python server.py
```

Open `http://127.0.0.1:8765/connect` on the host machine to scan and pair your phone. On Windows you can also double-click `StageRig.bat`; on macOS/Linux run `./start.sh`.

---

## Zero-Wi-Fi Stage Transports

StageRig listens on `0.0.0.0:8765` and auto-detects every active interface in real time on `/connect`, generating scannable offline QR codes for each transport:

| Priority | Transport | Typical Latency | Setup on Stage |
| :---: | :--- | :---: | :--- |
| **1** | **Bluetooth PAN** *(Default)* | 15–35 ms | Pair phone & PC once. Enable **Bluetooth Tethering** (Android) or **Personal Hotspot** (iPhone) -> Windows *Devices & Printers* -> **Connect using -> Access point** -> scan QR. |
| **2** | **Mobile Hotspot** | 2–6 ms | Toggle Windows Mobile Hotspot (fixed IP `http://192.168.137.1:8765`) or phone hotspot — no SIM or internet required. |
| **3** | **USB Cable** | < 1 ms | Enable **USB Tethering** (iOS/Android), or run `scripts/USB-Bridge.ps1` (`adb reverse`) and open `http://127.0.0.1:8765`. |
| **4** | **Wi-Fi LAN** | 5–15 ms | Auto-discovered on local studio or rehearsal networks. |

---

## Diagnostics, Audit & Building `.exe`

```powershell
# Live port, AbletonOSC, and Windows Firewall diagnostics
python setup.py --doctor

# Automated WCAG 2.1 contrast, ES2017 safety, and anti-slop UI audit
python tests/audit_ui.py

# Compile standalone portable dist/StageRig.exe (requires PyInstaller)
powershell -ExecutionPolicy Bypass -File scripts/build-exe.ps1
```

---

## Repository Structure

```text
StageRig/
├── server.py               # Push-first AbletonOSC engine, SSE server, BT/LAN discovery
├── stagerig_app.py         # Frameless desktop launcher & PyInstaller entry point
├── qr_svg.py               # Zero-dependency ISO/IEC 18004 QR SVG encoder
├── setup.py                # Cross-platform AbletonOSC installer & --doctor utility
├── ui.html                 # ES2017 stage PWA (Perform, Mixer, Setlist, Wake Lock)
├── connect.html            # Desktop multi-transport QR pairing & live diagnostics hub
├── DESIGN.md               # Industrial design system & WCAG contrast contract
├── docs/                   # Vector hardware banner, UI preview & architecture diagrams
├── fonts/                  # Offline Space Grotesk & IBM Plex Mono webfonts
├── scripts/
│   ├── build-exe.ps1       # Builds single-file dist/StageRig.exe with bundled AbletonOSC
│   ├── Allow-Firewall.ps1  # Opens Windows Firewall TCP 8765 across all profiles
│   └── USB-Bridge.ps1      # One-click Android ADB USB tunnel
├── tests/
│   └── audit_ui.py         # Automated 8-point WCAG & anti-slop verification gate
└── .github/workflows/ci.yml# Continuous compile, QR, and UI audit verification
```

---

## Credits & License

Built by **[Brahim Allal](https://github.com/brahimxallal)** on top of [AbletonOSC](https://github.com/ideoforms/AbletonOSC) (MIT License). Released under the [MIT License](LICENSE).