"""Build the same AbletonOSC payload for source installs and Windows releases."""
import hashlib
import io
from pathlib import Path
import shutil
import urllib.request
import zipfile


COMMIT = "0ca68214bd62c9b5cb641ca34006cfd70ba94430"
ARCHIVE_SHA256 = "3061a2dca3baba24aaf1ac459ca5c4787c1c96a24302cbd3cf6170996c82ad88"
PARTS = ("stagerig_bridge.py", "stagerig_take.py", "stagerig_sound.py", "stagerig_takes.py", "stagerig_follow.py",
         "stagerig_songs.py", "stagerig_live.py")  # Our own files inside Live
URL = f"https://codeload.github.com/ideoforms/AbletonOSC/zip/{COMMIT}"


def prepare_bundle(destination) -> None:
    """Create a new bundle in an empty staging area. Never copy a user's install."""
    with urllib.request.urlopen(URL, timeout=30) as response:
        archive = response.read(1024 * 1024)
    if hashlib.sha256(archive).hexdigest() != ARCHIVE_SHA256:
        raise ValueError("The AbletonOSC download failed verification.")

    dest = Path(destination)
    dest.mkdir(parents=True)
    with zipfile.ZipFile(io.BytesIO(archive)) as zf:
        for member in zf.namelist():
            name = member.removeprefix(f"AbletonOSC-{COMMIT}/")
            if name.endswith(".py") or name == "LICENSE.md":
                target = dest / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(zf.read(member))

    init = dest / "__init__.py"
    source = init.read_text(encoding="utf-8")
    if source.count("    return Manager(c_instance)") != 1:
        raise ValueError("Unexpected AbletonOSC entry point.")
    source = source.replace(
        "    return Manager(c_instance)",
        "    from .stagerig_bridge import attach\n"
        "    manager = Manager(c_instance)\n"
        "    attach(manager)\n"
        "    return manager",
    )
    init.write_bytes(source.encode("utf-8"))
    for name, old, new in (("abletonosc/osc_server.py", "('0.0.0.0', OSC_LISTEN_PORT)", "('127.0.0.1', OSC_LISTEN_PORT)"),
                           ("manager.py", 'self.log_level = "info"', 'self.log_level = "warning"')):
        source = (dest / name).read_text(encoding="utf-8")
        if source.count(old) != 1:
            raise ValueError("Unexpected AbletonOSC source.")
        (dest / name).write_bytes(source.replace(old, new).encode("utf-8"))
    for name in PARTS:
        shutil.copyfile(Path(__file__).with_name(name), dest / name)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination")
    prepare_bundle(parser.parse_args().destination)
