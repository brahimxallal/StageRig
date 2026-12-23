<p align="center">
  <img src="docs/banner.svg" alt="StageRig: Wireless Instrument Switcher and Mixer for Ableton Live" width="100%" />
</p>

<p align="center">
  <a href="https://github.com/brahimxallal/StageRig/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/brahimxallal/StageRig/ci.yml?style=flat-square&label=audit%20%26%20ci&color=22C55E" alt="CI Status" /></a>
  <a href="https://github.com/brahimxallal/StageRig/releases"><img src="https://img.shields.io/github/v/release/brahimxallal/StageRig?style=flat-square&label=download&color=F5B700" alt="Latest Release" /></a>
  <img src="https://img.shields.io/badge/Ableton_Live-11_%7C_12_%7C_13-181A1D?style=flat-square" alt="Ableton Live 11 12 13" />
  <img src="https://img.shields.io/badge/Python-stdlib_only-181A1D?style=flat-square" alt="Python stdlib only" />
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-181A1D?style=flat-square" alt="MIT License" /></a>
</p>

StageRig turns an iPhone or Android phone into a patch switcher, mixer and song player for Ableton Live. Open a Live set and your tracks appear on the phone as pads. The phone talks to your PC over Bluetooth, a hotspot, USB or Wi-Fi, and nothing goes through a cloud service.

<p align="center">
  <img src="docs/stage.png" alt="StageRig stage view with eight instrument pads in two keyboard groups" width="100%" />
</p>

## Install on Windows

