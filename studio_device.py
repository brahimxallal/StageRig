"""Shared by the stdlib host and the isolated Studio runtime."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
    subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0
)
AUDIO = Path(__file__).resolve().parent / "scripts" / "studio_audio.py"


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


def require_space(path, install=False):
    while not path.exists():
        path = path.parent
    if shutil.disk_usage(path).free < (1_000_000_000 if install else 250_000_000):
        raise RuntimeError(
            "Free at least 1 GB to install Studio."
            if install
            else "Free at least 250 MB to prepare this song."
        )


def save_device(tools, provider, reason):
    value = dict(provider=provider, reason=reason)
    with tempfile.NamedTemporaryFile(
        dir=tools, delete=False, mode="w", encoding="utf8"
    ) as f:
        json.dump(value, f)
    os.replace(f.name, tools / "device_cap.json")
    return value


def device(tools):
    if os.getenv("STAGERIG_FORCE_CPU") == "1":
        return dict(provider="cpu", reason="Forced by STAGERIG_FORCE_CPU")
    try:
        value = json.loads((tools / "device_cap.json").read_text(encoding="utf8"))
        if isinstance(value, dict) and value.get("provider") in ("cpu", "dml"):
            return value
    except (OSError, ValueError):
        pass
    return dict(provider="cpu", reason="GPU not verified")


def probe_device(tools, recheck=False):
    if os.getenv("STAGERIG_FORCE_CPU") == "1":
        return device(tools)
    if not recheck and (tools / "device_cap.json").exists():
        return device(tools)
    reason = "DirectML test failed"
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
            return save_device(tools, "dml", "100 ms audio test passed")
    except subprocess.TimeoutExpired:
        reason = "DirectML test exceeded five seconds"
    except OSError:
        reason = "Cannot start GPU test"
    return save_device(tools, "cpu", reason)


def doctor():
    root = studio_root()
    tools = root / "runtime" / "studio-2"
    cache = root / "cache"
    cap = device(tools)
    ready = all(
        (tools / name).is_file()
        for name in (
            "installed",
            "python.exe",
            "ffmpeg.exe",
            "logmel.onnx",
            "beat_this_small0.onnx",
        )
    )
    print("Studio runtime", "ready" if ready else "missing or incomplete")
    print(
        "Studio provider",
        "DirectML GPU" if cap["provider"] == "dml" else "CPU",
        cap.get("reason", ""),
    )
    try:
        print(
            "Free disk space",
            round(
                shutil.disk_usage(root if root.exists() else Path.home()).free / 1e9, 1
            ),
            "GB",
        )
        entries = list(cache.glob("*/chart_*.json"))
        for f in entries:
            chart = json.loads(f.read_text(encoding="utf8"))
            name = chart["audio_file"]
            if (
                Path(name).name != name
                or not (Path.home() / "Music" / "StageRig" / name).is_file()
            ):
                raise ValueError()
        print("Studio cache", len(entries), "charts OK" if entries else "charts yet")
    except (OSError, ValueError, TypeError, KeyError):
        print("Studio cache needs attention. Prepare missing songs again.")
