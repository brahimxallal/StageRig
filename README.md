<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/banner-dark.png" />
    <img src="docs/banner-light.png" alt="Third Hand. You play. It films you and edits the video." width="100%" />
  </picture>
</p>

<p align="center">
  <a href="https://github.com/brahimxallal/Third-Hand/releases/latest/download/ThirdHand-Setup.exe"><img src="docs/download.svg" alt="Download for Windows" height="56" /></a>
</p>

<p align="center">
  <a href="https://github.com/brahimxallal/Third-Hand/releases"><img src="https://img.shields.io/github/v/release/brahimxallal/Third-Hand?style=flat-square&label=version&color=F5B700" alt="Latest version" /></a>
  <a href="https://github.com/brahimxallal/Third-Hand/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/brahimxallal/Third-Hand/ci.yml?branch=main&style=flat-square&label=tests" alt="Test status" /></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-181A1D?style=flat-square" alt="MIT License" /></a>
</p>

Tap Record once on your phone. Third Hand plays the song in Ableton Live, films you with a second phone and edits the whole video by itself. It lines up Live's sound with the picture and zooms in slowly on the downbeats, and you save a video that is ready to post.

The phone you play with also switches your sounds, mixes, and shows the chords while the song runs. Any iPhone or Android phone works, in its browser. Phones and PC talk directly, with no account and no cloud service. Where there is no Wi-Fi, the PC opens one itself. A hotspot, USB and Bluetooth work too.

<p align="center">
  <img src="docs/phones.png" alt="Four phone screens: the finished edit of a filmed take, pads for the sounds of a Live set, the Mixer with a dB meter in every channel, and a song with its chords" width="860" />
</p>

## Install

You need a Windows PC with Ableton Live 11 or newer.

1. **Download [ThirdHand-Setup.exe](https://github.com/brahimxallal/Third-Hand/releases/latest/download/ThirdHand-Setup.exe) and open it.** It asks nothing, needs no administrator rights and starts Third Hand when it is done.
2. **Tell Live about it, once.** In Live, open **Settings > Tempo & MIDI** and choose **AbletonOSC** in an empty row under Control Surface.
3. **Scan the code** in Third Hand's window with your phone. Your pads appear.

Third Hand's window shows these steps too, and tells you when Live is connected:

<p align="center">
  <img src="docs/setup.png" alt="Third Hand's window on the PC, with the code for the phone on the left and three steps for Ableton Live on the right" width="720" />
</p>

> **"Windows protected your PC"?** Windows shows this because I haven't paid for a signing certificate. Choose **More info**, then **Run anyway**. You can [check the file](SECURITY.md#check-a-download) first.

**No Ableton at hand?** Open **Third Hand demo** in the Start menu. It has a made-up rig and made-up songs, and saves nothing.

### If something doesn't work

| Problem | What helps |
| :--- | :--- |
| AbletonOSC isn't in Live's list | Close Live and open it again. If it is still missing, choose **Repair AbletonOSC** in Third Hand's window, under **Other ways to connect, and repairs**. |
| The phone can't open the page | Phone and PC must be in the same network. Choose **Allow phone connections** if the window shows it. Guest Wi-Fi often keeps devices apart. Then click **Make a Wi-Fi for phones** under **Other ways to connect, and repairs**. |
| There is no Wi-Fi | Click **Make a Wi-Fi for phones** in the window and scan the two codes that it shows. [More about it](docs/guide.md#no-wi-fi-where-you-play) |
| No pads on the phone | Put an instrument on a MIDI track in Live. |
| The phone can't scan the code | Open **Can't scan? Connect manually** in the window, and type the address and the PIN. |

Third Hand keeps itself up to date and never updates while you play. If you'd rather not install anything, `ThirdHand.exe` on the [release page](https://github.com/brahimxallal/Third-Hand/releases) runs from any folder or USB drive.

## What it does

- **Film yourself** with a second phone. One tap starts its camera and Live together. When you stop, the PC joins the picture with Live's sound and makes a 1080 x 1920 video. You choose one of three edits: no zoom, zooms on downbeats, or one that follows the phrases of the song.
- **Record** a whole song or only the bars you tap. The take stops by itself and plays back, and you keep it or redo it.
- **Learn a song.** Type a title. Third Hand gets the recording, lines up its bars and shows the chords while it plays in Live.
- **Switch sounds.** One pad for each instrument, grouped by keyboard. The new sound is armed before the old one goes off. You can also layer sounds, or queue one for a pedal.
- **Mix.** Volume with a dB meter, sends, mute and the controls of your racks. A change in Live shows on the phone at once.
- **Transpose** every keyboard together, and set the octave of each one.
- **Give your band a page** of their own with the section, the chords and the beat.

The [guide](docs/guide.md) explains each part.

## Good to know

- Until version 2.0 this was called StageRig. If you have it, run the new Setup once. It keeps your rig, songs and paired phones, and folders that are already named StageRig stay where they are.
- Chords, key and sections are estimates. Check them before a gig.
- Songs, one-tap recording and filming are new in 2.0. I tested them with automatic checks, a stand-in for Live and an iPhone, and not yet on a stage. Try them at home first.
- Searching for a song goes to YouTube. Only use recordings you have permission to download.
- The connection to your phone isn't encrypted, so use a network you trust. [SECURITY.md](SECURITY.md) has the details.
- There is no Mac installer. The server starts on macOS and Linux [from source](docs/development.md), but nobody has tried it there with Live.

## Credits and license

Built by [Brahim Allal](https://github.com/brahimxallal) on top of [AbletonOSC](https://github.com/ideoforms/AbletonOSC) (MIT License). Released under the [MIT License](LICENSE).
