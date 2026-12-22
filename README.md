# StageRig

Zero-maintenance wireless instrument patch switcher, mixer, and setlist controller for **Ableton Live 11 / 12 / 13** over **AbletonOSC**. Open any .als set and StageRig auto-maps every MIDI keyboard bus, track pad, send, and rack macro to any iPhone or Android browser with no router or internet required.

## Highlights

- **Zero-Hardcode Auto-Mapping:** Reads MIDI input routings, channel splits, track colors, and device macros straight from Ableton Live; remaps automatically within ~3 seconds on project switch.
- **Push-First Low Latency:** Dedicated UDP OSC reader + Server-Sent Events (/api/events) with sub-50 ms switching, optimistic UI, and HTTP polling fallback for legacy phones.
- **Multi-Transport QR Hub (/connect):** Offline pure-Python SVG QR codes prioritizing **Bluetooth PAN** (default), **Mobile Hotspot**, **USB Tethering**, and **Wi-Fi LAN**.
- **Stage PWA UI:** Offline Space Grotesk + IBM Plex Mono fonts, WCAG AA/AAA Dark Console and Daylight Aluminum themes, Screen Wake Lock, Layer/Solo mode, touch faders, Setlist stepping, and one-tap **Panic**.
- **Standalone Windows Executable:** StageRig.exe bundles Python, offline fonts, and AbletonOSC (see [Releases](https://github.com/brahimxallal/StageRig/releases)).

## Quick Start

### Windows Standalone (StageRig.exe)
1. Download StageRig.exe from [Releases](https://github.com/brahimxallal/StageRig/releases) and launch it **before** Ableton Live.
2. In Live: **Settings -> Tempo & MIDI -> Control Surface -> AbletonOSC** (Input/Output: None).
3. Scan the QR code from your phone camera and tap **Install** / **Add to Home Screen**.

### From Source (Windows / macOS / Linux - Python 3.9+, stdlib only)
```bash
git clone https://github.com/brahimxallal/StageRig.git
cd StageRig
python setup.py --install
python server.py
```
Open http://127.0.0.1:8765/connect on the host PC to pair your phone.

## Transports

| Transport | Latency | Notes |
| :--- | :---: | :--- |
| **Bluetooth PAN** *(Default)* | 15-35 ms | Zero Wi-Fi/router; iPhone Personal Hotspot or Android Bluetooth Tethering |
| **Mobile Hotspot** | 2-6 ms | Fixed Windows IP http://192.168.137.1:8765; no SIM/internet needed |
| **USB Cable** | < 1 ms | USB Tethering (iOS/Android) or scripts/USB-Bridge.ps1 (adb reverse) |
| **Wi-Fi LAN** | 5-15 ms | Auto-discovered on studio or rehearsal networks |

## Build & Verify
```powershell
python tests/audit_ui.py
python setup.py --doctor
powershell -ExecutionPolicy Bypass -File scripts/build-exe.ps1
```

## Credits
Built on [AbletonOSC](https://github.com/ideoforms/AbletonOSC) (MIT).