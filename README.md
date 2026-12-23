<p align="center">
  <img src="docs/header.png" alt="StageRig on three phone screens: pads for the sounds of a Live set, a song with its chords, and the edit of a filmed take" width="100%" />
</p>

<p align="center">
  <a href="https://github.com/brahimxallal/StageRig/releases/latest/download/StageRig-Setup.exe"><img src="docs/download.svg" alt="Download for Windows" height="56" /></a>
</p>

<p align="center">
  <a href="https://github.com/brahimxallal/StageRig/releases"><img src="https://img.shields.io/github/v/release/brahimxallal/StageRig?style=flat-square&label=version&color=F5B700" alt="Latest version" /></a>
  <a href="https://github.com/brahimxallal/StageRig/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/brahimxallal/StageRig/ci.yml?branch=main&style=flat-square&label=tests" alt="Test status" /></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-181A1D?style=flat-square" alt="MIT License" /></a>
</p>

StageRig turns an iPhone or Android phone into the control surface for Ableton Live. Your tracks show up as pads, and you switch sounds, mix, record and read chords without touching the PC. The phone needs no app, only its browser. Phone and PC talk directly over Wi-Fi, a hotspot, USB or Bluetooth, with no account and no cloud service.

## Install

You need a Windows PC with Ableton Live 11 or newer.

1. **Download [StageRig-Setup.exe](https://github.com/brahimxallal/StageRig/releases/latest/download/StageRig-Setup.exe) and open it.** It asks nothing, needs no administrator rights and starts StageRig when it is done.
2. **Tell Live about it, once.** In Live, open **Settings > Tempo & MIDI** and choose **AbletonOSC** in an empty row under Control Surface.
3. **Scan the code** in StageRig's window with your phone. Your pads appear.

StageRig's window shows these steps too, and tells you when Live is connected:

<p align="center">
  <img src="docs/setup.png" alt="StageRig's window on the PC, with the code for the phone on the left and three steps for Ableton Live on the right" width="720" />
</p>

> **"Windows protected your PC"?** Windows shows this because I haven't paid for a signing certificate. Choose **More info**, then **Run anyway**. You can [check the file](SECURITY.md#check-a-download) first.

**No Ableton at hand?** Open **StageRig demo** in the Start menu. It has a made-up rig and made-up songs, and saves nothing.

### If something doesn't work

| Problem | What helps |
| :--- | :--- |
| AbletonOSC isn't in Live's list | Close Live and open it again. If it is still missing, choose **Repair AbletonOSC** in StageRig's window, under **Connection options and diagnostics**. |
| The phone can't open the page | Phone and PC must be in the same network. Choose **Allow phone connections** if the window shows it. Guest Wi-Fi often keeps devices apart, and then your phone's hotspot works. |
| No pads on the phone | Put an instrument on a MIDI track in Live. |
| The phone can't scan the code | Open **Can't scan? Connect manually** in the window, and type the address and the PIN. |

StageRig keeps itself up to date and never updates while you play. If you'd rather not install anything, `StageRig.exe` on the [release page](https://github.com/brahimxallal/StageRig/releases) runs from any folder or USB drive.

## What it does

<p align="center">
  <img src="docs/stage.png" alt="Stage view with eight pads for two keyboards" width="100%" />
</p>

- **Switch sounds.** One pad for each instrument, grouped by keyboard. The new sound is armed before the old one goes off. You can also layer sounds, or queue one for a pedal.
- **Mix.** Volume, sends, mute and the controls of your racks. A change in Live shows on the phone at once.
- **Transpose** every keyboard together, and set the octave of each one.
- **Learn a song.** Type a title. StageRig gets the recording, lines up its bars and shows the chords while it plays in Live.
- **Record** a whole song or only the bars you tap. The take stops by itself and plays back, and you keep it or redo it.
- **Film yourself** with a second phone. StageRig joins the picture with Live's sound and makes a 1080 x 1920 video. You choose one of three edits: no zoom, zooms on downbeats, or one that follows the phrases of the song.
- **Give your band a page** of their own with the section, the chords and the beat.

The [guide](docs/guide.md) explains each part.

## Good to know

- Chords, key and sections are estimates. Check them before a gig.
- Songs, one-tap recording and filming are new in 2.0. I tested them with automatic checks, a stand-in for Live and an iPhone, and not yet on a stage. Try them at home first.
- Searching for a song goes to YouTube. Only use recordings you have permission to download.
- The connection to your phone isn't encrypted, so use a network you trust. [SECURITY.md](SECURITY.md) has the details.
- There is no Mac installer. The server starts on macOS and Linux [from source](docs/development.md), but nobody has tried it there with Live.

## Credits and license

Built by [Brahim Allal](https://github.com/brahimxallal) on top of [AbletonOSC](https://github.com/ideoforms/AbletonOSC) (MIT License). Released under the [MIT License](LICENSE).
