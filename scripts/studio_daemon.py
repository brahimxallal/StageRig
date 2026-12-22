"""Isolated line protocol. Signed stream URLs never leave this process."""

import concurrent.futures
import json
import os
from pathlib import Path
import secrets
import tempfile
import subprocess
import sys
import time
from urllib.parse import urlsplit
import urllib.request
import wave

# Embedded Python isolates the import path.
# ruff: noqa: E402
sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).parent.parent)]
import numpy as np
import yt_dlp
from song import ID
from studio_audio import release_models, RATE, model, suggest_sections, STEMS
from song_audio import estimate_full, render_grid_locked, analyze

TOOLS = Path(sys.executable).parent
CACHE = TOOLS.parent.parent / "cache"
OUTPUT = Path.home() / "Music" / "StageRig"
streams = {}
searches = {}


def send(**msg):
    print(json.dumps(msg, allow_nan=False), file=sys.__stdout__, flush=True)


def extractor(flat=False):
    return yt_dlp.YoutubeDL(
        dict(
            quiet=True,
            no_warnings=True,
            noplaylist=True,
            cachedir=False,
            extract_flat=flat,
            socket_timeout=12,
            retries=2,
            js_runtimes={"deno": {"path": str(TOOLS / "deno.exe")}},
            format="bestaudio[ext=m4a]/bestaudio[acodec=opus]/bestaudio",
        )
    )


def resolve(vid):
    if not ID.fullmatch(vid):
        raise ValueError()
    if vid not in streams or streams[vid][0] < time.monotonic():
        info = audio_client.extract_info(
            "https://www.youtube.com/watch?v=" + vid, download=False
        )
        if info.get("is_live") or not 0 < (info.get("duration") or 0) <= 720:
            raise ValueError()
        streams.clear()
        streams[vid] = (time.monotonic() + 60, info)
    return streams[vid][1]


def download(info):
    url = info["url"]
    parsed = urlsplit(url)
    size = info.get("filesize")
    if (
        parsed.scheme != "https"
        or not (parsed.hostname or "").endswith(".googlevideo.com")
        or not size
        or not 0 < size <= 120_000_000
    ):
        raise ValueError()

    def part(i):
        a, b = i * size // 8, (i + 1) * size // 8
        req = urllib.request.Request(
            url, headers=dict(info.get("http_headers", {}), Range=f"bytes={a}-{b - 1}")
        )
        with urllib.request.urlopen(req, timeout=15) as r:
            data = r.read(b - a + 1)
            if r.status != 206 or len(data) != b - a:
                raise ValueError()
            return data

    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        return b"".join(pool.map(part, range(8)))


