"""What this PC can do for songs and videos: processor, memory, graphics cards, and the video encoder that really works.

Nobody has to know which cards and drivers are good. Every encoder makes one picture with the very settings of the
finished video, because an old driver can know an encoder and still refuse its settings. What was found is kept until
the PC, a driver or FFmpeg changes.
"""

from contextlib import suppress
import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
import uuid

from library import atomic_write_json, read_json
from studio_device import FLAGS, ram

OWN = 2000       # MB of memory that only a graphics card of its own has. The one inside a processor borrows from the PC.
PATIENCE = 12    # Seconds for one picture. A driver that hangs is as bad as one that fails.
VENDORS = {0x10DE: "NVIDIA", 0x1002: "AMD", 0x1022: "AMD", 0x8086: "Intel", 0x5143: "Qualcomm", 0x4D4F4351: "Qualcomm"}
# Best first, each with the settings that a finished video gets. They aim at the look of x264 at -crf 19.
ENCODERS = (
    ("h264_nvenc", ("-preset", "p5", "-tune", "hq", "-rc", "vbr", "-cq", "21", "-spatial-aq", "1",
                    "-maxrate", "20M", "-bufsize", "40M", "-profile:v", "high", "-pix_fmt", "yuv420p")),
    ("h264_qsv", ("-preset", "medium", "-global_quality", "21", "-profile:v", "high", "-pix_fmt", "nv12")),
    ("h264_amf", ("-usage", "transcoding", "-quality", "quality", "-rc", "qvbr", "-qvbr_quality_level", "21", "-b:v", "12M",
                  "-maxrate", "20M", "-bufsize", "40M", "-profile:v", "high", "-pix_fmt", "nv12")),
    # Windows' own way to the card. It takes no word for the profile, 100 is High.
    ("h264_mf", ("-hw_encoding", "1", "-rate_control", "pc_vbr", "-b:v", "12M", "-maxrate", "20M", "-bufsize", "40M",
                 "-profile:v", "100", "-pix_fmt", "nv12")),
    ("libx264", ("-preset", "veryfast", "-crf", "19", "-maxrate", "20M", "-bufsize", "40M",
                 "-profile:v", "high", "-pix_fmt", "yuv420p")),
)


# --- What is in the PC ---

