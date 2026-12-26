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
- **Meters**: quiet, loud and over are `#16A34A`, `#F5B700` and `#F04438` on dark, `#0F6B32`, `#B57200` and `#A31515` on light.
  They differ in brightness too, so nobody has to tell green from amber.

## Typography & Copy
- Display & Controls: `Space Grotesk` (served offline from `/fonts/`).
- Numeric Telemetry (BPM, dB, channel numbers): `IBM Plex Mono` with `font-variant-numeric: tabular-nums`.
- Chords and keys: ♭ and ♯ from `Third Hand Signs` (`scripts/signs_font.py`), ° for diminished, ø for half-diminished, a long dash for a bar without a chord. Never a question mark, and never a font of the phone. Files keep plain letters.
- Sentence-case, plain active verbs. Zero middle-dot metadata chains. Zero placeholder marketing copy.
- The one exception is the tally of the camera phone's page (`camera.html`), which has to read from 2 to 3 metres away: a border around the whole screen and one big
  line in capitals, `READY · 4K 30` with its dot, in Ready Green `#22C55E`, Accent Amber, Kill Red, Work Blue `#2563EB`, Saved Cyan `#22D3EE` or Lost Orange `#FF6B2C`,
  each 4.5:1 at least against its letters. Everything else on that page follows this contract.

## Spatial Rhythm & Ergonomics
- Strict 4px spacing scale (`4, 8, 12, 16, 20, 24`).
- Full-bleed viewport (`100dvh`) split by 1px hairlines. Every interactive target >= 44px, real `<button>`
  or `role="slider"` semantics, visible `:focus-visible` ring, and `prefers-reduced-motion` support.
- Only `transform` and `opacity` move. Colours change at once. Looks for a mouse stand in `@media (hover:hover)`, because a
  finger would leave them behind.
