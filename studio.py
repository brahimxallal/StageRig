"""Opt-in Windows Cover Studio. No third-party modules are imported by StageRig."""

from song import Songs
from studio_device import FLAGS, child_env, device, require_space, probe_device, save_device
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlsplit
import urllib.request
import wave
import zipfile


WORKER = Path(__file__).resolve().parent / "scripts" / "studio_audio.py"
PYPI = "https://files.pythonhosted.org/packages/"
BEAT = "https://huggingface.co/nilsbc/beat-this-onnx/resolve/0d66b58ee1b3b42ec5e82334949626295f3ed82b/"
STEM = ("https://huggingface.co/StemSplitio/htdemucs-6s-onnx/resolve/"
        "49df9b6989cf2150840ea65b0bef77a2e471b678/htdemucs_6s_fp16weights.onnx",
        "7ce55792e2231c93fbf92de95f5fd5b3a5e6c89f7db690dfd693e8f1dce56869")

# Pinned AMD64 artifacts. Extract the embeddable interpreter and wheels together,
# keeping Python's isolated ._pth file. No pip, system Python or user plugins.
PACK = [
    (PYPI + "57/99/0571bb13baed5596b7b941254a51ed1bb70fa81e6f8d2bac25b104a84aa3/msvc_runtime-14.51.36231-cp314-cp314-win_amd64.whl",
     "55a017355394fa78f87dbab6967cf2131398671ca0a77f8c97dadfc6c6f3de38"),
    (PYPI + "c8/b0/648ddb4e9c0a03af66f85e363f8034def1ca281c48e73118238e00676299/yt_dlp-2026.12.12-py3-none-any.whl",
     "76b13e5485f34841bf10807be1103bb9d8e0551c0aef9aedbfd0e8eb69d9d974"),
    ("https://github.com/denoland/deno/releases/download/v2.9.10/deno-x86_64-pc-windows-msvc.zip",
     "a450f28de01bcad49005eb4a1963883e871c19a0a1f642292882e5d079f3482d"),
    (PYPI + "d9/07/73b19acba7237928a8199c5526d9370b842bf51db457c4cbe835d7d2b9cd/imageio_ffmpeg-0.8.2-py3-none-win_amd64.whl",
     "c5d528e1daa9c17c71d7a600c31e1a0983ca739a20dd014159b2b7431b0b1ea7"),
    ("https://www.python.org/ftp/python/3.14.11/python-3.14.11-embed-amd64.zip",
     "52b9775fe08eb7344068fb2ea161482cd78fdccbbe921603271cd60aaaec5964"),
    (PYPI + "74/e2/494516771374b43060c1b778b371cba53d576abd3aee1275eecd73896e3b/numpy-2.5.5-cp314-cp314-win_amd64.whl",
     "20145b11776d2f7570cd61351b156a51d3a341822282095baa819d87272bc710"),
    (PYPI + "b7/04/816932a3ade867a687e406716ca76e0774c6b921545b45818e3ebfcc54ce/onnxruntime_directml-1.24.4-cp314-cp314-win_amd64.whl",
     "51d86bb949488e572b00422f344990a4a81d982416d73b6c0e4ced2bcd423d19"),
    (PYPI + "ba/7b/5504f91c9c2733f693d7759e50ede5d27119d4da7e5836c46d3b5ff81d56/packaging-26.4-py3-none-any.whl",
     "81383611a09c1bc0b08b76e0fd5829d7c6824c65b27a6aee339da133f4233ea2"),
    (PYPI + "e6/7f/bcc7654037a71c703a330be75a85a76b0b548c8d0edbfe092a662d268724/flatbuffers-26.12.11-py3-none-any.whl",
     "d66fbef33012bcb895eed8254f91ced8c3d5ef4ed6019ae3fe96195edd53e6b3"),
    (PYPI + "f3/bc/b6e53029e29a62f5c1d0390027f4e05232454fa94a4dc888e99aaa7d78ae/protobuf-7.37.1-py3-none-any.whl",
     "4bd055200f6efc2ce1a7bdfc73c9849092b2c12b3a3f6be4d39cc1d1c4a7331d"),
    (BEAT + "logmel.onnx", "f5afa499f5a42b05ea89a214561170cd4b76f92d67d3227f7c9833e8d79bbb43"),
    (BEAT + "beat_this_small0.onnx", "53fda6e96afae7f44d898fa5f020272eda967a92839306bf7a3d0898fb8a0d9a"),
]