def run(command, data=None):
    return subprocess.run(
        command,
        input=data,
        stdin=None if data is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=True,
        timeout=150,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout


def decode(vid):
    info = resolve(vid)
    try:
        data = download(info)
    except Exception:
        # Some audio streams only support fragment downloads.
        with tempfile.TemporaryDirectory(dir=TOOLS.parent / "scratch") as tmp:
            path = Path(tmp) / "track.audio"
            with extractor() as client:
                client.params.update(
                    outtmpl={"default": str(path)},
                    max_filesize=120_000_000,
                    concurrent_fragment_downloads=8,
                    fixup="never",
                    noprogress=True,
                    match_filter=yt_dlp.utils.match_filter_func(
                        "duration <= 720 & !is_live"
                    ),
                )
                info = client.extract_info(
                    "https://www.youtube.com/watch?v=" + vid, download=True
                )
            if path.stat().st_size > 120_000_000:
                raise ValueError()
            data = path.read_bytes()
    pcm = run(
        [
            TOOLS / "ffmpeg.exe",
            "-v",
            "error",
            "-protocol_whitelist",
            "pipe",
            "-i",
            "pipe:0",
            "-t",
            "720",
            "-f",
            "s16le",
            "-ac",
            "2",
            "-ar",
            "44100",
            "pipe:1",
        ],
        data,
    )
    return np.frombuffer(pcm, "<i2").reshape(-1, 2), info


def split(data, folder):
    # Each source is stored once. Later mute changes only sum cached stems.
    path = folder / "stems.npy"
    if path.exists():
        return np.load(path, mmap_mode="r", allow_pickle=False)
    release_models()
    session = model("htdemucs_6s_fp16weights.onnx")
    tmp = folder / "stems.tmp"
    output = np.lib.format.open_memmap(
        tmp, mode="w+", dtype="<i2", shape=(6, len(data), 2)
    )
    size = 343980
    overlap = size // 4
    fade = np.linspace(0, 1, overlap, dtype="f")
    tail = None
    for start in range(0, len(data), size - overlap):
        frames = data[start : start + size]
        block = np.zeros((1, 2, size), "f")
        block[0, :, : len(frames)] = frames.T / 32768
        stems = session.run(["stems"], {"mix": block})[0][0]
        if tail is not None:
            stems[:, :, :overlap] = stems[:, :, :overlap] * fade + tail * (1 - fade)
        end = min(start + size, len(data))
        output[:, start:end] = (
            (np.clip(stems[:, :, : end - start], -1, 1) * 32767)
            .astype("<i2")
            .transpose(0, 2, 1)
        )
        if end == len(data):
            break
        tail = stems[:, :, size - overlap :].copy()
    del output, session
    release_models()
    tmp.replace(path)
    return np.load(path, mmap_mode="r", allow_pickle=False)


def mix(stems, muted):
    data = np.zeros(stems.shape[1:], np.int32)
    for name, stem in zip(STEMS, stems):
        if name not in muted:
            data += stem
    return np.clip(data, -32768, 32767).astype("<i2")


def process(vid, opts, chart=None):
    folder = CACHE / vid
    folder.mkdir(parents=True, exist_ok=True)
    source = folder / "source.npy"
    if not source.exists():
        send(phase="downloading", message="Downloading audio…")
        pcm, info = decode(vid)
        meta = dict(
            title=info.get("title", vid),
            artist=info.get("artist") or info.get("uploader") or "",
        )
        (folder / "source.json").write_text(json.dumps(meta), encoding="utf8")
        np.save(folder / "data.npy", pcm)
        (folder / "data.npy").replace(source)
    data = np.load(source, mmap_mode="r", allow_pickle=False)
    meta = json.loads((folder / "source.json").read_text(encoding="utf8"))
    offset = opts["offset"] * RATE
    if chart is None:
        send(phase="analyzing_beats", message="Tracking the full song…")
        grid = estimate_full(data[offset:])
        if opts["bpm"] and opts["bpm"] != grid["bpm"]:
            grid["drift"] = max(
                grid["drift"],
                1000 * abs(60 / opts["bpm"] - 60 / grid["bpm"]) * len(grid["beats"]),
            )
        grid["bpm"] = (opts["bpm"] or grid["bpm"]) * opts["factor"]
        if not 20 <= grid["bpm"] <= 300:
            raise ValueError()
        if opts["downbeat"] is not None:
            delta = opts["downbeat"] - grid["downbeat"]
            grid.update(
                downbeat=opts["downbeat"],
                beats=[
                    v + delta
                    for v in grid["beats"]
                    if v + delta < len(data[offset:]) / RATE
                ],
            )
        if opts["factor"] != 1:
            grid["beats"] = np.interp(
                np.arange(0, len(grid["beats"]) - 1, 1 / opts["factor"]),
                np.arange(len(grid["beats"])),
                grid["beats"],
            ).tolist()
        (folder / "grid.json").write_text(json.dumps(grid))
    else:
        grid = json.loads((folder / "grid.json").read_text())
    bpm, meter = grid["bpm"], grid["meter"]

    def align(buf):
        return render_grid_locked(buf[offset:], grid, opts["grid_lock"])

    def pitched(track):
        if opts["pitch"]:
            raw = run(
                [
                    TOOLS / "ffmpeg.exe",
                    "-v",
                    "error",
                    "-f",
                    "s16le",
                    "-ar",
                    "44100",
                    "-ac",
                    "2",
                    "-i",
                    "pipe:0",
                    "-af",
                    "rubberband=pitch=" + str(2 ** (opts["pitch"] / 12)),
                    "-f",
                    "s16le",
                    "pipe:1",
                ],
                track.tobytes(),
            )
            track = np.frombuffer(raw, "<i2").reshape(-1, 2)
        return track

    bass = None
    if chart is None:
        send(phase="aligning_grid", message="Aligning bars…")
        track = align(mix(split(data, folder), opts["mute"]) if opts["mute"] else data)
        track = pitched(track)
        filename = "StageRig-" + secrets.token_hex(6) + ".wav"
        OUTPUT.mkdir(parents=True, exist_ok=True)
        temp = OUTPUT / (filename + ".tmp")
        try:
            with wave.open(str(temp), "wb") as w:
                w.setparams((2, 2, RATE, 0, "NONE", "NONE"))
                w.writeframes(memoryview(track).cast("B"))
            os.replace(temp, OUTPUT / filename)
        finally:
            temp.unlink(missing_ok=True)
        total = len(track) * bpm / 60 / RATE
        cues = (
            suggest_sections(str(OUTPUT / filename), bpm, meter * 60 / bpm)
            if meter == 4
            else []
        )
        cues = cues or [dict(name="Song", time=meter)]
        sections = []
        for i, c in enumerate(cues):
            a = c["time"]
            b = cues[i + 1]["time"] if i + 1 < len(cues) else total
            sections.append(
                dict(
                    id=f"sec_{i}",
                    role="section",
                    name=c["name"],
                    beat_start=a,
                    beat_end=b,
                    bar_start=1 + a // meter,
                    bars=round((b - a) / meter),
                )
            )
        chart = dict(
            meta,
            schema_version=2,
            tier="fast",
            video_id=vid,
            bpm=bpm,
            time_signature=[meter, 4],
            grid_locked=opts["grid_lock"],
            original_drift_ms=grid["drift"],
            count_in_beats=meter,
            total_beats=total,
            audio_file=filename,
            sections=sections,
        )
    else:
        stems = split(data, folder)
        track = pitched(align(mix(stems, ["vocals", "drums"])))
        bass = pitched(align(stems[1]))
        chart["tier"] = "pro"
    chart["key"], chart["chords"] = analyze(track, bass, bpm, meter)
    return chart


def dispatch(msg):
    op = msg["op"]
    if op in ("warm", "ping"):
        return True
    if op == "search":
        q = msg["query"]
        if q not in searches or searches[q][0] < time.monotonic():
            result = search_client.extract_info(
                "ytsearch8:" + q + " official audio", download=False
            )
            entries = [
                {
                    k: e.get(k)
                    for k in (
                        "id",
                        "duration",
                        "title",
                        "uploader",
                        "channel",
                        "live_status",
                    )
                }
                for e in result["entries"]
                if e
            ]
            searches.clear()
            searches[q] = (time.monotonic() + 60, entries)
        return searches[q][1]
    vid = msg["vid"]
    if not ID.fullmatch(vid):
        raise ValueError()
    if op == "resolve":
        resolve(vid)
        return True
    return process(vid, msg["opts"], msg.get("chart"))


if __name__ == "__main__":
    sys.stdout = sys.stderr  # Reserve the original stdout for protocol messages.
    search_client = extractor(True)
    audio_client = extractor()
    for model_name in ("logmel.onnx", "beat_this_small0.onnx"):
        model(model_name)
    for line in sys.stdin:
        try:
            send(result=dispatch(json.loads(line)))
        except Exception:
            send(error=True)
