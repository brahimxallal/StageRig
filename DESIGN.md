# StageRig Design Contract

## Direction
Single canonical industrial instrument archetype (Braun / Teenage Engineering / Ableton Push 3).
Shared-edge 1px hairline architectural grid with zero card-in-card nesting, zero neon glow halos,
zero decorative gradients, and zero all-caps micro-label spam.

## Polarity-Calibrated Tokens (WCAG 2.1 AA/AAA Verified)
- **Dark Console (`dark`)**: Canvas `#111214`, Surface `#181A1D`, Active `#22252A`, Hairline `#2D3138`,
  Primary Ink `#F3F2EE` (15.6:1), Secondary Ink `#A6ACB5` (7.5:1), Accent Amber `#F5B700` (9.5:1),
  Kill Red `#C62828` (5.6:1 w/ `#FFFFFF`).
- **Daylight Aluminum (`light`)**: Canvas `#E6E4DE`, Surface `#F2F0EB`, Active `#FFFFFF`, Hairline `#C8C4BA`,
  Primary Ink `#141517` (16.2:1), Secondary Ink `#52514C` (7.0:1), Accent International Orange `#C23E0A` (5.0:1),
  Kill Red `#C62828` (5.6:1 w/ `#FFFFFF`).

## Typography & Copy
- Display & Controls: `Space Grotesk` (served offline from `/fonts/`).
- Numeric Telemetry (BPM, dB, channel numbers): `IBM Plex Mono` with `font-variant-numeric: tabular-nums`.
- Sentence-case, plain active verbs. Zero middle-dot metadata chains. Zero placeholder marketing copy.

## Spatial Rhythm & Ergonomics
- Strict 4px spacing scale (`4, 8, 12, 16, 20, 24`).
- Full-bleed viewport (`100dvh`) split by 1px hairlines. Every interactive target >= 40px, real `<button>`
  or `role="slider"` semantics, visible `:focus-visible` ring, and `prefers-reduced-motion` support.
## Song pages
- Four tabs: Stage, Mixer, Setlist, Song. `song.css` uses the tokens of the page that loads it and brings no colours of its own.
- The current chord keeps one size and one place for the whole song, set by its widest chord. State changes never move it.
- One row at the bottom of the chart: the next song, Play and Record. Everything else is behind a button.
- The band page reads the song only: its own instrument and capo, never the keyboards' transpose.