def youtube_link(value):
    """Rebuild the URL from an ID. Never send arbitrary URLs, fragments or options to yt-dlp."""
    error = "Paste a YouTube video or Shorts link."
    if not isinstance(value, str) or len(value) > 2048:
        raise ValueError(error)
    url = urlsplit(value.strip())
    query = parse_qs(url.query)
    if url.scheme not in ("http", "https"):
        raise ValueError(error)
    if url.netloc.lower() == "youtu.be":
        vid = url.path.lstrip("/")
    elif url.netloc.lower() in ("youtube.com", "www.youtube.com", "music.youtube.com", "m.youtube.com"):
        if url.path == "/watch":
            vid = query.get("v", [""])[0]
        elif url.path.startswith("/shorts/"):
            vid = url.path[8:]
        else:
            raise ValueError(error)
    else:
        raise ValueError(error)
    if not re.fullmatch(r"[a-zA-Z0-9_-]{11}", vid):
        raise ValueError(error)
    stamp = (query.get("t") or query.get("start") or parse_qs(url.fragment).get("t") or ["0"])[0]
    parts = re.fullmatch(r"(?:(\d{1,3})h)?(?:(\d{1,3})m)?(?:(\d{1,4})s?)?", stamp)
    if not parts:
        raise ValueError("Check the video start time.")
    offset = sum(int(n or 0) * m for n, m in zip(parts.groups(), (3600, 60, 1)))
    if offset >= 900:
        raise ValueError("Choose a video under 15 minutes.")
    return "https://www.youtube.com/watch?v=" + vid, offset


def _settings(intent):
    url, offset = youtube_link(intent.get("url"))
    mute = intent.get("mute", [])
    if not isinstance(mute, list) or len(mute) > 5 or any(
        part not in ("drums", "bass", "vocals", "keys", "guitar") for part in mute
    ):
        raise ValueError("Select valid instruments to mute.")
    pitch = intent.get("pitch", 0)
    factor = intent.get("factor", 1)
    if type(pitch) is not int or not -12 <= pitch <= 12:
        raise ValueError("Choose a pitch between −12 and +12 semitones.")
    if type(factor) not in (float, int) or factor not in (0.5, 1, 2):
        raise ValueError("Choose half, normal or double tempo.")
    bpm, beat = intent.get("bpm"), intent.get("downbeat")
    if bpm is not None and (type(bpm) not in (float, int) or not 20 <= bpm <= 300):
        raise ValueError("Set the tempo between 20 and 300 BPM.")
    if beat is not None and (type(beat) not in (float, int) or not 0 <= beat < 900):
        raise ValueError("Enter the downbeat in seconds after the start time.")
    sections = intent.get("sections", False)
    if type(sections) is not bool:
        raise ValueError("Choose whether to suggest song sections.")
    return url, offset, pitch, mute, factor, bpm, beat, sections


