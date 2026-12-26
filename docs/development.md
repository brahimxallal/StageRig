# Development

## Run from source

Python 3.9 or newer. Only two parts need more: `pip install cryptography` for the camera phone, and on Windows with Python 3.12 `pip install -r scripts/wifi-packages.txt` for the Wi-Fi of the PC.

```bash
git clone https://github.com/brahimxallal/Third-Hand.git
cd Third-Hand
python setup.py --install
python stagerig_app.py
```

`python setup.py --doctor` checks the ports, AbletonOSC and the Windows firewall rule. On macOS and Linux the server and tests run, but nobody has tested them with Live.

## Tests and build

```bash
python -m unittest discover -s tests
python tests/audit_ui.py
python tests/ui_check.py        # needs playwright and Chrome
python tests/camera_check.py    # the same, and cryptography, numpy and imageio-ffmpeg
```

With the path of [MediaMTX](https://github.com/bluenviron/mediamtx/releases/tag/v1.22.1) for your computer in `STAGERIG_MEDIAMTX`, `tests/test_ingest.py` and `tests/camera_check.py` film with the real program instead of a stand-in.

```powershell
# Builds dist\ThirdHand.exe and dist\ThirdHand-Setup.exe. Needs Python 3.12 and Inno Setup 7.
powershell -ExecutionPolicy Bypass -File scripts/build-exe.ps1
```

GitHub Actions runs these on every change. On Windows it also builds the two files, runs the download tools with them, installs, updates and uninstalls, and pulls a virtual USB drive from under the portable version.

| File | Purpose |
| :--- | :--- |
| `server.py` | Rig state, AbletonOSC link and web server |
| `api.py`, `openapi.json` | The one shape of every answer, taps that count once, and the description of the API |
| `connectivity.py` | The way to the phones and the way to the internet, looked at separately |
| `own_wifi.py` | The Wi-Fi that the PC opens itself where there is none |
| `performance.py` | Locators, recording, transpose and demo timeline |
| `stagerig_bridge.py`, `stagerig_take.py`, `stagerig_takes.py`, `stagerig_sound.py`, `stagerig_follow.py`, `stagerig_live.py` | Run inside Live next to AbletonOSC: the bridge, recording, the book of takes, Live's sound for a video, following the set, and what belongs to the song and to Automation Arm |
| `set_songs.py`, `live_picture.py`, `demo_take.py` | Song starts and ends, the set as the phones see it, and recording in the demo |
| `new_version.py`, `self_update.py` | Look for a newer Third Hand, and download, check and install it when nobody needs Third Hand |
| `ableton_setup.py`, `osc_bundle.py` | Find Live and install a verified AbletonOSC |
| `song.py`, `jobs.py`, `library.py`, `setlist_folder.py`, `live_songs.py`, `stagerig_songs.py` | Songs: the work, its list, what is saved, lists on a drive, and loading into Live |
| `studio.py`, `studio_device.py`, `hardware.py`, `scripts/studio_*.py`, `scripts/song_*.py`, `chords.py` | The download tools, what the PC can do, and finding beats and chords |
| `ui.html`, `song.js`, `song.css`, `band.html`, `connect.html`, `pair.html` | Controller, band view, pairing window and PIN page |
| `awake.js` | Keeps phone screens on |
| `camera.py`, `camera_ingest.py`, `camera.html`, `camera.js` | The camera phone: its videos on the PC, how they come here, and its page |
| `certificates.py`, `camera_setup.html` | The certificates of the camera's page, and the steps with which an iPhone trusts them |
| `cover.py`, `scripts/cover_*.py`, `scripts/mastering.py` | Get Live's sound of a filmed take, line it up with the video, choose where the picture moves in, make the sound as loud as other videos, and make the finished video |
| `scripts/ThirdHand.iss` | Windows installer |
