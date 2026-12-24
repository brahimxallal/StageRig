# Third Hand Design Contract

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
- Full-bleed viewport (`100dvh`) split by 1px hairlines. Every interactive target >= 44px, real `<button>`
  or `role="slider"` semantics, visible `:focus-visible` ring, and `prefers-reduced-motion` support.
## First use
- A screen shows what the player needs now. The rest is behind one button per screen, named after what is inside: Sound settings, More controls, Song settings, Record settings.
- What is on never hides. A moved key shows in the top row, a moved octave beside its keyboard, Layer and Queue on Sound settings, a chosen part on Practice, a muted instrument, pitch or tempo on Song settings, a solo in its channel and in the top row, and On at the channel of a sound that plays.
- Channels start with name, fader, level and Mute. More controls adds sends, Arm, Solo and Parameters, for the Mixer and Levels together, and the phone remembers it.
- The timeline and Levels take turns. On a phone Levels takes the place of the bars.
- One tap never costs the music: Stop ignores a second tap for 0.4 seconds, and while a song plays, another song asks "Switch?", a bar "Jump?" and To start and Back to start "Restart?", for longer than a double tap. Panic and another tab take back what still waits to start. What can't be undone asks first.
- A message stays 70 ms per letter, at least 1.6 seconds, and sits above the bottom row.
- The capo and the chosen part belong to the recording, so every version of a song keeps them.
- Everyday words: On, not Armed. Save these sounds, not Snapshot. A hint shows once and goes after the first tap.
## Song pages
- Three tabs: Stage, Mixer, Songs. What isn't needed for playing is in the menu beside the song field. `song.css` uses the tokens of the page that loads it and brings no colours of its own.
- The current chord keeps one size and one place for the whole song, set by its widest chord. State changes never move it.
- One row at the bottom: Record settings, Play and Record. The next song joins it only when there is something to tap.
- While anything plays, counts in or records, Stop is on every tab. Panic is always in the top row. Stop never waits for an answer, and both say when they did not arrive.
- In a part that repeats, Up next is the chord the music really goes to.
- The timeline is the one way to choose a part. It opens with Practice a part. My view is in Song settings, and shows beside it while the chords are shifted.
- One status line names the one thing to fix. It is hidden while all is well.
- One line per song and one button: Play, Stop, Get or Try again. While a song downloads, its line shows the step, the percent and a thin bar, and only those change.
- The band page reads the song only: its own instrument and capo, never the keyboards' transpose.