class CoverStudio:
    def __init__(self, data_dir):
        self.base = Path(data_dir).resolve() / "runtime"
        self.tools = self.base / "studio-2"
        self.output = Path.home() / "Music" / "StageRig"
        self.is_playing = lambda: False
        self.songs = Songs(self)
        self.lock = threading.Lock()
        self.cancel = threading.Event()
        enabled = (self.tools / "installed").is_file()
        self.state = dict(enabled=enabled, busy=False, phase="idle", message="",
                          bpm=None, downbeat=None, ready=False, file=None, results=[], sections=[])

        if enabled:
            threading.Thread(target=self.songs.warm,daemon=True).start()

    def status(self):
        with self.lock:
            return dict(self.state, **device(self.tools))

    def result_path(self):
        state = self.status()
        if state["ready"] and re.fullmatch(r"StageRig-[0-9a-f]{12}\.wav",state["file"] or ""):
            path = self.output / state["file"]
            if path.is_file() and not path.is_symlink():
                return str(path)
        return None

    def perform(self, intent, local=False):
        action = intent.get("action")
        if action=="studio_reveal":
            path=self.result_path()
            if not local or not path or sys.platform!="win32":
                raise ValueError("Open the prepared WAV on the StageRig PC.")
            subprocess.Popen(["explorer.exe","/select,",path])
            return {"ok":True}
        if action in ("studio_refine","studio_instant","studio_suggest","studio_prefetch_setlist","studio_pick_candidate","studio_edit_chord"):
            return self.songs.perform(intent)
        query = settings = None
        with self.lock:
            if action == "studio_cancel":
                self.cancel.set()
                self.songs.stop()
                return {"ok": True}
            if self.state["busy"]:
                return {"ok": False, "error": "A Studio job is already running."}
            if action=="studio_recheck_gpu" and local and self.state["enabled"]:
                self.state.update(busy=True,phase="checking",message="Testing DirectML…")
                self.cancel.clear()
                threading.Thread(target=self.songs.recheck,daemon=True).start()
                return {"ok":True}
            if action in ("studio_enable","studio_repair"):
                if not local:
                    return {"ok": False, "error": "Enable Cover Studio on the computer running StageRig."}
                if sys.platform != "win32":
                    return {"ok": False, "error": "Cover Studio requires Windows x64."}
                if self.state["enabled"] and action=="studio_enable":
                    return {"ok": True}
            elif action == "studio_search" and self.state["enabled"]:
                query = intent.get("query")
                if (not isinstance(query, str) or not 1 <= len(query.strip()) <= 120
                        or not query.isprintable() or "://" in query):
                    return {"ok": False, "error": "Enter an artist or song title, up to 120 characters."}
                query = query.strip()
                self.state.update(results=[])
            elif action == "studio_prepare" and self.state["enabled"]:
                try:
                    settings = _settings(intent)
                except ValueError as exc:
                    return {"ok": False, "error": str(exc)}
                self.state.update(chart=None, bpm=None, downbeat=None, ready=False, file=None, sections=[])
            else:
                return {"ok": False, "error": "Enable Cover Studio on your PC first."}
            self.cancel.clear()
            self.state.update(busy=True, phase="starting", message="Starting…")
            threading.Thread(target=self._job, args=(settings, query), daemon=True).start()
            return {"ok": True}

    def _update(self, phase, message, **fields):
        with self.lock:
            self.state.update(phase=phase, message=message, **fields)

    def _check(self):
        if self.cancel.is_set():
            raise InterruptedError

    def _job(self, settings, query):
        try:
            self.base.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=self.base) as temp:
                if query:
                    results = self._search(Path(temp), query)
                    result = dict(results=results)
                    message = "Choose a video." if results else "No matches under 15 minutes."
                elif settings is None:
                    self._install(Path(temp))
                    result = dict(enabled=True)
                    message = "Cover Studio is ready."
                else:
                    require_space(self.base)
                    require_space(self.output)
                    result = self._prepare(Path(temp), *settings)
                    message = "WAV saved in Music/StageRig. Start the clip at bar 1."
            self._update("done", message, busy=False, **result)
        except InterruptedError:
            self._update("cancelled", "Cancelled.", busy=False)
        except RuntimeError as exc:
            self._update("error", str(exc), busy=False)
        except Exception:
            # Do not expose local paths, network details or command output over HTTP.
            self._update("error", "Studio stopped. Check your connection and free disk space.", busy=False)

    def _download(self, item, folder):
        url, sha = item
        name = url.rsplit("/", 1)[-1]
        target = folder / name
        digest = hashlib.sha256()
        with urllib.request.urlopen(url, timeout=30) as response, target.open("wb") as out:
            while chunk := response.read(256 * 1024):
                self._check()
                if out.tell() + len(chunk) > 150_000_000:
                    raise RuntimeError("Unexpected add-on size. Update StageRig and retry.")
                digest.update(chunk)
                out.write(chunk)
        if digest.hexdigest() != sha:
            raise RuntimeError("Add-on verification failed. Check your connection and retry.")
        return target

    def _install(self, tmp):
        require_space(tmp,install=True)
        package = tmp / "package"
        package.mkdir()
        for n, item in enumerate(PACK, 1):
            self._check()
            self._update("install", f"Downloading and verifying add-on {n} of {len(PACK)}…")
            file = self._download(item, tmp)
            if file.suffix in (".whl", ".zip"):
                with zipfile.ZipFile(file) as archive:
                    if file.name.startswith("msvc_runtime-"):
                        # App-local VC++ imports required by ONNX on stock Windows.
                        for dll in ("msvcp140.dll","msvcp140_1.dll"):
                            data=archive.read("msvc_runtime-14.51.36231.data/data/"+dll)
                            (package/dll).write_bytes(data)
                    else:
                        archive.extractall(package)
                file.unlink()
            else:
                file.rename(package / file.name)
        (package / "imageio_ffmpeg/binaries/ffmpeg-win-x86_64-v9.0.2.exe").rename(package / "ffmpeg.exe")
        self._update("install", "Checking audio tools…")
        for exe, args in (("ffmpeg", ["-version"]), ("deno", ["--version"]),
                          ("python", ["-X","utf8","-m","yt_dlp","--ignore-config", "--no-plugin-dirs", "--version"]),
                          ("python", [WORKER, "check"])):
            self._run(tmp, [package / (exe + ".exe"), *args], 90,
                      f"Cannot start {exe}. Check Windows x64 support and try again.")
        self._check()
        (package / "installed").touch()
        # Keep the working pack until all replacement dependencies pass.
        self.songs.stop()
        with self.songs.io:
            previous=tmp/"previous"
            if self.tools.exists():
                if (self.tools/"device_cap.json").exists():
                    shutil.copyfile(self.tools/"device_cap.json",package/"device_cap.json")
                self.tools.rename(previous)
            try:
                package.rename(self.tools)
            except Exception:
                if previous.exists():
                    previous.rename(self.tools)
                raise
        threading.Thread(target=self.songs.warm,daemon=True).start()

    def _run(self, folder, args, timeout, error):
        audio=len(args)>2 and args[1]==WORKER and args[2] in ("separate","estimate")
        gpu=audio and probe_device(self.tools)["provider"]=="dml"
        try:
            self._execute(folder,args,timeout,error)
        except RuntimeError:
            if not gpu:
                raise
            save_device(self.tools,"cpu","Audio worker failed on GPU")
            self.songs.stop()
            self._execute(folder,args,timeout,error)

    def _execute(self, folder, args, timeout, error):
        if len(args)>2 and args[2]=="separate" and self.is_playing() and device(self.tools)["provider"]=="cpu":
            raise RuntimeError("Stop Live playback to separate instruments on CPU.")
        self._check()
        end = time.monotonic() + timeout
        flags = FLAGS
        with subprocess.Popen(args, cwd=folder, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, creationflags=flags,
                              env=child_env(folder)) as proc:
            while proc.poll() is None:
                if self.cancel.wait(0.2) or time.monotonic() > end:
                    # The extractor may have started a JS runtime.
                    if os.name == "nt" and proc.poll() is None:
                        subprocess.run(["taskkill.exe", "/T", "/F", "/PID", str(proc.pid)],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                       creationflags=flags, timeout=5)
                    proc.kill()
                    self._check()
                    raise RuntimeError("Studio timed out. Try a shorter track.")
            self._check()
            if proc.returncode:
                raise RuntimeError(error)

    def _yt_dlp(self):
        return [
            self.tools / "python.exe", "-X", "utf8", "-m", "yt_dlp", "--ignore-config", "--no-plugin-dirs", "--no-cache-dir",
            "--no-remote-components", "--no-js-runtimes", "--js-runtimes", f"deno:{self.tools / 'deno.exe'}",
            "--socket-timeout", "15", "--retries", "2",
        ]

    def _search(self, tmp, query):
        self._update("search", "Searching YouTube…")
        self._run(tmp, [
            *self._yt_dlp(), "--simulate", "--flat-playlist", "--print-to-file",
            "%(.{id,title,duration,live_status})j", "results.jsonl", "--", f"ytsearch5:{query}",
        ], 60, "YouTube search failed. Try pasting the video link.")
        results = []
        file = tmp / "results.jsonl"
        if not file.is_file() or file.stat().st_size > 65536:
            return results
        for line in file.read_text(encoding="utf-8").splitlines():
            entry = json.loads(line)
            if not isinstance(entry, dict):
                continue
            title, video = entry.get("title"), entry.get("id")
            duration = entry.get("duration")
            if (not isinstance(title, str) or not title.strip() or not isinstance(video, str)
                    or not re.fullmatch(r"[a-zA-Z0-9_-]{11}", video)
                    or entry.get("live_status") in ("is_live", "is_upcoming")
                    or type(duration) not in (float, int) or not 0 < duration <= 900):
                continue
            results.append({"title": " ".join(title.split())[:160],
                            "url": "https://www.youtube.com/watch?v=" + video})
            if len(results) == 5:
                break
        return results

    def _prepare(self, tmp, url, offset, pitch, mute, factor, bpm, beat, sections=False):
        self._update("download", "Fetching audio…")
        self._run(tmp, [
            *self._yt_dlp(), "--concurrent-fragments", "8", "--no-playlist", "--max-filesize", "120M", "--match-filters",
            "duration <= 900 & !is_live", "--fixup", "never", "-f", "bestaudio",
            "-o", "input.audio", "--", url,
        ], 240, "Could not fetch audio. Try another public video under 15 minutes.")
        ffmpeg = [self.tools / "ffmpeg.exe", "-nostdin", "-v", "error", "-protocol_whitelist", "file"]
        self._run(tmp, [*ffmpeg, "-ss", str(offset), "-i", "input.audio", "-t", "900", "-map", "0:a:0",
                        "-map_metadata", "-1", "-ac", "2", "-ar", "44100", "-c:a", "pcm_s16le", "track.wav"],
                  120, "Check the video and start time, then try again.")
        return self._render(tmp, pitch, mute, factor, bpm, beat, sections)

    def _render(self, tmp, pitch, mute, factor, bpm, beat, sections=False):
        worker = [self.tools / "python.exe", WORKER]
        if bpm is None or beat is None:
            self._update("analysis", "Estimating tempo and first downbeat…")
            self._run(tmp, [*worker, "estimate"], 120, "Set BPM and the downbeat manually.")
            tempo, first = json.loads((tmp / "beats.json").read_text(encoding="ascii"))
            if bpm is None:
                bpm = tempo
            if beat is None:
                beat = first
        with wave.open(str(tmp / "track.wav"), "rb") as audio:
            if beat is None or not 0 <= beat * 44100 < audio.getnframes():
                raise RuntimeError("Set the first downbeat in seconds after your start time.")
        if not bpm or not 20 <= bpm * factor <= 300:
            raise RuntimeError("Set a tempo between 20 and 300 BPM after scaling.")
        bpm = round(bpm * factor, 2)
        suggestions = []
        if sections:
            self._update("sections", "Looking for changes between musical phrases…")
            self._run(tmp, [*worker, "sections", str(bpm), str(beat)], 120,
                      "Could not analyze the song. Try without section suggestions.")
            suggestions = json.loads((tmp / "sections.json").read_text(encoding="ascii"))
        self._update("render", "Aligning the downbeat to bar 2…", bpm=bpm, downbeat=beat)
        if mute:
            name = STEM[0].rsplit("/", 1)[-1]
            if not (self.tools / name).is_file():
                self._update("model", "Downloading and verifying the stem model (136 MB)…")
                self._download(STEM, tmp).rename(self.tools / name)
            self._update("stems", "Separating instruments locally. This can take several minutes.")
            self._run(tmp, [*worker, "separate", *mute], 2700, "Could not separate stems. Try without mutes.")
        effects = [f"atrim=start_sample={round(beat * 44100)}", "asetpts=PTS-STARTPTS"]
        if pitch:
            effects.append(f"rubberband=pitch={2 ** (pitch / 12):.9f}")
        effects.append(f"adelay={round(44100 * 240 / bpm)}S:all=1")
        self._run(tmp, [self.tools / "ffmpeg.exe", "-nostdin", "-i", "mix.wav" if mute else "track.wav",
                        "-af", ",".join(effects), "-c:a", "pcm_s16le", "aligned.wav"],
                  240, "Couldn't render the WAV. Check the pitch and downbeat.")
        self._check()
        self.output.mkdir(parents=True, exist_ok=True)
        file = "StageRig-" + secrets.token_hex(6) + ".wav"
        stage=self.output/(file+".tmp")
        try:
            shutil.move(str(tmp/"aligned.wav"),str(stage))
            os.replace(stage,self.output/file)
        finally:
            stage.unlink(missing_ok=True)
        return dict(ready=True, file=file, bpm=bpm, downbeat=beat, sections=suggestions)
