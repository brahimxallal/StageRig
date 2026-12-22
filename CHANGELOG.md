# Changelog

## v2.0.0

### New
- Windows installer. It upgrades version 1, keeps your rig and needs no administrator rights.
- Setlist from Live's locators, with your own order and chord notes.
- Read-only band view with its own QR code.
- Pairing with an address and a 6-digit PIN, for phones that can't scan.
- Recording with count-in, retake and an optional sync flash and click.
- Transpose for armed instruments, patch queue, and Space or pedal trigger.
- Snapshots also save sends and rack macros.
- Rig export and import, and a demo mode that needs no Ableton.
- Cover Studio, an optional download that prepares a practice track on your PC.

### Changed
- Phones must scan a pairing code. Version 1 let any device on the network take control.
- Faders move only after your finger crosses the current value.
- The firewall rule covers the local network only.

### Fixed
- StageRig could crash on Windows while checking which system it runs on. Version 1 has this bug too.
- A saved rig that was locked or damaged at startup could be overwritten by an empty one. Version 1 has this bug too.
- Failed saves now show a message.
- Phone screens stay on over a normal `http` connection.
- Phones notice a network that goes silent, and reconnect.
- Snapshots restore rack macros after transpose adds a Pitch effect.
- Updating AbletonOSC while Live is open no longer fails with "Access denied". StageRig asks you to close Live, then finishes.
- Setup quits a running StageRig before replacing it.

## v1.0.0 — Initial Stage-Ready Release
- **Standalone Windows Build (`StageRig.exe`):** Bundles Python 3.13, offline Space Grotesk + IBM Plex Mono fonts, and offline `AbletonOSC` auto-installer into one 8.14 MB executable.
- **Zero-Hardcode Auto-Mapping:** Dynamically groups Ableton Live MIDI tracks by controller input and channel splits; auto-remaps within ~3 seconds on `.als` project switches.
- **Push-First Low Latency:** Dedicated UDP OSC reader thread + Server-Sent Events (`/api/events`) with sustain-safe arming and zero HTTP polling pileups.
- **Zero-Wi-Fi Transports:** Offline ISO 18004 SVG QR pairing hub (`/connect`) with **Bluetooth PAN** default, Mobile Hotspot, USB Tethering/ADB, and Wi-Fi LAN.
- **Universal Phone PWA:** Strict ES2017 client with iOS Safari wake recovery, Dark Console & Daylight Aluminum polarity themes (8/8 WCAG AA/AAA verified), vertical touch faders, device macros, and Setlist stepping.
