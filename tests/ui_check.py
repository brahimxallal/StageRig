"""Drive the demo in a real browser: python tests/ui_check.py [screenshot-folder]

Needs `pip install playwright` and Chrome, or `playwright install chromium` with STAGERIG_BROWSER=chromium.
"""
import os
import socket
import sys
import threading
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import server

SHOTS = Path(sys.argv[1]) if len(sys.argv) > 1 else None
OVERFLOW = """Array.from(document.querySelectorAll('.shell,.rail,.pad-grid,.buses,.deck,.part-pane,.dialog,.console,body'))
    .filter(e => e.scrollWidth > e.clientWidth + 2).map(e => e.className || e.tagName)"""


def check(page, name, width=390, height=844):
    page.set_viewport_size({"width": width, "height": height})
    page.wait_for_timeout(150)
    if SHOTS:
        page.screenshot(path=SHOTS / f"{name}.png")
    wide = page.evaluate(OVERFLOW)
    assert not wide, f"{name}: content is wider than the screen in {wide}"


def stage(page, base):
    page.goto(base + "/")
    page.wait_for_selector(".pad")
    page.evaluate("document.fonts.ready")
    check(page, "stage")
    check(page, "small", 320, 568)
    check(page, "wide", 1050, 640)
    check(page, "land", 844, 390)
    page.set_viewport_size({"width": 390, "height": 844})

    # A queued patch waits for Space.
    page.click("#queueBtn")
    page.locator(".pad").nth(1).click()
    assert page.locator(".pad").nth(0).get_attribute("aria-pressed") == "true"
    page.keyboard.press("Space")
    page.wait_for_selector('.pad[data-index="1"][aria-pressed=true]')
    page.click("#queueBtn")

    # Save a layer, then transpose.
    page.click("#layerBtn")
    page.locator(".pad").nth(3).click()
    page.wait_for_selector('.pad[data-index="3"][aria-pressed=true]')
    page.click(".scene-btn.add")
    page.fill("#scName", "Test layer")
    page.click("#scSave")
    page.get_by_text("Test layer", exact=True).wait_for()
    page.click("#keyBtn")
    page.click("#up")
    page.wait_for_function("app.state.transpose === 1")

    # Setlist: jump, add chords, reorder.
    page.click("#tabSetlist")
    page.locator(".jump").nth(2).click()
    page.wait_for_function("app.state.song_time === 48")
    page.locator(".cue-row.current button").nth(1).click()
    page.fill("#chart", "Dm7   G7   Cmaj7")
    page.click("#saveNotes")
    page.get_by_text("Dm7   G7   Cmaj7", exact=True).wait_for()
    page.locator(".cue-row.current button").nth(2).click()
    page.wait_for_function("document.querySelectorAll('.cue-row')[1].classList.contains('current')")
    check(page, "cues")

    # Record, retake, keep.
    page.click("#tabStudio")
    page.select_option("#bars", "0")
    for take in ("recording", "review", "recording", "review"):
        page.click("#record")
        page.wait_for_function(f"app.state.take === '{take}'")
    page.click("#play")
    page.wait_for_function("app.state.take === 'idle'")
    check(page, "deck")
    page.click("#tabMix")
    check(page, "mix")
    page.click("#cfgBtn")
    check(page, "cfg")
    page.click("#thLight")
    page.click("#tabPerform")
    check(page, "day")

    # Panic disarms everything, and the saved layer brings its three tracks back.
    page.click("#panicBtn")
    page.wait_for_function("app.state.tracks.every(t => !t.arm)")
    page.get_by_text("Test layer", exact=True).click()
    page.wait_for_function("app.state.tracks.filter(t => t.arm).length === 3")


def pairing(page, base):
    page.goto(base + "/connect")
    page.wait_for_selector("#code")
    check(page, "connect", 960, 690)
    page.click("#band")
    assert "role=band" in page.locator("#code").get_attribute("src")


def phone(browser, port, codes):
    """Phones use plain http and a LAN address, where the browser hides navigator.wakeLock."""
    base = f"http://phone.test:{port}"
    page = browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True)
    page.set_default_timeout(5000)
    assert page.goto(base + "/").status == 403, "An unpaired phone reached the controls."
    playing = "Array.from(document.querySelectorAll('video')).some(v => !v.paused && !v.muted && v.volume > 0)"

    page.goto(f"{base}/pair/{codes['control']}")
    page.wait_for_selector(".pad")
    assert not page.evaluate("isSecureContext || 'wakeLock' in navigator")
    page.locator(".pad").nth(0).click()
    page.wait_for_function(playing)
    page.wait_for_timeout(2500)  # Longer than the clip, so it has to loop.
    assert page.evaluate(playing), "The keep-awake video stopped."
    page.click("#cfgBtn")
    page.click("#tWake")
    page.wait_for_function(f"!({playing})")
    page.click("#cfgBtn")
    page.click("#tWake")
    page.wait_for_function(playing)

    page.context.clear_cookies()
    page.goto(f"{base}/pair/{codes['band']}")
    page.wait_for_selector("#notes:not(:empty)")
    check(page, "band")
    page.click("#toggle")
    page.wait_for_function(playing)
    assert page.goto(base + "/").status == 403, "The band view reached the controls."


def main():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server.DEMO = True  # Never opens MIDI or OSC ports, and keeps rig changes in memory.
    threading.Thread(target=server.run_server, args=(port,), daemon=True).start()
    for _ in range(100):
        if server.http_srv:
            break
        time.sleep(0.05)
    base = f"http://127.0.0.1:{port}"
    channel = os.environ.get("STAGERIG_BROWSER", "chrome")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel=None if channel == "chromium" else channel,
                                     args=["--host-resolver-rules=MAP phone.test 127.0.0.1"])
        page = browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True)
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.set_default_timeout(5000)
        stage(page, base)
        phone(browser, port, server.http_srv.pairing)
        pairing(page, base)
        assert not errors, errors
        browser.close()
    print("UI check passed.")


if __name__ == "__main__":
    main()