1. Download `StageRig-Setup.exe` from [Releases](https://github.com/brahimxallal/StageRig/releases) and open it. It needs no administrator rights. The file isn't code-signed, so Windows may show a SmartScreen warning.
2. In Ableton Live, open **Settings > Tempo & MIDI** and choose **AbletonOSC** as a Control Surface. You do this once.
3. Scan the QR code in the StageRig window with your phone.

StageRig installs its AbletonOSC script in your User Library. If you have changed that script yourself, StageRig leaves it alone until you choose Repair, and then it keeps a backup. If Ableton Live is open during an update, StageRig asks you to close it and then finishes the update.

**Coming from version 1:** run Setup. It quits the old copy, looks for it beside Setup, on your Desktop and in Downloads, and brings your saved rig along. The old EXE is renamed to `StageRig.exe.bak`. If you kept version 1 in another folder, move Setup into that folder first.

`StageRig.exe` is the portable version for people who don't want to install anything.

### Try it without Ableton

```powershell
StageRig.exe --demo
```

Demo mode shows a sample rig, opens no MIDI or OSC ports and saves nothing.

## On stage

- **Stage:** pads are grouped by the keyboard that plays them. A new patch is armed before the old one is disarmed. Layer stacks instruments, and Queue holds a patch until you tap Go, press Space or use a pedal on CC 66.
- **Snapshots:** save the armed instruments with their levels, sends and rack macros. Tracks are matched by name, so reordering them in Live is fine.
- **Mixer:** volume, sends and mute. Tap **Parameters** to open an instrument's controls. A fader moves only after your finger crosses its current position, so levels don't jump. What you change in Live shows on the phone at once.
- **Transpose:** one key for every keyboard, up to 11 semitones up or down, always in the top bar.
- **Octave:** each keyboard has its own, up to 4 octaves up or down. StageRig finds the keyboards from your Live set.
- **Record:** one tap. The take starts at the beginning of the song, or at the playhead if you choose, and stops at the end of the song or when you press Stop. It then plays back, with **Keep** or **Redo**. Redo keeps the earlier take. An optional screen flash and sync click help you line up video.
- **Band view:** a second QR code gives your band a read-only page with the current section, chords and beat.
- **Songs:** type a title. The recording downloads by itself, joins your open Live set and shows its chords.
- **Sections:** jump between the locators in your Live set, change their order and add chords or notes. Open them from the menu next to the search field on **Songs**.
- **Panic:** stops playback, disarms MIDI tracks and sends sustain off and all notes off to the MIDI output chosen for AbletonOSC.

### How transpose works

StageRig puts one of Live's Pitch effects, named **StageRig Pitch**, at the start of each sound you arm. It sets the pitch before it arms the next sound. Your own Pitch effects stay as they are, and Drum Racks are never shifted. The key and octaves are saved in your Live set.

- Tap the value twice to reset it.
- StageRig adds the effect by itself in Live 12.3 or newer. In older versions, put a Pitch effect at the start of each track first.
- MIDI clips on those tracks go through the same effect, so changing the key also changes how they play back.

The phone screen stays on while StageRig is open. On a normal `http` connection this starts with your first tap. If the network drops, the phone says so within about 10 seconds and reconnects by itself.

## Songs

Open **Songs**, type a title and tap **Get**. Typing mistakes are fine, and a link works too. StageRig finds the recording, downloads it, lines up its bars and puts it into your open Live set. The row shows how far it is, and a thin line on the **Songs** tab shows it from everywhere else.

- **Your set keeps playing.** A new song joins on StageRig's own track, muted, with one silent bar in front. When you tap **Play**, Live takes the song's tempo and bars and starts it.
- **Newest on top.** Every song you type is in one list. Tap a title to read its chords, also while another song plays.
- **Wrong recording?** Open the chart, then **More** and **Wrong song?** to choose another one.
- You can mute instruments, change the key or the tempo, and type your own chord over a wrong one.
- **Record only a part.** Open the chart, tap **Record: Whole song**, then a section, or the first and the last bar. The take starts and stops there by itself.
- Chords, key, tempo and sections are estimates, so check them before a gig.
- A saved song opens again without internet.
- Songs can be up to 12 minutes long, 15 minutes from a link.

The menu next to the search field has the rest: edit the list, make more lists, put all songs into Live at once, and copy a list to a USB drive. Open that drive on another PC with the portable `StageRig.exe`. Once a song is copied you can pull the drive out.

### What gets downloaded

New songs need a Windows x64 PC. The first time a phone opens **Songs**, StageRig gets its download tools by itself, about 150 MB. Muting instruments needs one more file of 136 MB. `THIRD-PARTY-NOTICES.txt` lists each part and its license.

Searches go to YouTube, and so does what you type in the song field, for suggestions. You can turn that off on the PC: open **Songs**, the menu, **This PC**, then **Online search**. The audio itself is processed on your PC. Only use audio you have permission to download, because YouTube's terms restrict downloading.

## Connecting a phone

| Connection | Setup |
| :--- | :--- |
| Bluetooth | Pair the phone, turn on its Bluetooth tethering or Personal Hotspot, then choose **Connect using > Access point** in Windows. |
| Hotspot | Use the PC's Mobile Hotspot or the phone's. Internet access isn't needed. |
| USB | Turn on USB tethering, or run `scripts/USB-Bridge.ps1` for Android with ADB. |
| Wi-Fi | Join the same private network as the PC. |

**No QR scanner?** In the StageRig window on the PC, open **Can't scan? Connect manually**. Type the address in the phone's browser and enter the PIN. The PIN changes each time StageRig starts, and works while that window is open and for 5 minutes after.

**"No internet connection" bar on Android:** Chrome shows this bar when the phone has no internet, and StageRig can't hide it. Turning on mobile data should remove it.

The controller QR code and PIN give full control, so keep them private. **Forget paired devices** in the pairing window disconnects every phone and makes new codes. The connection is not encrypted.

## Filming with a second phone

1. On the phone you play with, open **Songs**, **Options**, **Camera phone** and tap **Turn on the camera**. Windows asks once on the PC to allow the connection. The StageRig window on the PC has the same under **Camera**.
2. Scan the code with the phone that will film. It has to be in the same Wi-Fi as the PC. Bluetooth is too slow for video.
3. Safari warns you once, because the page comes from your PC and not from the internet. Tap **Show Details**, then visit the website, and allow the camera.

From then on, Record films the take as well. The camera starts first, so the video covers the whole take. If the Wi-Fi drops, the phone films on and sends the rest later, so keep its page open until it says Ready. An iPhone needs iOS 16.4 or newer.

The camera films in 4K (3840 x 2160) at 30 pictures a second. The page tries that out before it says Ready. If the camera or the phone can't do it, it films in Full HD, and both the phone and the StageRig window say so. In a slow Wi-Fi, the picture gets less sharp but none is left out, and the rest of the video arrives after the take. If the Wi-Fi is gone for the whole take, the phone's memory holds at least four minutes. After that the video ends early, and StageRig says so. Nothing is stored on the phone.

After Stop, the take opens on the phone you play with. You see the camera's picture, hear Live's sound, and choose one of three edits. A tap shows it at once:

- **Normal** never moves. There is only a short fade at both ends.
- **Downbeats** comes a little closer on the first beat of some bars. Tap it again for other bars.
- **Studied** moves from the first picture on, arrives on a downbeat after about three seconds, follows the phrases of the song, is closest on the strongest downbeat, and ends as wide as it began.

All moves are slow and go to the middle of the picture, never closer than 1.2 times. The sound, the notes and the bars of this take decide when. Studied follows research on music videos, on zooms that make people feel sick, and on what Instagram says about its ranking. Nobody has measured whether it brings more viewers.

Meanwhile the PC makes the finished video, 1080 x 1920 for a phone screen. A phone that can't show 4K opens that one instead. **Save video** loads it onto the phone you play with, and the phone that filmed gets it by itself: keep its page open, tap **Save video** there, and choose Save Video or the app you post with. If you hear the sound too early or too late, tap **Sound not in time?** and move it. StageRig remembers that for the next takes.

Everything lands in `Videos\StageRig`: the camera's video, Live's sound, and the finished video with `cover` in its name. Five minutes in 4K take about 1 GB. StageRig never changes or deletes the first two, so clear the folder yourself now and then. The StageRig window shows how much is in it, and filming needs 4 GB free. The finished video is made by the download tools, so only Windows makes it. While you record another take it waits, and after a restart it goes on.

To get Live's sound, StageRig records Live's output on an extra track named StageRig sound, and removes that track once the file is copied. If Live has no room for the track, you still get the camera's video.

**Test the camera** in the same place films up to five minutes and shows what arrived: size, pictures a second, missing pictures, and whether the Wi-Fi was fast enough.

We tested filming with Chrome's test picture and a stand-in for Live, and the camera test with a real iPhone: five minutes in 4K, with 2 of 9019 pictures missing. Nobody has tried it with a real Live yet.

The camera page uses an encrypted connection with a certificate that your PC makes for itself. It can film, send its videos and load the finished ones, and nothing else.

## Your saved rig

Snapshots, songs and settings are in `rig_data.json` next to StageRig. A copy of the last good version is kept as `rig_data.json.bak`, and Settings has Export and Import.

## Updates

StageRig installed with **StageRig-Setup.exe** keeps itself up to date:

- **It looks** once a day while it runs, but not while something plays. The first look is a day after you first open its window on the PC. It asks GitHub for the public list of StageRig releases. Without an answer it tries again an hour later.
- **It downloads** a newer Setup from this project's releases on GitHub. It waits until nothing plays, records or is being prepared and no phone was touched for a minute, and it stops when Live starts to play.
- **It installs** when you quit StageRig with **Quit** while Live is closed, or when Live has been closed and no phone connected for five minutes. In that second case StageRig comes back by itself. While Live is open, nothing is installed. With Live closed, **Update now** in the window does it at once.

Before Setup runs, StageRig compares its size, its SHA-256 and the version inside it with what GitHub lists for that release. Setup then starts the new version once as a test, and replaces the old one only if that works. If an update fails, the version you have stays in use. StageRig tries the same file once more on another day, and after that its window tells you how to install it yourself. Your rig, songs, lists, recordings and paired phones stay as they are.

This protects you from a damaged or exchanged download. StageRig trusts this project's GitHub account, so it can't protect you if somebody takes over that account.

If you run a final version, you get only final versions. If you run a beta, you get newer betas until the final version is out.

The portable **StageRig.exe** doesn't replace itself. It looks in the same way and shows a link when a newer version is out.

The requests name StageRig and have no version number, and nothing about you, your PC or your Live set. The download address has the version that is fetched. GitHub sees your internet address, like any website you open.

To turn all of this off, open **Updates itself** in the window on the PC and choose **Turn off**. In a portable copy it is called **Looks for new versions once a day**. Turning it on again looks at once.

Apart from this, StageRig goes online only for songs: for the download tools, for suggestions while you type, and for the songs you get. **Online search** on the PC turns that off. Demo mode never goes online.

## Uninstall

Uninstalling removes StageRig, the download tools, the cache and the phones' pairing keys. Your work stays:

| What | Where |
| :--- | :--- |
| Recordings | `Music\StageRig` |
| Videos | `Videos\StageRig` |
| Song list, your chords and lists | `%LOCALAPPDATA%\StageRig\library` |
| Saved rig | `rig_data.json` in the StageRig folder |
| Lists you took along | `StageRig Setlists` on the drive or in Documents |

Delete those folders yourself if you want everything gone. With the portable version, delete `StageRig.exe` and the folders above.

## Run from source

Python 3.9 or newer. Only the camera phone needs another package: `pip install cryptography`.

```bash
git clone https://github.com/brahimxallal/StageRig.git
cd StageRig
python setup.py --install
python stagerig_app.py
```

`python setup.py --doctor` checks the ports, AbletonOSC and the Windows firewall rule. On macOS and Linux the server and tests run, but nobody has tested them with Live.

## Development

```bash
python -m unittest discover -s tests
python tests/audit_ui.py
python tests/ui_check.py        # needs playwright and Chrome
python tests/camera_check.py    # the same, and cryptography, numpy and imageio-ffmpeg
```

```powershell
# Builds dist\StageRig.exe and dist\StageRig-Setup.exe. Needs Python 3.12 and Inno Setup 7.
powershell -ExecutionPolicy Bypass -File scripts/build-exe.ps1
```

GitHub Actions runs these on every change. On Windows it also builds the two files, runs the download tools with them, installs, updates and uninstalls, and pulls a virtual USB drive from under the portable version.

| File | Purpose |
| :--- | :--- |
| `server.py` | Rig state, AbletonOSC link and web server |
| `performance.py` | Locators, recording, transpose and demo timeline |
| `stagerig_bridge.py`, `stagerig_take.py`, `stagerig_sound.py`, `stagerig_follow.py` | Run inside Live next to AbletonOSC: the bridge, recording, Live's sound for a video, and following the set |
| `set_songs.py`, `live_picture.py`, `demo_take.py` | Song starts and ends, the set as the phones see it, and recording in the demo |
| `new_version.py`, `self_update.py` | Look for a newer StageRig, and download, check and install it when nobody needs StageRig |
| `ableton_setup.py`, `osc_bundle.py` | Find Live and install a verified AbletonOSC |
| `song.py`, `library.py`, `setlist_folder.py`, `live_songs.py`, `stagerig_songs.py` | Songs: the work, what is saved, lists on a drive, and loading into Live |
| `studio.py`, `studio_device.py`, `scripts/studio_*.py`, `scripts/song_audio.py`, `chords.py` | The download tools and the chord analysis |
| `ui.html`, `song.js`, `song.css`, `band.html`, `connect.html`, `pair.html` | Controller, band view, pairing window and PIN page |
| `awake.js` | Keeps phone screens on |
| `camera.py`, `camera.html`, `camera.js`, `mediabunny.mjs` | The camera phone: its videos on the PC, its page, and the library that writes them |
| `cover.py`, `scripts/cover_*.py` | Get Live's sound of a filmed take, line it up with the video, choose where the picture moves in, and make the finished video |
| `scripts/StageRig.iss` | Windows installer |

## Credits and license

Built by [Brahim Allal](https://github.com/brahimxallal) on top of [AbletonOSC](https://github.com/ideoforms/AbletonOSC) (MIT License). Released under the [MIT License](LICENSE).
