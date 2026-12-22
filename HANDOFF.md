# StageRig 2.0 handoff

Written 2026-12-22 on the Windows PC where 2.0 was built. Branch `stagerig-2.0`, based on `main` (v1.0.0, `b86b407`).
"Checked" means it was run or read here. "Inferred" means it follows from the code but was not tested. "Unknown" means nobody checked.

**2.0 is not ready to release.** Fix these first:

1. **The server can crash outright on Windows.** Cause proven, fix not applied. See [Crash](#crash-platformsystem-from-a-short-lived-thread).
2. **A single failed read of `rig_data.json` at startup can erase the saved rig.** Reproduced, fix not applied. See [Data loss](#data-loss-rig_datajson).
3. **The phone screen can go to sleep.** The fix is half-written. See [Keep-awake](#keep-awake).
4. **The installer may fail to replace a running StageRig.** See [Upgrade while running](#upgrade-while-running).

## Goal

- Setup should tend to zero clicks, for any musician.
- Setup must detect an older version and upgrade or remove it without losing the user's rig.
- Stage view stays simple. Studio and Setlist stay out of the way during a gig.
- Owner's rule for features inspired by other projects: take the idea, never the code. Write our own implementation and
  make it better than theirs. Some of those projects are non-commercial or GPL, so copying is not allowed.

## What 2.0 changes compared with v1.0.0

Version is `2.0.0` (`server.py:26`).

| File | Status | What it does |
|---|---|---|
| `server.py` | changed | HTTP/SSE server and rig controller. Adds demo mode, pairing codes and roles, snapshot recall by track name, `/band`, `/pair/`, `/api/band`, `/api/studio`, `/api/cover.wav`, stricter Host/Origin checks |
| `performance.py` | new | Locators, record/retake/keep, count-in, transpose, sync clap, Panic, WAV import, demo timeline |
| `stagerig_bridge.py` | new | Runs inside Live next to AbletonOSC. Pitch device control, Panic, WAV import, sync clip. Accepts loopback only |
| `osc_bundle.py` | new | Downloads a pinned AbletonOSC commit, checks its SHA-256 and adds the bridge |
| `ableton_setup.py` | new | Finds Live and the User Library, installs AbletonOSC with backup and rollback, leaves customised scripts alone |
| `studio.py` | new | Cover Studio: optional add-on download, YouTube search and fetch, jobs, cancel |
| `scripts/studio_audio.py` | new | Cover Studio worker: tempo, first downbeat, sections, stem separation (ONNX) |
| `band.html` | new | Read-only band view: current and next section, notes, beat pulse |
| `ui.html` | changed | Layers, snapshots, patch queue, transpose, soft-takeover faders, setlist from locators, Studio deck, rig export/import |
| `connect.html` | changed | Pairing window with one recommended connection and separate controller and band QR codes |
| `setup.py` | changed | Source install and `--doctor`, now using `ableton_setup.py` |
| `stagerig_app.py` | changed | EXE entry point: single instance, `--demo`, `--background`, version-mismatch message |
| `qr_svg.py` | changed | Quiet zone 4, code text no longer exposed in the label |
| `scripts/build-exe.ps1` | changed | Clean build of the EXE and installer with version info |
| `scripts/StageRig.iss` | new | Per-user Inno Setup installer with v1 migration and downgrade refusal |
| `scripts/test-installer.ps1` | new | Installs into a throwaway folder, without registry entries or shortcuts |
| `scripts/Allow-Firewall.ps1` | changed | Firewall rule limited to the local subnet |
| `tests/test_launcher.py`, `test_performance.py`, `test_studio.py` | new | 25 unit tests |
| `tests/ui_check.py` | new | Browser test against demo mode. Currently fails, see below |
| `awake.js` | new, **not wired in** | Half-finished keep-awake fix |

## Test status (last run 2026-12-22)

| Check | Result |
|---|---|
| Unit tests | 25 passed (launcher and performance 18, studio 7) |
| UI audit | 8/8 |
| Ruff 0.15.9 | 2 errors: `server.py:64` E402 (import not at top) and `tests/audit_ui.py:2` E401 (`import re, sys` on one line). The second is also in v1 |
| `tests/ui_check.py` | **Fails** |
| CI on this branch | Unknown. The workflow only runs for `main` pushes and pull requests to `main` |

## Keep-awake

**Not applied.** Phones open StageRig over plain `http://`. Browsers hide `navigator.wakeLock` there, so
`acquireWakeLock` (`ui.html:649`, called at 1852, 2017 and 2028) does nothing on a phone. `band.html` has no keep-awake code.

`awake.js` defines `keepAwake(on)`. It uses the Wake Lock API when available, otherwise a tiny silent video. Chromium's source
(`video_wake_lock.cc`) only counts a hidden video that has a sound track and is not muted, so the video has a silent AAC track.
The video was generated here with FFmpeg, so there is no third-party licence. Only its syntax was checked.
The comment in it about the iOS `loop` attribute is copied reasoning from how NoSleep.js behaves, not something tested.

Still to do:
- Serve `/awake.js` from `server.py` without pairing.
- Load it in `ui.html` and `band.html`, and replace `acquireWakeLock`. Follow the `wakeLock` setting when state arrives.
- Add it to `--add-data` in `scripts/build-exe.ps1`.
- Try it on a real iPhone and a real Android phone. No test on this PC can prove the screen stays on.

## Phone browser test

- Path: `tests/ui_check.py`. It runs demo mode inside the test and maps the made-up name `phone.test` to this computer, so the
  browser treats the page like a phone does: plain `http`, not localhost.
- Run: `tools\qa\Scripts\python.exe tests\ui_check.py [screenshot-folder]`
- Last result: failed. The whole stage section passed (queue, layers, transpose, setlist, notes, record, retake, mixer, settings, Panic, and no
  sideways overflow). It then failed in `phone()` at line 113, opening `/pair/<code>`:
  `playwright._impl._errors.TimeoutError: Page.goto: Timeout 5000ms exceeded.`
- An earlier run with 30-second timeouts got further and failed in a `wait_for_function` with `Timeout 30000ms exceeded`. The line was not
  recorded. The expected cause is the missing keep-awake video (inferred).
- The band and pairing-window parts of this new test have never been reached.

## Slow page load after pairing

The cause of the 5-second timeout is **unknown**. Single requests, demo mode, on this PC:

| Request | As the PC | As a paired phone |
|---|---|---|
| `/pair/<code>` | 4 to 115 ms | 13 ms |
| `/` | 15 to 159 ms | 43 ms |
| `/fonts/fonts.css` | 3 to 86 ms | 51 ms |
| `/manifest.json` | 5 to 104 ms | 38 ms |
| `/icon.svg` | 13 to 103 ms | 9 ms |
| `/api/state` | 16 to 86 ms | 34 ms |
| `/api/health` | **545, 583, 1065, 1321 and 6499 ms** | 15 ms (short reply) |

PC figures come from 5 runs, phone figures from 1. Other heavy work was running on the PC. The planned per-request timing inside a
real browser never ran, because the server crashed first. A crashed server would also explain a page that never loads (inferred).

## Crash: `platform.system()` from a short-lived thread

On Windows, Python 3.12 answers `platform.system()` with a WMI query run on a native helper thread. When the thread that asked has
already ended, the helper can write to memory that is gone.

- **StageRig:** in demo mode, the process died in 3 of 4 traced runs, each time after `/api/health`
  (access violation, or code `0x80000001`). An earlier untraced run also crashed.
- **First isolated test** ("does the platform call alone cause the crash"): inconclusive. Runs with the call: 12 ok, 12 failed. Runs without it:
  14 ok, 10 failed. The PC was overloaded and the script counted 25-second timeouts as failures.
- **Main thread, one at a time:** 0 crashes in 40 runs with the call, 0 in 40 without. The call took 91 to 2264 ms.
- **Short-lived thread, no StageRig code:** with the call, **18 of 29 runs crashed** (17 `0xc0000005`, 1 `0x80000001`).
  Without it, 0 of 20. This is the proof. Python 3.12.10 on Windows.
- Related CPython issues: python/cpython#125315 and #130727. Whether a newer Python fixes it is unknown.

Python caches the answer, so only the first call in a process is risky. In demo mode that first call happens in a request
thread. In normal mode it probably happens on the main thread during startup (inferred), so how often the real app crashes is unknown.

Every call:

- `server.py`: 159, 174, 217, 248, 1337, 1686, 1691, 1696
- `ableton_setup.py`: 44, 60
- `stagerig_app.py`: 45 (runs in a short-lived thread, see line 95)
- `setup.py`: 65, 82 (82 also calls `platform.release()`)

Suggested fix: use `sys.platform` everywhere, and add a test that no `platform.` call remains. v1.0.0 has the same calls
(9 in `server.py`, 3 in `setup.py`, 1 in `stagerig_app.py`).

The slow `/api/health` has a second effect: the launcher waits only 4 seconds for it (`stagerig_app.py:17`), so a healthy running copy
could be reported as "Port is busy" (inferred).

Proof script, Windows only. Run it about 15 times and compare with `time.sleep(0.3)` in place of the call:

```python
import platform, threading, time
t = threading.Thread(target=platform.system); t.start(); t.join()
for _ in range(20):
    x = threading.Thread(target=lambda: bytearray(70000)); x.start(); x.join(); time.sleep(0.1)
```

## Independent review: unfinished

A reviewer read the code and ran experiments, but was cut off before writing its report. These are its measured results.

### Data loss: `rig_data.json`

Reproduced with a simulated locked file. `_load_data` (`server.py:563`) falls back to an empty rig when the file can't be read. The next
settings change saves that empty rig over the real one: combos went from 1 to 0 and songs from 1 to 0. v1 has the same code.
`_save_data` (`server.py:586`) also hides failures: with the file open elsewhere, the save failed, the user was told nothing, and a `.tmp` file
was left behind.

### Upgrade while running

Windows Restart Manager, which Inno Setup uses for `CloseApplications=yes` (`scripts/StageRig.iss:22`), was tried on a packaged EXE running in the
background. A normal close failed (error 351) and StageRig kept running. A forced close worked but took 32 seconds. The real installer
was not tried against a running copy.

### Other results

- **Macros after transpose:** in a simulation, once a Pitch device sits before the rack, recalling a snapshot sets the volume but silently skips
  its saved macros. The device number has moved.
- **Dead connection:** when traffic stalled without closing, the phone still showed the old tempo as connected after 45 seconds.
- **Fine:** a v1 rig file loads in 2.0. Taps registered 12 of 12, also while another track's volume was moving. An unpaired device got 403. Three
  attempts to read files outside the fonts folder failed.

The rest of the review was not finished. Run a fresh one after the fixes.

## Setup, tests and build

Versions used here: Windows 10 Pro x64, Python 3.12.10, PyInstaller 6.22.3, Inno Setup 7.1.1, Ruff 0.15.9, Playwright 1.66.1, NumPy 1.26.4, FFmpeg 9.1.
The app itself needs only the Python standard library.

```powershell
# Unit tests and audit. NumPy and FFmpeg are optional: one Studio test each is skipped without them.
py -3.12 -m pip install numpy==1.26.4 ruff==0.15.9
py -3.12 -m unittest tests.test_launcher tests.test_performance tests.test_studio
py -3.12 tests/audit_ui.py
ruff check --exclude tools,runtime .

# Browser test. Uses installed Chrome, or set STAGERIG_BROWSER=chromium after "playwright install chromium".
py -3.12 -m venv tools/qa
tools\qa\Scripts\python.exe -m pip install playwright==1.66.1
tools\qa\Scripts\python.exe tests\ui_check.py

# Try it without Ableton
py -3.12 stagerig_app.py --demo

# EXE and installer. Windows only. Creates tools\build-env and installs PyInstaller itself.
# Needs Inno Setup 7 in its default folder, in tools\inno, or passed with -Iscc <path to ISCC.exe>.
powershell -ExecutionPolicy Bypass -File scripts/build-exe.ps1
powershell -ExecutionPolicy Bypass -File scripts/build-exe.ps1 -PortableOnly

# Installer test. The v1 EXE is the StageRig.exe asset of release v1.0.0.
powershell -ExecutionPolicy Bypass -File scripts/test-installer.ps1 -LegacyExe <path to v1 StageRig.exe>
```

- The build needs internet access for PyInstaller and AbletonOSC.
- There is no PyInstaller spec file. `build-exe.ps1` generates it in a temporary folder on every build.
- The EXE and installer can't be built or tested on Linux. A Windows machine or a `windows-latest` GitHub Actions job is needed.

## Installer: tested and not tested

Last pass 2026-12-22 on a 2.0.0 build: `Installer checks passed for 2.0.0 (legacy migration tested: True)`. It covered v1 migration, keeping the rig file,
reinstall, refusing a downgrade (exit code 7) and leaving an unrelated `StageRig.exe` alone. **The source changed after that build** and `dist/` no
longer exists, so build and test again.

Never tested:
- A normal install with shortcuts, registration, automatic start and uninstall
- Upgrading while StageRig is running
- Any real Ableton Live, version 11, 12 or 13
- Real phones, and pairing over Bluetooth, hotspot, USB or Wi-Fi
- A real YouTube search or download, and importing the result into Live
- The Windows firewall prompt, SmartScreen or antivirus reaction (the EXE is unsigned)
- macOS and Linux

## Decisions already made

- Per-user install, no administrator rights. Keep `AppId` and the install scope the same in every release.
- Setup recognises v1 only by its exact SHA-256, and only beside Setup or in the install folder. It renames a copy beside Setup to `.bak` instead of deleting it.
- Customised AbletonOSC scripts are never replaced without the user's confirmation. Replaced copies go to `StageRig Backups`.
- Controller and band have separate pairing codes, and the server enforces the band's read-only access. The codes are kept between restarts.
- Retake returns to the original recording position and never uses Live's global Undo.
- Snapshots match tracks by name, so a renamed or missing track can't arm the wrong instrument.
- Cover Studio is an optional download, checked by hash, and is not in the installer.
- Demo mode opens no MIDI or OSC ports and keeps changes in memory.

## Known limitations

- A v1 EXE anywhere else, such as on the Desktop when Setup is in Downloads, is not found. Extending the search was planned, not started.
- Live needs AbletonOSC selected once as a control surface.
- Cover Studio is Windows x64 only and uses one fixed tempo per song, so recordings not played to a click will drift.
- YouTube's developer rules don't allow downloading or extracting audio, and the Demucs author describes the 6-stem model's licence as unclear and
  probably non-commercial. Both need a decision before any paid version.
- `README.md` and `CHANGELOG.md` still describe v1. CI doesn't compile the new modules or run the new tests.
- The GitHub Pages demo from the brief is not built.

## Left out of this branch

Nothing here is needed as a file. Everything can be recreated with the commands above.

| Ignored item | Why | Replacement |
|---|---|---|
| `tools/qa` | Virtual environment, 132 MB, holds only Playwright | Commands above. The test itself is `tests/ui_check.py` |
| `tools/build-env` | Virtual environment | Created by `build-exe.ps1` |
| `tools/inno` | Inno Setup program files | Install Inno Setup 7.1.1 |
| `tools/StageRig.exe` | v1 test file, 8 MB | Release v1.0.0 asset, same SHA-256 (checked) |
| `tools/` scratch files and screenshots | Old drafts and timing scripts | Not needed |
| `runtime/` | Logs and pairing data | Created when StageRig runs |

Only on that PC: a Windows environment, Inno Setup and the owner's Ableton Live setup and phones, which the final real-world tests need.