def cores():
    """(cores, what they can do at the same time). A core that does two things at once is still one core."""
    every = os.cpu_count() or 2
    with suppress(Exception):  # Half of them is a safe guess, and the answer where there is no Windows.
        kernel, size = ctypes.windll.kernel32, ctypes.c_uint32()
        kernel.GetLogicalProcessorInformationEx(0, None, ctypes.byref(size))  # 0 asks for the cores.
        data = ctypes.create_string_buffer(size.value)
        if kernel.GetLogicalProcessorInformationEx(0, data, ctypes.byref(size)):
            rows, at = 0, 0
            while at < size.value:
                at += max(8, int.from_bytes(data.raw[at + 4:at + 8], "little"))
                rows += 1
            return max(1, rows), max(rows, every)
    return max(1, every // 2), every


def thread_cap():
    """How many threads may work on a song or a video. Two cores stay free for Live, whatever it does."""
    return max(1, cores()[0] - 2)


def _guid(text):
    return (ctypes.c_ubyte * 16).from_buffer_copy(uuid.UUID(text).bytes_le)


def _call(this, place, *args):
    """Call a method of one of Windows' objects by its place in the object's table."""
    table = ctypes.cast(this, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    kind = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *[ctypes.c_void_p] * len(args))
    return kind(table[place])(this, *args)


def _release(*objects):
    for one in objects:
        if one:
            _call(one, 2)


def _graphics_cards():
    """The graphics cards as Windows lists them, without the ones that are only software."""
    class About(ctypes.Structure):  # DXGI_ADAPTER_DESC1
        _fields_ = [("name", ctypes.c_wchar * 128), *((n, ctypes.c_uint32) for n in ("vendor", "device", "board", "revision")),
                    *((n, ctypes.c_size_t) for n in ("own", "system", "shared")), ("place", ctypes.c_int64),
                    ("flags", ctypes.c_uint32)]

    found, factory = [], ctypes.c_void_p()
    if ctypes.windll.dxgi.CreateDXGIFactory1(_guid("770aae78-f26f-4dba-a829-253c83d1b387"), ctypes.byref(factory)) < 0:
        return found
    try:
        for n in range(16):
            card, about, driver = ctypes.c_void_p(), About(), ctypes.c_int64()
            if _call(factory, 12, n, ctypes.byref(card)) < 0:  # EnumAdapters1
                break
            try:
                if _call(card, 10, ctypes.byref(about)) < 0 or about.flags & 2 or about.vendor == 0x1414:  # GetDesc1
                    continue
                _call(card, 9, _guid("54ec77fa-1377-44e6-8c32-88fd5f44c84c"), ctypes.byref(driver))  # CheckInterfaceSupport
                version = driver.value & (1 << 64) - 1
                found.append({"name": about.name, "vendor": VENDORS.get(about.vendor, "%04x" % about.vendor),
                              "mb": about.own // 1_000_000, "driver": ".".join(str(version >> s & 0xFFFF) for s in (48, 32, 16, 0))})
            finally:
                _release(card)
    finally:
        _release(factory)
    return found


def _ai_chips():
    """The names of the chips that do nothing but AI. Windows tells them apart since version 24H2."""
    names, factory, rows = [], ctypes.c_void_p(), ctypes.c_void_p()
    core = ctypes.WinDLL("dxcore")
    if core.DXCoreCreateAdapterFactory(_guid("78ee5945-c36e-4b13-a669-005dd11c0f06"), ctypes.byref(factory)) < 0:
        return names
    try:
        if _call(factory, 3, 1, _guid("d46140c4-add7-451b-9e56-06fe8c3b58ed"), _guid("526c7776-40e9-459b-b711-f32ad76dfc28"),
                 ctypes.byref(rows)) < 0:  # CreateAdapterList
            return names
        for n in range(min(8, _call(rows, 4))):  # GetAdapterCount
            chip, size = ctypes.c_void_p(), ctypes.c_size_t()
            if _call(rows, 3, n, _guid("f0db4c7f-fe5a-42a2-bd62-f2a6cf6fc83e"), ctypes.byref(chip)) < 0:  # GetAdapter
                continue
            try:
                if _call(chip, 7, 2, ctypes.byref(size)) >= 0:  # GetPropertySize of the DriverDescription
                    text = ctypes.create_string_buffer(size.value + 1)
                    if _call(chip, 6, 2, size.value, text) >= 0:  # GetProperty
                        names.append(text.value.decode("utf-8", "replace"))
            finally:
                _release(chip)
    finally:
        _release(rows, factory)
    return names


def _processor():
    """(name, AVX2, AVX-512)"""
    import winreg

    kernel = ctypes.windll.kernel32
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as key:
        name = str(winreg.QueryValueEx(key, "ProcessorNameString")[0]).strip()
    return name, bool(kernel.IsProcessorFeaturePresent(40)), bool(kernel.IsProcessorFeaturePresent(41))


def tier(cards):
    """1 with a graphics card of its own, 2 with graphics inside the processor, 3 without any."""
    return 3 if not cards else 1 if any(card["mb"] >= OWN for card in cards) else 2


def inspect(log=lambda event, **more: None):
    """Everything that stays the same while the PC runs. A part that can't be read counts as missing."""
    def ask(part, question, otherwise):
        try:
            return question()
        except Exception as error:
            if os.name == "nt":  # Elsewhere there is nothing to find.
                log("hardware-unknown", level="warn", part=part, reason=type(error).__name__)
            return otherwise

    name, avx2, avx512 = ask("processor", _processor, ("", False, False))
    many, threads = cores()
    cards = ask("graphics", _graphics_cards, [])
    return {"tier": tier(cards), "windows": sys.getwindowsversion().build if os.name == "nt" else 0, "cpu": name,
            "cores": many, "threads": threads, "avx2": avx2, "avx512": avx512, "ram_mb": ask("memory", lambda: ram()[0], 0),
            "gpus": cards, "npus": ask("ai", _ai_chips, [])}


# --- What works ---

class HardwareProfiler:
    """One per Third Hand. Everybody else asks here and gets an answer that was tried out on this PC."""

    def __init__(self, path, log=lambda event, **more: None, read=inspect, run=subprocess.run):
        self.path, self.log, self._read, self._run = Path(path), log, read, run
        self._look, self._probe = threading.Lock(), threading.Lock()
        self._parts = None
        self._saved = {}

    def look(self):
        """What is in the PC. The first time takes a moment, so nobody asks from a request or from Live's thread."""
        with self._look:
            if self._parts is None:
                self._parts = self._read(self.log)
                with suppress(OSError, ValueError):
                    self._saved = read_json(self.path, 100_000)
                self.log("hardware", **{k: self._parts[k] for k in ("tier", "windows", "cores", "threads", "avx2", "ram_mb")},
                         gpus=[card["name"] for card in self._parts["gpus"]], npus=self._parts["npus"], cap=thread_cap())
        return self._parts

    def _mark(self, ffmpeg):
        """Another one as soon as something changes that an encoder depends on."""
        try:
            file = os.stat(ffmpeg)
            build = [file.st_size, file.st_mtime_ns]
        except OSError:  # One from the PATH.
            build = str(ffmpeg)
        pc = self.look()
        text = json.dumps([pc["windows"], pc["gpus"], build, ENCODERS], sort_keys=True)
        return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]

    def encoders(self, ffmpeg):
        """What to make a video with, best first, as [name, settings]. The last one always works.

        The first time on a PC it takes some seconds, because every encoder has to show what it can do.
        """
        mark = self._mark(ffmpeg)
        with self._probe:
            if self._saved.get("mark") != mark:
                self._saved = {"mark": mark, "broken": []}
            if "encoder" not in self._saved:
                begun, tried = time.monotonic(), {}
                self._saved["encoder"] = next(name for name, settings in ENCODERS if name == ENCODERS[-1][0]
                                              or name not in self._saved["broken"] and self._works(ffmpeg, name, settings, tried))
                self._save()
                self.log("encoder-selected", encoder=self._saved["encoder"], refused=tried, broken=self._saved["broken"],
                         reason="the first that made a picture" if self._saved["encoder"] != ENCODERS[-1][0]
                         else "no graphics card made a picture", ms=round(1000 * (time.monotonic() - begun)))
            best = self._saved["encoder"]
        return [[name, list(settings)] for name, settings in ENCODERS if name in (best, ENCODERS[-1][0])]

    def _works(self, ffmpeg, name, settings, tried):
        """Whether this encoder makes one real picture of a finished video, with the settings of a finished video."""
        try:
            done = self._run([str(ffmpeg), "-hide_banner", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                              "testsrc2=size=1080x1920:rate=30", "-frames:v", "1", "-c:v", name, *settings, "-g", "60",
                              "-f", "framecrc", "-"],
                             timeout=PATIENCE, creationflags=FLAGS, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE)
        except subprocess.TimeoutExpired:
            tried[name] = "hung"
            return False
        except OSError as error:
            tried[name] = type(error).__name__
            return False
        # A line for the picture: stream, two times, how long it stays, its size, its sum.
        pictures = [line.split(b",") for line in done.stdout.splitlines() if line and not line.startswith(b"#")]
        if done.returncode == 0 and any(len(p) > 4 and int(p[4]) > 0 for p in pictures):
            return True
        # The first thing that FFmpeg says, without its own [name @ address] in front.
        words = re.sub(rb"^(\[[^\]]*\] *)+", b"", done.stderr.strip().split(b"\n")[0]).decode("utf-8", "replace").strip()
        tried[name] = words[:120] or "no picture"
        return False

    def distrust(self, name):
        """This encoder broke in the middle of a video that x264 could make. It gets no other until something changes."""
        with self._probe:
            if name != ENCODERS[-1][0] and self._saved.get("encoder") == name:
                self._saved["broken"] = [*self._saved["broken"], name]
                del self._saved["encoder"]
                self._save()
                self.log("encoder-distrusted", level="warn", encoder=name, reason="broke in the middle of a video")

    def _save(self):
        with suppress(OSError):
            atomic_write_json(self.path, self._saved)

    def view(self):
        """For the health page. Never waits, so it says less while the PC is still being looked at."""
        parts = self._parts
        return parts and dict(parts, encoder=self._saved.get("encoder", ""), thread_cap=thread_cap())
