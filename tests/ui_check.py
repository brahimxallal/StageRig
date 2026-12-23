"""Drive the demo in a real browser: python tests/ui_check.py [screenshot-folder]

Needs `pip install playwright` and Chrome. Set STAGERIG_BROWSER to "chromium" after `playwright install chromium`,
or to the path of another Chromium-based browser.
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
OVERFLOW = """Array.from(document.querySelectorAll('.shell,.rail,.bus-bar,.ch-strip,.mixer-layout,.pad-grid,.buses,.deck,.part-pane,.dialog,.console,body'))
    .filter(e => e.scrollWidth > e.clientWidth + 2).map(e => e.className || e.tagName)"""


def check(page, name, width=390, height=844):
    page.set_viewport_size({"width": width, "height": height})
    page.wait_for_timeout(150)
    if SHOTS:
        page.screenshot(path=SHOTS / f"{name}.png")
    if page.locator("#fsBtn").count() and not page.locator("#backdrop.open").count():
        for button in ("#fsBtn", "#keyDown", "#keyUp", "#panicBtn", "#cfgBtn"):
            assert page.locator(button).is_visible(), f"{name}: {button} is hidden"
            box = page.locator(button).bounding_box()
            assert box["x"] >= 0 and box["x"] + box["width"] <= width + 1, f"{name}: {button} is off the screen"
        squashed = page.evaluate("""Array.from(document.querySelectorAll('.rail button'))
            .filter(b => b.scrollWidth > b.clientWidth + 1 || b.clientWidth < 38).map(b => b.id)""")
        assert not squashed, f"{name}: {squashed} are too narrow"
        rows = page.evaluate("new Set(Array.from(document.querySelectorAll('.rail .tab')).map(b => b.offsetTop)).size")
        assert rows == 1, f"{name}: the tabs are split over two rows"
    wide = page.evaluate(OVERFLOW)
    assert not wide, f"{name}: content is wider than the screen in {wide}"


def stage(page, base):
    page.goto(base + "/")
    page.wait_for_selector(".pad")
    page.evaluate("document.fonts.ready")
    check(page, "stage")
    check(page, "small", 320, 568)
    check(page, "wide", 1050, 640)
    for name, width, height in (("land", 844, 390), ("land-small", 640, 320), ("land-old", 667, 375), ("land-tight", 740, 300)):
        check(page, name, width, height)
        hidden = page.evaluate("""() => { const end = document.querySelector('.buses').getBoundingClientRect().bottom;
            return Array.from(document.querySelectorAll('.pad-name')).filter(n => n.getBoundingClientRect().bottom > end + 1).length; }""")
        assert not hidden, f"{name}: {hidden} pad names are cut off"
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
    steps(page)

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

    # Exercise the Song view without a network request or a real recording.
    chart = dict(title="Bühne 音楽 Café", artist="Band", tier="fast", bpm=120, count_in_beats=4,
                 key=dict(tonic_pc=0,mode="major",label="C Major"),
                 sections=[dict(name="Verse",beat_start=4,beat_end=20)],
                 chords=[dict(beat_start=4,beat_end=20,symbol="C/E",clean_symbol="C/E",nashville="1/3",confidence=.9)])
    page.route("**/api/studio",lambda route: route.fulfill(json=dict(enabled=True,local=True,ready=True,provider="cpu",chart=chart)))
    page.click("#tabSong")
    page.wait_for_selector("#measure1")
    page.select_option("#voicing","Nashville")
    assert page.inner_text("#measure1")=="1/3"
    check(page,"song")
    check(page,"song-desktop",1280,800)
    page.unroute("**/api/studio")
    page.set_viewport_size({"width":390,"height":844})

    # Record, retake, keep.
    page.click("#tabStudio")
    page.select_option("#bars", "0")
    for take in ("recording", "review", "recording", "review"):
        page.click("#record")
        page.wait_for_function(f"app.state.take === '{take}'")
    page.click("#play")
    page.wait_for_function("app.state.take === 'idle'")
    page.wait_for_function("app.state.song_time === 0")  # Recorded from the start, so Play is back there.

    # Metronome and back to start.
    page.click("#metro")
    page.wait_for_selector('#metro[aria-pressed=true]')
    page.click("#metro")
    page.wait_for_selector('#metro[aria-pressed=false]')
    page.evaluate("perform({type: 'jumpLocator', index: 2})")
    page.wait_for_function("app.state.song_time === 48")
    page.click("#toStart")
    page.wait_for_function("app.state.song_time === 0")
    # The choice must survive a visit to another tab, or the next take lands on top of an old one.
    page.select_option("#from", "playhead")
    page.click("#tabMix")
    page.click("#tabStudio")
    assert page.input_value("#from") == "playhead"
    page.select_option("#from", "start")
    check(page, "studio")
    page.click("#tabMix")
    assert page.locator(".ch-strip").first.locator(".h-bar-top span:first-child").all_inner_texts() == ["Reverb", "Delay"]
    check(page, "mixer-sends")
    # The band view below shows the notes of the section at the playhead, so go back to it.
    page.evaluate("perform({type: 'jumpLocator', index: 2})")
    page.wait_for_function("app.state.song_time === 48")
    page.click("#tabStudio")
    check(page, "deck")
    mixer(page)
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


def steps(page):
    """Quick taps add up, a change of sound keeps them, and a reset needs two taps."""
    page.evaluate("$('keyUp').click(); $('keyUp').click()")
    page.wait_for_function("app.state.transpose === 2")
    up = page.locator(".bus-bar").nth(1).get_by_label("Octave up")
    up.click()
    page.wait_for_function("app.state.buses[1].octave === 1 && app.state.buses[0].octave === 0")
    page.locator(".pad").nth(5).click()
    page.wait_for_selector('.pad[data-index="5"][aria-pressed=true]')
    assert page.evaluate("[app.state.transpose, app.state.buses[1].octave]") == [2, 1]
    check(page, "shifted")
    page.click("#keyValue")
    page.wait_for_timeout(200)
    assert page.evaluate("app.state.transpose") == 2, "One tap reset the key."
    assert "Reset?" in page.locator("#keyValue").inner_text()
    page.click("#keyValue")
    page.wait_for_function("app.state.transpose === 0")


def mixer(page):
    """Parameters open from their own button only, and close again."""
    page.click("#tabMix")
    check(page, "mix")
    assert not page.locator(".macros-pane").count(), "Parameters opened by themselves."
    for width, height in ((844, 390), (844, 300), (640, 320)):
        check(page, f"mix-{width}-{height}", width, height)
        cut = page.evaluate("""() => { const c = document.querySelector('.channels'), b = c.getBoundingClientRect();
            return c.scrollHeight > c.clientHeight + 1 ||
                Array.from(c.querySelectorAll('.params')).some(p => p.getBoundingClientRect().bottom > b.bottom + 1); }""")
        assert not cut, f"A Mixer strip is taller than a {width}x{height} screen."
        assert page.locator(".v-fader").first.bounding_box()["height"] >= 90, "The fader is too short to use."
    for width, height in ((320, 454), (568, 320)):
        check(page, f"mix-{width}-{height}", width, height)
        hidden = page.evaluate("""Array.from(document.querySelectorAll('.ch-strip .ch-name, .ch-strip .ch-bus'))
            .filter(e => !e.clientHeight || e.clientHeight < e.scrollHeight - 1).length""")
        assert not hidden, f"{hidden} Mixer names are cut off at {width}x{height}."
        assert page.evaluate("""() => { const c = document.querySelector('.channels'); c.scrollTop = c.scrollHeight;
            const end = c.getBoundingClientRect().bottom, ok = end <= innerHeight + 1 &&
                Array.from(c.querySelectorAll('.params')).every(p => p.getBoundingClientRect().bottom <= end + 1);
            c.scrollTop = 0; return ok; }"""), f"Parameters is out of reach at {width}x{height}."
    page.locator(".params").first.click()
    page.wait_for_selector(".macro-cell")
    check(page, "params-land", 844, 390)
    check(page, "params")
    page.click("#closePanel")
    assert not page.locator(".macros-pane").count()
    page.locator(".params").first.click()
    page.click("#tabPerform")
    page.click("#tabMix")
    assert not page.locator(".macros-pane").count(), "Parameters came back by themselves."


def late_answer(browser, base):
    """An answer held up on a bad link must not replace newer news from the PC."""
    page = browser.new_page(viewport={"width": 390, "height": 844})
    page.set_default_timeout(5000)
    page.goto(base + "/")
    page.wait_for_selector(".pad")
    page.click("#panicBtn")
    page.wait_for_function("app.state.tracks.every(t => !t.arm)")
    held = []
    page.route("**/api/perform", lambda route: held.append((route, route.fetch())), times=1)
    for pad in ("1", "2"):  # The live stream shows both, while the first answer is still on its way.
        page.locator(f'.pad[data-index="{pad}"]').click()
        page.wait_for_selector(f'.pad[data-index="{pad}"][aria-pressed=true]')
    with page.expect_response("**/api/perform"):
        held[0][0].fulfill(response=held[0][1])
    page.wait_for_timeout(200)
    shown = page.locator('.pad[data-index="2"]').get_attribute("aria-pressed")
    assert shown == "true", "A late answer replaced newer news."
    # A restarted PC counts from 0 again, and the phone must still listen.
    page.evaluate("applyIncomingState(Object.assign({}, app.state, {run: 'restarted', version: 0, tempo: 99}))")
    assert page.evaluate("app.state.tempo") == 99
    page.close()


def pairing(page, base):
    page.goto(base + "/connect")
    page.wait_for_selector("#code")
    check(page, "connect", 960, 690)
    page.click("#band")
    assert "role=band" in page.locator("#code").get_attribute("src")


def one_error(page, base):
    """A waiting AbletonOSC update is explained once, also after Check again."""
    message = "Close Ableton Live to finish updating AbletonOSC, then click Check again."
    waiting = {"ok": False, "status": "live_running", "error": message, "path": "", "live": "Live 12.4"}

    def health(route):
        data = route.fetch().json()
        data.update(demo=False, osc_connected=False, osc_install=waiting)
        route.fulfill(json=data)

    page.route("**/api/health", health)
    page.route("**/api/local/detect", lambda route: route.fulfill(json=waiting))
    page.goto(base + "/connect")
    page.get_by_text(message).wait_for()
    with page.expect_response("**/api/local/detect"):
        page.click("#fix")
    page.wait_for_function("document.getElementById('feedback').textContent === ''")
    assert page.locator("body").inner_text().count(message) == 1, "The same error is shown twice."
    assert "Open Live" not in page.locator("body").inner_text(), "Asks to open and close Live at once."
    check(page, "update-waiting", 960, 690)
    page.unroute_all()


def pin(browser, base, port):
    """A phone without a scanner types the address and the PIN shown on the PC."""
    pc = browser.new_page()
    pc.goto(base + "/connect")
    pc.wait_for_selector("#code")
    pc.click("#manual summary")
    check(pc, "connect-manual", 960, 690)
    for button, page_path, ready in (("#control", "/", ".pad"), ("#band", "/band", "#notes:not(:empty)")):
        pc.click(button)
        code = pc.locator("#pin").inner_text()
        phone_page = browser.new_context(viewport={"width": 390, "height": 844}).new_page()
        phone_page.goto(f"http://phone.test:{port}/")
        check(phone_page, "pin")
        phone_page.fill("#pin", "000 00")
        phone_page.click("#go")
        phone_page.get_by_text("Enter all 6 digits.").wait_for()
        phone_page.fill("#pin", "999999" if code != "999 999" else "888888")
        phone_page.click("#go")
        phone_page.get_by_text("Wrong PIN.").wait_for()
        phone_page.fill("#pin", code)
        phone_page.click("#go")
        phone_page.wait_for_url("**" + page_path)
        phone_page.wait_for_selector(ready)
        phone_page.close()
    pc.close()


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


class Relay:
    """A network that can go silent without closing, like a phone walking out of range."""

    def __init__(self, target):
        self.target, self.open = target, threading.Event()
        self.open.set()
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            phone = self.listener.accept()[0]
            pc = socket.create_connection(("127.0.0.1", self.target))
            for pair in ((phone, pc), (pc, phone)):
                threading.Thread(target=self._pump, args=pair, daemon=True).start()

    def _pump(self, source, sink):
        try:
            while data := source.recv(65536):
                self.open.wait()
                sink.sendall(data)
            sink.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def dead_link(browser, port, codes):
    relay = Relay(port)
    base = f"http://phone.test:{relay.port}"
    pages = []
    for role, ready in (("control", ".pad"), ("band", "#notes:not(:empty)")):
        page = browser.new_context(viewport={"width": 390, "height": 844}).new_page()
        page.goto(f"{base}/pair/{codes[role]}")
        page.wait_for_selector(ready)
        pages.append(page)
    stage_page, band_page = pages
    stage_page.wait_for_timeout(9000)  # A quiet rig must not look like a dead link.
    assert stage_page.evaluate("app.sseOk && app.state.connected"), "A quiet rig was reported as offline."
    relay.open.clear()
    stage_page.get_by_text("Reconnecting to StageRig").wait_for(timeout=12000)
    assert stage_page.locator("#bpmUnit").inner_text() == "Offline"
    assert stage_page.locator("#fsBtn").is_visible()
    stage_page.click("#fsBtn")
    stage_page.wait_for_function("document.fullscreenElement && $('fsBtn').getAttribute('aria-pressed') === 'true'")
    band_page.get_by_text("Offline").wait_for(timeout=8000)
    relay.open.set()
    stage_page.wait_for_selector(".pad", timeout=15000)
    band_page.wait_for_selector("#notes:not(:empty)", timeout=15000)


def stream(browser):
    """The page's state equals the PC's: after changes, after a lost patch and after a restart of the PC."""
    import subprocess

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    script = Path(__file__).resolve().parent.parent / "server.py"

    def start():
        pc = subprocess.Popen([sys.executable, str(script), "--demo", "--port", str(port)],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                return pc
            except OSError:
                time.sleep(0.05)
        pc.kill()
        raise AssertionError("The second demo server did not start.")

    def same():
        differs = """async () => {
            const sorted = v => Array.isArray(v) ? v.map(sorted) : v && typeof v === 'object' ?
                Object.fromEntries(Object.keys(v).sort().map(k => [k, sorted(v[k])])) : v;
            const pc = await (await fetch('/api/state')).json();
            return Object.keys(pc).filter(k => JSON.stringify(sorted(pc[k])) !== JSON.stringify(sorted(app.state[k])));
        }"""
        deadline = time.monotonic() + 5
        while page.evaluate(differs):
            assert time.monotonic() < deadline, f"The page differs from the PC in {page.evaluate(differs)}"
            page.wait_for_timeout(50)

    pc = start()
    page = browser.new_page(viewport={"width": 390, "height": 844})
    page.set_default_timeout(10000)
    try:
        page.goto(f"http://127.0.0.1:{port}/")
        page.wait_for_selector(".pad")
        page.wait_for_function("app.sseOk")
        for intent in ("{type: 'selectPatch', track: 2}", "{type: 'setParam', track: 2, param: 'volume', value: 0.4}",
                       "{type: 'setDeviceParam', track: 2, device: 0, param: 1, value: 9}",
                       "{type: 'transpose', step: 1}", "{type: 'setTempo', bpm: 96}",
                       "{type: 'configure', ui: {showCues: true}}", "{type: 'jumpLocator', index: 2}",
                       "{type: 'play'}"):
            page.evaluate(f"perform({intent})")
        page.wait_for_selector('.pad[data-index="2"][aria-pressed=true]')
        page.wait_for_function("app.state.song_time > 49")  # Clock events move the position.
        page.evaluate("perform({type: 'stop'})")
        same()

        # Lose one patch. The next one doesn't fit, and the page asks for everything once.
        page.evaluate("""() => { const real = applyPatch; let lost = false;
            applyPatch = patch => { if (lost) real(patch); else lost = true; };
            connectSSE(); }""")
        page.wait_for_function("app.sseOk")
        asked = []
        page.on("request", lambda r: asked.append(r.url) if r.url.endswith("/api/state") and r.resource_type == "fetch"
                else None)
        page.evaluate("perform({type: 'selectPatch', track: 1})")
        page.wait_for_timeout(300)
        assert page.locator('.pad[data-index="1"]').get_attribute("aria-pressed") == "false", "Nothing was lost."
        page.evaluate("perform({type: 'setParam', track: 5, param: 'volume', value: 0.2})")
        page.wait_for_selector('.pad[data-index="1"][aria-pressed=true]')
        assert len(asked) == 1, f"The page asked for the state {len(asked)} times."
        same()

        run = page.evaluate("app.state.run")
        pc.kill()
        pc.wait()
        page.get_by_text("Reconnecting to StageRig").wait_for()
        pc = start()
        page.wait_for_function(f"app.state.run !== '{run}' && app.sseOk")
        page.wait_for_selector(".pad")
        page.evaluate("perform({type: 'selectPatch', track: 3})")
        page.wait_for_selector('.pad[data-index="3"][aria-pressed=true]')
        same()
    finally:
        page.close()
        pc.kill()
        pc.wait()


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
        where = {"executable_path": channel} if os.path.isfile(channel) else {
            "channel": None if channel == "chromium" else channel}
        # A system proxy or its slow auto-detection must not sit between the test and phone.test.
        browser = pw.chromium.launch(**where, args=[
            "--host-resolver-rules=MAP phone.test 127.0.0.1", "--no-proxy-server"])
        page = browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True)
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.set_default_timeout(5000)
        stage(page, base)
        late_answer(browser, base)
        phone(browser, port, server.http_srv.pairing)
        pin(browser, base, port)
        one_error(page, base)
        dead_link(browser, port, server.http_srv.pairing)
        pairing(page, base)
        stream(browser)
        assert not errors, errors
        browser.close()
    print("UI check passed.")


if __name__ == "__main__":
    main()
