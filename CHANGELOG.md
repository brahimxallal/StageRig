# Changelog

## v1.0.0 — Initial Stage-Ready Release
- **Standalone Windows Build (`StageRig.exe`):** Bundles Python 3.13, offline Space Grotesk + IBM Plex Mono fonts, and offline `AbletonOSC` auto-installer into one 8.14 MB executable.
- **Zero-Hardcode Auto-Mapping:** Dynamically groups Ableton Live MIDI tracks by controller input and channel splits; auto-remaps within ~3 seconds on `.als` project switches.
- **Push-First Low Latency:** Dedicated UDP OSC reader thread + Server-Sent Events (`/api/events`) with sustain-safe arming and zero HTTP polling pileups.
- **Zero-Wi-Fi Transports:** Offline ISO 18004 SVG QR pairing hub (`/connect`) with **Bluetooth PAN** default, Mobile Hotspot, USB Tethering/ADB, and Wi-Fi LAN.
- **Universal Phone PWA:** Strict ES2017 client with iOS Safari wake recovery, Dark Console & Daylight Aluminum polarity themes (8/8 WCAG AA/AAA verified), vertical touch faders, device macros, and Setlist stepping.