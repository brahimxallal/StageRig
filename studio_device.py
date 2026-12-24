"""What the PC can give to songs: its processor, memory, disk and thread priority. Standard library only."""

from contextlib import contextmanager, suppress
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import time

from library import publish

FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
    subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0
)
AUDIO = Path(__file__).resolve().parent / "scripts" / "studio_audio.py"
MB = 1_000_000


class Trouble(Exception):
    """A known reason why something can't be done. The code leads to the sentence for the player."""

    def __init__(self, code, amount=0):
        super().__init__(code)
        self.code, self.amount = code, amount


def studio_root():
    return (
        Path(os.getenv("LOCALAPPDATA") or Path.home() / ".local" / "share") / "StageRig"
    )


def child_env(scratch):
    scratch.mkdir(parents=True, exist_ok=True)
    return dict(
        os.environ,
        PYTHONUTF8="1",
        PYINSTALLER_RESET_ENVIRONMENT="1",
        DENO_NO_UPDATE_CHECK="1",
        DENO_NO_PROMPT="1",
        TEMP=str(scratch),
        TMP=str(scratch),
        OPENBLAS_NUM_THREADS="1",
        OMP_NUM_THREADS="1",
    )


# --- Which processor separates instruments ---


def _read(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def pack_of(tools):
    """The ID of the add-on in this folder, or "" for none and for the beta that did not write one."""
    pack = _read(tools / "installed").get("pack")
    return pack if isinstance(pack, str) else ""


def device(tools):
    """What to use now. "tested" is false until the graphics card was tried with this add-on."""
    if os.getenv("STAGERIG_FORCE_CPU") == "1":
        return dict(provider="cpu", reason="Forced by STAGERIG_FORCE_CPU", forced=True, tested=True)
    value = _read(tools / "device_cap.json")
    if value.get("provider") in ("cpu", "dml") and value.get("pack") == pack_of(tools):
        return dict(provider=value["provider"], reason=str(value.get("reason", ""))[:200], forced=False, tested=True)
    return dict(provider="cpu", reason="Not tested yet", forced=False, tested=False)


def save_device(tools, provider, reason):
    part = tools / ("." + secrets.token_hex(6) + ".part")
    value = dict(provider=provider, reason=reason, pack=pack_of(tools), at=int(time.time()))
    try:
        part.write_text(json.dumps(value), encoding="utf-8")
        publish(part, tools / "device_cap.json")  # Another part of Third Hand may be reading it at this moment.
    finally:
        with suppress(OSError):
            part.unlink()
    return device(tools)


def probe(tools, again=False):
    """Try the graphics card in a process of its own, because a bad driver can end the process or hang."""
    now = device(tools)
    if now["forced"] or now["tested"] and not again:
        return now
    provider, reason = "cpu", "The test on the graphics card failed"
    try:
        result = subprocess.run(
            [tools / "python.exe", "-X", "utf8", AUDIO, "probe"],
            timeout=5,
            cwd=tools,
            creationflags=FLAGS,
            env=child_env(tools.parent / "scratch"),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if result.returncode == 0:
            provider, reason = "dml", "Tested with 100 ms of audio"
    except subprocess.TimeoutExpired:
        reason = "The test on the graphics card took longer than 5 seconds"
    except OSError:
        reason = "The test on the graphics card didn't start"
    return save_device(tools, provider, reason)


# --- Disk, memory, priority ---


def free(path):
    """Free bytes on the drive of a folder that may not exist yet. None if the drive doesn't answer."""
    path = Path(path)
    while not path.exists() and path != path.parent:
        path = path.parent
    try:
        return shutil.disk_usage(path).free
    except OSError:
        return None


def need(path, amount):
    left = free(path)
    if left is not None and left < amount:
        raise Trouble("space", -(-(amount - left) // (50 * MB)) * 50)


def memory():
    """(percent in use, free MB), or None where that is not known."""
    if os.name == "nt":
        import ctypes

        class Status(ctypes.Structure):
            _fields_ = [("size", ctypes.c_uint32), ("load", ctypes.c_uint32)] + [
                (name, ctypes.c_uint64) for name in ("total", "free", "pages", "free_pages", "room", "free_room", "more")
            ]

        now = Status(size=ctypes.sizeof(Status))
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(now)):
            return now.load, now.free // MB
        return None
    try:
        with open("/proc/meminfo", encoding="utf-8") as f:
            rows = dict(line.split(":") for line in f)
        total, left = (int(rows[name].split()[0]) // 1000 for name in ("MemTotal", "MemAvailable"))
        return round(100 * (total - left) / total), left
    except (OSError, ValueError, KeyError):
        return None


def memory_tight(was):
    """True while the PC is short of memory. The way back needs more room, so it doesn't flicker.

    A high share in use counts only when little is left: at 90 percent a PC with 32 GB still has 3 GB, and the
    separation would fit.
    """
    now = memory()
    if now is None:
        return False
    used, left = now
    return left < 1000 or used >= 85 and left < 2000 if was else left < 700 or used >= 90 and left < 1500


@contextmanager
def low_priority():
    """This thread's work and its reading and writing wait for everybody else, above all for Live."""
    if os.name != "nt":
        yield
        return
    import ctypes

    kernel = ctypes.windll.kernel32
    kernel.GetCurrentThread.restype = ctypes.c_void_p
    kernel.SetThreadPriority.argtypes = [ctypes.c_void_p, ctypes.c_int]
    began = kernel.SetThreadPriority(kernel.GetCurrentThread(), 0x00010000)  # THREAD_MODE_BACKGROUND_BEGIN
    try:
        yield
    finally:
        if began:
            kernel.SetThreadPriority(kernel.GetCurrentThread(), 0x00020000)  # THREAD_MODE_BACKGROUND_END


def doctor():
    """Lines about the add-on for setup.py and the health page."""
    from library import own_folder
    from studio import Studio

    root = studio_root()
    studio = Studio(root, own_folder(Path.home() / "Music"))
    cap, left = device(studio.tools), free(root)
    return [
        "Studio: " + studio.look(),
        "Studio processor: " + ("graphics card" if cap["provider"] == "dml" else "CPU") + ". " + cap["reason"],
        "Free disk space: " + ("not known" if left is None else f"{left / 1e9:.1f} GB"),
    ]