## First use
- What a player changes while playing is on the screen itself, at every size, and works where it is tapped: the key, full screen and Panic in the top row of every tab, each octave above its sounds, Layer, Queue and the saved sounds below them, the camera, Play and Record at the bottom of Stage, a fader, Reverb, Delay, Solo and Mute on every channel, Undo and Redo below them, and Loop and the parts of a song above its chords.
- What opens, opens in place. Pan, Arm, more sends than two and the knobs of a sound open inside its channel, and the bars of a chosen part below its name. The button that was tapped stays under the finger, and the same button or All closes it. No button leads to another page for something that belongs here.
- Calmer never means fewer controls. A control is not taken away or moved behind another button to tidy a page: it gets smaller, joins its group, or opens in place. `direct()` in `tests/ui_check.py` holds the list.
- Where a browser has no full screen, its button says in one line what helps. From the Home Screen the page is full already, so the button is gone.
- Only what is set once is behind a named button: Song settings, Record settings, Settings, and the menu beside the song field.
- What is on never hides. A moved key or octave shows between its two buttons, Layer and Queue on their own buttons, a chosen part by its name and on Play and Record, a muted instrument, pitch or tempo on Song settings, a solo in its channel and on the Mixer tab, Auto Write on its switch and on the Mixer tab, and On at the channel of a sound that plays.
- There is one mixer, the Mixer tab. Songs has one level, the song's own track, under Balance: a small box beside its button that lies over the bars, so nothing moves and the chord stays in sight. Open Mixer in it leads to that track in the Mixer.
- One row stands below the channels, sideways beside them: Undo, Redo, the switch Auto Write, and the place for Re-enable automation. That place stays empty until there is something to do, so no channel moves for it. While a finger holds a fader, nothing but the meters comes, goes or moves on the whole page.
- Every channel has a dB meter beside its fader, on the fader's own scale, so 0 dB is at one height for both. It shows left and right, and a line keeps the highest level for a moment. The whole ladder is lit from the start and what covers it moves, so no level costs a layout. A dashed line cuts it into steps, no gradient. The PC is asked for levels only while the Mixer is in sight, and a channel out of sight is not drawn. With less motion the meters move four times a second.
- Holding a name picks its channel, and a tap on other names picks them too. One fader then moves all of them by as many dB. Main never goes along.
- One tap never costs the music: Stop ignores a second tap for 0.4 seconds, and while a song plays, another song asks "Switch?", a bar "Jump?" and To start and Back to start "Restart?", for longer than a double tap. Panic asks "Again" for 2.5 seconds, as the key asks "Reset?", and holding it for 0.4 seconds works too. Panic and another tab take back what still waits to start.
- What can't be undone asks first, in the place of the tap: the button says "Delete?" for 2.5 seconds, and a second tap does it, but not the second one of a double tap. Never ask with a box of the browser. It stops the whole page, and Panic with it.
- While Live plays, counts in or records, what can't be undone is off, with the reason beside it, or it asks. Panic and Stop are never off: beside an open dialog a tap on them counts too, the camera's sheet leaves both free on every phone, and the preview of a video shows Stop as soon as something plays.
- A message stays 70 ms per letter, at least 1.6 seconds, and sits above the rows at the bottom.
- The capo and the chosen part belong to the recording, so every version of a song keeps them.
- Everyday words: On, not Armed. Save these sounds, not Snapshot. No script, port, firewall or packet, and no Wi-Fi as the cause when nobody knows it. Settings say in a sentence what is wrong and what helps. A hint shows once and goes after the first tap.
## Song pages
- Three tabs: Stage, Mixer, Songs. What isn't needed for playing is in the menu beside the song field. `song.css` uses the tokens of the page that loads it and brings no colours of its own.
- The current chord keeps one size and one place for the whole song, set by its widest chord. State changes never move it.
- One row at the bottom of Stage and Songs: Play and Record, after the camera on Stage and after Record settings on Songs. A chosen part counts on the chart that shows it. Everywhere else both take the whole song. In the Mixer only Stop is there, while something plays. The next song joins the row on a chart, when there is something to tap.
- While anything plays, counts in or records, Stop is on every tab. Panic is always one small button in the top row, never a row of its own. When a large text leaves no room, the word beside the tempo goes first, then Panic shows its sign, then full screen stands beside the tabs. Stop never waits for an answer, and both say when they did not arrive.
- In a part that repeats, Up next is the chord the music really goes to.
- A tap on its name chooses a part. Its bars open below it, with one bar more or less and a wave with two handles for any other range. There is no second way to choose bars. My view stands beside Balance and Song settings, and names the key the player reads while the chords are shifted.
- On a small phone or with large text the whole chart scrolls. The chord stays at the top and the tools at the bottom, sideways at the right of the chord. What a tool opens comes into sight, and closed, the chart is back at its place.
- One status line names the one thing to fix. It is hidden while all is well. On Stage the pads show which sounds are on and the camera's button says Off, Connect, Check or Ready with its picture, like Ready 4K 30, so no news of them moves a pad. A pad is at least 56 px high, and two keyboards with four sounds each fit a phone of 320 x 568, sideways too.
- A song has a short name in one line, and in the line below stands which recording it is, like Live version. What an uploader adds to a title is left out, what belongs to the name stays, and Song settings and files have it whole. A phone's larger text gives a name more lines, but never the place of the chord.
- What happens now, like Playing or Ready in Live, has a line of its own below the facts of the song. Sideways it stands first, and facts that don't fit are left out. So the chord below never moves.
- One line per song and one button: Play, Stop, Get or Try again. While a song downloads, its line shows the step, the percent and a thin bar, and only those change.
- A song plays as soon as it is downloaded. Until its chords are there its line keeps Play, the percent stands in the place of the chord, and what needs bars is left out. When they come, the bars appear below and everything else stays where it is. If nobody can find them, the reason and Try again stand there.
- The band page reads the song only: its own instrument and capo, never the keyboards' transpose.
## Camera and video
- The camera's sheet says in one sentence what is wrong. Below it stand one code, the address with the PIN, and the way for an iPhone that warns, at the same place. Record brings the sheet only when a camera phone is in use and not ready. Then it has one button to record without it and Cancel, and goes by itself once the camera is ready. It never comes to somebody who films nothing, and never starts to record.
- After Keep one line on every tab follows the video, with its step like 2 of 4 and a thin bar, until the finished video was saved or closed. A problem goes first. The line is as high for one word as for three rows of them, and on Stage it comes and goes only with a tap.
- Auto-Master and Raw are two buttons at the video. A tap changes the sound at the same place while it plays, without a gap. What another phone chose waits until the video stands still.
