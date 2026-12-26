"""Drive the demo in a real browser: python tests/ui_check.py [screenshot-folder]

Needs `pip install playwright` and Chrome. Set STAGERIG_BROWSER to "chromium" after `playwright install chromium`,
or to the path of another Chromium-based browser.
"""
import json
import os
import re
import socket
import sys
import threading
import time
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import server
from camera import TROUBLE

SHOTS = Path(sys.argv[1]) if len(sys.argv) > 1 else None
ERRORS = []  # Script errors of every page.
OVERFLOW = """Array.from(document.querySelectorAll('.shell,.rail,.bus-bar,.ch-strip,.ch-list,.balance,.passage,.pad-grid,.buses,.part-pane,.dialog,.console,.take-bar,.song,.lists,.chart,.next,.dock,.mix-foot,body'))
    .filter(e => e.scrollWidth > e.clientWidth + 2).map(e => e.className || e.tagName)"""


def watch(page):
    """No page may have a script error, and no tap may reach another track than the one it meant."""
    def meant(request):
        if request.method == "POST" and request.url.endswith("/api/perform"):
            tap = request.post_data_json or {}
            if "track" in tap and not (tap.get("identity") and tap.get("expectedName")):
                ERRORS.append(f"A track by its place alone: {tap}")

    page.on("pageerror", lambda e: ERRORS.append(str(e.stack)))
    page.on("request", meant)
    return page


def drawn(page):
    """Two frames: the layout has followed a new size or new news."""
    page.evaluate("new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")


def until(ready, seconds=5):
    """For what happens on the PC's side."""
    end = time.monotonic() + seconds
    while not ready():
        assert time.monotonic() < end, "The PC did not get there."
        time.sleep(0.02)


# Every button, field and slider that shows and is smaller than a fingertip.
SMALL = """() => Array.from(document.querySelectorAll('button,a[href],input,select,textarea,[role=slider]')).filter(e => {
    const box = (e.closest('label') || e).getBoundingClientRect();
    return e.offsetParent && box.width && (Math.round(box.width) < 44 || Math.round(box.height) < 44);
}).map(e => e.id || e.getAttribute('aria-label') || e.textContent)"""
# Text with less contrast than 4.5 to 1, or 3 to 1 where it is large. What is off may be fainter.
FAINT = """() => { const out = new Set(), walk = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    const rgb = c => { const m = c.match(/[\\d.]+/g).map(Number); return m.length > 3 ? m : [...m, 1]; };
    const over = (top, below) => top.slice(0, 3).map((v, i) => v * top[3] + below[i] * (1 - top[3]));
    const light = c => { const [r, g, b] = c.map(v => { v /= 255; return v <= .03928 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4; }); return .2126 * r + .7152 * g + .0722 * b; };
    while (walk.nextNode()) {
        const e = walk.currentNode.parentElement, s = getComputedStyle(e), stack = [];
        if (!walk.currentNode.data.trim() || !e.getClientRects().length || s.visibility === 'hidden' || e.closest('.sr,.say,.probes,button:disabled,[aria-disabled=true]')) continue;
        let seen = 1, back = [0, 0, 0];
        for (let n = e; n; n = n.parentElement) { seen *= getComputedStyle(n).opacity; stack.unshift(rgb(getComputedStyle(n).backgroundColor)); }
        for (const c of stack) back = over(c, back);
        const ink = rgb(s.color), pair = [light(over([...ink.slice(0, 3), ink[3] * seen], back)), light(back)].sort((a, b) => b - a);
        const ratio = (pair[0] + .05) / (pair[1] + .05), size = parseFloat(s.fontSize);
        if (seen < 1 && e.closest('.toast')) continue;  // On its way in or out.
        if (seen && ratio < (size >= 24 || size >= 18.66 && s.fontWeight >= 700 ? 3 : 4.5)) out.add(walk.currentNode.data.trim() + ' ' + ratio.toFixed(2));
    }
    return Array.from(out); }"""
# What moves by anything else than its place, its size as a picture or its opacity makes the phone lay out or paint every frame.
HEAVY = """() => { const out = new Set();
    for (const e of document.querySelectorAll('*')) for (const part of [null, '::before', '::after']) {
        const s = getComputedStyle(e, part), times = s.transitionDuration.split(', ').map(parseFloat);
        s.transitionProperty.split(', ').forEach((p, i) => { if (times[i % times.length] && !/^(transform|opacity)$/.test(p)) out.add((e.id || e.className) + (part || '') + ': ' + p); });
    }
    return Array.from(out); }"""


def check(page, name, width=390, height=844):
    page.set_viewport_size({"width": width, "height": height})
    drawn(page)
    for what, rule in (("too small to tap", SMALL), ("hard to read", FAINT), ("animates layout or colour", HEAVY)):
        found = page.evaluate(rule)
        assert not found, f"{name} {width}x{height}: {what}: {found}"
    if SHOTS:
        page.screenshot(path=SHOTS / f"{name}.png")
    if page.locator("#keyUp").count() and not page.locator("#backdrop.open").count():
        for button in ("#panicBtn", "#cfgBtn", "#fsBtn", "#keyDown", "#keyUp"):
            assert page.locator(button).is_visible(), f"{name}: {button} is hidden"
            box = page.locator(button).bounding_box()
            assert box["x"] >= 0 and box["x"] + box["width"] <= width + 1, f"{name}: {button} is off the screen"
        squashed = page.evaluate("""Array.from(document.querySelectorAll('.rail button'))
            .filter(b => b.offsetParent && (b.scrollWidth > b.clientWidth + 1 || b.clientWidth < 43)).map(b => b.id)""")
        assert not squashed, f"{name}: {squashed} are too narrow"
        rows = page.evaluate("new Set(Array.from(document.querySelectorAll('.rail .tab')).map(b => b.offsetTop)).size")
        assert rows == 1, f"{name}: the tabs are split over two rows"
    wide = page.evaluate(OVERFLOW)
    assert not wide, f"{name}: content is wider than the screen in {wide}"


def opened(page, button, inside):
    """Opens what a button hides, once."""
    if not page.locator(inside).first.is_visible():
        page.click(button)
        page.locator(inside).first.wait_for()


def panic(page):
    """The first tap asks, the second one stops everything."""
    page.click("#panicBtn")
    page.click("#panicBtn")


# What of these is not under the finger at once: hidden, too small, off the screen or below something else.
AWAY = """names => names.filter(name => !Array.from(document.querySelectorAll(name)).some(b => { const r = b.getBoundingClientRect();
    return r.width >= 40 && r.height >= 44 && b.contains(document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2)); }))"""
TOP = ["#keyDown", "#keyValue", "#keyUp", "#fsBtn", "#cfgBtn", "#panicBtn"]


def direct(page):
    """What a player changes while playing is on the screen itself and works where it is tapped. Nothing leads to another place."""
    assert page.get_by_text("Tap a sound to play it on your keyboard.").is_visible()
    page.locator(".pad").nth(0).click()
    page.wait_for_selector(".tip", state="detached")
    page.reload()
    page.wait_for_selector(".pad")
    assert not page.locator(".tip").count(), "The hint came back."
    octaves = [f"section[aria-label={bus}] .stepper button:{side}-child" for bus in ("Upper", "Lower") for side in ("first", "last")]
    song = ["#repeat", "[data-act=whole]", "[data-act=section]", "#tShift", "#tBalance", "#tSound", "#options", "#play", "#record"]
    for tab, names in (("#tabPerform", octaves + ["#layerBtn", "#queueBtn", ".scene-btn.add", "#camBtn", "#play", "#record"]),
                       ("#tabMix", [".knob", ".v-fader", ".ch-btn.solo", ".ch-btn.mute", ".ch-open", "#autoWrite"]), ("#tabSong", song)):
        page.click(tab)
        if tab == "#tabSong" and not page.locator("#songChart").is_visible():
            page.locator(".pick", has_text="Harbour Lights").click()
            page.wait_for_selector(".map .bar")
        for name, width, height in SIZES_DIRECT:
            check(page, f"direct-{tab[4:].lower()}-{name}", width, height)
            away = page.evaluate(AWAY, TOP + names)
            assert not away, f"{tab} {name}: {away} are not on the screen."
    page.set_viewport_size({"width": 390, "height": 844})
    page.click("#songBack")
    page.click("#tabMix")
    # Fader, Solo and Mute of three channels fit on the smallest phone.
    for name, width, height in SIZES_DIRECT:
        page.set_viewport_size({"width": width, "height": height})
        drawn(page)
        assert page.evaluate("""Array.from(document.querySelectorAll('.ch-strip')).slice(0, 2).every(c =>
            c.getBoundingClientRect().right <= innerWidth && c.querySelector('.v-fader').clientHeight >= 90)"""), name
    page.set_viewport_size({"width": 390, "height": 844})
    page.click("#tabPerform")


SIZES_DIRECT = (("small", 320, 568), ("phone", 390, 844), ("land", 844, 390), ("tablet", 768, 1024), ("desk", 1280, 800))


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
    page.evaluate("applyTheme('light')")
    for tab, name in (("#tabMix", "mixer-light"), ("#tabPerform", "stage-light")):
        page.click(tab)
        check(page, name)
    page.evaluate("applyTheme('dark')")

    direct(page)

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
    assert page.get_attribute("#layerBtn", "aria-pressed") == "true", "A layer that is on doesn't show."
    page.click("#layerBtn")
    page.click(".scene-btn.add")
    page.fill("#scName", "Test layer")
    page.click("#scSave")
    page.get_by_text("Test layer", exact=True).wait_for()
    steps(page)

    # The sections of the set: jump, add chords, reorder.
    sections(page)
    page.locator(".jump").nth(2).click()
    page.wait_for_function("app.state.song_time === 48")
    page.wait_for_function("document.querySelectorAll('.cue-row')[2].classList.contains('current')")  # Drawn a little later.
    page.locator(".cue-row.current button").nth(1).click()
    page.fill("#chart", "Dm7   G7   Cmaj7")
    page.click("#saveNotes")
    page.get_by_text("Dm7   G7   Cmaj7", exact=True).wait_for()
    page.locator(".cue-row.current button").nth(2).click()
    page.wait_for_function("document.querySelectorAll('.cue-row')[1].classList.contains('current')")
    check(page, "cues")

    takes(page)

    # Metronome and back to start.
    song_tab(page)
    page.click("#metro")
    page.wait_for_selector('#metro[aria-pressed=true]')
    page.click("#metro")
    page.wait_for_selector('#metro[aria-pressed=false]')
    page.evaluate("perform({type: 'jumpLocator', index: 2})")
    page.wait_for_function("app.state.song_time === 48")
    page.click("#toStart")
    page.wait_for_function("app.state.song_time === 0")
    check(page, "song-list")
    page.click("#tabMix")
    page.locator(".ch-open").first.click()
    assert page.locator(".ch-strip").first.locator(".knob").all_inner_texts() == ["Reverb", "Delay"]
    check(page, "mixer-sends")
    page.locator(".ch-open").first.click()
    # The band view below shows the notes of the section at the playhead, so go back to it.
    page.evaluate("perform({type: 'jumpLocator', index: 2})")
    page.wait_for_function("app.state.song_time === 48")
    song_tab(page)
    check(page, "song-record")
    mixer(page)
    sliders(page)
    page.click("#cfgBtn")
    check(page, "cfg")
    page.click("#thLight")
    page.click("#tabPerform")
    check(page, "day")
    names_and_sizes(page)
    status(page)

    # Panic disarms everything, and the saved layer brings its three tracks back.
    panic(page)
    page.wait_for_function("app.state.tracks.every(t => !t.arm)")
    page.get_by_text("Test layer", exact=True).click()
    page.wait_for_function("app.state.tracks.filter(t => t.arm).length === 3")


SIZES = ((320, 454), (390, 844), (568, 320), (844, 390), (1050, 640))
# What is wrong with the take bar: cut texts, small or unreachable buttons, content underneath it.
BAR = """() => { const bar = $('takeBar').getBoundingClientRect(), bad = [];
    const work = $('workspace').getBoundingClientRect();
    if (!bar.height) bad.push('no bar');
    if (bar.top < work.bottom - 1 && bar.bottom > work.top + 1) bad.push('covers the page');
    if (bar.bottom > innerHeight) bad.push('off the screen');
    for (const e of $('takeBar').querySelectorAll('#takeCount, #takeTitle, #takeLine, button')) {
        const r = e.getBoundingClientRect();
        if (e.offsetParent && (e.scrollWidth > e.clientWidth + 1 && e.clientWidth || r.right > innerWidth + 1))
            bad.push(e.id + ' is cut off');
        if (e.offsetParent && e.tagName === 'BUTTON' && r.height < 48) bad.push(e.id + ' is small');
    }
    return bad; }"""


def bar_everywhere(page, name):
    for tab in ("#tabPerform", "#tabMix", "#tabSong"):
        page.click(tab)
        for width, height in SIZES:
            check(page, f"{name}-{tab[4:].lower()}-{width}x{height}", width, height)
            assert not page.evaluate(BAR), f"{name} {tab} {width}x{height}: {page.evaluate(BAR)}"
    for hidden in ("#record", "#play", "#toStart"):
        assert page.locator(hidden).is_hidden(), f"{hidden} repeats the take bar."
    page.set_viewport_size({"width": 390, "height": 844})


def title(page, text, timeout=5000):
    page.wait_for_function(f"!$('takeBar').hidden && $('takeTitle').textContent === '{text}'", timeout=timeout)
    assert page.locator("#takeSay").text_content().startswith(text)  # Read aloud by a screen reader.


# The buttons that a finger can reach now: on the screen and with nothing on top.
TOUCHABLE = """Array.from(document.querySelectorAll('button')).filter(b => { const r = b.getBoundingClientRect();
    return r.width && r.height && b.contains(document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2)); })
    .map(b => (b.id === 'panicBtn' ? 'Panic' : b.textContent.startsWith('Stop') ? 'Stop' : ''))"""
# Every control has a name in the accessibility tree.
NAMELESS = re.compile(r"^\s*- (button|slider|textbox|combobox|checkbox|link)(?! \"| '| /)", re.M)


def reachable(page, state):
    """While something runs, Stop and Panic are in reach on every tab."""
    for tab in ("#tabPerform", "#tabMix", "#tabSong"):
        page.click(tab)
        for width, height in ((390, 844), (320, 568), (667, 375)):
            page.set_viewport_size({"width": width, "height": height})
            drawn(page)
            found = page.evaluate(TOUCHABLE)
            assert "Stop" in found and "Panic" in found, f"{state} {tab} {width}x{height}: {[f for f in found if f]}"
            if SHOTS:
                page.screenshot(path=SHOTS / f"{state}-{tab[4:].lower()}-{width}.png")
    page.set_viewport_size({"width": 390, "height": 844})


# A phone's larger text enlarges every font, also of what is drawn later. The big chord opts out, as on the phone,
# and so does the line that the page measures the size of the text with.
ENLARGE = """() => { const twice = rules => { for (const r of rules) {
        if (r.cssRules && r.cssRules.length) twice(r.cssRules);
        if (!r.style || /\\.own|\\.hero (strong|#)/.test(r.selectorText)) continue;
        // "font" with a variable in it doesn't tell its size any other way.
        const name = r.style.fontSize ? 'font-size' : 'font', was = r.style.getPropertyValue(name);
        if (was) r.style.setProperty(name, was.replace(/[\\d.]+(?=px|vw|vh)/g, n => 2 * n), r.style.getPropertyPriority(name)); } };
    for (const sheet of document.styleSheets) twice(sheet.cssRules);
    document.head.appendChild(document.createElement('style')).textContent = '.own { font-size:100px }'; }"""
# What is wrong with the top row: its rows, texts that are cut or touch the next button, and a Panic that spreads.
RAIL = """() => { const box = e => e.getBoundingClientRect(), bad = [], all = Array.from(document.querySelectorAll('.rail button')).filter(b => b.offsetParent);
    const rows = new Set(all.map(b => Math.round(box(b).top))).size, sideways = innerHeight <= 480 && innerWidth >= 560;
    if (rows > (sideways || innerWidth > 780 ? 1 : 2)) bad.push(rows + ' rows');
    for (const b of all) {
        const outer = box(b), texts = document.createTreeWalker(b, NodeFilter.SHOW_TEXT);
        const air = b.classList.contains('value') ? 0 : 2;  // Between − and + there is room enough.
        if (outer.left < 0 || outer.right > innerWidth + 1) bad.push(b.id + ' is off the screen');
        if (b.scrollHeight > b.clientHeight + 4) bad.push(b.id + ' is too low');
        while (texts.nextNode()) {
            const range = document.createRange(); range.selectNodeContents(texts.currentNode);
            const r = range.getBoundingClientRect();
            if (r.width && (r.left < outer.left + air || r.right > outer.right - air))
                bad.push((b.id || b.className) + ' cuts "' + texts.currentNode.data + '"');
        }
    }
    const panic = box($('panicBtn')), tempo = box($('tempoBtn'));
    if (panic.top !== tempo.top || panic.width < 44 || panic.width > 120) bad.push('Panic is ' + Math.round(panic.width) + ' wide at ' + panic.top);
    return bad; }"""


def top_row(page):
    """Panic is one small button in the top row at every size, also with a phone's larger text."""
    for large in ("", "-large"):
        if large:
            page.set_viewport_size({"width": 320, "height": 568})
            drawn(page)
            page.evaluate(ENLARGE)  # A phone does not tell the page about it, with a resize event for example.
            drawn(page)
            assert not page.evaluate(RAIL), f"The top row did not follow the size of the text: {page.evaluate(RAIL)}"
        for width, height in ((320, 568), (360, 740), (390, 844), (640, 320), (667, 375), (844, 390), (768, 1024), (1280, 800)):
            page.set_viewport_size({"width": width, "height": height})
            for unit, key, asking in (("BPM", 0, None), ("Offline", -11, None), ("BPM", 3, "key")):
                page.evaluate("""([unit, key, asking]) => { app.state.connected = unit === 'BPM'; app.state.demo = false;
                    app.state.transpose = key; app.asking = asking; renderRail(); }""", [unit, key, asking])
                drawn(page)
                name = f"{width}x{height}{large}-{unit}-{asking or key}"
                if SHOTS:
                    page.screenshot(path=SHOTS / f"top-{name}.png", clip={"x": 0, "y": 0, "width": width, "height": 160})
                bad = page.evaluate(RAIL)
                assert not bad, f"{name}: {bad}"
                rail = page.evaluate("document.querySelector('.rail').offsetHeight")
                assert large or rail <= (48 if width > 780 or height <= 480 else 89), f"{name}: the top row is {rail} px high."
    page.set_viewport_size({"width": 390, "height": 844})
    page.reload()
    page.wait_for_selector(".pad")


def every_size(page, state, large=False):
    """Every tab fits, keeps Panic in reach and names its controls."""
    if large:
        page.evaluate(ENLARGE)
    for tab in ("#tabPerform", "#tabMix", "#tabSong"):
        page.set_viewport_size({"width": 390, "height": 844})
        page.click(tab)
        tree = page.locator("body").aria_snapshot()
        assert not NAMELESS.search(tree), f"{state} {tab}: a control without a name in\n{tree}"
        if SHOTS:
            (SHOTS / f"{state}-{tab[4:].lower()}.aria.txt").write_text(tree, encoding="utf-8")
        for width, height in ((320, 568), (390, 844), (568, 320), (667, 375), (844, 390), (768, 1024), (1280, 800)):
            name = f"{state}-{tab[4:].lower()}-{width}x{height}" + ("-large" if large else "")
            page.set_viewport_size({"width": width, "height": height})
            drawn(page)
            if SHOTS:
                page.screenshot(path=SHOTS / f"{name}.png")
            wide = page.evaluate(OVERFLOW)
            assert not wide, f"{name}: content is wider than the screen in {wide}"
            assert "Panic" in page.evaluate(TOUCHABLE), f"{name}: Panic is out of reach."
            over = page.evaluate("""Array.from(document.querySelectorAll('.ch-strip')).flatMap(c => {
                const r = Array.from(c.querySelectorAll('.ch-name, .ch-bus, .ch-db, .ch-btn')).filter(e => e.offsetParent)
                    .map(e => e.getBoundingClientRect());
                return r.filter((a, i) => r.some((b, k) => k > i && a.left < b.right - 1 && b.left < a.right - 1 &&
                    a.top < b.bottom - 3 && b.top < a.bottom - 3)).map(() => c.title); })""")
            assert not over or height < 480, f"{name}: rows overlap in {over}"
    page.set_viewport_size({"width": 390, "height": 844})
    page.reload()
    page.wait_for_selector(".pad")


def said(page):
    """What the line of the video says and offers, as far as it can be seen."""
    return page.evaluate("""$('coverLine').hidden ? [] : Array.from($('coverLine').children).filter(e => e.offsetWidth && e.textContent).map(e => e.textContent)""")


def status(page):
    """One line names the one thing to fix, and the video of a kept take is followed to the end."""
    page.click("#tabSong")
    assert page.locator("#planLine").is_hidden(), page.inner_text("#takeHelp")
    panic(page)
    page.wait_for_function("$('takeHelp').textContent.startsWith('No sound is on') && !$('planLine').hidden")
    page.click("#tabPerform")
    assert page.locator("#planLine").is_hidden()
    page.locator(".pad").nth(0).click()
    page.wait_for_selector('.pad[aria-pressed=true]')
    page.evaluate("app.state.storage_error = 'Your saved rig is damaged.'; updateTake()")
    assert page.inner_text("#planLine") == "Your saved rig is damaged."
    page.evaluate("app.state.storage_error = ''")
    # An update that waits for a restart of Live is no hurry. It stands there once nothing else does.
    again = "Close Ableton Live and open it again to finish the update."
    page.click("#tabSong")
    page.evaluate("text => { app.state.live = {update: text}; updateTake(); }", again)
    assert page.inner_text("#planLine") == again
    page.evaluate("app.state.live = null; updateTake()")
    page.click("#tabPerform")
    camera = """c => { app.state.camera = Object.assign({ready:true, text:'', film:'', cover:null}, c); updateTake(); }"""
    cover = dict(key="k9", state="making", preview=0, text="Making the video, 10 %", sound_ms=0, style="studied", mix=0,
                 again=False)
    line = page.locator("#coverLine")
    page.click("#tabSong")
    page.evaluate(camera, {"state": "sending", "film": "Saving the video, 40 %"})
    assert said(page) == ["Saving the video", "40 %"], said(page)
    page.evaluate(camera, {"state": "done", "cover": cover})
    assert said(page) == ["Making the video"], said(page)
    assert page.text_content("#filmSay") == "Making the video."  # Without the percent.
    page.evaluate(camera, {"state": "done", "cover": dict(cover, state="failed", again=True, text="It did not work.")})
    assert said(page) == ["It did not work.", "Try again", "Close"] == [*said(page)[:1], *reversed(said(page)[:0:-1])], said(page)
    with page.expect_request(lambda r: r.url.endswith("/api/perform") and r.post_data_json["type"] == "coverSound"):
        line.get_by_role("button", name="Try again").click()
    # A film that never came, and one whose sound is missing. Nothing more comes, so Close takes the line away, also after a reload.
    lost = {"state": "gone", "take": 7, "film": "No video of this take. The camera phone was closed."}
    for tab in ("#tabPerform", "#tabMix", "#tabSong"):
        page.click(tab)
        page.evaluate(camera, lost)
        assert said(page) == [lost["film"], "Close"], said(page)
    long = "Video saved, but without the sound of Live. Live did not answer, so close and reopen Ableton Live once before the next take."
    page.evaluate(camera, dict(lost, state="done", film=long))
    page.set_viewport_size({"width": 320, "height": 568})
    drawn(page)
    assert page.evaluate("$('lineText').scrollHeight <= $('lineText').clientHeight + 1"), "Why the video has no sound can't be read to its end."
    page.set_viewport_size({"width": 390, "height": 844})
    line.get_by_role("button", name="Close").click()
    assert line.is_hidden() and page.evaluate("JSON.parse(localStorage.getItem('stagerig_take')).left") == 7
    page.evaluate(camera, dict(lost, take=8))
    assert line.is_visible()  # The next one is told again.
    page.evaluate("app.state.camera = null; updateTake()")
    assert line.is_hidden()
    page.click("#tabPerform")


def names_and_sizes(page):
    top_row(page)
    every_size(page, "idle")
    every_size(page, "text200", large=True)


def idle(page):
    page.wait_for_function("app.state.take === 'idle' && $('takeBar').hidden && !app.takeBusy")


def tap(page, selector):
    """A player's tap: what just changed its meaning ignores taps for a moment."""
    page.wait_for_function("!app.takeBusy && !justTurned() && Date.now() - app.takeSince >= 400 && !(Date.now() - app.listenSince < 400)")
    page.click(selector)


def song_tab(page):
    """The list of the Songs tab with the recording options open."""
    page.click("#tabSong")
    if page.locator("#songBack").is_visible():
        page.click("#songBack")
    if page.locator("#recPanel").is_hidden():
        page.click("#options")


def menu(page, name):
    """One line of the small menu. Its rows take no taps for the first moment."""
    page.click("#songMenu")
    page.wait_for_timeout(450)
    page.locator("#lists .row", has_text=name).first.click()


def sections(page):
    page.click("#tabSong")
    page.wait_for_selector(".row")
    menu(page, "Sections of this Live set")


def takes(page):
    """Record, Cancel, Stop, Redo, Listen and Keep, and a take that ends by itself."""
    song_tab(page)
    page.select_option("#from", "playhead")
    page.select_option("#bars", "1")
    page.reload()
    page.wait_for_selector(".pad")
    song_tab(page)
    assert [page.input_value("#from"), page.input_value("#bars")] == ["playhead", "1"], "Settings were forgotten."
    page.select_option("#from", "start")
    help_text = page.locator("#takeHelp").inner_text()
    assert "bars 1 to 32. Stops by itself." in help_text.replace("Bars", "bars"), help_text
    for width, height in ((740, 300), (844, 390), (320, 568)):
        check(page, f"record-{width}x{height}", width, height)
        for select in ("#from", "#bars"):
            box = page.locator(select).bounding_box()
            assert box["height"] >= 40 and box["y"] + box["height"] <= height, f"{select} is cut off at {height}"
    page.set_viewport_size({"width": 390, "height": 844})

    sent = []
    page.on("request", lambda r: sent.append(r.post_data_json) if r.url.endswith("/api/perform") else None)
    page.wait_for_function("Date.now() - app.takeSince >= 400")
    step = page.evaluate("app.state.take_step")
    page.evaluate("$('record').click(); $('record').click()")
    title(page, "Counting in")
    assert page.inner_text("#takeStop") == "Stop"
    reachable(page, "count-in")
    assert page.locator("#takeCount").inner_text() in ("1", "2", "3", "4")
    assert [s["type"] for s in sent] == ["recordTake"], f"A second tap sent {sent}"
    assert sent[0]["step"] == step, "The tap did not say which picture it was made on."
    page.wait_for_function("$('takeCount').textContent === '2'")  # The phone counts by itself.
    tap(page, "#takeStop")
    idle(page)

    page.select_option("#bars", "0")
    tap(page, "#record")
    title(page, "Recording")
    assert page.locator("#takeLine").inner_text() == "Bar 1 of 32"
    bar_everywhere(page, "recording")
    reachable(page, "recording")
    tap(page, "#takeStop")
    title(page, "Your take")
    taps = len(sent)
    page.evaluate("$('takeRedo').click()")  # The second tap of a double tap on Stop.
    assert len(sent) == taps, f"A double tap went on to Redo: {sent[taps:]}"
    # While the take plays back, Stop stands where Listen will be.
    assert page.inner_text("#takeListen") == "Stop" and page.locator("#takeStop").is_hidden()
    reachable(page, "playback")
    keep = page.locator("#takeKeep").bounding_box()
    tap(page, "#takeRedo")
    title(page, "Recording")
    tap(page, "#takeStop")
    title(page, "Keep this take?", 20000)
    assert page.locator("#takeKeep").bounding_box() == keep, "Keep moved when the playback ended."
    bar_everywhere(page, "review")
    tap(page, "#takeListen")
    title(page, "Your take")
    tap(page, "#takeKeep")
    idle(page)

    # The last section is short, so the take reaches the end of the song soon and stops by itself.
    page.evaluate("perform({type: 'jumpLocator', index: 4})")
    page.wait_for_function("app.state.song_time === 112")
    page.select_option("#from", "playhead")
    tap(page, "#record")
    title(page, "Recording")
    title(page, "Your take", 20000)
    title(page, "Keep this take?", 20000)
    tap(page, "#takeKeep")
    idle(page)
    page.wait_for_function("Math.abs(app.state.song_time - 128) < 1")  # The next part records from the end.
    page.select_option("#from", "start")
    take_list(page)


def take_list(page):
    """The kept takes: play, rename, delete and undo, by touch and by keyboard, on every size."""
    rows = page.locator("#takesList li")
    names = "Array.from(document.querySelectorAll('#takesList b')).map(b => b.textContent)"
    assert page.locator("#takesOpen").inner_text() == "Takes (3)"
    page.click("#takesOpen")
    rows.first.wait_for()
    assert page.evaluate(names) == ["Take 3", "Take 2", "Take 1"], page.evaluate(names)
    # The Redo is heard instead of the first take. The third is of another place.
    assert ["In the song" in rows.nth(i).inner_text() for i in range(3)] == [True, True, False]

    page.locator("#takesList [data-do=more]").nth(2).click()
    for name, width, height in (("small", 320, 568), ("land", 740, 300), ("tablet", 820, 1180), ("wide", 1280, 800), ("phone", 390, 844)):
        check(page, f"takes-{name}", width, height)
        small = page.evaluate("""Array.from(document.querySelectorAll('#dialog button, #dialog input')).filter(b => {
            const r = b.getBoundingClientRect(); return r.height < 44 || r.width < 44 || r.right > innerWidth; }).map(b => b.textContent)""")
        assert not small, f"{small} are too small or cut off at {width}x{height}"
    page.evaluate("$('dialog').style.zoom = 1.6")  # Large text.
    check(page, "takes-large", 390, 844)
    page.evaluate("$('dialog').style.zoom = ''")

    # A name that is being typed survives a change from another phone.
    page.fill("#takeName", "Slow <one>")
    page.evaluate("perform({type: 'renameTake', id: app.state.takes[0].id, name: 'Outro'})")
    page.wait_for_function(f"({names})[0] === 'Outro'")
    assert page.input_value("#takeName") == "Slow <one>"
    page.press("#takeName", "Enter")
    page.wait_for_function(f"({names})[2] === 'Slow <one>'")
    assert page.locator("#takeName").count() == 0

    page.locator("#takesList [data-do=more]").nth(2).focus()
    page.keyboard.press("Enter")
    page.locator("[data-do=delete]").focus()
    page.keyboard.press("Enter")
    page.get_by_text("Deleted", exact=True).wait_for()
    assert page.evaluate("document.activeElement.dataset.do") == "undo", "The keyboard lost its place."
    assert page.locator("#takesOpen").text_content() == "Takes (2)"
    check(page, "takes-deleted")
    page.wait_for_function("!Takes.busy")
    page.keyboard.press("Enter")
    page.wait_for_function("$('takesOpen').textContent === 'Takes (3)'")

    page.wait_for_function("!Takes.busy")
    page.locator("#takesList [data-do=play]").nth(2).click()
    title(page, "Your take")
    assert page.locator("#backdrop.open").count() == 0
    tap(page, "#takeKeep")
    idle(page)
    page.click("#takesOpen")
    rows.first.wait_for()
    assert ["In the song" in rows.nth(i).inner_text() for i in range(3)] == [True, False, True], "The old take is not heard."
    page.keyboard.press("Escape")
    page.wait_for_function("document.activeElement.id === 'takesOpen'")


def sliders(page):
    """Levels move in place, two fingers move two faders, and a held fader does not jump."""
    page.click("#tabMix")
    fader = "document.querySelectorAll('.v-fader')"
    page.evaluate(f"window.node = {fader}[2]")
    server.rig.perform({"type": "setParam", "track": 2, "param": "volume", "value": 0.3})  # Another phone.
    page.wait_for_function(f"{fader}[2].getAttribute('aria-valuenow') === '0.300'")
    assert page.evaluate(f"node === {fader}[2]"), "A level change redrew the page."

    cdp = page.context.new_cdp_session(page)
    boxes = [page.locator(".v-fader").nth(i).bounding_box() for i in (0, 1)]

    def touch(kind, values):
        points = [{"id": i, "x": b["x"] + b["width"] / 2, "y": b["y"] + 12 + (1 - v) * (b["height"] - 24)}
                  for i, (b, v) in enumerate(zip(boxes, values))]
        cdp.send("Input.dispatchTouchEvent", {"type": kind, "touchPoints": points})

    held, sent = [], []
    def hold(route):
        sent.append(route.request.post_data_json)
        if held is None:
            route.continue_()
        else:
            held.append(route)

    page.route("**/api/perform", hold)
    start = page.evaluate("[app.state.tracks[0].volume, app.state.tracks[1].volume]")
    touch("touchStart", start)
    for step in (0.05, 0.1, 0.2):
        touch("touchMove", [v - step for v in start])
        page.wait_for_timeout(100)
    assert page.evaluate("app.dragging") == 2, "Two fingers did not hold two faders."
    assert len(sent) == 2, f"A slider sent a move before its last one was answered: {sent}"
    before = page.evaluate(f"{fader}[0].getAttribute('aria-valuenow')")
    page.evaluate("app.state.tracks[0].volume = 0.1; updateLevels()")
    page.wait_for_timeout(100)
    assert page.evaluate(f"{fader}[0].getAttribute('aria-valuenow')") == before, "A fader jumped under a finger."
    waiting, held = held, None
    for route in waiting:
        route.continue_()
    for i in (0, 1):  # The newest position follows the answer.
        page.wait_for_function(f"Math.abs(app.state.tracks[{i}].volume - {start[i] - 0.2}) < 0.02")
    page.unroute("**/api/perform")
    cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
    page.wait_for_function("app.dragging === 0")


def steps(page):
    """The key stands in the top row of every tab, each octave above its sounds. Quick taps add up, a change of sound keeps them,
    and a reset needs two taps."""
    page.evaluate("$('keyUp').click(); $('keyUp').click()")
    page.wait_for_function("app.state.transpose === 2")
    octave = page.get_by_role("group", name="Octave for").nth(1)
    octave.get_by_label("Octave up").click()
    page.wait_for_function("app.state.buses[1].octave === 1 && app.state.buses[0].octave === 0")
    page.locator(".pad").nth(5).click()
    page.wait_for_selector('.pad[data-index="5"][aria-pressed=true]')
    assert page.evaluate("[app.state.transpose, app.state.buses[1].octave]") == [2, 1]
    check(page, "shifted")
    values = page.locator(".bus-bar .value").all_inner_texts()
    assert [v.split()[0] for v in values] == ["0", "+1"], f"A moved octave doesn't show on Stage: {values}"
    for tab in ("#tabMix", "#tabSong", "#tabPerform"):  # Nobody leaves a page to see or change the key.
        page.click(tab)
        assert page.inner_text("#keyValue").split() == ["+2", "Key"], f"{tab}: a moved key doesn't show."
    page.click("#tabMix")
    page.click("#keyDown")
    page.wait_for_function("app.state.transpose === 1")
    page.click("#keyValue")
    page.wait_for_timeout(200)
    assert page.evaluate("app.state.transpose") == 1, "One tap reset the key."
    assert "Reset?" in page.locator("#keyValue").inner_text()
    page.click("#keyValue")
    page.wait_for_function("app.state.transpose === 0")
    page.click("#keyValue")
    assert page.inner_text("#keyValue").split() == ["0", "Key"], "The key asks although there is nothing to reset."
    assert page.evaluate("app.tab") == "mix", "The key led away from the Mixer."
    page.click("#tabPerform")


def mixer(page):
    """The sends and knobs of a channel open in that channel, and close at the same button."""
    page.click("#tabMix")
    assert not page.locator(".ch-list").count(), "A channel opened by itself."
    check(page, "mix")
    # The demo has only instrument pads. Include tracks with fewer controls and compare their scales.
    assert page.evaluate("""() => {
        const saved = app.state.mix_tracks;
        const channel = (index,role) => ({index,role,name:role,volume:.6,color:'#bbb'});
        try {
            app.state.mix_tracks = [channel(40,'backing'), app.state.tracks[0], channel(41,'audio'),
                channel(42,'group'), channel(-2,'return'), channel(-1,'main')];
            render();
            const scales = Array.from(document.querySelectorAll('.v-track'), f => {
                const r = f.getBoundingClientRect(); return [r.top, r.bottom].join('/');
            });
            const lock = document.querySelector('.main-lock'), main = document.querySelector('[data-role=main] .v-fader');
            if (!main.inert || document.querySelector('[data-role=backing] .ch-actions')) return false;
            if (document.querySelector('[data-role=backing] .ch-open')) return false;  // A button for nothing.
            lock.click();
            if (main.inert) return false;
            lock.click();
            return main.inert && scales.length === 6 && new Set(scales).size === 1;
        } finally {
            app.state.mix_tracks = saved;
            render();
        }
    }"""), "Mixed faders have different scales or Main is unprotected."
    strip = page.locator(".ch-strip").nth(1)
    says = strip.locator("button").all_inner_texts()
    assert says == ["Grand Piano\nOn / Upper", "Solo", "Mute", "Pan and FX"], says
    for state in ("", "-open"):
        if state:
            page.set_viewport_size({"width": 390, "height": 844})  # On the smallest screen the click would scroll to the button.
            fader = strip.locator(".v-fader").bounding_box()
            strip.locator(".ch-open").click()
            page.wait_for_function("document.querySelectorAll('.ch-list .h-bar').length > 2")  # Its knobs come from Live.
            assert page.locator(".ch-list").count() == 1, "More than one channel opened."
            now = strip.locator(".v-fader").bounding_box()
            assert (now["y"], now["height"]) == (fader["y"], fader["height"]), "The fader moved up or down."
            assert page.evaluate("document.activeElement.textContent") == "Close" and strip.locator(".ch-open").inner_text() == "Close"
        for width, height in ((844, 390), (844, 300), (640, 320), (568, 320)):
            check(page, f"mix-{width}-{height}{state}", width, height)
            cut = page.evaluate("""() => { const c = document.querySelector('.channels'), b = c.getBoundingClientRect();
                return c.scrollHeight > c.clientHeight + 1 ||
                    Array.from(c.querySelectorAll('.ch-open')).some(p => p.getBoundingClientRect().bottom > b.bottom + 1); }""")
            assert not cut, f"A Mixer strip is taller than a {width}x{height} screen."
            assert page.locator(".v-fader").first.bounding_box()["height"] >= 90, "The fader is too short to use."
        for width, height in ((320, 454),):
            check(page, f"mix-{width}-{height}{state}", width, height)
            hidden = page.evaluate("""Array.from(document.querySelectorAll('.ch-strip .ch-name, .ch-strip .ch-bus'))
                .filter(e => !e.clientHeight || e.clientHeight < e.scrollHeight - 1).length""")
            assert not hidden, f"{hidden} Mixer names are cut off at {width}x{height}."
            assert page.evaluate("""() => { const c = document.querySelector('.channels'); c.scrollTop = c.scrollHeight;
                const end = c.getBoundingClientRect().bottom, ok = end <= innerHeight + 1 &&
                    Array.from(c.querySelectorAll('.ch-open')).every(p => p.getBoundingClientRect().bottom <= end + 1);
                c.scrollTop = 0; return ok; }"""), f"A channel's button is out of reach at {width}x{height}."
    # Every send and knob of the open channel can be reached, and it stays open on the way to another tab and back.
    last = strip.locator(".ch-del")
    for width, height in ((568, 320), (390, 844)):
        page.set_viewport_size({"width": width, "height": height})
        last.scroll_into_view_if_needed()
        assert page.evaluate(AWAY, [".ch-del"]) == [], f"{width}x{height}: the end of the channel is out of reach."
    page.click("#tabPerform")
    page.click("#tabMix")
    assert strip.locator(".ch-list").count() == 1, "The open channel closed by itself."
    strip.locator(".ch-open").click()
    assert not page.locator(".ch-list").count() and strip.locator(".ch-open").inner_text() == "Pan and FX"


# Targets a finger can miss, and words that are cut off.
# The same rows as tests/test_chords.py writes from chords.py: tonic, mode, root, bass, quality and the three spellings.
NAMES = """rows => rows.flatMap(r => ['Pro', 'Clean', 'Nashville'].map((style, i) => {
    const got = Song.name(r[2], r[3], r[4], r[0], r[1], style);
    return got === r[5 + i] ? '' : r.slice(0, 5).join(' ') + ' ' + style + ': ' + got + ', not ' + r[5 + i];
})).filter(Boolean)"""
# Clock events on a clock that the test moves. A beat is 500 ms.
CLOCK = """() => { const real = performance.now; let t = 10000; performance.now = () => t;
    const sample = (beat, sent, playing) => Clock.sample({song_time: beat, tempo: 120, is_playing: playing, sent: sent, age: 0});
    const out = [];
    Clock.reset();
    sample(8, 1000, true); t += 500; out.push(Clock.read());
    sample(8.8, 1500, true); out.push(Clock.read());  // A little old: never a step back.
    t += 5000; out.push(Clock.read());  // Silence: the position stops.
    sample(3, 7000, false); out.push(Clock.read());
    performance.now = real; Clock.reset();
    return out; }"""


def look(page, name):
    for width, height in ((390, 844), (320, 568), (844, 390), (1050, 640)):
        check(page, f"{name}-{width}x{height}", width, height)
    page.set_viewport_size({"width": 390, "height": 844})
    page.evaluate("applyTheme('light')")
    check(page, f"{name}-light")
    page.evaluate("applyTheme('dark')")


def panels(page):
    """The song settings beside the chart: every button that shows can be tapped, on a phone, a tablet and a PC."""
    covered = """() => { const box = document.getElementById('panel').getBoundingClientRect();
        return Array.from(document.querySelectorAll('#tools button, #panel button')).filter(b => {
            const r = b.getBoundingClientRect(), x = r.left + r.width / 2, y = r.top + r.height / 2;
            return r.width && (b.closest('.tools') || y < box.bottom) && !b.contains(document.elementFromPoint(x, y));
        }).map(b => b.textContent); }"""
    for tool in ("#tSound",):
        page.click(tool)
        page.wait_for_selector("#panel button")
        for name, width, height in (("phone", 390, 844), ("small", 320, 568), ("land", 844, 390), ("tablet", 768, 1024), ("desk", 1050, 640)):
            check(page, f"panel-{tool[2:].lower()}-{name}", width, height)
            assert not page.evaluate(covered), f"{tool} {name}: {page.evaluate(covered)} are covered"
        page.set_viewport_size({"width": 390, "height": 844})
        page.click(tool)


SIGNS = "♯♭°ø"


def signs(page, where):
    """The signs that names on the page have. Each one is drawn by a font of the app, not by one of the phone."""
    found = page.evaluate("""([where, signs]) => { const own = e => Array.from(e.childNodes).filter(n => n.nodeType === 3).map(n => n.data).join('');
        document.querySelectorAll('[data-sign]').forEach(e => e.removeAttribute('data-sign'));
        const all = Array.from(document.querySelectorAll(where)).filter(e => e.offsetParent && Array.from(own(e)).some(c => signs.includes(c)));
        all.forEach(e => { e.dataset.sign = ''; }); return Array.from(new Set(all.map(own).join(''))).filter(c => signs.includes(c)); }""", [where, SIGNS])
    page.evaluate("document.fonts.ready")
    tools = page.context.new_cdp_session(page)
    tools.send("DOM.enable")
    tools.send("CSS.enable")
    document = tools.send("DOM.getDocument", {"depth": 0})["root"]["nodeId"]
    for node in tools.send("DOM.querySelectorAll", {"nodeId": document, "selector": "[data-sign]"})["nodeIds"]:
        fonts = tools.send("CSS.getPlatformFontsForNode", {"nodeId": node})["fonts"]
        assert fonts and all(f["isCustomFont"] for f in fonts), f"A font of the phone draws a name in {where}: {fonts}"
    tools.detach()
    return set(found)


def names(page):
    """What a chart shows for chords: a dash where there is none, never a question mark, and real signs."""
    shown = page.locator("#map .in, #nowChord, #nextChord").all_inner_texts()
    assert not [t for t in shown if "?" in t], f"A question mark stands for a chord: {shown}"
    assert "—" in shown, "No bar of the demo shows how a break looks."
    plain = [t for t in shown if re.search(r"#|[A-G]b|dim|m7b5", t)]
    assert not plain, f"Letters stand for signs: {plain}"
    # A screen reader calls the signs "o with a stroke" and "degrees" and skips a dash, so it gets words.
    for said in ("3 A♯ half dim 7/G♯", "10 No chord"):
        assert page.get_by_role("button", name=said, exact=True).count() == 1, page.locator("#map").aria_snapshot()[:600]
    assert page.locator("#nextBox").get_by_role("img", name="A♯ half dim 7/G♯", exact=True).count() == 1
    seen = signs(page, "#songChart *")
    page.click("#tSound")
    page.click("#panel [data-act=editing]")
    page.click("#bar2")
    page.click("#panel [data-act=quality][data-value=dim7]")
    assert page.inner_text("#panel .pick-head b") == "C♯°7/B"
    seen |= signs(page, "#panel *")
    assert seen == set(SIGNS), f"Only {seen} were on the page."
    page.click("#panel [data-act=cancelEdit]")
    page.click("#tEdit")


def rail(page, bar):
    """The point of the timeline that stands for a bar of the chart, counted from its first bar."""
    beats = page.locator(".map .bar").evaluate_all("cells => cells.map(c => Number(c.dataset.beat))")
    end = 2 * beats[-1] - beats[-2]
    box = page.locator("#railWave").bounding_box()
    return {"x": box["x"] + box["width"] * (beats[bar] + 2 - beats[0]) / (end - beats[0]), "y": box["y"] + box["height"] / 2}


def chosen(page):
    return page.locator(".bar.chosen").evaluate_all("cells => cells.map(c => Number(c.id.slice(3)))")


def timeline(page):
    """One way to choose a part: the timeline, by tap, drag and keyboard."""
    assert not page.locator("#tPart, .pick-part").count(), "A second way to choose bars came back."
    bars = page.locator(".map .bar").count()
    first, last = page.locator(".edge.from"), page.locator(".edge.to")
    assert [e.get_attribute("role") for e in (first, last)] == ["slider", "slider"]
    for edge in (first, last):
        box = edge.bounding_box()
        assert box["width"] >= 44 and box["height"] >= 44, box
    # Keyboard: arrows move one bar, Page keys four, Home and End go as far as they may.
    first.press("Home")
    last.press("End")
    assert not chosen(page), "Home and End don't bring the whole song back."
    low = int(first.get_attribute("aria-valuenow"))
    first.press("ArrowRight")
    assert chosen(page) == list(range(1, bars))
    assert first.get_attribute("aria-valuetext") == f"bar {low + 1}, {bars - 1} bars chosen"
    assert page.evaluate("document.activeElement.className").startswith("edge from"), "The focus left the handle."
    first.press("PageUp")
    assert chosen(page)[0] == 5
    last.press("Home")
    assert chosen(page) == [5] and page.inner_text("#rangeText").startswith(f"Bar {low + 5}")
    last.press("End")
    assert chosen(page)[-1] == bars - 1
    first.press("Home")
    assert not chosen(page) and page.inner_text("#rangeText").startswith("Whole song")
    # A tap moves the nearer edge, a drag draws a new range, and the bar buttons are exact.
    page.mouse.click(**rail(page, bars - 3))
    assert chosen(page) == list(range(0, bars - 2))
    page.mouse.move(**rail(page, 2))
    page.mouse.down()
    page.mouse.move(**rail(page, 6), steps=4)
    page.mouse.up()
    assert chosen(page) == [2, 3, 4, 5, 6]
    page.wait_for_timeout(420)  # A part that just opened ignores a double tap here.
    for step, wanted in (("-1", [2, 3, 4, 5]), ("-1", [2, 3, 4])):
        page.click(f'[data-act=nudge][data-step="{step}"]')
        assert chosen(page) == wanted, chosen(page)
    assert page.evaluate("document.activeElement.dataset.step") == "-1", "The focus left the bar button."
    page.click('[data-act=nudge][data-step="-1"]')
    assert chosen(page) == [2, 3]
    # A part that opens shows its name above its first bar.
    part = page.locator("#sectionStrip [data-act=section]", has_text="Chorus 1")
    part.click()
    name = page.locator("#map").get_by_role("heading", name="Chorus 1").bounding_box()
    box = page.locator("#map").bounding_box()
    assert box["y"] - 1 <= name["y"] <= box["y"] + 8, f"Its name is {name['y'] - box['y']:.0f} px below the top of the bars."
    page.click('[data-act="whole"]')
    assert not chosen(page) and not page.locator("[data-act=nudge]").count() and not page.locator("#railWave").is_visible()


def cancelled(page):
    """Record on a running loop waits for Live to stop. A tap in that time takes the recording back."""
    sent = []

    def note(request):
        if request.url.endswith("/api/perform"):
            sent.append(request.post_data_json["type"])

    page.on("request", note)
    for second in ("#play", "#tabMix"):  # Stop, and another tab.
        page.click("#repeat")
        page.wait_for_function("Clock.playing() && !app.takeBusy && !$('record').disabled")
        # The PC has the stop, and Live has not stopped yet.
        page.route("**/api/perform", lambda route: route.fulfill(json={"ok": True}), times=1)
        with page.expect_response("**/api/perform"):
            tap(page, "#record")
        page.wait_for_function("!app.takeBusy")
        page.click(second)
        server.rig.perform({"type": "stop"})  # Now it does.
        server.rig._schedule_broadcast()
        page.wait_for_function("!app.takeBusy && !app.state.is_playing")
        page.wait_for_timeout(300)  # Longer than the page waits between two looks.
        assert "recordTake" not in sent and page.evaluate("app.state.take") == "idle", f"{second} did not cancel: {sent}"
        page.click("#tabSong")
        if page.locator("#songChart").is_hidden():
            page.locator('.pick', has_text="Harbour Lights").click()
        page.wait_for_selector(".map .bar")
    page.remove_listener("request", note)


def parts_stay(page):
    """A part stays under the finger that taps it, also one that the edge of the screen cuts off: a double tap chooses that part."""
    for width, height in ((320, 568), (390, 844)):
        page.set_viewport_size({"width": width, "height": height})
        drawn(page)
        name, x, y = page.evaluate("""() => {
            const strip = $('sectionStrip'), end = strip.getBoundingClientRect().right;
            strip.scrollLeft = 0;
            const cut = Array.from(strip.querySelectorAll('[data-act=section]')).find(b => b.getBoundingClientRect().right > end);
            const box = cut.getBoundingClientRect();
            strip.scrollLeft = box.left + box.width / 2 - end;  // The edge goes through its middle.
            return [cut.textContent, end - 8, box.top + box.height / 2]; }""")
        page.mouse.dblclick(x, y)
        now = page.locator("[data-act=section][aria-pressed=true]").all_text_contents()
        assert now == [name], f"{width}x{height}: a double tap on {name} chose {now}."
        page.click("[data-act=whole]")
    page.set_viewport_size({"width": 390, "height": 844})


def exact(page):
    """The player picks a part, rehearses it in a loop and records it from there."""
    assert not page.locator("#railWave").is_visible(), "The timeline opens by itself."
    parts_stay(page)
    second = page.locator('#sectionStrip [data-act="section"]').nth(1)
    before, loop = second.bounding_box(), page.locator("#repeat").bounding_box()
    second.click()
    part = page.evaluate("Song.part()")
    assert part and part["end"] > part["start"]
    assert page.inner_text("#playText") == "Play once"
    # What was tapped stays under the finger, and its bars open right below it.
    assert (second.bounding_box(), page.locator("#repeat").bounding_box()) == (before, loop), "The parts moved away from the finger."
    assert page.locator(".range-actions").bounding_box()["y"] < before["y"] + before["height"] + 4 and page.locator("#railWave").is_visible()
    timeline(page)
    second.click()
    page.wait_for_timeout(420)  # The bar buttons take no double tap from the part.
    page.mouse.move(**rail(page, 18))  # Outside the handle at the end of the part, which is three bars wide on each side.
    page.mouse.down()
    page.mouse.move(**rail(page, 20), steps=3)
    page.mouse.up()
    page.click('[data-act=nudge][data-step="-1"]')
    assert chosen(page) == [18, 19], chosen(page)
    part = page.evaluate("Song.part()")
    numbers = page.locator(".bar.chosen small").all_inner_texts()
    assert page.inner_text("#recordWhat") == f"bars {numbers[0]} to {numbers[-1]}", page.inner_text("#recordWhat")
    for width, height in ((320, 568), (390, 844), (844, 340), (568, 320)):
        page.set_viewport_size({"width": width, "height": height})
        drawn(page)
        assert not page.evaluate(OVERFLOW)
        assert page.evaluate("""() => { const r = $('railWave').getBoundingClientRect(), at =
            document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2); return !!at && !!at.closest('#railWave'); }"""), "The timeline is covered."
        away = page.evaluate(AWAY, ["#repeat", "[data-act=whole]", "[data-act=nudge]", "#play", "#record"])
        assert not away, f"{width}x{height}: {away} are out of reach while a part is chosen."
        assert page.evaluate("""() => { const c = $('nowChord').getBoundingClientRect(), at = document.elementFromPoint(c.left + 4, c.bottom - 8);
            return Boolean(at && at.closest('.hero')); }"""), f"{width}x{height}: the chord is cut."
    page.set_viewport_size({"width": 390, "height": 844})
    page.click("#options")
    assert f"bars {numbers[0]} to {numbers[-1]}" in page.inner_text("#takeHelp"), page.inner_text("#takeHelp")
    page.select_option("#bars", "0")
    page.click("#options")
    cancelled(page)
    page.click("#repeat")
    page.wait_for_function("Clock.playing() && $('playText').textContent === 'Stop'")
    reachable(page, "rehearse")
    # Going back to the list and its menu while a part is chosen.
    page.click("#songBack")
    page.click("#songMenu")
    page.wait_for_timeout(450)
    page.click('[data-act="back"]')
    page.locator('.pick', has_text="Harbour Lights").click()
    page.wait_for_selector(".map .bar.chosen")
    assert not page.is_disabled("#record"), "A loop can't go straight to recording."
    tap(page, "#record")
    title(page, "Recording")
    title(page, "Your take", 30000)
    info = page.evaluate("app.state.take_info")
    assert (info["start"], info["end"]) == (part["start"], part["end"]), f"{part} became {info}"
    tap(page, "#takeListen")  # Stop, while it plays back.
    title(page, "Keep this take?")
    tap(page, "#takeKeep")
    idle(page)
    assert page.inner_text("#toast") == "Take kept. Find it in Record settings."
    page.click('[data-act="whole"]')
    page.wait_for_function("!document.querySelector('.bar.chosen') && $('recordWhat').hidden")


def camera(page):
    """The player's phone turns the camera on, sees its code, and turns it off again."""
    song_tab(page)
    page.click("#camera")
    page.wait_for_selector("#camOn", state="visible")
    look(page, "camera-off")
    page.click("#camOn")
    page.wait_for_selector("#camOff", state="visible")
    look(page, "camera-on")
    page.click("#camOff")
    page.wait_for_selector("#camOn", state="visible")
    page.evaluate("closeDialog()")
    page.click("#options")


def songs(browser, base):
    """The Songs tab: list, chart, what a player reads, the band's page and the news a phone must survive."""
    server.rig.perform({"type": "stop"})
    page = watch(browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True))
    page.set_default_timeout(5000)
    page.goto(base + "/")
    page.wait_for_selector(".pad")
    assert page.locator(".rail .tab").all_inner_texts() == ["Stage", "Mixer", "Songs"]
    rows = json.loads((Path(__file__).parent / "chord_names.json").read_text(encoding="utf-8"))
    wrong = page.evaluate(NAMES, rows)
    assert not wrong, f"{len(wrong)} chord names differ from chords.py, for example {wrong[:3]}"
    read = page.evaluate(CLOCK)
    assert read[0] == 9 and read[1] >= read[0] and read[2] < 11 and read[3] == 3, f"The clock read {read}"

    page.click("#tabSong")
    page.wait_for_selector(".pick")
    assert signs(page, "#lists *") == {"♭", "♯"}  # The keys of the songs.
    look(page, "songs")
    # What is typed stays when news arrives.
    page.fill("#songInput", "north")
    server.rig.songs.do({"do": "check"})
    server.rig._schedule_broadcast()
    page.wait_for_timeout(300)
    assert page.evaluate("[document.activeElement.id, $('songInput').value]") == ["songInput", "north"]
    page.fill("#songInput", "")

    typed(page)

    page.click('.pick[data-value="i_6"]')  # A long title and long chord names. Reading a chart changes nothing in Live.
    page.wait_for_selector(".map .bar")
    page.wait_for_function("$('songState').textContent === 'Tap Play to start it'")
    assert server.rig.songs.active["title"] != "Harbour Lights"
    assert page.inner_text("#playWhat").startswith("Harbour Lights")  # Play says what it starts.
    tap(page, "#play")
    page.wait_for_function("$('songState').textContent === 'Playing' && $('playText').textContent === 'Stop'")
    tap(page, "#play")
    page.wait_for_function("$('songState').textContent === 'Ready in Live'")
    look(page, "chart")
    cut = """Array.from(document.querySelectorAll('#nowChord, #nextChord, .map .bar .in'))
        .filter(e => e.scrollWidth > e.clientWidth + 1 && e.clientWidth).map(e => e.textContent)"""
    assert not page.evaluate(cut), f"Chord names are cut off: {page.evaluate(cut)}"
    names(page)
    panels(page)
    before = page.locator("#nowChord").bounding_box()
    band = browser.new_page(viewport={"width": 390, "height": 844})
    band.set_default_timeout(5000)
    band.goto(base + "/band")
    band.wait_for_selector("#bandChart .map .bar")
    assert band.locator(".map").get_attribute("class") == "map", "The band's chart measured itself while it was hidden."

    page.click("#tShift")
    page.wait_for_selector("#panel [data-act=instrument]")
    look(page, "my-view")
    page.click("#tShift")

    # The keyboards' transpose moves what the player reads, never what the band reads.
    concert = page.locator("#bar1 .in").inner_text()
    page.click("#tShift")
    page.click('[data-act="match"]')
    page.click("#tShift")
    for _ in range(2):
        server.rig.perform({"type": "transpose", "step": 1})
    page.wait_for_function("app.state.transpose === 2")
    page.wait_for_function("$('tShift').textContent.includes('In B♭')")
    assert page.locator("#bar1 .in").inner_text() != concert
    assert band.locator("#bar1 .in").inner_text() == concert, "The band reads the keyboards' transpose."
    for _ in range(2):
        server.rig.perform({"type": "transpose", "step": -1})
    page.wait_for_function("app.state.transpose === 0")

    tap(page, "#play")
    page.wait_for_function("$('songState').textContent === 'Playing'")
    band.wait_for_function("document.getElementById('songState').textContent === 'Playing'")
    now = page.locator("#nowChord").bounding_box()
    assert (now["x"], now["y"], now["height"]) == (before["x"], before["y"], before["height"]), "The chord moved."
    page.locator("#bar5").click()
    assert "Jump?" in page.locator("#bar5").inner_text(), "One tap jumped while playing."
    tap(page, "#play")
    page.wait_for_function("$('songState').textContent === 'Ready in Live'")

    exact(page)
    page.evaluate("Song.link(false)")
    assert page.inner_text("#songState").startswith("Reconnecting")
    assert page.locator(".map .bar").count(), "A lost link erased the chart."
    page.evaluate("Song.link(true)")

    # A phone without the live stream asks again and again, and still follows.
    old = browser.new_context(viewport={"width": 390, "height": 844}).new_page()
    old.set_default_timeout(8000)
    old.add_init_script("window.EventSource = undefined")
    old.goto(base + "/band")
    old.wait_for_selector("#bandChart .map .bar")
    old.close()

    page.click("#songBack")
    camera(page)

    # Pages that changed on the PC reload, but not while something is typed.
    page.focus("#songInput")
    assert page.evaluate("stale('new')") is False
    page.evaluate("document.activeElement.blur()")
    assert page.evaluate("stale('new')") is True

    server.rig.songs.do({"do": "close"})
    server.rig._schedule_broadcast()
    band.wait_for_selector("#cues", state="visible")  # No song: the locators again.
    band.close()
    page.close()


LONG = "The Extraordinarily Long Road Back to the Lighthouse at the Very End of the World"
# How many lines a text takes, and how it ends if it doesn't fit: with "…", or cut.
LINES = """e => { const s = getComputedStyle(e), over = e.scrollWidth > e.clientWidth + 1 || e.scrollHeight > e.clientHeight + 4;
    return Math.round(e.clientHeight / parseFloat(s.lineHeight)) + (!over ? '' : s.textOverflow === 'ellipsis' ? ' …' : ' cut'); }"""
# The whole current chord is on the screen, and nothing lies over it.
CHORD = """() => { const chord = $('nowChord'), r = chord.getBoundingClientRect();
    return r.height > 40 && [r.top + 2, r.bottom - 2].every(y => chord.contains(document.elementFromPoint(r.left + 4, y))); }"""


def titles(browser, base):
    """A song has a short name in one line, and beside it which recording it is. The whole name stands in Song settings."""
    rig, songs, full = server.rig, server.rig.songs, "Harbour Lights (Live at the Old Mill, the Long Version)"
    rig.perform({"type": "stop"})
    songs._make_active(5)  # Harbour Lights comes after it.
    northbound = songs.songs[0]
    songs.songs[0] = (LONG, *northbound[1:])
    songs.library.set_rows({"i_0"}, title=LONG)
    page = watch(browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True))
    page.set_default_timeout(5000)
    page.goto(base + "/")
    page.wait_for_selector(".pad")
    page.click("#tabSong")
    row, long = page.locator('.pick[data-value="i_6"]'), page.locator('.pick[data-value="i_0"]')
    row.wait_for()
    for name, width, height in SIZES_DIRECT:
        check(page, f"titles-{name}", width, height)
        assert (row.locator("b").inner_text(), row.locator("b").evaluate(LINES)) == ("Harbour Lights", "1"), name
        assert row.locator("small").inner_text().startswith("Live version, Marla Quist"), row.inner_text()
        assert long.locator("b").evaluate(LINES) in ("1", "1 …"), f"{name}: a long name takes {long.locator('b').evaluate(LINES)}."
    page.set_viewport_size({"width": 390, "height": 844})
    page.fill("#songInput", "old mill")  # The whole name is still found.
    page.wait_for_function("$('lists').textContent.includes('Live version, Marla Quist')")
    page.fill("#songInput", "")
    menu(page, "Edit the list")
    assert "Live version" in page.locator(".row", has_text="Harbour Lights").inner_text()
    page.click("[data-act=editSet]")
    # Delete stands beside each of these.
    menu(page, "This PC")
    page.wait_for_function("Array.from(document.querySelectorAll('#lists .line')).some(l => /^Harbour Lights\\s*Live version/.test(l.innerText))")
    page.click("#lists [data-act=menu]")
    page.click("#lists [data-act=back]")

    long.click()
    page.wait_for_selector(".map .bar")
    assert page.locator("#songTitle").evaluate(LINES) == "1 …", page.locator("#songTitle").evaluate(LINES)
    page.click("#tSound")
    assert LONG not in page.inner_text("#panel"), "The name is said twice."
    page.click("#songBack")
    row.click()
    page.wait_for_function("$('songTitle').textContent === 'Harbour Lights'")
    for name, width, height in SIZES_DIRECT:
        check(page, f"titles-chart-{name}", width, height)
        assert page.locator("#songTitle").evaluate(LINES) == "1", name
        assert page.inner_text("#title .meta").startswith("Live version"), page.inner_text("#title .meta")
    page.set_viewport_size({"width": 390, "height": 844})
    page.click("#tSound")
    assert page.inner_text("#panel").startswith(full), page.inner_text("#panel")[:80]
    songs._seek(songs.chart(songs.active["rendition"])["end"])
    songs._tell()
    page.click("#songBack")
    page.wait_for_timeout(420)  # The second tap of a double tap opens nothing.
    page.locator(".row .pick", has_text="Cold Coffee").click()
    page.wait_for_selector("#nextLine .open")
    assert page.inner_text("#nextLine .open").split("\n") == ["Next, C, 70 BPM, Live version", "Harbour Lights"]
    page.evaluate("notify('Not sent. Try again.')")
    assert page.evaluate("$('toast').getBoundingClientRect().bottom <= $('nextLine').getBoundingClientRect().top"), "A message hides the next song."
    # It stands above any other chart that is read, too. With its own chart open, Play below starts it.
    for other, name, there in ((long, LONG, True), (row, "Harbour Lights", False)):
        page.click("#songBack")
        page.wait_for_timeout(420)
        other.click()
        page.wait_for_function("name => $('playWhat').textContent === name", arg=name)
        assert page.is_visible("#nextLine .open") == there, f"{name}: the line of the next song shows: {not there}"
    page.click("#songBack")

    # With the phone's larger text the names in the list take more lines, but no name fills the screen, and the chart
    # keeps the current chord in sight.
    page.click("#tabMix")
    page.evaluate(ENLARGE)
    page.click("#tabSong")
    for width, height in ((320, 568), (390, 844), (667, 375)):
        check(page, f"titles-large-{width}", width, height)
        cut = [text.inner_text() for text in page.locator(".row .pick b").all() if text.evaluate(LINES).endswith(("…", "cut"))]
        assert cut in ([], [LONG]), f"{width}x{height}: {cut} are cut off."
        assert long.locator("b").evaluate(LINES) in ("3", "3 …"), f"{width}x{height}: a long name takes {long.locator('b').evaluate(LINES)}."
    page.set_viewport_size({"width": 390, "height": 844})
    row.click()
    page.wait_for_selector(".map .bar")
    drawn(page)
    room = page.evaluate("[$('map').clientHeight, $('songChart').scrollHeight - $('songChart').clientHeight]")
    assert room[0] >= 110 or room[1] > 0, f"A chart opened with {room[0]} pixels for its bars, and nothing scrolls."
    middle = songs.chart(songs.active["rendition"])["end"] / 2
    for state, beat in (("ready", None), ("count-in", 0.0), ("playing", middle)):
        if state == "count-in":
            tap(page, "#play")
            page.wait_for_function("Clock.playing()")
        for width, height in ((320, 568), (390, 844), (568, 320), (667, 375), (844, 390), (768, 1024), (1280, 800)):
            if beat is not None:
                songs._seek(beat)
                page.wait_for_function("on => Boolean(document.querySelector('.bar.at')) === on", arg=state == "playing")
            check(page, f"titles-{state}-{width}", width, height)
            assert page.evaluate(CHORD), f"{width}x{height}, {state}: the current chord is not on the screen."
            assert page.locator("#songTitle").evaluate(LINES)[0] in "12", f"{width}x{height}, {state}: the title takes too many lines."
    tap(page, "#play")
    # On the band's page too a long name takes a second line then.
    songs._make_active(0)
    band = watch(browser.new_page(viewport={"width": 768, "height": 1024}))
    band.goto(base + "/band")
    band.wait_for_selector(".map .bar")
    band.evaluate(ENLARGE)
    page.click("#songBack")
    long.click()
    page.wait_for_function("name => $('songTitle').textContent === name", arg=LONG)
    for who, reader in (("player", page), ("band", band)):
        check(reader, f"titles-second-line-{who}", 390, 844)
        assert reader.locator("#songTitle").evaluate(LINES) == "2 …", f"{who}: {reader.locator('#songTitle').evaluate(LINES)}"
    band.close()
    page.close()
    songs.songs[0] = northbound
    songs.library.set_rows({"i_0"}, title=northbound[0])
    songs.do({"do": "close"})


# What the line below the title can say of the song that is on.
STATES = ("Ready in Live", "Count-in", "Playing", "Looping", "Recording", "Muted in Live", "Another track is soloed",
          "Plays to another output", "Waiting for Live")
# In how many places the current chord stands, one after the other, when the line says all of that.
PLACES = """words => { const line = $('songState'), had = line.textContent, places = new Set(words.map(word => {
    line.textContent = word; const r = $('nowChord').getBoundingClientRect(); return r.top + ' ' + r.height; }));
    line.textContent = had; return places.size; }"""


# What happens now stands on the screen, in the line below the title.
SAID = """() => { const line = $('songState'), r = line.getBoundingClientRect();
    return document.elementFromPoint(r.left + 2, (r.top + r.bottom) / 2) === line; }"""


def steady(browser, base):
    """The current chord keeps its place, whatever the line below the title says."""
    songs = server.rig.songs
    server.rig.perform({"type": "stop"})
    page = watch(browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True))
    page.set_default_timeout(5000)
    page.goto(base + "/")
    page.wait_for_selector(".pad")
    page.click("#tabSong")
    page.click('.pick[data-value="i_5"]')
    for i in (5, 6):  # The page goes along with Live. The second song says which recording it is too.
        songs._make_active(i)
        songs._tell()
        page.wait_for_function("name => $('songTitle').textContent === name && $('songState').textContent === 'Ready in Live'", arg=songs.active["title"])
        for width, height in ((320, 568), (360, 740), (390, 844), (430, 932), (568, 320), (667, 375), (740, 360), (844, 390), (768, 1024), (1280, 800)):
            page.set_viewport_size({"width": width, "height": height})
            drawn(page)
            assert page.evaluate(PLACES, STATES) == 1, f"{songs.active['title']}, {width}x{height}: the chord moves with the line above it."
            place = page.locator("#nowChord").bounding_box()
            page.evaluate("Song.link(false)")
            assert page.inner_text("#songState").startswith("Reconnecting")
            assert page.locator("#nowChord").bounding_box() == place, f"{width}x{height}: the chord moves when the connection drops."
            page.evaluate("Song.link(true)")
            assert page.evaluate(SAID), f"{songs.active['title']}, {width}x{height}: nobody can read what happens now."
    # With the phone's larger text a phone held sideways has little height. The chord gets smaller there, and the smallest
    # phone scrolls: the count-in comes into sight with the tap on Play.
    page.evaluate(ENLARGE)
    for i in (6, 5):  # Long names of chords, then short ones.
        songs._make_active(i)
        songs._tell()
        page.wait_for_function("name => $('songTitle').textContent === name", arg=songs.active["title"])
        for width, height in ((844, 390), (667, 375), (568, 320)):
            check(page, f"steady-large-{i}-{width}", width, height)
            assert page.evaluate(CHORD) or width == 568, f"{songs.active['title']}, {width}x{height}: the current chord is not on the screen."
    tap(page, "#play")
    page.wait_for_function("Clock.playing()")
    page.wait_for_function(CHORD)
    assert page.inner_text("#where") == "Count-in"
    tap(page, "#play")
    songs.do({"do": "close"})
    page.close()


# Everything of the chart that a player looks at or taps, and where it stands.
CHART = "['title', 'passage', 'hero', 'nowChord', 'map', 'tools', 'play', 'record'].map(i => JSON.stringify($(i).getBoundingClientRect())).join() + $('map').scrollTop"
# A finger scrolls the bars, or the whole chart on a small phone.
SCROLLED = """() => { $('map').dispatchEvent(new PointerEvent('pointerdown'));
    ($('songChart').classList.contains('flow') ? $('songChart') : $('map')).scrollTop = 40; }"""
# What is wrong with the open Balance: off the screen, over something that is needed, or hard to tap.
BALANCE = """() => { const box = e => e.getBoundingClientRect(), it = $('balance'), r = box(it), bad = [], song = box($('song'));
    if (r.left < 0 || r.right > innerWidth || r.top < song.top || r.bottom > song.bottom) bad.push('it leaves the song');
    if (it.scrollWidth > it.clientWidth || it.scrollHeight > it.clientHeight) bad.push('something is cut');
    for (const i of ['tBalance', 'play']) {
        const o = box($(i));
        if (r.left < o.right - 1 && o.left < r.right - 1 && r.top < o.bottom - 1 && o.top < r.bottom - 1) bad.push('it covers ' + i);
    }
    for (const e of it.querySelectorAll('[role=slider], button')) {
        const b = box(e), at = document.elementFromPoint(b.left + b.width / 2, b.top + b.height / 2), name = e.textContent;
        if (b.width < 44 || b.height < 44) bad.push(name + ' is small');
        if (!at || !e.contains(at)) bad.push(name + ' is covered');
        for (const t of e.querySelectorAll('span, b')) if (t.scrollWidth > t.clientWidth + 1) bad.push(name + ' is cut');
    }
    return bad; }"""


def cold_coffee(browser, base):
    """The chart of the song that is on in Live, with its own track in the mixer."""
    songs = server.rig.songs
    songs._make_active(5)
    songs._tell()
    page = watch(browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True))
    page.set_default_timeout(5000)
    page.goto(base + "/")
    page.wait_for_selector(".pad")
    page.click("#tabSong")
    page.click('.pick[data-value="i_5"]')
    page.wait_for_function("$('songState').textContent === 'Ready in Live' && app.state.mix_tracks[0].role === 'backing'")
    return page


def balance(browser, base):
    """The level of the song's own track opens beside its button, over the bars, and nothing else moves."""
    rig, songs = server.rig, server.rig.songs
    page = cold_coffee(browser, base)
    button, box = page.locator("#tBalance"), page.locator("#balance")
    sizes = ((320, 568), (360, 740), (390, 844), (667, 375), (844, 390), (768, 1024), (1280, 800), (568, 320))

    # At every size it opens over the chart, where nothing moves, and the same button closes it again.
    for large in ("", "-large"):
        if large:
            page.evaluate(ENLARGE)
        for width, height in sizes:
            page.set_viewport_size({"width": width, "height": height})
            drawn(page)
            assert not large or page.evaluate("$('songChart').classList.contains('big')")
            page.evaluate(SCROLLED)
            drawn(page)
            place, chord = page.evaluate(CHART), page.evaluate(CHORD)
            for state in ("open", "shut", "open"):
                button.click()
                drawn(page)
                assert page.evaluate(CHART) == place, f"{width}x{height}{large} {state}: the chart moved."
                assert box.is_visible() == (state == "open")
            assert page.evaluate(CHORD) or not chord, f"{width}x{height}{large}: the chord is covered."
            check(page, f"balance{large}-{width}", width, height)
            bad = page.evaluate(BALANCE)
            assert not bad, f"{width}x{height}{large}: {bad}"
            assert button.inner_text() == "Close" and button.get_attribute("aria-expanded") == "true"
            button.click()
        # The level is set while the song plays, by ear, and the player goes on reading.
        button.click()
        page.click("#tFollow")
        tap(page, "#play")
        page.wait_for_function("Clock.playing()")
        for width, height in sizes:
            songs._seek(20.0)  # The bar that is on begins here, so the next one can't put right what turning the phone moved.
            page.wait_for_function("document.querySelector('.bar.at') && Math.abs(Clock.read() - 20) < 2")
            drawn(page)
            page.set_viewport_size({"width": width, "height": height})
            drawn(page)
            bad = page.evaluate(BALANCE)
            assert not bad and page.evaluate(CHORD), f"{width}x{height}{large} playing: {bad or 'the chord is covered.'}"
        tap(page, "#play")
        page.wait_for_function("!Clock.playing()")
        rig.perform({"type": "toStart"})
        button.click()
    songs.do({"do": "close"})
    page.close()


def balance_use(browser, base):
    """Balance stays open for the song, closes for whatever takes its place, and leads to the Mixer, which has all other levels."""
    rig, songs = server.rig, server.rig.songs
    page = cold_coffee(browser, base)
    button, box, fader = page.locator("#tBalance"), page.locator("#balance"), page.get_by_role("slider", name="Backing track volume")
    button.click()
    look(page, "balance")
    tap(page, "#play")
    page.wait_for_function("Clock.playing()")
    assert box.is_visible() and not page.evaluate(BALANCE), page.evaluate(BALANCE)
    tap(page, "#play")
    page.wait_for_function("!Clock.playing()")
    for other, there in (("#tSound", "#panel"), ("#tShift", "#panel"), ("#options", "#recPanel")):
        page.click(other)
        assert box.is_hidden() and page.locator(there).is_visible(), f"{other} took a second tap, or left Balance open."
        page.click(other)
        assert box.is_hidden() and page.locator(there).is_hidden(), f"Balance came back after {other}."
        button.click()
        assert box.is_visible()
    # Escape closes what is open and goes back to its button.
    for tool, inside in (("#tBalance", "#balance"), ("#tSound", "#panel"), ("#tShift", "#panel")):
        if page.locator(inside).is_hidden():
            page.click(tool)
        page.locator(inside).locator("[role=slider], button").first.focus()
        page.keyboard.press("Escape")
        assert page.locator(inside).is_hidden() and "#" + page.evaluate("document.activeElement.id") == tool, f"Escape did not close {tool}."
    # So does another tab, also while the song plays and the chart comes back by itself.
    for state in ("ready", "playing"):
        button.click()
        page.click("#tabPerform")
        page.click("#tabSong")
        page.evaluate("if (!$('songChart').offsetParent) document.querySelector('.pick[data-value=i_5]').click()")
        assert box.is_hidden() and button.inner_text() == "Balance", f"{state}: another tab did not close it."
        tap(page, "#play")
        page.wait_for_function("playing => Clock.playing() === playing", arg=state == "ready")

    # A chart that is only read has no level of its own. The words say why, and go when the song is on.
    button.click()
    page.click("#songBack")
    page.click('.pick[data-value="i_6"]')
    page.wait_for_function("$('songTitle').textContent === 'Harbour Lights'")
    button.click()
    assert fader.count() == 0 and "Live" in box.inner_text(), box.inner_text()
    assert not page.evaluate(BALANCE), page.evaluate(BALANCE)
    songs._make_active(6)
    songs._tell()
    fader.wait_for()

    # Open Mixer leads to the same track: in sight, with the focus on it, also when the Mixer would show a Solo far away.
    page.set_viewport_size({"width": 320, "height": 568})
    rig.perform({"type": "setParam", "track": 7, "param": "solo", "value": True})
    page.wait_for_selector("#soloChip")
    page.click("#balance button")
    page.wait_for_selector(".channels")
    drawn(page)
    assert page.evaluate("""() => { const e = document.activeElement, r = e.getBoundingClientRect(); return e.getAttribute('role') === 'slider' &&
        Boolean(e.closest('[data-role=backing]')) && r.left >= 0 && r.right <= innerWidth && r.top >= 0 && r.bottom <= innerHeight; }"""), "Open Mixer lost the track."
    rig.perform({"type": "setParam", "track": 7, "param": "solo", "value": False})
    look(page, "mixer-song")
    rig.perform({"type": "stop"})
    songs.do({"do": "close"})
    page.close()


def without_chords(*numbers, percent=0):
    """The demo has these songs without their chords. The first one is being heard, and that stands still until the check goes on."""
    songs = server.rig.songs
    with server.rig.lock, songs.lock:
        songs.drafts, songs.unheard = list(numbers), {}
        songs.hearing = dict(id="j_check", song=numbers[0], stage="analyzing", percent=percent) if numbers else None
        songs._news()
        songs._tell()


def chords_come(number):
    """Its chords are found. Live plays the first recording on until it stands still, and then the finished song takes its place."""
    songs = server.rig.songs
    with server.rig.lock, songs.lock:
        songs._heard(number)
        songs.hearing = dict(id="j_check", song=songs.drafts[0], stage="analyzing", percent=0) if songs.drafts else None
        songs._tell()


def unheard(browser, base):
    """Songs play before their chords are there. The list says how far each one is, and nothing in it moves."""
    rig, songs = server.rig, server.rig.songs
    rig.perform({"type": "stop"})
    page = watch(browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True))
    page.set_default_timeout(5000)
    page.goto(base + "/")
    # Somebody else types a song. The tab says how it went, though the list was never open here.
    page.wait_for_function("app.state.demo")
    item = songs.do({"do": "grab", "text": "fail on the way"})["item"]
    page.wait_for_function("/^Songs \\d+%$/.test($('tabSong').textContent)")
    page.wait_for_function("$('tabSong').textContent === 'Songs failed'")
    songs.do({"do": "set", "op": "remove", "item": item})
    without_chords(5, 0, 7, percent=34)  # Northbound is in Live already, Glass Elevator is not.
    page.click("#tabSong")
    heard, inside, saved = (page.locator("#lists .row", has_text=name) for name in ("Cold Coffee", "Northbound", "Glass Elevator"))
    page.wait_for_selector(".row[data-job]")
    says = [row.locator(".state").inner_text() for row in (heard, inside, saved)]
    assert says == ["Analyzing chords and beats 34%", "Synced to Live", "Downloaded"], says
    assert [row.locator(".do").inner_text() for row in (heard, inside, saved)] == ["Play"] * 3, "A song without chords can't be played."
    assert "BPM" not in saved.inner_text(), "Nobody knows the tempo of this song yet."
    look(page, "unheard")
    songs.joining.add(7)
    songs._news()
    page.wait_for_function("Array.from(document.querySelectorAll('#lists .state')).some(e => e.textContent === 'Adding to Live')")
    songs.joining.clear()
    songs.hearing.update(percent=0)
    songs._news()
    songs._tell()
    page.wait_for_function("!$('lists').textContent.includes('Adding') && !$('lists').textContent.includes('34%')")
    assert heard.locator(".state").inner_text().strip() == "Analyzing chords and beats", heard.inner_text()
    # A row keeps its height when its song is fetched, so the ones below stay under the finger.
    fetched = page.locator("#lists .row", has_text="After Hours")
    high = fetched.bounding_box()["height"]
    fetched.locator(".do").click()
    fetched.locator(".percent").wait_for()
    assert "Fenwick & Lowe" in fetched.inner_text() and fetched.bounding_box()["height"] == high, "The list moved."
    songs.library.set_rows({songs.job["item"]}, get=0)  # Nobody wants it any more.
    songs.job = None
    songs._news()
    songs._tell()
    fetched.locator(".do", has_text="Get").wait_for()
    page.wait_for_function("document.querySelectorAll('#lists .row[data-job]').length === 1")

    # Every percent changes two places, and no row is drawn again under a finger.
    row = page.evaluate_handle("document.querySelector('.row[data-job]')")
    songs.hearing.update(percent=58)
    songs._tell()
    page.wait_for_function("row => { const at = (%s)(row); return at.percent === 58 && Math.abs(at.line - 58) < 3; }" % AT_WORK, arg=row)
    assert page.evaluate("row => row.isConnected", row), "Every percent drew the list again."
    assert page.inner_text("#tabSong") == "Songs", "Nobody waits for these chords on another tab."

    # Nobody listens while Live plays, and the list says when it goes on.
    songs.do({"do": "play", "item": "i_8"})
    page.wait_for_function("Clock.playing() && $('playText').textContent === 'Stop'")
    page.click("#songBack")
    page.wait_for_function("document.querySelectorAll('#lists .state').length && $('lists').innerText.split('Chords come when Live stops').length === 3")
    assert heard.locator(".state").inner_text() == "Analyzing chords and beats 58%"  # What is in work goes on.
    rig.perform({"type": "stop"})

    # Why there are none stands at the song. A tap looks for them again, right there.
    songs.unheard = {0: ("The chords couldn't be found. Tap Try again.", "retry"), 7: ("No beat found, so this song has no chords.", "")}
    songs._news()
    ask = page.locator("#lists .line", has_text="The chords couldn't be found. Tap Try again.")
    again = ask.get_by_role("button", name="Try again Northbound")
    again.wait_for()
    assert inside.locator(".state").inner_text() == "Synced to Live" and inside.locator(".do").inner_text() == "Play"
    assert saved.locator(".state").inner_text() == "No beat found, so this song has no chords."
    assert page.get_by_role("button", name="Try again").count() == 1
    line, song = ask.bounding_box(), inside.bounding_box()
    assert abs(line["y"] - song["y"] - song["height"]) < 2, "The reason doesn't stand below its song."
    look(page, "unheard-why")
    again.click()
    ask.wait_for(state="detached")
    assert list(songs.unheard) == [7] and page.locator("#songForm").is_visible(), "A second try led away from the list."

    # With the largest text of a phone too.
    songs.unheard = {0: ("The chords couldn't be found. Tap Try again.", "retry")}
    songs._news()
    again.wait_for()
    page.evaluate(ENLARGE)
    for width, height in ((320, 568), (390, 844), (568, 320)):
        check(page, f"unheard-large-{width}", width, height)
        cut = page.evaluate("Array.from(document.querySelectorAll('#lists .state')).filter(e => e.scrollWidth > e.clientWidth + 1).map(e => e.textContent)")
        assert not cut, f"{width}x{height}: {cut} is cut off."
    without_chords()
    songs.do({"do": "close"})
    page.close()


# What a song without chords doesn't have: the next chord, its bars, its parts, its tempo and its key.
MISSING = ["#nextBox", "#beats", "#passage", "#songBpm", "#songKey", "#songFree"]


def chords_later(browser, base):
    """The page of a song without chords says how far they are. They come without a tap, and nothing that is open goes away."""
    rig, songs = server.rig, server.rig.songs
    rig.perform({"type": "stop"})
    page = watch(browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True))
    page.set_default_timeout(5000)
    page.goto(base + "/")
    without_chords(5, 7, percent=34)
    page.click("#tabSong")
    page.locator(".pick", has_text="Cold Coffee").click()
    page.wait_for_function("$('nowChord').textContent === '34%'")
    assert page.inner_text("#where") == "Analyzing chords and beats" and page.inner_text("#songState") == "Tap Play to start it"
    assert page.inner_text("#map") == "You can play it now. Its chords come here by themselves."
    assert not [name for name in MISSING if page.locator(name).is_visible()], "The page shows what nobody knows yet."
    assert page.locator("#tShift").inner_text().strip().startswith("My view") and "In " not in page.inner_text("#tShift")
    look(page, "chords-later")
    songs.hearing.update(percent=71)
    songs._tell()
    page.wait_for_function("$('nowChord').textContent === '71%'")
    assert page.evaluate("$('where').offsetWidth / $('hero').clientWidth") > .85, "The words have to share their line with nothing."
    page.click("#songBack")
    page.locator(".pick", has_text="Glass Elevator").click()
    page.wait_for_function("$('songTitle').textContent === 'Glass Elevator'")
    assert [page.inner_text(name) for name in ("#where", "#nowChord")] == ["Downloaded", "—"], "It shows how far another song is."
    page.click("#songBack")
    page.locator(".pick", has_text="Cold Coffee").click()
    page.wait_for_function("$('nowChord').textContent === '71%'")

    # Song settings has what works without chords, and says when the rest comes.
    page.click("#tSound")
    page.wait_for_selector("#panel [data-act=mute]")
    acts = page.evaluate("Array.from(new Set(Array.from(document.querySelectorAll('#panel button')).map(b => b.dataset.act)))")
    assert acts == ["wrong", "mute", "pitch", "reveal", "gone"], acts
    assert page.locator("#panel a").all_inner_texts() == ["Audio (WAV)"]
    assert "Its tempo, bars and key can be changed when the chords are there." in page.inner_text("#panel")
    look(page, "chords-later-settings")
    page.click("#tSound")
    page.click("#tShift")
    page.wait_for_selector("#panel [data-act=instrument]")
    assert "Sounds in" not in page.inner_text("#panel")
    page.click("#tShift")

    # It plays, though nobody knows its chords.
    tap(page, "#play")
    page.wait_for_function("$('songState').textContent === 'Playing'")
    songs.hearing = None
    songs._tell()
    page.wait_for_function("$('where').textContent === 'Chords come when Live stops' && $('nowChord').textContent === '—'")
    assert page.inner_text("#map") == "Its chords come here by themselves."
    band = browser.new_page(viewport={"width": 390, "height": 844})
    band.set_default_timeout(5000)
    band.goto(base + "/band")
    band.wait_for_function("document.getElementById('songState').textContent === 'Playing'")
    assert [band.inner_text(name) for name in ("#where", "#nowChord", "#map")] == ["No chords yet", "—", ""]
    assert not [name for name in ("#nextBox", "#beats", "#songBpm", "#songKey") if band.locator(name).is_visible()]
    # They come in the middle of it and follow the music, also for the band.
    chords_come(5)
    for where in (page, band):
        where.wait_for_selector(".map .bar.at")
        assert where.locator("#songKey").is_visible() and where.locator("#songState").inner_text() == "Playing"
        assert not [name for name in ("#songBpm", "#songFree") if where.locator(name).is_visible()], "Live's 120 BPM is not its tempo."
    band.close()
    page.click("#songBack")
    on = page.locator("#lists .row.on")
    assert "Cold Coffee" in on.inner_text() and on.locator(".do").inner_text() == "Stop", "The list lost the song that is on."
    on.locator(".pick").click()
    page.wait_for_function("$('songState').textContent === 'Playing' && $('songStart').textContent === 'To start'")
    # The finished song takes its place at the stop, and the settings that are open stay open.
    page.click("#tSound")
    page.wait_for_selector("#panel [data-act=mute]")
    assert "Its chords, tempo, bars and key can be changed when Live stops." in page.inner_text("#panel")
    assert page.locator("#panel [data-act=wrong]").count() == 1, "Another recording can't be chosen while Live plays the first one."
    assert not page.locator("#panel [data-act=editing]").count()
    tap(page, "#play")
    page.wait_for_selector("#panel [data-act=editing]")
    page.click("#tSound")
    assert page.locator(".map .bar").count() and page.inner_text("#songTitle") == "Cold Coffee"
    assert not [name for name in ("#nextBox", "#passage", "#songBpm", "#songKey") if not page.locator(name).is_visible()]

    # Beats are counted before a take, whatever is known about the song.
    without_chords(5, 7, percent=12)
    songs._make_active(5)
    songs._tell()
    page.wait_for_function("$('nowChord').textContent === '12%'")
    rig.perform({"type": "recordTake", "bars": 2})
    page.wait_for_function("$('where').textContent === 'Count-in' && /^[1-8]$/.test($('nowChord').textContent)")
    title(page, "Recording")
    page.wait_for_function("$('where').textContent !== 'Count-in'")
    rig.perform({"type": "stopTake"})
    page.wait_for_function("app.state.take === 'review'")
    rig.perform({"type": "keepTake"})
    idle(page)

    # A song that is on gets its chords. Whoever looks at the list stays there.
    page.click("#songBack")
    chords_come(5)
    until(lambda: not songs.active["draft"], 5)
    page.wait_for_timeout(300)
    assert "BPM" in page.locator("#lists .row.on").inner_text()
    assert page.locator("#songForm").is_visible(), "The chords pulled the page away from the list."

    # Somebody reads the page of a song that is not on. Its chords come there too.
    page.locator(".pick", has_text="Glass Elevator").click()
    page.wait_for_function("$('nowChord').textContent === '0%'")
    charts = []
    page.on("request", lambda request: charts.append(request.url) if "/api/songs/chart" in request.url else None)
    songs.unheard = {7: ("Live has no room for another track.", "")}
    songs._news()
    page.wait_for_selector("#map .line")
    assert page.inner_text("#map") == "Live has no room for another track." and page.inner_text("#nowChord") == "0%"
    songs.hearing = None
    songs.unheard = {7: ("The chords couldn't be found. Tap Try again.", "retry")}
    songs._news()
    songs._tell()
    page.wait_for_function("$('where').textContent === 'No chords' && $('nowChord').textContent === '—'")
    page.locator("#map .line", has_text="The chords couldn't be found. Tap Try again.").wait_for()
    assert page.evaluate("document.querySelector('#map .line').offsetWidth === $('map').clientWidth"), "The reason is squeezed."
    assert not charts, "Every news about the list fetched the same chart again."
    look(page, "chords-later-why")
    songs.rig.is_playing = True  # So that the demo doesn't begin at once.
    page.locator("#map").get_by_role("button", name="Try again").click()
    page.wait_for_function("!document.querySelector('#map .line')")
    assert not songs.unheard and page.inner_text("#songTitle") == "Glass Elevator"
    songs.rig.is_playing = False
    chords_come(7)
    page.wait_for_selector(".map .bar")
    assert page.inner_text("#songTitle") == "Glass Elevator" and page.inner_text("#songState") == "Tap Play to start it"
    assert songs.active["title"] == "Cold Coffee"

    # The largest text of a phone, on the smallest one and on one held sideways.
    without_chords(8, percent=100)
    page.click("#songBack")
    page.locator(".pick", has_text="Sundial").click()
    page.wait_for_function("$('nowChord').textContent === '100%'")
    page.evaluate(ENLARGE)
    for width, height in ((320, 568), (390, 844), (844, 390), (568, 320)):
        check(page, f"chords-later-large-{width}", width, height)
        cut = page.evaluate("['nowChord', 'where', 'map'].filter(name => $(name).scrollWidth > $(name).clientWidth + 1)")
        assert not cut, f"{width}x{height}: {cut} is cut off."
    without_chords()
    songs.do({"do": "close"})
    page.close()


def at_the_turn(browser, base):
    """A phone can stand still for more than half a second, also right before the part that repeats is over. It turns back then too."""
    rig, songs = server.rig, server.rig.songs
    rig.perform({"type": "stop"})
    songs._make_active(14)  # Tin Roof, 140 BPM: more than one beat goes by in that time.
    songs._tell()
    page = watch(browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True))
    page.set_default_timeout(5000)
    page.goto(base + "/")
    page.click("#tabSong")
    page.locator("#lists .row.on .pick").click()
    page.locator('#sectionStrip [data-act="section"]').first.click()
    page.wait_for_timeout(450)
    while page.evaluate("Song.part().end - Song.part().start") > 8:
        page.click('[data-act="nudge"][data-step="-1"]')
    page.evaluate("""() => { const heard = Clock.sample; Clock.sample = d => { heard(d);
        const loop = app.state.looping, left = loop && Clock.playing() ? loop[1] - Clock.read() : 0;
        if (window.shown !== undefined || left < 1.02 || left > 1.3) return;
        Song.fit();
        for (const end = performance.now() + 700; performance.now() < end;);
        Song.fit();
        window.shown = Array.from(document.querySelectorAll('.map .bar.at')).map(b => loop[1] - b.dataset.beat); }; }""")
    page.click("#repeat")
    page.wait_for_function("window.shown !== undefined", timeout=30000)
    assert len(page.evaluate("shown")) == 1, "Two bars are lit at once."
    assert page.evaluate("shown[0]") > 0, "After standing still the chart shows the bar behind the part."
    rig.perform({"type": "stop"})
    songs.do({"do": "close"})
    page.close()


def in_reach(browser, base):
    """With a phone's larger text the chart scrolls as a whole. Its tools stay in reach, and what they open comes into sight and stays."""
    songs, tools = server.rig.songs, ["#tShift", "#tBalance", "#tSound"]
    # A song that begins with its first bar, as most do, opens at the top of its chart. The browser would keep a chart it has seen.
    real = songs.chart

    def no_pickup(*which):
        chart = real(*which)
        return dict(chart, start=0.0, sections=[[0.0, *chart["sections"][0][1:]], *chart["sections"][1:]])
    with patch.object(songs, "chart", no_pickup):
        page = cold_coffee(browser, base)
        for large, sizes in ((False, ((320, 568),)), (True, ((320, 568), (390, 844)))):
            if large:
                page.evaluate(ENLARGE)
            for width, height in sizes:
                state = f"{width}x{height}, large text: {large}"
                page.set_viewport_size({"width": width, "height": height})
                page.click("#tabMix")  # A tab that is opened again begins empty.
                page.click("#tabSong")
                page.click('.pick[data-value="i_5"]')
                page.wait_for_selector("#bar0.at", state="attached")
                drawn(page)
                away = page.evaluate(AWAY, tools + ["#songBack", "#songStart", "#repeat", "[data-act=whole]"])
                assert not away and page.evaluate(CHORD), f"{state}: {away or 'the first chord'} is out of sight when a song opens."
                place = page.evaluate(CHART)
                for size in ((height, width), (width, height)):  # Turned, and back.
                    page.set_viewport_size({"width": size[0], "height": size[1]})
                    drawn(page)
                assert page.evaluate(CHART) == place, f"{state}: the chart opened at another place than it keeps."
                part = page.locator('#sectionStrip [data-act="section"]').first
                was = part.bounding_box()
                part.click()
                drawn(page)
                assert part.bounding_box() == was, f"{state}: the part left the finger that tapped it."
                assert not page.evaluate(AWAY, ['[data-act=nudge][data-step="1"]']), f"{state}: what the part opens is out of sight."
                page.click("[data-act=whole]")
                page.wait_for_timeout(450)  # For so long a tap on a row counts as the second half of a double tap.
        page.close()
    page = cold_coffee(browser, base)
    page.evaluate(ENLARGE)
    # What opens before the song plays comes into sight too, and the chart is back at its place when it closes.
    for width, height in ((320, 568), (390, 844), (667, 375), (568, 320)):
        page.set_viewport_size({"width": width, "height": height})
        drawn(page)
        page.evaluate(SCROLLED)
        drawn(page)
        place = page.evaluate(CHART)
        for less in (56, 0):  # The bars of a phone's browser come and go.
            page.set_viewport_size({"width": width, "height": height - less})
            drawn(page)
        assert page.evaluate(CHART) == place, f"{width}x{height}: the bars of the browser moved the chart."
        for tool in ("#tSound", "#tShift"):
            page.click(tool)
            drawn(page)
            seen = page.evaluate("() => { const r = $('panel').firstElementChild.getBoundingClientRect(); return $('panel').contains(document.elementFromPoint(r.left + 20, r.top + 8)); }")
            assert seen, f"{width}x{height}: {tool} opened out of sight."
            if tool == "#tShift":  # A capo writes every chord anew.
                page.click('[data-act=capo][data-step="1"]')
                page.click('[data-act=capo][data-step="-1"]')
                drawn(page)
            page.click(tool)
            drawn(page)
            assert page.evaluate(CHART) == place, f"{width}x{height}: the chart lost its place when {tool} closed."
        # A bar that the arrow keys reach never lies behind the chord or the tools.
        page.focus("#bar1")
        for key in ["ArrowDown"] * 12 + ["ArrowUp"] * 10:
            page.keyboard.press(key)
            assert page.evaluate("() => { const e = document.activeElement, r = e.getBoundingClientRect(); return e.matches('.bar') && [r.top + 4, r.bottom - 4].every(y => e.contains(document.elementFromPoint(r.left + 6, y))); }"), \
                f"{width}x{height}: {key} led to a bar that is covered."
    page.click("#tFollow")
    tap(page, "#play")
    page.wait_for_function("Clock.playing()")
    # The first thing in the panel, between the chord and the bottom of the chart.
    begins = """() => { const e = $('panel').firstElementChild, r = e.getBoundingClientRect(), at = document.elementFromPoint(r.left + 20, r.top + 8);
        return Boolean(at && e.contains(at)) && Math.round(r.top); }"""
    for width, height in ((320, 568), (390, 844), (667, 375), (568, 320)):
        page.set_viewport_size({"width": width, "height": height})
        songs._seek(20.0)  # In the middle of the song, where the music scrolled away from the top.
        page.wait_for_function("document.querySelector('.bar.at') && Math.abs(Clock.read() - 20) < 8")
        drawn(page)
        away = page.evaluate(AWAY, tools + ["#nowChord", "#play"])
        assert not away, f"{width}x{height}: {away} are out of reach while the song plays."
        gap = page.evaluate("() => $('toolRow').getBoundingClientRect().bottom - $('hero').getBoundingClientRect().bottom")
        assert height > width or abs(gap) < 1 or not page.evaluate("$('songChart').classList.contains('flow')"), f"{width}x{height}: bars show between the chord and the tools."
        for tool in ("#tSound", "#tShift"):
            page.click(tool)
            drawn(page)
            check(page, f"reach-{tool[1:]}-{width}", width, height)
            top = page.evaluate(begins)
            assert top and page.evaluate(CHORD), f"{width}x{height}: {tool} opened out of sight."
            was = page.evaluate("document.querySelector('.bar.at').id")
            songs._seek(songs.rig.performance.song_time + 8)
            page.wait_for_function("was => document.querySelector('.bar.at').id !== was", arg=was)
            assert page.evaluate(begins) == top, f"{width}x{height}: the music moved the open {tool}."
            page.click(tool)
            page.wait_for_function(CHORD)
            page.wait_for_function("""() => { const b = document.querySelector('.bar.at').getBoundingClientRect(), h = $('hero').getBoundingClientRect(),
                side = b.left >= h.right - 1; return side || b.top >= h.bottom - 2 && b.top < $('dock').getBoundingClientRect().top; }""")
    tap(page, "#play")
    page.wait_for_function("!Clock.playing()")
    # What adjusts a chosen part can take more rows there than the screen has, but is never wider, and nothing covers it once it is scrolled to.
    page.set_viewport_size({"width": 568, "height": 320})
    page.locator('#sectionStrip [data-act="section"]').last.click()  # The one with the longest times.
    for state in ("ready", "playing"):
        drawn(page)
        assert not page.evaluate(OVERFLOW), f"{state}: {page.evaluate(OVERFLOW)} is wider than a low phone with large text."
        for tool in ("#repeat", "[data-act=whole]", '[data-act=nudge][data-step="1"]', "#railWave .edge.from", "#railWave .edge.to"):
            if state == "ready":  # They rest while the part plays.
                page.locator(tool).scroll_into_view_if_needed()
                assert not page.evaluate(AWAY, [tool]), f"{tool} is out of reach with large text on a low phone."
        tap(page, "#play")
        page.wait_for_function("play => Clock.playing() === play", arg=state == "ready")
    page.click("[data-act=whole]")
    songs.do({"do": "close"})
    page.close()


# What a row says about the work on its song: the words, the percent, and how much of its thin line is full.
AT_WORK = """row => { if (!row || !row.dataset.job) return null;
    const line = getComputedStyle(row.querySelector('.work'), '::before'), words = row.querySelector('.state').textContent;
    return {words: words.replace(/ ?\\d+%$/, ''), percent: parseInt(row.textContent.match(/(\\d+)%/), 10) || 0,
        line: new DOMMatrix(line.transform).a * parseFloat(line.width) / row.offsetWidth * 100}; }"""


def typed(page):
    """A song that is only typed: it downloads by itself, shows how far it is, is in Live at once, and its chords follow."""
    songs = server.rig.songs
    page.fill("#songInput", "mirrors justin timberlake")
    page.keyboard.press("Enter")
    first = page.locator("#lists .row").first
    page.wait_for_selector(".row[data-job]")
    assert "mirrors justin timberlake" in first.inner_text() and page.input_value("#songInput") == ""
    row = page.evaluate_handle("document.querySelector('#lists .row')")
    page.wait_for_function("row => { const at = (%s)(row); return at.words === 'Downloading' && at.percent >= 8; }" % AT_WORK, arg=row)
    look(page, "work")
    page.wait_for_function("row => (%s)(row).percent >= 40" % AT_WORK, arg=row)
    assert page.evaluate("row => row.isConnected", row), "Every percent drew the list again."
    page.wait_for_function("""row => { const at = (%s)(row), line = getComputedStyle($('tabSong'), '::before');
        const tab = new DOMMatrix(line.transform).a * parseFloat(line.width) / $('tabSong').offsetWidth * 100;
        return at.percent < 90 && [at.line, tab].every(full => Math.abs(full - at.percent) < 4); }""" % AT_WORK, arg=row)
    page.click("#tabPerform")
    page.wait_for_function("/^Songs \\d+%$/.test($('tabSong').textContent)")  # Seen from every tab, and so is the end.
    page.wait_for_function("$('tabSong').textContent === 'Songs ready'")
    page.click("#tabSong")
    page.wait_for_function("$('tabSong').textContent === 'Songs'")  # As soon as the list has come from the PC.
    # Live stands still, so the song is on at once. Its chords come while it can be played already.
    page.wait_for_function("$('songState').textContent === 'Ready in Live' && !$('tabSong').classList.contains('busy')")
    page.wait_for_function("$('where').textContent === 'Analyzing chords and beats' && /^[1-9]\\d?%$/.test($('nowChord').textContent)")
    assert not page.locator(".map .bar").count()
    page.wait_for_selector(".map .bar", timeout=8000)
    assert page.inner_text("#songTitle") == "Mirrors Justin Timberlake" and page.inner_text("#songState") == "Ready in Live"

    # While a song plays, the next one comes without touching it. Its Play switches over.
    tap(page, "#play")
    page.wait_for_function("$('songState').textContent === 'Playing'")
    page.click("#songBack")
    page.locator(".row", has_text="Sundial").locator(".pick").click()  # Reading another chart keeps Stop where it is.
    page.wait_for_function("$('songState').textContent === 'Live plays Mirrors Justin Timberlake'")
    assert page.inner_text("#playText") == "Stop" and page.inner_text("#songStart") == "Play this"
    look(page, "chart-other")
    page.click("#songBack")
    page.fill("#songInput", "another one")
    page.click("#songLoad")
    page.wait_for_function("document.querySelector('#lists .row').textContent.includes('Another One')", timeout=8000)
    page.wait_for_function("!document.querySelector('#lists .row').textContent.includes('Adding')")
    assert songs.active["title"] == "Mirrors Justin Timberlake" and server.rig.is_playing, "A new song stopped the music."
    assert page.locator("#songForm").is_visible(), "The page jumped away from the list."
    first.locator(".do").click()  # One stray tap in a list never cuts off the song that plays.
    assert first.locator(".do").inner_text() == "Switch?" and songs.active["title"] == "Mirrors Justin Timberlake"
    first.locator(".do").click()  # The second tap of a double tap, before anyone could read the question.
    assert first.locator(".do").inner_text() == "Switch?" and songs.active["title"] == "Mirrors Justin Timberlake"
    page.wait_for_timeout(420)
    first.locator(".do").click()
    page.wait_for_function("$('songTitle').textContent === 'Another One' && $('songState').textContent === 'Playing'")
    tap(page, "#play")
    page.wait_for_function("$('songState').textContent === 'Ready in Live'")
    page.click("#songBack")

    # A download that fails says why, and other recordings are one tap away.
    page.fill("#songInput", "fail to load")
    page.keyboard.press("Enter")
    page.locator(".row.bad", has_text="Choose another version").wait_for()
    first.locator(".do").click()
    page.wait_for_selector(".drawer .row")
    look(page, "others")
    page.click('.drawer [data-act="out"]')
    page.locator(".line", has_text="Took out").wait_for()
    assert "fail to load" not in page.inner_text("#lists .row")
    look(page, "songs-list")
    page.click("#songMenu")
    look(page, "songs-menu")
    page.click('[data-act="back"]')


def double_taps(page, base):
    """The second tap of a double tap on Stop hits nothing: not Play, not a saved sound, not Save."""
    rig = server.rig
    page.goto(base + "/")
    page.wait_for_selector(".pad")
    page.set_viewport_size({"width": 390, "height": 844})
    on = "app.state.tracks.filter(t => t.arm).map(t => t.index).join()"
    sounds = page.evaluate(on)
    for tab, at in (("#tabPerform", (190,)), ("#tabMix", (60, 340)), ("#tabSong", (190,))):
        page.click(tab)
        page.wait_for_timeout(100)
        for x in at:
            rig.perform({"type": "play"})
            page.wait_for_function("Clock.playing() && !$('dock').hidden && !justTurned() && !$('play').disabled")
            box = page.locator("#play").bounding_box()
            page.mouse.click(x, box["y"] + box["height"] / 2)
            page.wait_for_timeout(180)
            page.mouse.click(x, box["y"] + box["height"] / 2)
            page.wait_for_timeout(500)
            assert not rig.is_playing, f"{tab} {x}: the second tap started the music again."
            assert not page.locator("#backdrop.open, .ch-list").count(), f"{tab} {x}: the second tap opened something."
            assert page.evaluate(on) == sounds, f"{tab} {x}: the second tap changed the sounds."
    page.click("#tabPerform")


def in_sight(page, base):
    """What is on shows where the player looks, and what was tapped stays where it is."""
    rig = server.rig
    page.goto(base + "/")
    page.wait_for_selector(".pad")
    # A solo anywhere silences sounds that Stage shows as on.
    page.set_viewport_size({"width": 320, "height": 568})
    last = page.evaluate("mixerTracks().filter(t => t.pad).slice(-1)[0].index")
    rig.perform({"type": "transpose", "step": -1})
    rig.perform({"type": "setParam", "track": last, "param": "solo", "value": True})
    page.wait_for_selector("#soloChip:not([hidden])")
    check(page, "solo-small", 320, 568)
    page.click("#tabMix")
    assert page.evaluate("""() => { const r = document.querySelector('.solo.arm-on').getBoundingClientRect();
        return r.left >= 0 && r.right <= innerWidth && r.width >= 44; }"""), "The solo is out of sight."
    page.click(".solo.arm-on")
    page.wait_for_selector("#soloChip", state="hidden")
    rig.perform({"type": "transpose", "step": 1})
    # The channel of a sound that is on says so, and follows Live.
    names = page.evaluate("app.state.tracks.filter(t => t.arm).map(t => t.name)")
    marked = "Array.from(document.querySelectorAll('.ch-strip.on')).map(c => c.querySelector('.ch-name').textContent)"
    assert page.evaluate(marked) == names and page.locator(".ch-strip.on .ch-bus").first.inner_text().startswith("On / ")
    # A lost phone says what is wrong on the Mixer too, and Panic says that nobody heard it.
    page.set_viewport_size({"width": 390, "height": 844})
    page.evaluate("app.linkDown = true; updateTake()")
    assert page.evaluate("$('planLine').innerText.includes(GONE)"), page.inner_text("#planLine")
    page.route("**/api/perform", lambda route: route.abort(), times=1)
    panic(page)
    page.wait_for_function("$('toast').textContent.startsWith('Panic did not reach the PC')")
    page.evaluate("app.linkDown = false; updateTake()")
    page.click("#tabPerform")
    # Every name of both keyboards on the smallest phones.
    for width, height in ((320, 568), (360, 640), (375, 667)):
        page.set_viewport_size({"width": width, "height": height})
        drawn(page)
        assert page.evaluate("""() => { const end = document.querySelector('.buses').getBoundingClientRect().bottom;
            return Array.from(document.querySelectorAll('.pad-name')).every(n => n.getBoundingClientRect().bottom <= end + 1); }"""), \
            f"{width}x{height}: a sound has no name in sight."
    # With large text the octave and its word stay whole, and the second tap of "Reset?" lands where the first one did.
    page.set_viewport_size({"width": 320, "height": 568})
    page.evaluate(ENLARGE)
    assert page.evaluate("""Array.from(document.querySelectorAll('.bus-bar, .rail .stepper .value'))
        .every(r => r.scrollHeight <= r.clientHeight + 4)"""), "Large text cuts the octave or the key."
    page.click("#tabPerform")
    octave = page.get_by_role("group", name="Octave for").first
    was = page.evaluate("app.state.buses[0].octave || 0")
    octave.get_by_label("Octave up").focus()
    page.keyboard.press("Enter")
    page.wait_for_function("was => app.state.buses[0].octave === was + 1", arg=was)
    assert page.evaluate("document.activeElement.getAttribute('aria-label')").startswith("Octave up"), "The focus jumped onto another control."
    drawn(page)  # The new state builds the keyboards again, and only what stands then has a place.
    box = octave.locator(".value").bounding_box()
    for _ in range(2):
        page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        page.wait_for_timeout(150)
    page.wait_for_function("app.state.buses[0].octave === 0")
    page.set_viewport_size({"width": 390, "height": 844})
    # A message never covers Stop, and a long one stays long enough to be read.
    rig.perform({"type": "play"})
    page.wait_for_function("Clock.playing() && !$('dock').hidden")
    page.evaluate("notify('Close and reopen Ableton Live once, then record. If this stays, open Third Hand on the PC.')")
    page.wait_for_timeout(2500)
    assert page.evaluate("""$('toast').classList.contains('show') &&
        $('toast').getBoundingClientRect().bottom <= $('play').getBoundingClientRect().top"""), "The message is gone, or covers Stop."
    rig.perform({"type": "stop"})
    # Tab stays inside the settings while the rare ones are closed.
    page.click("#cfgBtn")
    page.focus(".rare summary")
    page.keyboard.press("Tab")
    assert page.evaluate("$('dialog').contains(document.activeElement)"), "Tab left the dialog."
    page.keyboard.press("Escape")


def same_song(browser, base):
    """A song without its vocals is still that song: its settings stay open, and the part, the capo and the loop stay."""
    page = watch(browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True))
    page.set_default_timeout(5000)
    page.goto(base + "/")
    song_tab(page)
    page.locator(".pick", has_text="Northbound").click()
    page.wait_for_selector(".map .bar")
    assert page.evaluate("document.activeElement.id") == "songBack", "Opening a song lost the focus."
    if page.inner_text("#songState") == "Tap Play to start it":
        assert page.inner_text("#where") == "Starts with" and page.inner_text("#nowChord") == page.inner_text("#bar0 .in")
    tap(page, "#play")
    page.wait_for_function("$('songState').textContent === 'Playing' && !justTurned()")
    tap(page, "#play")
    page.wait_for_function("$('songState').textContent === 'Ready in Live'")
    chorus = page.locator('#sectionStrip [data-act="section"]', has_text="Chorus").first
    chorus.click()
    assert page.evaluate("document.activeElement.textContent").startswith("Chorus"), "The focus left the part."
    ring = "getComputedStyle(document.activeElement).outlineStyle + getComputedStyle(document.activeElement).outlineWidth"
    page.keyboard.press("Tab")
    page.keyboard.press("Shift+Tab")
    assert page.evaluate(ring) == "solid3px", "A chosen button hides its focus."
    part = page.evaluate("Song.part()")
    # Whoever counts in reads the chord and the part that come first.
    page.wait_for_function("!justTurned() && !$('record').disabled")
    page.focus("#record")
    page.keyboard.press("Enter")
    title(page, "Counting in")
    page.wait_for_function("document.activeElement.id === 'takeStop'")  # A keyboard goes on at Stop.
    label = page.evaluate("p => Array.from(document.querySelectorAll('.bar')).filter(b => +b.dataset.beat === p.start)[0].querySelector('.ch').textContent", part)
    page.wait_for_function("$('where').textContent === 'Count-in'")  # The chart draws a moment after the bar.
    coming = [page.inner_text("#nextChord"), page.inner_text("#nextPart")]
    assert coming == [label, "Chorus 1"], f"The count-in names {coming} instead of {label}."
    assert not page.inner_text("#takeLine"), "Beats left stands without its number."
    tap(page, "#takeStop")
    idle(page)
    page.wait_for_function("!$('repeat').disabled && !justTurned()")
    page.click("#repeat")
    page.wait_for_function("$('songState').textContent === 'Looping'")
    assert page.get_attribute("#repeat", "aria-pressed") == "true"
    page.wait_for_function("!justTurned()")
    tap(page, "#play")
    page.wait_for_function("$('songState').textContent === 'Ready in Live'")
    page.click("#tShift")
    page.click('#panel [data-act=capo][data-step="1"]')
    page.click("#tShift")
    reading = page.inner_text("#bar1 .in")
    page.click("#tSound")
    vocals, drums = (page.locator(f"#panel [data-act=mute][data-value={v}]") for v in ("vocals", "drums"))
    vocals.click()
    drums.click()  # At once, before the first one is made.
    page.wait_for_function("$('songState').textContent === 'Ready in Live' && !app.state.is_playing")
    page.wait_for_timeout(600)
    assert [b.get_attribute("aria-pressed") for b in (vocals, drums)] == ["true", "true"], "One of two quick taps got lost."
    drums.click()
    page.click("#tSound")
    page.wait_for_function("$('tSound').innerText.includes('Vocals off')")
    assert page.inner_text("#bar1 .in") == reading, "The capo is gone."
    now = page.evaluate("Song.part()")
    assert (now["start"], now["end"]) == (part["start"], part["end"]) and now["song"] != part["song"], "The chosen part is gone."
    # The parts by name also on a small and on a sideways phone, and All brings them back on a very low one.
    for width, height in ((320, 568), (667, 375), (844, 390)):
        page.set_viewport_size({"width": width, "height": height})
        drawn(page)
        assert chorus.is_visible(), f"{width}x{height}: no parts by name."
        assert not page.evaluate(OVERFLOW)
    page.set_viewport_size({"width": 568, "height": 320})
    page.click("[data-act=whole]")
    assert chorus.is_visible() and not page.evaluate(AWAY, ["#repeat", "[data-act=section]", "#nowChord"]), "A low phone hides the parts."
    chorus.click()
    assert page.locator("#railWave").is_visible() and page.evaluate("Song.part().start") == part["start"]
    page.set_viewport_size({"width": 390, "height": 844})
    # Takes belong to the song in Live. Another chart says whose they are.
    server.rig.perform({"type": "recordTake", "bars": 0})
    title(page, "Recording")
    page.wait_for_timeout(500)
    tap(page, "#takeStop")
    page.locator("#takeKeep").wait_for()
    page.focus("#takeKeep")
    tap(page, "#takeKeep")
    idle(page)
    page.click("#songBack")
    assert page.get_attribute(".row .do", "aria-label").split(" ", 1)[1] == page.locator(".row b").first.inner_text()
    page.locator(".pick", has_text="Harbour Lights").click()
    page.wait_for_function("Song.other()")
    opened(page, "#options", "#recPanel")
    assert page.inner_text("#takesOpen").startswith("Takes of Northbound")
    page.click("#takesOpen")
    assert page.inner_text("#dialogTitle") == "Takes of Northbound"
    page.keyboard.press("Escape")
    page.click("#options")
    server.rig.songs.do({"do": "close"})
    page.close()


def sounds_on(page, off=True):
    """Panic switched the sounds off, and later checks play them."""
    if off:
        page.wait_for_function("!app.state.tracks.some(t => t.arm)")
    for track in page.evaluate("app.state.buses.map(b => app.state.tracks.filter(t => t.bus === b.id)[0].index)"):
        server.rig.perform({"type": "setParam", "track": track, "param": "arm", "value": True})
    page.wait_for_function("app.state.tracks.some(t => t.arm)")


def slips(browser, base):
    """What a slip of the thumb must not cost, and ways that must not end nowhere."""
    rig = server.rig
    page = watch(browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True))
    page.set_default_timeout(5000)
    page.goto(base + "/")
    # A tap beside a dialog keeps what was typed, and Panic beside it works as ever.
    page.evaluate("openNotes({name: 'Verse', time: 0})")
    page.fill("#chart", "Dm7 G7")
    page.mouse.click(200, 820)
    at = page.locator("#panicBtn").bounding_box()
    for _ in range(2):
        page.mouse.click(at["x"] + at["width"] / 2, at["y"] + at["height"] / 2)
    sounds_on(page)
    assert page.locator("#backdrop.open").count() and page.input_value("#chart") == "Dm7 G7", "A slip lost what was typed."
    page.keyboard.press("Escape")
    # Settings open at once, however slow the PC is, and its late answer never opens them again.
    held = []
    page.route("**/api/health", held.append)
    page.click("#cfgBtn")
    assert page.locator("#backdrop.open").count(), "Settings wait for the PC."
    page.keyboard.press("Escape")
    until(lambda: held or page.evaluate("0"))
    with page.expect_response("**/api/health"):
        held.pop().continue_()
    drawn(page)
    assert not page.locator("#backdrop.open").count(), "Settings came back by themselves."
    page.unroute("**/api/health")
    page.click("#cfgBtn")
    page.wait_for_function("$('health').textContent === 'Live and this phone are connected.'")
    page.mouse.click(at["x"] + at["width"] / 2, at["y"] + at["height"] / 2)
    page.wait_for_function("!$('backdrop').classList.contains('open')")
    page.click("#panicBtn")  # The first tap closed the dialog and asked.
    sounds_on(page)
    # A long name stays inside its channel.
    page.click("#tabMix")
    page.wait_for_selector(".ch-strip")
    page.evaluate("app.state.tracks.forEach((t, i) => t.name = ['Electric Piano MKII', 'Synthesizer Strings'][i % 2]); render()")
    for width, height in ((390, 844), (844, 390), (568, 320)):
        page.set_viewport_size({"width": width, "height": height})
        assert page.evaluate("""Array.from(document.querySelectorAll('.ch-strip')).every(c => {
            const n = c.querySelector('.ch-name').getBoundingClientRect(), b = c.getBoundingClientRect();
            return n.left >= b.left - 1 && n.right <= b.right + 1; })"""), f"{width}x{height}: names of channels overlap."
    page.set_viewport_size({"width": 390, "height": 844})
    drawn(page)  # The page looks at its names once it has the new size.
    assert page.evaluate("""Array.from(document.querySelectorAll('.ch-name')).every(n => n.scrollHeight <= n.clientHeight + 1 && n.scrollWidth <= n.clientWidth + 1)
        && new Set(Array.from(document.querySelectorAll('.v-fader')).map(f => f.getBoundingClientRect().top)).size === 1"""), "A long name is cut, or its fader stands lower."
    # The channel in sight stays when all of them change their size.
    first = """box => { const b = document.querySelector(box).getBoundingClientRect();
        return Array.from(document.querySelectorAll(box + ' > *')).findIndex(c => {
            const r = c.getBoundingClientRect(); return r.right > b.left + 20 && r.bottom > b.top + 20; }); }"""
    page.evaluate("() => { const c = document.querySelector('.channels'); c.scrollLeft = c.children[2].offsetLeft - c.children[0].offsetLeft; }")
    before = page.evaluate(first, ".channels")
    for _ in range(2):
        page.locator(".ch-open").nth(before).click()
        page.wait_for_timeout(400)  # It scrolls only as far as the opened channel needs.
        assert before and page.evaluate(first, ".channels") == before, "The Mixer jumped to another channel."
    # An empty list can get another name or go again, and the PC's own page stays in the menu.
    song_tab(page)
    for step in ("[data-act=menu]", "[data-act=sets]"):
        page.click(step)
    page.fill("#songInput", "Fridya")
    page.click("#songLoad")
    page.wait_for_function("document.querySelector('#songInput').placeholder === 'Type a song'")
    page.wait_for_timeout(420)  # Rows that just appeared ignore a double tap.
    page.click("#songMenu")
    assert page.locator("[data-act=pcPanel]").count(), "This PC left the menu."
    page.click("[data-act=editSet]")
    page.click("[data-act=nameSet]")
    page.fill("#songInput", "Friday")
    page.keyboard.press("Enter")
    page.wait_for_function("document.querySelector('#lists .top b').textContent === 'Friday'")
    page.click("[data-act=deleteSet]")
    page.locator("[data-act=undoSet]").wait_for()
    page.wait_for_timeout(420)
    page.locator("[data-act=openList]").last.click()
    page.wait_for_function("document.querySelector('#songInput').placeholder === 'Type a song'")
    page.wait_for_timeout(420)
    rig.perform({"type": "stop"})
    page.close()


def asks_first(browser, base):
    """What can't be undone asks where it was tapped. A box of the browser would stop the page, its clock and Panic."""
    rig = server.rig
    before = {key: rig.data[key] for key in ("combos", "songs")}
    rig.perform({"type": "configure", "songs": [{"id": "s1", "name": "Old Town", "key": "", "bpm": 100, "sections": [
        {"id": "p1", "name": "Verse", "summary": "Suitcase", "armedNames": ["Suitcase"], "armedIndices": [0]}]}]})
    page = watch(browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True))
    page.set_default_timeout(5000)
    boxes, sent = [], []
    page.on("dialog", lambda d: (boxes.append(d.message), d.dismiss()))
    page.goto(base + "/")

    def keep(route):  # The PC of this check loses nothing.
        if route.request.method != "POST":
            return route.continue_()
        sent.append(route.request.post_data_json)
        route.fulfill(json={"ok": True})

    def question(button, name):
        sent.clear()
        page.locator(button).first.dblclick()
        assert not boxes, f"A box of the browser stopped the page: {boxes}"
        assert not sent, f"{button} deletes without a question, or a double tap answers it: {sent}"
        assert page.locator(button).all_inner_texts().count("Delete?") == 1 and page.locator(button).first.inner_text() == "Delete?"
        said = page.text_content("#newsSay") + page.evaluate("$('say') ? $('say').textContent : ''")
        assert f"Delete {name}" in said, f"Nobody hears the question about {name}: {said!r}"
        check(page, "asks-" + name)
        page.wait_for_function("button => document.querySelector(button).textContent !== 'Delete?'", arg=button)  # No answer is a no.
        assert not sent
        page.locator(button).first.click()
        page.wait_for_timeout(450)  # An answer counts from 0.4 s on.
        page.locator(button).first.click()
        until(lambda: sent or page.evaluate("0"))
        return sent[0]

    page.click("#cfgBtn")
    page.click("#rename")
    page.route("**/api/perform", keep)
    page.route("**/api/songs/pc", keep)
    names = [c["name"] for c in rig.data["combos"]]
    assert [c["name"] for c in question(".scene-del", names[0])["combos"]] == names[1:]
    sections(page)
    page.click("#partsTab")
    assert question(".part-del", "Verse")["songs"][0]["sections"] == []
    assert question(".song-row .scene-del", "Old Town") == {"type": "configure", "songs": []}
    page.click("#partsBack")
    page.click("#songMenu")
    page.click("[data-act=pcPanel]")
    row = page.locator("#lists .line", has=page.locator('[data-value^="remove:"]')).first
    assert "download it again" not in row.inner_text()
    page.locator('[data-value^="remove:"]').first.click()
    assert "download it again" in row.inner_text(), "Nobody says what Delete costs."
    page.wait_for_function("!document.querySelector('#lists').textContent.includes('Delete?')")
    gone = question('[data-value^="remove:"]', row.inner_text().split("\n")[0])
    assert (gone["do"], gone["wav"]) == ("remove", True) and gone["rendition"]

    # A file that replaces everything asks in a window of the page.
    sent.clear()
    page.click("#cfgBtn")
    page.locator("summary", has_text="More settings").click()
    rig_file = {"format": "stagerig-1", "combos": [], "songs": []}
    page.set_input_files("#rigFile", files=[{"name": "My rig.thirdhand.json", "mimeType": "application/json", "buffer": json.dumps(rig_file).encode()}])
    page.get_by_role("heading", name="Import rig").wait_for()
    assert not sent and not boxes, "The file replaced everything without a question."
    page.click("#importRig")
    until(lambda: sent or page.evaluate("0"))
    assert (sent[0]["type"], sent[0]["combos"], sent[0]["songs"]) == ("configure", [], [])
    page.wait_for_function("!$('backdrop').classList.contains('open')")
    rig.perform({"type": "configure", **before})
    page.close()


def by_finger(browser, base):
    """A tap on a phone leaves nothing behind: no button that still looks pressed, no page that loads again, no chord that the keyboard changed."""
    page = watch(browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True))
    page.set_default_timeout(5000)
    page.goto(base + "/")
    page.wait_for_selector(".pad")
    look = "button => { const s = getComputedStyle(document.querySelector(button)); return [s.backgroundColor, s.color, s.textDecorationLine].join(); }"

    def same(button, done):
        before = page.evaluate(look, button)
        page.tap(button)
        done()
        assert page.evaluate(look, button) == before, f"{button} still looks pressed after the tap."

    def closed():
        page.tap("#dlgClose")
        page.wait_for_function("!$('backdrop').classList.contains('open')")

    same("#cfgBtn", closed)
    same("#panicBtn", lambda: page.wait_for_function("!$('panicBtn').classList.contains('asking')"))
    same(".scene-item .scene-btn", lambda: page.wait_for_timeout(300))
    same("#camBtn", closed)
    band = watch(browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True))
    band.goto(base + "/band")
    for phone in (page, band):
        assert phone.evaluate("getComputedStyle(document.documentElement).overscrollBehaviorY") == "none", "Pulling down loads the page again."
    band.close()
    # The keyboard of a phone takes Dm7 for a word.
    plain = "field => { const f = document.querySelector(field); return [f.autocomplete, f.autocapitalize, f.getAttribute('autocorrect'), f.spellcheck]; }"
    for opens, field in (("openNotes({name: 'Verse', time: 0})", "#chart"), ("openNewSongDialog()", "#sKey")):
        page.evaluate(opens)
        assert page.evaluate(plain, field) == ["off", "none", "off", False], f"{field}: {page.evaluate(plain, field)}"
        closed()
    page.close()
    # With a mouse the button under it stands out, and it changes once more while it is held down.
    page = watch(browser.new_page(viewport={"width": 1366, "height": 768}))
    page.set_default_timeout(5000)
    page.goto(base + "/")
    page.wait_for_selector(".pad")
    looks = [page.evaluate(look, "#tabMix")]
    page.hover("#tabMix")
    looks.append(page.evaluate(look, "#tabMix"))
    page.mouse.down()
    looks.append(page.evaluate(look, "#tabMix"))
    page.mouse.up()
    assert len(set(looks)) == 3, f"Rest, mouse and press look like this: {looks}"
    page.close()


def kept(browser, base):
    """The capo and the part belong to the song, whoever changes it and wherever the phone stands."""
    rig, songs = server.rig, server.rig.songs
    page = watch(browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True))
    page.set_default_timeout(5000)
    page.goto(base + "/")
    song_tab(page)
    songs.do({"do": "play", "item": next(s["id"] for s in songs.home()["set"]["songs"] if s["title"] == "Northbound"), "go": "stop"})
    page.wait_for_function("$('songState') && $('songState').textContent === 'Ready in Live'")
    band = watch(browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True))
    band.goto(base + "/band")
    band.wait_for_selector(".map .bar")
    for phone in (page, band):
        phone.click("#tShift")
        while phone.inner_text("#panel [data-act=capo] + output") != "2":
            phone.click('#panel [data-act=capo][data-step="1"]')
        phone.click("#tShift")
    page.locator('#sectionStrip [data-act="section"]', has_text="Chorus").first.click()
    part, reading, theirs = page.evaluate("Song.part()"), page.inner_text("#bar1 .in"), band.inner_text("#bar1 .in")
    old = songs.active["rendition"]
    page.click("#tSound")
    page.click("#panel [data-act=mute][data-value=keys]")
    page.click("#songBack")  # Back in the list before it is made.
    until(lambda: songs.active and songs.active["rendition"] != old)
    page.wait_for_function("$('songChart').offsetParent && $('songState').textContent === 'Ready in Live'")  # It opens by itself.
    now = page.evaluate("Song.part()")
    assert now and (now["start"], now["end"], now["song"]) == (part["start"], part["end"], songs.active["rendition"]), "The part is gone."
    assert page.inner_text("#bar1 .in") == reading, "The capo is gone."
    band.wait_for_timeout(300)
    assert band.inner_text("#bar1 .in") == theirs, "The band lost its capo."
    band.close()

    # A chart that is only read neither stops the song that plays nor speaks for it.
    tap(page, "#play")
    page.wait_for_function("Clock.playing()")
    playing = songs.active["title"]
    page.click("#songBack")
    page.locator(".row", has_text="Paper Lanterns").locator(".pick").click()
    page.wait_for_function("Song.other()")
    if not page.evaluate("Song.part()"):  # Parts wait until the music stops.
        rig.perform({"type": "stop"})
        page.wait_for_function("!Clock.playing() && !justTurned()")
        page.locator('#sectionStrip [data-act="section"]').nth(1).click()
        rig.perform({"type": "play"})
        page.wait_for_function("Clock.playing() && !justTurned()")
    assert page.is_disabled("#record") and page.inner_text("#recordWhat") == "stop first" and page.inner_text("#playWhat") == playing
    page.click("#songStart")
    page.wait_for_function("$('songStart').textContent === 'Switch?'")
    page.click("#songStart")  # A double tap.
    assert songs.active["title"] == playing and rig.is_playing, "Reading a chart cost the music."
    page.wait_for_timeout(420)
    page.click("#songStart")
    until(lambda: songs.active and songs.active["title"] == "Paper Lanterns")
    tap(page, "#play")
    page.wait_for_function("!Clock.playing() && !justTurned()")

    # What was cancelled is not shown as muted, and two steps of bar 1 are two steps.
    page.click("#songBack")
    page.locator(".row", has_text="Borrowed Time").locator(".do").click()
    page.locator("[data-act=activate]").first.click()
    page.wait_for_function("$('songChart').offsetParent && $('songTitle').textContent === 'Borrowed Time'")  # It opens by itself.
    page.click("#tSound")
    drums = page.locator("#panel [data-act=mute][data-value=drums]")
    drums.click()
    until(lambda: songs.next and songs.next["phase"] == "prepared")
    assert drums.get_attribute("aria-pressed") == "true"
    songs.do({"do": "cancel", "id": songs.next["id"]})
    page.wait_for_function("""document.querySelector('#panel [data-value="drums"]').getAttribute('aria-pressed') === 'false'""", timeout=1000)
    wants = []
    page.on("request", lambda r: wants.append(json.loads(r.post_data)["want"]) if "change" in (r.post_data or "") else None)
    for what in ("[data-act=move][data-value='1']", "[data-act=move][data-value='1']", "[data-value=keys]"):
        page.click("#panel " + what)
    assert wants == [{"move": 1}, {"move": 2}, {"move": 2, "mute": ["keys"]}], wants
    page.wait_for_timeout(200)
    songs.do({"do": "cancel", "id": songs.next["id"]})
    rig.perform({"type": "stop"})
    songs.do({"do": "close"})
    page.close()


def stays_true(browser, base):
    """What the screen says is what happens: in a loop, at another tempo, on bad Wi-Fi and in both mixers."""
    rig, songs = server.rig, server.rig.songs
    page = watch(browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True))
    page.set_default_timeout(5000)
    page.goto(base + "/")
    song_tab(page)
    songs.do({"do": "play", "item": next(s["id"] for s in songs.home()["set"]["songs"] if s["title"] == "Northbound"), "go": "stop"})
    page.wait_for_function("$('songState') && $('songState').textContent === 'Ready in Live'")

    # A part that repeats: after its last bar comes its first one, on every phone. While it plays, the timeline says why it rests.
    band = watch(browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True))
    band.goto(base + "/band")
    band.wait_for_selector(".map .bar")
    strip = page.locator('#sectionStrip [data-act="section"]')
    strip.nth(1).click()  # It starts with another chord than the part behind it.
    whole = page.inner_text("#rangeText")
    page.click("#repeat")
    page.wait_for_function("Clock.playing() && app.state.looping")
    assert page.inner_text("#rangeText") == "Stop to change the part"
    first, behind = page.evaluate("""app.state.looping.map(b => document.querySelector('.map .bar[data-beat="' + b + '"] .ch').textContent)""")
    assert first != behind
    for phone in (page, band):
        phone.wait_for_function("app.state.looping[1] - Clock.read() < 2 && Clock.read() < app.state.looping[1]", timeout=30000)
        said = phone.evaluate("['nextChord', 'nextPart'].map(name => document.getElementById(name).textContent)")
        assert said == [first, "Again in 1 bar"], f"In a loop comes {first}, and the screen says {said}."
    band.close()

    # Neither a stray tap nor a double tap on a bar or on To start moves the music.
    at = page.evaluate("Clock.read()")
    for target, question in (("#songStart", "Restart?"), ("#bar1", "Jump?")):
        page.dblclick(target)
        assert question in page.inner_text(target), f"{target} did not ask."
    assert rig.is_playing and (page.evaluate("Clock.read()") > at or page.evaluate("app.state.looping")), "A double tap moved the music."
    page.click("#songStart")
    page.click("#tabMix")  # The question ends while another tab is open.
    page.wait_for_timeout(2700)
    assert not ERRORS, ERRORS
    page.click("#tabSong")
    page.wait_for_selector("#railWave")

    # Slow Wi-Fi: Stop works before the answer to an earlier tap is there. Lost Wi-Fi: Stop stays and says so.
    tap(page, "#play")
    page.wait_for_function("!Clock.playing() && !justTurned()")
    assert page.inner_text("#rangeText") == whole
    page.click('#sectionStrip [data-act="whole"]')
    held = []
    page.route("**/api/perform", lambda route: held.append(route) if "play" in route.request.post_data else route.continue_())
    with page.expect_request("**/api/perform"):
        page.evaluate("takeCommand('play')")
    rig.perform({"type": "play"})  # It arrived. Only its answer is late.
    page.wait_for_function("Clock.playing() && !justTurned()")
    page.click("#play")
    page.wait_for_function("!Clock.playing()")
    held[0].fulfill(json={"ok": True})
    page.unroute("**/api/perform")
    page.wait_for_function("!app.takeBusy && !justTurned() && !$('play').disabled")
    tap(page, "#play")
    page.wait_for_function("Clock.playing() && !justTurned()")
    page.evaluate("app.linkDown = true; updateTake()")
    page.route("**/api/perform", lambda route: route.abort())
    page.click("#play")
    page.wait_for_function("$('toast').textContent === GONE")
    page.unroute("**/api/perform")
    page.evaluate("app.linkDown = false; updateTake()")
    page.wait_for_function("!$('play').disabled")
    tap(page, "#play")
    page.wait_for_function("!Clock.playing() && !justTurned()")
    page.evaluate("app.state.connected = false")
    panic(page)
    page.wait_for_function("$('toast').textContent === 'Live is not answering. Stop it on the PC.'")
    page.evaluate("app.state.connected = true")
    sounds_on(page)

    # A slower tempo is one tap, and it shows once the settings are closed.
    page.click("#tSound")
    page.click("[data-act=speed][data-value=slow]")
    page.wait_for_function("Math.abs(app.state.tempo - 106.2) < .1")
    page.click("#tSound")
    assert "106 BPM" in page.inner_text("#tSound"), "Nothing says that the song is slower."
    page.click("#tSound")
    page.click("[data-act=speed][data-value=original]")
    page.wait_for_function("app.state.tempo === 118 && !$('tSound').textContent.includes('BPM')")
    page.click("#panel [data-act=followTempo]")
    page.wait_for_function("document.querySelector('[data-act=followTempo]').getAttribute('aria-pressed') === 'false'")
    page.click("#tSound")

    # The chart keeps its place under Song settings.
    page.hover("#map")
    page.mouse.wheel(0, 400)
    page.wait_for_selector("#tFollow")  # The player reads somewhere else now.
    page.wait_for_timeout(200)
    place = page.evaluate("$('map').scrollTop")
    assert place > 100
    page.click("#tSound")
    page.click("#tSound")
    assert abs(page.evaluate("$('map').scrollTop") - place) < 2, "The chart jumped."

    # A channel opens in its place, and the focus stays at the button that opened it.
    page.click("#tabMix")
    button = page.locator(".ch-strip .ch-open").nth(1)
    for width, height in ((320, 568), (844, 390), (390, 844)):
        page.set_viewport_size({"width": width, "height": height})
        button.click()
        page.wait_for_function("document.querySelectorAll('.ch-list [role=slider]').length > 2")
        assert page.evaluate("document.activeElement.textContent") == "Close"
        look(page, f"channel-open-{width}")
        button.click()
        assert page.evaluate("document.activeElement.className").startswith("ch-btn ch-open") and not page.locator(".ch-list").count()
    # Sideways the Mixer still says which sounds are on.
    for width, height in ((844, 390), (667, 375), (568, 320)):
        page.set_viewport_size({"width": width, "height": height})
        assert page.locator(".ch-strip.on .ch-bus").first.inner_text().startswith("On / "), f"{width}x{height}: On is hidden."
        assert page.evaluate("Math.min(...Array.from(document.querySelectorAll('.v-fader')).map(f => f.clientHeight))") >= 90
    rig.perform({"type": "stop"})
    songs.do({"do": "close"})
    page.close()


# The pads that a finger can't hit well, or that stand below the edge of the screen.
SMALL_PADS = """() => { const room = document.querySelector('.buses').getBoundingClientRect();
    return Array.from(document.querySelectorAll('.pad')).map(p => [p.textContent, p.getBoundingClientRect()])
        .filter(([, r]) => r.height < 56 || r.top < room.top - 1 || r.bottom > room.bottom + 1)
        .map(([name, r]) => name + ' ' + Math.round(r.height) + ' high at ' + Math.round(r.top)); }"""


def stage_transport(browser, base):
    """Stage plays and records by itself: all of the song in Live, whatever is chosen or read on Songs."""
    songs = server.rig.songs
    page = watch(browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True))
    page.set_default_timeout(5000)
    page.goto(base + "/")
    sent = []
    page.on("request", lambda r: sent.append(r.post_data_json) if r.url.endswith("/api/perform") else None)
    songs.do({"do": "play", "item": next(s["id"] for s in songs.home()["set"]["songs"] if s["title"] == "Northbound"), "go": "stop"})
    page.click("#tabSong")
    page.wait_for_function("$('songState') && $('songState').textContent === 'Ready in Live'")
    page.locator('#sectionStrip [data-act="section"]', has_text="Chorus").first.click()
    page.click("#options")
    assert page.inner_text("#playText") == "Play once"
    assert page.get_by_role("region", name="Record settings").get_by_role("button", name="Metronome").is_visible()

    page.click("#tabPerform")
    assert page.locator("#dock button:visible").all_inner_texts() == ["Camera\nOff", "Play\nNorthbound", "Record"]
    assert page.is_hidden("#recPanel") and page.is_hidden("#planLine"), "Record settings of Songs stand on Stage."
    tap(page, "#play")
    page.wait_for_function("Clock.playing()")
    assert sent[-1] == {"type": "play"} and not page.evaluate("app.state.looping"), f"Stage plays a part: {sent[-1]}"
    assert page.locator("#dock button:visible").all_inner_texts() == ["Camera\nOff", "Stop\nNorthbound", "Record\nstop first"]
    assert page.is_disabled("#record")
    tap(page, "#play")
    page.wait_for_function("!Clock.playing()")

    assert page.is_visible(".tip")
    tap(page, "#record")
    title(page, "Recording", 15000)
    assert (sent[-1]["type"], sent[-1]["part"]) == ("recordTake", None), "Stage records the part that is chosen on Songs."
    assert page.is_hidden("#dock")
    assert page.get_by_role("region", name="Your take").get_by_role("button", name="Stop").is_visible()
    tap(page, "#takeStop")
    title(page, "Keep this take?", 20000)
    # The question about the take needs the room that the first hint has.
    assert page.is_hidden(".tip")
    assert not page.evaluate(SMALL_PADS), f"While a take waits: {page.evaluate(SMALL_PADS)}"
    tap(page, "#takeRedo")
    title(page, "Recording", 15000)
    tap(page, "#takeStop")
    title(page, "Keep this take?", 20000)
    tap(page, "#takeKeep")
    idle(page)
    page.wait_for_function("$('toast').textContent === 'Take kept. Find it on Songs, in Record settings.'")

    # A song that is only read on Songs is not the one that Stage plays.
    page.click("#tabSong")
    page.wait_for_selector("#recPanel")
    assert page.is_visible("#from") and "Chorus" not in page.inner_text("#takeHelp"), "The list records a part that it doesn't show."
    page.wait_for_timeout(450)  # The second tap of a double tap opens nothing.
    page.locator("#lists .pick", has_text="Paper Lanterns").first.click()
    page.wait_for_function("Song.other()")
    assert page.inner_text("#playWhat") == "Paper Lanterns"
    page.click("#tabPerform")
    assert page.inner_text("#playWhat") == "Northbound"

    # The pads have room beside all of it, also on the smallest phone and sideways.
    for width, height in ((320, 568), (390, 844), (568, 320), (640, 320), (740, 300), (844, 390)):
        page.set_viewport_size({"width": width, "height": height})
        drawn(page)
        assert not page.evaluate(SMALL_PADS), f"{width}x{height}: {page.evaluate(SMALL_PADS)}"
    page.set_viewport_size({"width": 390, "height": 844})
    page.close()


def stage_camera(browser, base):
    """The camera's button on Stage says how the camera phone is, and no news of it moves a pad."""
    page = watch(browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True))
    page.set_default_timeout(5000)
    page.goto(base + "/")
    page.wait_for_selector(".pad")
    before = page.locator(".pad").first.bounding_box()
    away = "The camera phone is not connected."
    for told, name in ((None, "Camera Off"), ({"ready": True, "here": True, "format": "4K 30"}, "Camera Ready 4K 30"),
                       ({"ready": True, "here": True, "format": "Full HD 30"}, "Camera Ready Full HD 30"), ({"ready": True}, "Camera Ready"),
                       ({"here": False, "text": away}, "Camera Connect"), ({"here": True, "text": "The camera phone is full."}, "Camera Check")):
        page.evaluate("""c => { app.state.camera = c && Object.assign({ready:false, text:'', film:'', state:'', take:0, cover:null}, c);
            updateTake(); }""", told)
        assert page.get_by_role("button", name=name, exact=True).is_visible(), page.inner_text("#camBtn")
        assert page.locator(".pad").first.bounding_box() == before, f"{name} moved the pads."
        assert page.inner_text("#camWhat").count(" ") <= 1, f"{name}: half of the picture's name may stand in a hidden row."
        # What needs a look stands out. A camera that is off needs none.
        bright = page.evaluate("getComputedStyle($('camWhat')).color !== getComputedStyle($('camBtn')).color")
        assert bright == (name in ("Camera Connect", "Camera Check")), name
    page.click("#camBtn")
    page.wait_for_function("$('backdrop').classList.contains('open') && $('camText')")
    page.keyboard.press("Escape")
    page.click("#tabSong")
    assert page.is_hidden("#camBtn") and page.is_visible("#options")
    # Without Live there is one thing to do on Stage, and this is neither.
    page.click("#tabPerform")
    page.evaluate("app.state.connected = false; render()")
    assert page.is_hidden("#dock")
    page.close()


def camera_sheet(browser, base):
    """How the camera phone gets here, on one sheet. Record brings it by itself when that phone isn't ready, and it goes by itself when it is."""
    rig = server.rig
    page = watch(browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True))
    page.set_default_timeout(5000)
    page.goto(base + "/")
    page.wait_for_selector(".pad")
    page.evaluate(SENT)
    sheet, title, skip = page.locator("#dialog"), page.locator("#dialogTitle"), page.locator("#camSkip")
    is_open = "$('backdrop').classList.contains('open')"

    def sent():
        return page.evaluate("sent.splice(0).map(s => [s.type, s.film])")

    # Who has no camera never sees the sheet.
    tap(page, "#record")
    page.wait_for_timeout(100)
    assert [kind for kind, _ in sent()] == ["recordTake"] and not page.evaluate(is_open)
    page.wait_for_function("!app.takeBusy")

    # By hand: the code, the address and the PIN. For an iPhone the code of its three steps, at the same place.
    rig.camera = server.DemoCamera(rig)
    rig.camera.comes = float("inf")
    rig.camera.trouble = lambda: ""  # It is on, but no phone was ever there, or somebody has closed its page. Then nobody waits for a video.
    rig._schedule_broadcast()
    page.wait_for_function("$('camWhat').textContent === 'Connect'")
    tap(page, "#record")
    page.wait_for_timeout(100)
    assert [kind for kind, _ in sent()] == ["recordTake"] and not page.evaluate(is_open), "The sheet asks somebody who doesn't use the camera."
    page.wait_for_function("!app.takeBusy")
    nobody = rig.camera.trouble
    rig.camera.trouble = lambda: "" if rig.camera.here() else max(TROUBLE.values(), key=len)  # The longest sentence it can say.
    rig._schedule_broadcast()
    page.wait_for_function("app.state.camera.text")
    page.click("#camBtn")
    code = "want => $('camCode').naturalWidth > 0 && $('camCode').getAttribute('src').includes(want)"
    page.wait_for_function(code, arg="/code.svg")
    told = page.evaluate("fetch('/api/camera').then(r => r.json())")
    assert title.inner_text() == "Camera phone" and page.inner_text("#camText") == told["text"]
    assert page.inner_text("#camUrl") == told["url"] and page.inner_text("#camPin").replace("\u00a0", "") == told["pin"]
    assert skip.is_hidden() and page.is_visible("#camOff")

    def fits():
        """Everything is in sight without scrolling, also on a small phone that is held sideways. Panic and Stop stay in reach beside it."""
        for width, height in ((390, 844), (320, 568), (844, 390), (667, 375), (568, 320), (1280, 800)):
            page.set_viewport_size({"width": width, "height": height})
            drawn(page)
            assert page.evaluate("$('dialog').scrollHeight <= $('dialog').clientHeight + 1"), f"The camera sheet scrolls at {width}x{height}."
            covered = page.evaluate("""() => ['panicBtn', 'play'].filter(id => {
                const sheet = $('dialog').getBoundingClientRect(), at = $(id).getBoundingClientRect(), x = at.left + at.width / 2, y = at.top + at.height / 2;
                return x > sheet.left && x < sheet.right && y > sheet.top - 4 && y < sheet.bottom + 4; })""")
            assert not covered, f"The camera sheet covers {covered} at {width}x{height}."
        page.set_viewport_size({"width": 390, "height": 844})
    for name, code_of, address in (("code", "/code.svg", told["url"]), ("iphone", "/setup.svg", told["setup"])):
        page.wait_for_function(code, arg=code_of)
        assert page.inner_text("#camUrl") == address and page.is_visible("#camPin") == (name == "code")
        profile = page.locator("#camProfile")
        assert profile.is_visible() == (name == "iphone")
        if name == "iphone":  # As a download an iPhone would only put it away. The demo has none, and says so.
            assert profile.get_attribute("href") == "/third-hand.mobileconfig" and profile.get_attribute("download") is None
            page.wait_for_timeout(400)
            profile.click()
            page.wait_for_function("$('toast').textContent === 'The demo has no profile.'")
        look(page, "camera-" + name)
        fits()
        page.click("#camNew")
    page.wait_for_function(code, arg="/code.svg")
    # It opens where it was tapped, and the second tap of a double tap hits nothing that stands there now.
    spot, what = page.locator("#camSide").bounding_box(), page.locator("#camOff")
    assert what.is_visible()
    for side in (.25, .75):
        page.evaluate("$('toast').textContent = ''")
        page.wait_for_timeout(400)
        for _ in range(2):
            page.touchscreen.tap(spot["x"] + spot["width"] * side, spot["y"] + spot["height"] / 2)
        page.wait_for_function(code, arg="/setup.svg")
        assert not page.inner_text("#toast"), "A double tap opened the profile."
        now = page.locator("#camSide").bounding_box()
        assert abs(now["y"] - spot["y"]) < 22 and what.is_visible(), f"The buttons moved from {spot['y']} to {now['y']}."
        page.wait_for_timeout(400)
        page.click("#camNew")
        page.wait_for_function(code, arg="/code.svg")
    # What the last test found stands here, but never in the sheet that Record brings.
    rig.camera.window = lambda: dict(server.DemoCamera.window(rig.camera), test={"state": "short", "lines": ["The video ends at 0:03.", "It came in pieces."]})
    page.wait_for_function("$('camLines').children.length === 2")
    page.keyboard.press("Escape")
    assert not page.evaluate(is_open)

    # Record with that camera: nothing is recorded yet, and the second tap of a double tap does nothing.
    where = page.locator("#record").bounding_box()
    page.wait_for_function("!justTurned() && Date.now() - app.takeSince >= 400")
    page.touchscreen.tap(where["x"] + where["width"] / 2, where["y"] + where["height"] / 2)
    page.touchscreen.tap(where["x"] + where["width"] / 2, where["y"] + where["height"] / 2)
    page.evaluate("$('camSkip').click(); $('dlgClose').click()")
    page.wait_for_function(code, arg="/code.svg")
    assert page.evaluate(is_open) and not sent() and title.inner_text() == "The camera is not ready", title.inner_text()
    mixed = page.evaluate("""() => new Promise(done => { let count = 0; const end = performance.now() + 1700;
        (function frame() { count += Number($('camType').hidden); performance.now() < end ? requestAnimationFrame(frame) : done(count); })(); })""")
    assert not mixed, "The sheet before this one still draws into it."
    assert page.is_hidden("#camOff") and page.is_hidden("#camTest") and not page.inner_text("#camLines"), page.inner_text("#camLines")
    del rig.camera.window
    look(page, "camera-record")
    fits()
    page.click("#camNew")
    page.wait_for_function(code, arg="/setup.svg")
    fits()
    sheet.get_by_role("button", name="Cancel").click()
    assert not page.evaluate(is_open) and not sent()
    # The phone comes back: the sheet goes and says so. The next tap records with it.
    tap(page, "#record")
    page.wait_for_function(is_open)
    rig.camera.comes = 0
    page.wait_for_function(f"{is_open} && $('camText').textContent.startsWith('Ready to film.') && $('camCode').hidden && $('camSkip').hidden")
    assert title.inner_text() == "The camera is ready"
    page.wait_for_function(f"!{is_open} && $('toast').textContent === 'Camera ready. Tap Record.'")
    page.wait_for_function("$('camWhat').textContent.replace('\\u00a0', ' ') === 'Ready 4K 30'")
    # Opened by hand it stays, for the test and to turn the camera off. The window on the PC also names the folder and the room on its disk.
    rig.camera.window = lambda: dict(server.DemoCamera.window(rig.camera), disk="30.7 GB are free there.")
    page.click("#camBtn")
    page.wait_for_function("$('camTest').checkVisibility() && $('camText').textContent.startsWith('Ready to film.')")
    assert page.inner_text("#camText") == "Ready to film. It films in 4K (3840 × 2160) at 30 pictures a second.", page.inner_text("#camText")
    del rig.camera.window
    gaps = page.evaluate("""() => { const at = Array.from(document.querySelectorAll('.pair .how > *')).map(e => e.getBoundingClientRect()).filter(r => r.height);
        return at.slice(1).map((r, i) => Math.round(r.top - at[i].bottom)); }""")
    assert gaps == [12, 12], f"The rows of the ready camera stand {gaps} px apart."
    page.wait_for_timeout(1700)
    assert page.evaluate(is_open)
    page.keyboard.press("Escape")
    tap(page, "#record")
    page.wait_for_function("sent.length && !app.takeBusy")
    assert sent() == [["recordTake", True]]
    # It is gone again. Record without it is one tap, and that answer counts until it is back.
    rig.camera.comes = float("inf")
    page.wait_for_function("$('camWhat').textContent === 'Connect'")
    page.evaluate("""() => { const ask = request; window.late = 300; request = (url, ...more) => url === '/api/camera' && late ?
        new Promise(done => setTimeout(done, late)).then(() => ask(url, ...more)) : ask(url, ...more); }""")
    tap(page, "#record")
    page.wait_for_function(is_open)
    drawn(page)
    box = "$('camSkip').getBoundingClientRect().top"
    before, words = page.evaluate(box), page.inner_text("#camText")
    page.wait_for_function(code, arg="/code.svg")
    page.wait_for_function("$('camUrl').checkVisibility({visibilityProperty: true})")
    assert abs(page.evaluate(box) - before) <= 1 and page.inner_text("#camText") == words, "The button moved after the sheet had opened."
    page.evaluate("late = 0")
    page.wait_for_timeout(400)
    skip.click()
    page.wait_for_function("sent.length && !app.takeBusy")
    assert sent() == [["recordTake", False]] and not page.evaluate(is_open)
    tap(page, "#record")
    page.wait_for_function("sent.length && !app.takeBusy")
    assert sent() == [["recordTake", False]] and not page.evaluate(is_open)
    # Its page is closed: nobody waits for a video. After a new start the PC knows of no camera, but this phone remembers the one it had.
    trouble = rig.camera.trouble
    rig.camera.comes = 0
    page.wait_for_function("app.state.camera.ready")
    rig.camera.comes, rig.camera.trouble = float("inf"), nobody
    rig.camera.window = lambda: {"on": True, "here": False, "ready": False, "error": "", "test": None, "text": "Scan the code with the phone that will film."}
    rig._schedule_broadcast()
    page.wait_for_function("!app.state.camera.ready && !app.state.camera.text")
    tap(page, "#record")
    page.wait_for_function("sent.length && !app.takeBusy")
    assert sent() == [["recordTake", True]] and not page.evaluate(is_open)
    camera, rig.camera = rig.camera, None  # Turned off and on again: now somebody wants it.
    rig._schedule_broadcast()
    page.wait_for_function("app.state.camera === null")
    rig.camera = camera
    rig._schedule_broadcast()
    page.wait_for_function("app.state.camera")
    tap(page, "#record")
    page.wait_for_function(is_open)
    sheet.get_by_role("button", name="Cancel").click()
    page.reload()
    page.wait_for_function("app.state.camera && $('camWhat').textContent === 'Connect'")
    page.evaluate(SENT)
    tap(page, "#record")
    page.wait_for_function(is_open)
    page.wait_for_function(code, arg="/code.svg")
    assert not sent() and title.inner_text() == "The camera is not ready" and page.inner_text("#camText") == rig.camera.window()["text"], page.inner_text("#camText")
    fits()
    sheet.get_by_role("button", name="Cancel").click()
    del rig.camera.window
    rig.camera.comes, rig.camera.trouble = 0, trouble
    rig._schedule_broadcast()
    page.wait_for_function("app.state.camera.ready")
    rig.camera.comes = float("inf")
    page.wait_for_function("!app.state.camera.ready")
    # Redo asks the same way, and a take that somebody else starts takes the sheet away, so Stop can be reached.
    page.evaluate("app.takeSince = 0; takeCommand('retake')")
    page.wait_for_function(is_open)
    assert not sent()
    page.wait_for_timeout(400)
    skip.click()
    page.wait_for_function("sent.length && !app.takeBusy")
    assert sent() == [["retake", False]]
    page.evaluate("app.noCamera = false; app.takeSince = 0; takeCommand('recordTake')")
    page.wait_for_function(is_open)
    page.evaluate(f"({NEWS})(s => {{ s.take = 'countIn'; s.count_in = 2; }})")
    page.wait_for_function(f"!{is_open}")
    page.reload()
    page.wait_for_selector(".pad")
    page.evaluate(SENT)

    # It was ready, but it did not start. The phone that tapped gets the reason and the two ways on, and the sheet stays.
    rig.camera.comes = 0
    page.wait_for_function("app.state.camera && app.state.camera.ready")
    tap(page, "#record")
    page.wait_for_function("sent.length && !app.takeBusy")
    why = "The camera did not start in time."
    page.evaluate(f"why => ({NEWS})(s => {{ s.film_failed = why; }})", why)
    page.wait_for_function(f"why => {is_open} && $('camText').textContent === why", arg=why)
    page.wait_for_timeout(1700)  # Longer than one look at the camera.
    assert page.evaluate(is_open) and page.inner_text("#camText") == why and page.is_hidden("#camCode")
    sent()
    sheet.get_by_role("button", name="Cancel").click()
    page.wait_for_function("sent.length")
    assert sent() == [["stopTake", None]] and not page.evaluate(is_open)
    page.reload()
    page.wait_for_selector(".pad")
    page.evaluate(f"why => ({NEWS})(s => {{ s.film_failed = why; }})", why)
    drawn(page)
    assert not page.evaluate(is_open) and page.inner_text("#takeLine") == why  # Another phone has it in its take bar.
    page.evaluate(f"({NEWS})(s => {{ s.film_failed = ''; }})")

    # What a ready camera can't do better is no problem. It stands beside the record settings.
    page.click("#tabSong")
    rig.camera.comes, rig.camera.trouble = 0, lambda: "Camera ready. This camera can't do 4K."
    rig._schedule_broadcast()
    page.wait_for_function("app.state.camera.ready && app.state.camera.text")
    drawn(page)
    assert page.is_hidden("#planLine"), page.inner_text("#planLine")
    page.click("#options")
    assert "This camera can't do 4K." in page.inner_text("#planLine") and page.is_hidden("#planAct"), page.inner_text("#planLine")
    page.click("#options")
    # On Songs one line says what is wrong, with the way to the sheet. It asks the PC only while somebody looks.
    rig.camera.comes, rig.camera.trouble = float("inf"), trouble
    rig._schedule_broadcast()
    page.wait_for_function("!$('planLine').hidden")
    wide = page.evaluate("[$('takeHelp'), $('planAct'), $('planLine')].map(e => e.getBoundingClientRect().width)")
    assert wide[1] < 110 and wide[0] + wide[1] > wide[2] - 20, f"Text, button and line are {wide} px wide."
    gap = page.evaluate("""() => { const words = document.createRange(); words.selectNodeContents($('takeHelp'));
        return $('planAct').getBoundingClientRect().left - words.getBoundingClientRect().right; }""")
    assert gap >= 8, f"The words end {gap} px before the button."
    page.get_by_role("button", name="Connect", exact=True).click()
    page.wait_for_function(code, arg="/code.svg")
    page.evaluate(HIDDEN, True)
    page.wait_for_timeout(1700)
    asked = []
    page.on("request", lambda r: r.url.endswith("/api/camera") and asked.append(r))
    page.wait_for_timeout(1700)
    assert not asked, "It asks the PC while nobody sees it."
    page.evaluate(HIDDEN, False)
    page.keyboard.press("Escape")
    assert page.evaluate("document.activeElement.id") == "planAct"
    # With large text the title has its room, and no news of the camera moves a pad.
    page.click("#tabPerform")
    page.evaluate(ENLARGE)
    page.set_viewport_size({"width": 320, "height": 568})
    drawn(page)
    pad, row = page.locator(".pad").first.bounding_box(), page.locator("#dock").bounding_box()
    rig.camera.comes = 0
    page.wait_for_function("$('camWhat').textContent.startsWith('Ready')")
    drawn(page)
    assert page.locator(".pad").first.bounding_box() == pad and page.locator("#dock").bounding_box() == row, "The ready camera moved the page."
    rig.camera.comes = float("inf")
    page.wait_for_function("$('camWhat').textContent === 'Connect'")
    page.evaluate("app.noCamera = false; app.takeSince = 0; takeCommand('recordTake')")
    drawn(page)
    over = page.evaluate("""() => { const head = document.querySelector('.dialog-head').getBoundingClientRect(), title = $('dialogTitle').getBoundingClientRect();
        return [title.top - head.top, head.bottom - title.bottom]; }""")
    assert min(over) >= 0, f"The title stands {over} px outside of its row."
    page.keyboard.press("Escape")
    rig.camera = None
    rig._schedule_broadcast()
    page.wait_for_function("app.state.camera === null && $('planLine').hidden")
    page.close()


def safety(browser, base):
    """While something runs, Stop is one tap away wherever the player is, and nothing that can't be taken back can happen by a slip."""
    rig = server.rig
    page = watch(browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True))
    page.set_default_timeout(5000)
    page.goto(base + "/")
    page.wait_for_selector(".pad")
    runs, is_open = "Clock.playing() && !justTurned()", "$('backdrop').classList.contains('open')"

    def beside(selector):
        """A tap on what stands dark behind an open dialog."""
        page.wait_for_timeout(420)
        box = page.locator(selector).bounding_box()
        page.touchscreen.tap(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)

    # A dialog darkens the page, but Stop goes on working. While nothing plays, that place is Play, and there a tap only closes.
    page.click("#cfgBtn")
    page.evaluate(SENT)
    beside("#play")
    assert not page.evaluate(is_open) and page.evaluate("sent.splice(0)") == []
    page.reload()
    page.wait_for_selector(".pad")
    for typed in (False, True):
        rig.perform({"type": "play"})
        page.wait_for_function(runs)
        page.evaluate("openSaveSceneDialog()")
        if typed:
            page.fill("#scName", "Bridge")
        beside("#play")
        page.wait_for_function("!app.state.is_playing")
        assert page.evaluate(is_open) == typed and (not typed or page.input_value("#scName") == "Bridge")
    page.keyboard.press("Escape")

    # The camera can't be turned off while it films, or while its video is still coming in.
    rig.camera = server.DemoCamera(rig)
    rig.camera.comes, rig.camera.SENDS, rig.camera.STEP = 0, 1000, .01
    rig._schedule_broadcast()
    page.wait_for_function("app.state.camera && app.state.camera.ready")
    off = page.locator("#camOff")

    def turns_off(why):
        page.click("#camBtn") if page.is_visible("#camBtn") else page.evaluate("openCameraDialog()")
        off.wait_for(state="visible")
        page.wait_for_function("why => ($('camStay').hidden ? '' : $('camStay').textContent) === why", arg=why)
        assert off.is_disabled() == bool(why) and off.get_attribute("aria-describedby") == "camStay"
        assert page.is_disabled("#camTest") == bool(why)  # A test would need the same phone.
        page.keyboard.press("Escape")
    turns_off("")
    page.evaluate("perform({type:'recordTake', bars:0, from:'start', clapper:false, film:true})")
    page.wait_for_function("app.state.camera.state === 'filming'")
    turns_off("It films now. Stop the take first.")
    page.wait_for_timeout(1000)
    page.evaluate("perform({type:'stopTake'})")
    page.wait_for_function("app.state.camera.state === 'sending'")
    turns_off("The video of the last take is still coming in.")
    rig.camera.SENDS = .01
    page.wait_for_function("app.state.camera.cover && app.state.camera.cover.state === 'ready'")
    turns_off("")

    # The preview has no row at the bottom, until something plays.
    page.evaluate("if ($('cover').hidden) { Cover.open(); updateTake(); }")
    page.evaluate("perform({type:'keepTake'})")
    page.wait_for_function("app.state.take === 'idle'")
    page.wait_for_function("!$('dock').checkVisibility() && $('cover').checkVisibility()")
    rig.perform({"type": "play"})
    page.wait_for_function(runs)
    page.wait_for_timeout(420)
    there = page.locator("#dock button:visible").all_inner_texts()
    assert len(there) == 1 and there[0].startswith("Stop\n"), there
    look(page, "preview-stop")
    page.click("#play")
    page.wait_for_function("!app.state.is_playing && !$('dock').checkVisibility()")
    assert page.is_visible("#cover")
    page.click("#coverClose")
    page.wait_for_function("$('camBtn').checkVisibility() && $('record').checkVisibility() && $('playText').textContent === 'Play'")
    camera_gone(page)

    # Undo takes a track back. Live can't do that while it records, so the button says so in its own place.
    page.click("#tabMix")
    page.evaluate(f"({NEWS})(s => {{ s.undo = {{on: true, id: 7, text: 'Delete Warm Pad'}}; }})")
    undo = page.locator("#undoLive")
    page.wait_for_function("$('undoLive').textContent.includes('Warm Pad')")
    assert undo.is_enabled() and undo.inner_text() == "Undo\nDelete Warm Pad"
    page.evaluate(f"({NEWS})(s => {{ s.recording = true; s.is_playing = true; }})")
    drawn(page)
    assert undo.is_disabled() and undo.inner_text() == "Undo\nStop the recording first"
    page.close()


def health(browser, base):
    """Settings say in the player's words what is wrong, the worst first, and nothing that only a technician can use."""
    page = watch(browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True))
    page.set_default_timeout(5000)
    page.goto(base + "/")
    page.wait_for_selector(".pad")
    page.wait_for_function("app.sseOk")
    well = page.evaluate("fetch('/api/health').then(r => r.json())")
    well.update(status="healthy", why=[], demo=False)
    well["internet_probe"] = {"status": "ok", "text": "", "checked_ts": None}
    fine, late = "Live and this phone are connected.", "Changes reach this phone a moment late."
    away, no_net = "The camera phone does not answer.", "No internet on the PC. Saved songs still work."
    closed, again = "Ableton Live doesn’t answer. Open it on the PC.", "Close Ableton Live and open it again to finish the update."
    old = "Close Ableton Live and open it again, so that it loads Third Hand."
    hangs, failed = "Third Hand on the PC hangs. Close it there and open it again.", "Something failed on the PC at 15:32. If something doesn’t work, close Third Hand there and open it again."

    def says(told, *lines):
        def answer(route):
            if told is None:
                return route.abort()
            route.fulfill(json=told)
        page.route("**/api/health", answer)
        page.click("#cfgBtn")
        page.wait_for_function("want => $('health').innerText === want", arg="\n".join(lines))
        assert page.is_visible("#health")
        page.keyboard.press("Escape")
        page.unroute("**/api/health")
    says(well, fine)
    says({**well, "status": "degraded", "why": ["error"], "last_error_ts": "2026-12-25T15:32:10"}, failed)
    says({**well, "why": ["error"], "last_error_ts": "2026-12-25T15:32:10", "internet_probe": {"status": "offline", "text": no_net}}, no_net)
    says({**well, "camera_link": {"status": "waiting", "text": away, "port": 8767}}, away)
    says({**well, "ableton_osc": {**well["ableton_osc"], "state": "restart_live"}, "why": ["error"], "last_error_ts": None}, again)
    says({**well, "ableton_osc": {**well["ableton_osc"], "state": "old"}}, old)
    page.evaluate("app.sseOk = false; app.state.storage_error = 'Your saved rig is damaged.'")
    says({**well, "status": "down", "why": ["error", "no_live", "stuck", "storage"], "internet_probe": {"status": "offline", "text": no_net}},
         hangs, "Your saved rig is damaged.", closed, late, no_net)
    # A PC that was not updated yet knows less, and one that doesn't answer nothing.
    page.evaluate("app.sseOk = true; app.state.storage_error = ''")
    before = {"status": "degraded", "osc_connected": False, "buses": 2, "tracks": 8, "metrics": {"osc_tx": 4, "osc_rx": 2}, "last_live_error": None}
    says(before, closed)
    says({**before, "osc_connected": True}, fine)
    page.evaluate("GONE = 'The PC is away.'")
    says(None, "The PC is away.")
    # The pages that wait for Live say what helps, without a word of a technician.
    page.click("#tabMix")
    for connected, words in ((True, "No tracks yet"), (False, "Waiting for Ableton Live")):
        page.evaluate(f"on => ({NEWS})(s => {{ s.connected = on; s.tracks = []; s.mix_tracks = []; }})", connected)
        page.wait_for_function("words => $('workspace').textContent.includes(words)", arg=words)
    page.close()


def full_screen(browser, base):
    """Full screen is one button. Where a page can't have it, one line says what helps, and from the Home Screen there is nothing to do."""
    none = "delete Element.prototype.requestFullscreen; delete Element.prototype.webkitRequestFullscreen;"
    iphone = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.5 Mobile/15E148 Safari/604.1"
    share = "For full screen, tap Share, then Add to Home Screen."
    for agent, script, says in ((iphone, none, share), (None, none, "This browser has no full screen."), (iphone, none + "navigator.standalone = true", "")):
        context = browser.new_context(user_agent=agent, viewport={"width": 390, "height": 844}, has_touch=True)
        page = watch(context.new_page())
        page.set_default_timeout(5000)
        page.add_init_script(script)
        page.goto(base + "/")
        page.wait_for_selector(".pad")
        button = page.get_by_role("button", name="Full screen")
        assert button.is_visible() == bool(says), f"The button for full screen: {says or 'from the Home Screen'}"
        if says:
            button.click()
            page.wait_for_function("words => $('toast').textContent === words", arg=says)
            assert button.get_attribute("aria-pressed") == "false"
        else:  # The others share its room, at every size and with large text.
            for width, height in ((390, 844), (320, 568), (844, 390)):
                page.set_viewport_size({"width": width, "height": height})
                drawn(page)
                ends = page.evaluate("[$('panicBtn').getBoundingClientRect().right, document.querySelector('.rail').getBoundingClientRect().right]")
                assert abs(ends[0] - ends[1]) <= 1, f"The top row ends at {ends} at {width}x{height}."
        context.close()


def demo_camera(browser, base):
    """The camera of the demo comes, films and answers like the real one, so everything that shows it can be tried without a phone."""
    rig = server.rig
    page = watch(browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True))
    page.set_default_timeout(5000)
    page.goto(base + "/")
    page.wait_for_selector(".pad")
    get, post = "path => fetch(path).then(r => r.json())", """body => fetch('/api/camera', {method:'POST', headers:{'Content-Type':'application/json'},
        body:JSON.stringify(body)}).then(r => r.json())"""
    assert page.evaluate(get, "/api/camera") == {"on": False} and page.evaluate("app.state.camera") is None
    assert page.evaluate(post, {"do": "on"}) == {"ok": True}
    page.wait_for_function("app.state.camera && !app.state.camera.here && !app.state.camera.ready && app.state.camera.text")
    told = page.evaluate(get, "/api/camera")
    assert told["on"] and re.fullmatch(r"\d{6}", told["pin"]) and told["url"].startswith("https://") and told["setup"].endswith("/camera-setup"), sorted(told)
    assert page.evaluate("fetch('/api/camera/code.svg').then(r => r.status)") == 200
    rig.camera.comes, rig.camera.SENDS, rig.camera.STEP = 0, 1, 1.5  # Its phone is there, and it hurries.
    page.wait_for_function("app.state.camera.ready && app.state.camera.here && !app.state.camera.text")

    # A take is filmed from before the count-in to its end. Then its video goes through its four steps, and both sounds can be heard.
    page.evaluate("perform({type:'recordTake', bars:0, from:'start', clapper:false, film:true})")
    page.wait_for_function("app.state.take === 'recording' && app.state.camera.state === 'filming'")
    page.wait_for_timeout(1500)
    page.evaluate("perform({type:'stopTake'})")
    seen = []
    until(lambda: seen.append(page.evaluate("app.state.camera.cover && [app.state.camera.cover.step, app.state.camera.cover.sounds.length]"))
          or seen[-1] == ["", 2], 30)
    assert [step for step, _ in sorted({tuple(s): n for n, s in enumerate(seen) if s}.items(), key=lambda s: s[1])] == [
        ("audio", 1), ("levels", 1), ("frame", 2), ("export", 2), ("", 2)], seen
    cover = page.evaluate("app.state.camera.cover")
    assert (cover["state"], cover["text"], cover["sound"], cover["seen"]) == ("ready", "Video ready", "master", False), cover
    assert page.evaluate("app.state.takes[0].video && app.state.camera.take === app.state.takes[0].id")
    rig.perform({"type": "keepTake"})
    # What it shows is a film that this browser can play.
    film = page.evaluate("""async key => { const plan = await (await fetch('/api/cover/' + key + '/plan')).json(), video = document.createElement('video');
        video.src = '/api/cover/' + key + '/preview?sound=raw&n=1#t=1';
        await new Promise((done, bad) => { video.onseeked = done; video.onerror = () => bad(video.error); });
        return [video.duration, video.currentTime, plan.plans.normal[0].end, Object.keys(plan.plans)]; }""", cover["key"])
    assert abs(film[0] - film[2]) < .01 and film[1] == 1 and film[3] == ["normal", "downbeats", "studied"], film

    # Another sound only writes the video anew, another edit frames it again.
    for tap, step in (({"type": "coverAudio", "sound": "raw"}, "export"), ({"type": "coverStyle", "style": "normal", "mix": 0}, "frame")):
        rig.perform(tap)
        page.wait_for_function("step => app.state.camera.cover.step === step", arg=step)
        rig.camera.last.since = 0
        page.wait_for_function("app.state.camera.cover.state === 'ready'")
    cover = page.evaluate("app.state.camera.cover")
    assert (cover["sound"], cover["style"]) == ("raw", "normal"), cover
    rig.perform({"type": "coverSeen", "key": cover["key"]})
    page.wait_for_function("app.state.camera.cover.seen")

    # The mix changes after the take, so the take is another one now. Live plays it once more for the video, if nobody stops it.
    rig.perform({"type": "setParam", "track": 0, "param": "volume", "value": .5})
    page.wait_for_function("app.state.takes[0].edited")
    for whole in (False, True):
        rig.perform({"type": "recapture", "id": page.evaluate("app.state.takes[0].id")})
        page.wait_for_function("takePhase() === 'playing'")
        if not whole:
            rig.perform({"type": "stopTake"})
            page.wait_for_function("app.state.performance_error.startsWith('The video keeps the sound it had.')")
            assert page.evaluate("app.state.takes[0].edited && !app.state.camera.cover.step")
    page.wait_for_function("!app.state.takes[0].edited && app.state.camera.cover.step === 'audio' && !app.state.camera.cover.seen", timeout=15000)
    rig.perform({"type": "keepTake"})
    # The next take is filmed as before.
    page.evaluate("perform({type:'recordTake', bars:0, from:'start', clapper:false, film:true})")
    page.wait_for_function("app.state.take === 'recording' && app.state.camera.state === 'filming'")
    rig.perform({"type": "stop"})
    rig.perform({"type": "keepTake"})
    page.wait_for_function("app.state.take === 'idle'")
    rig.raw_tracks[0]["volume"] = .85
    page.evaluate(post, {"do": "off"})
    page.wait_for_function("app.state.camera === null")
    page.close()


def film_take(page, seconds=2, **camera):
    """The camera of the demo is there and films a take, which this phone starts. camera: how fast it goes on, or how far it is."""
    rig = server.rig
    rig.camera = server.DemoCamera(rig)
    vars(rig.camera).update(comes=0, SENDS=.5, STEP=1.5)
    vars(rig.camera).update(camera)
    rig._schedule_broadcast()
    page.wait_for_function("app.state.camera && app.state.camera.ready")
    page.evaluate("takePrefs.film = true; takePrefs.bars = 0; takePrefs.from = 'start'; takePrefs.clapper = false; updateTake()")
    tap(page, "#record")
    page.wait_for_function("app.state.take === 'recording'")
    page.wait_for_timeout(1000 * seconds)
    page.click("#takeStop")
    page.wait_for_function("takePhase() !== 'recording'")


def camera_gone(page):
    server.rig.perform({"type": "stop"})
    server.rig.perform({"type": "keepTake"})
    server.rig.camera = None
    server.rig._schedule_broadcast()
    page.wait_for_function("app.state.camera === null && app.state.take === 'idle'")


# Where the pads of Stage are.
PADS = """() => Array.from(document.querySelectorAll('.pad')).map(e => { const r = e.getBoundingClientRect(); return [r.top, r.left, r.width, r.height].map(Math.round).join(' '); }).join('\\n')"""


def calm(browser, base):
    """Who asked the phone for less motion gets the same news at once: the bar of the video, a channel that opens, the camera sheet."""
    context = browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True, reduced_motion="reduce")
    page = watch(context.new_page())
    page.set_default_timeout(8000)
    page.goto(base + "/")
    page.wait_for_selector(".pad")
    moves = """() => Array.from(document.querySelectorAll('body, body *')).filter(e => { const s = getComputedStyle(e);
        return s.scrollBehavior === 'smooth' || (s.transitionDuration + ', ' + s.animationDuration).split(', ').some(d => parseFloat(d) > .001);
        }).map(e => e.id || e.className)"""
    film_take(page, STEP=1000)
    server.rig.perform({"type": "keepTake"})
    page.evaluate("Cover.close(); updateTake()")
    page.wait_for_function("$('coverLine').checkVisibility() && $('lineStep').textContent === '1 of 4'")
    bar = "document.querySelector('#coverLine .bar').getBoundingClientRect().width"
    before = page.evaluate(bar)
    server.rig.camera.last.since -= 2000
    server.rig._schedule_broadcast()
    page.wait_for_function("$('lineStep').textContent === '3 of 4'")
    drawn(page)
    assert page.evaluate(bar) > before + 100 and not page.evaluate("document.getAnimations().length"), "The bar slides."
    assert not page.evaluate(moves), page.evaluate(moves)
    page.click("#camBtn")
    page.wait_for_selector("#camOff")
    assert not page.evaluate(moves), page.evaluate(moves)
    page.keyboard.press("Escape")
    page.click("#tabMix")
    page.locator(".ch-open").nth(2).click()
    drawn(page)
    at = "document.querySelector('.channels').scrollLeft"
    there = page.evaluate(at)
    page.wait_for_timeout(300)
    assert there > 0 and page.evaluate(at) == there and not page.evaluate(moves), "The channel slides into sight."
    camera_gone(page)
    context.close()


# Notes with every picture what can be seen and heard of the video: which sound, where it is, whether it stands still, and how many are heard.
WATCH_VIDEO = """() => { window.looks = []; const look = () => { const all = Array.from(document.querySelectorAll('#coverView video')), v = $('coverVideo');
    looks.push([(/sound=(\\w+)/.exec(v.currentSrc) || [])[1], v.currentTime, v.paused, v.readyState, getComputedStyle(v).visibility,
        all.filter(e => !e.paused && !e.muted).length]); requestAnimationFrame(look); }; look(); }"""


def two_sounds(browser, base):
    """The better sound and Live's own lie side by side at the video. A tap changes between them at the same place, and nothing stops for it."""
    rig = server.rig
    page = watch(browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True))
    page.set_default_timeout(8000)
    page.goto(base + "/")
    page.wait_for_selector(".pad")
    film_take(page, 7, STEP=1000)
    page.wait_for_selector("#cover", state="visible")  # It opens by itself on the phone that filmed.
    group = page.get_by_role("group", name="Sound")
    master, raw = group.locator("button").nth(0), group.locator("button").nth(1)
    playing = "want => { const v = $('coverVideo'); return !v.paused && v.readyState > 2 && v.currentSrc.includes('sound=' + want); }"
    heard = "want => { const v = $('coverVideo'); return v.readyState > 1 && v.currentSrc.includes('sound=' + want); }"
    pressed = "Array.from(document.querySelectorAll('#coverSounds button')).map(b => b.getAttribute('aria-pressed') === 'true')"
    # The better sound is still being made. Its button says so, and Live's own is heard until then.
    page.wait_for_function(heard, arg="raw")
    assert [b.inner_text().split("\n") for b in (master, raw)] == [["Auto-Master", "Getting ready"], ["Raw", "As Live played it"]], group.inner_text()
    assert page.evaluate(pressed) == [True, False]
    page.wait_for_function("Cover.made")
    page.locator("#coverPlace").fill("1")
    page.wait_for_function("$('coverVideo').currentTime === Cover.from + 1")
    rig.camera.STEP = .01  # Now everything is there. The video stands still, so it changes at once.
    page.wait_for_function(heard, arg="master")
    assert master.inner_text().split("\n")[1] == "Louder, you in front" and page.evaluate("$('coverVideo').currentTime - Cover.from") == 1
    look(page, "two-sounds")
    # Sideways every button is in sight beside the picture, and on the smallest phone the picture stays while the buttons move.
    page.set_viewport_size({"width": 844, "height": 390})
    drawn(page)
    assert page.evaluate("$('cover').scrollHeight <= $('cover').clientHeight"), "A button of the video is cut off sideways."
    page.set_viewport_size({"width": 568, "height": 320})
    for place in ("0", "$('cover').scrollHeight"):
        page.evaluate(f"$('cover').scrollTop = {place}")
        drawn(page)
        assert page.evaluate("""() => { const v = $('coverView').getBoundingClientRect(), c = $('cover').getBoundingClientRect();
            return v.top >= c.top - 1 && v.bottom <= c.bottom + 1; }"""), "The picture of the video is not in sight."
    page.set_viewport_size({"width": 390, "height": 844})
    page.evaluate(ENLARGE)
    drawn(page)
    cut = page.evaluate("""Array.from(document.querySelectorAll('.cover-styles button')).filter(b => { const r = document.createRange();
        r.selectNodeContents(b.firstChild); return r.getBoundingClientRect().right > b.getBoundingClientRect().right; }).map(b => b.textContent)""")
    assert not cut, f"{cut} can't be read with large text."
    page.reload()
    page.wait_for_selector(".pad")
    page.wait_for_function("app.state.camera && takePhase() !== 'loading'")
    page.evaluate("Cover.open(); updateTake()")
    page.wait_for_function(heard, arg="master")

    # While it plays: the same place, never a gap, never both at once.
    page.locator("#coverPlace").fill("0")
    page.click("#coverPlay")
    page.wait_for_function(playing, arg="master")
    for button, sound in ((raw, "raw"), (master, "master")):
        page.evaluate(WATCH_VIDEO)
        with page.expect_request(lambda r: r.url.endswith("/api/perform") and r.post_data_json == {**r.post_data_json, "type": "coverAudio", "sound": sound}):
            button.click()
        page.wait_for_function(playing, arg=sound)
        page.wait_for_timeout(150)
        seen = page.evaluate("looks.splice(0)")
        assert not [row for row in seen if row[2] or row[3] < 2 or row[4] != "visible" or row[5] != 1], f"{sound}: {seen}"
        jumps = [b[1] - a[1] for a, b in zip(seen, seen[1:])]
        assert min(jumps) > -.6 and max(jumps) < .6, f"{sound}: it went to another place: {jumps}"
        assert page.evaluate(pressed) == [sound == "master", sound == "raw"] and page.evaluate("$('coverPlay').classList.contains('on')")
        page.wait_for_function("want => app.state.camera.cover.sound === want", arg=sound)
    page.locator("#coverPlace").fill("0")  # On a busy PC it may be near its end by now.
    page.wait_for_function(playing, arg="master")
    # However often it changes, each picture is drawn once.
    page.evaluate("window.draws = 0; window.pictures = 0; const zoom = Cover.zoom; Cover.zoom = second => { draws++; return zoom.call(Cover, second); };"
                  "const count = () => { pictures++; requestAnimationFrame(count); }; count()")
    page.wait_for_timeout(500)
    assert page.evaluate("draws <= pictures * 1.3"), page.evaluate("[draws, pictures]")
    page.locator("#coverPlace").fill("0")
    page.wait_for_function(playing, arg="master")
    # Two taps at once: the last one counts, also when the network takes its time with the first one.
    page.evaluate("""() => { const ask = request; request = (...what) => { request = ask;
        return new Promise(done => setTimeout(done, 200)).then(() => ask(...what)); }; }""")
    page.evaluate("document.querySelectorAll('#coverSounds button')[1].click(); document.querySelectorAll('#coverSounds button')[0].click()")
    page.wait_for_timeout(900)
    seen = page.evaluate("Array.from(document.querySelectorAll('#coverView video')).map(v => [v.id, v.paused, v.readyState, v.currentTime - Cover.from, v.currentSrc])"
                         ".concat([[Cover.to - Cover.from, Cover.wait]])")
    assert rig.camera.wish["sound"] == "master" and page.evaluate(pressed) == [True, False], "The first of two taps came last and won."
    assert page.evaluate(playing, "master") and page.evaluate("$('coverNext').paused"), seen
    # The PC's news of a tap may come after its answer. The mark never goes back for that.
    put, rig._put = rig._put, lambda *news: threading.Timer(.2, put, news).start()
    page.evaluate("""() => { const first = document.querySelector('#coverSounds button');
        window.marks = []; new MutationObserver(() => marks.push(first.getAttribute('aria-pressed'))).observe(first, {attributes:true}); }""")
    raw.click()
    page.wait_for_timeout(100)
    master.click()
    page.wait_for_timeout(700)
    rig._put = put
    marks = page.evaluate("marks.slice(marks.indexOf('false')).filter((m, i, all) => m !== all[i - 1])")
    assert marks == ["false", "true"], marks

    # Another phone chose. What plays goes on as it is, and the change waits for the next stop.
    page.evaluate("document.querySelector('#coverView video').loop = document.querySelectorAll('#coverView video')[1].loop = true")
    rig.perform({"type": "coverAudio", "sound": "raw"})
    page.wait_for_function(pressed + "[1]")
    assert page.evaluate(playing, "master")
    page.click("#coverPlay")
    page.wait_for_function(heard, arg="raw")
    # A phone that loads slowly: the place moves and the video plays before the other sound is there. Then it is there at the right place.
    held = []
    page.route("**/preview?sound=master*", lambda route: held.append(route))
    page.evaluate("Cover.close(); Cover.open()")  # So it forgot the other sound.
    master.click()
    page.locator("#coverPlace").fill("1.5")
    page.click("#coverPlay")
    page.wait_for_timeout(300)
    assert page.evaluate(playing, "raw") and held, held
    page.evaluate(WATCH_VIDEO)
    held.pop().continue_()
    page.unroute("**/preview?sound=master*")
    page.wait_for_function(playing, arg="master")
    page.wait_for_timeout(100)
    seen = page.evaluate("looks.splice(0)")
    jumps = [b[1] - a[1] for a, b in zip(seen, seen[1:])]
    assert min(jumps) > -.3 and max(jumps) < .3 and not [row for row in seen if row[2] or row[5] != 1], seen
    page.click("#coverPlay")
    raw.click()
    page.wait_for_function(heard, arg="raw")
    # A tap that didn't arrive counts for nothing: the PC still has the other sound.
    page.route("**/api/perform", lambda route: route.abort())
    master.click()
    page.wait_for_function("$('toast').classList.contains('show')")
    page.wait_for_function(pressed + "[1]")
    page.wait_for_function(heard, arg="raw")
    page.unroute("**/api/perform")
    page.wait_for_function("!app.linkDown")

    # A phone that can't show the camera's video plays the finished one, and gets it anew when its sound is another one.
    page.evaluate("Cover.cant = Cover.now().key; Cover.shown = ''; updateTake()")
    finished = "() => { const v = $('coverVideo'); return Cover.finished && v.readyState > 1 && v.currentSrc.includes('/video?'); }"
    page.wait_for_function(finished)
    with page.expect_request("**/api/cover/*/video?*"):
        master.click()
        page.wait_for_function("app.state.camera.cover.sound === 'master'")
    page.wait_for_function(finished)
    # An older PC knows one sound, and one that could not make the better one offers none.
    page.evaluate(f"({NEWS})(s => {{ s.camera.cover.sounds = ['raw']; s.camera.cover.state = 'ready'; }})")
    page.wait_for_function("document.querySelector('#coverSounds button').disabled")
    assert master.inner_text().split("\n")[1] == "Not available"
    page.evaluate(f"({NEWS})(s => {{ delete s.camera.cover.sounds; delete s.camera.cover.sound; }})")
    group.wait_for(state="hidden")
    page.click("#coverClose")
    left = page.evaluate("Array.from(document.querySelectorAll('#cover video')).map(v => [v.paused, v.hasAttribute('src')])")
    assert sorted(left) == [[True, False], [True, True]], f"What the closed video still holds: {left}"
    camera_gone(page)
    page.close()


def tracker(browser, base):
    """After Keep one line on every tab follows the video, until the finished one was saved or closed. No pad moves for it."""
    rig = server.rig
    page = watch(browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True))
    page.set_default_timeout(8000)
    page.goto(base + "/")
    page.wait_for_selector(".pad")
    line, tabs = page.locator("#coverLine"), ("#tabPerform", "#tabMix", "#tabSong")

    def at(step, part=.4):  # The PC is in this step of the video.
        rig.camera.last.since = time.monotonic() - rig.camera.STEP * (step + part)
        rig.camera.tick()
        page.wait_for_function("([step, part]) => app.state.camera.cover.step === step && (!step || app.state.camera.cover.percent >= part)",
                               arg=[("audio", "levels", "frame", "export", "")[step], int(100 * part)])
        drawn(page)

    film_take(page, SENDS=1000, STEP=1000)
    page.wait_for_function("app.state.camera.state === 'sending'")
    assert line.is_hidden()  # First comes Keep or Redo.
    rig.camera.last.since -= 400
    tap(page, "#takeKeep")
    page.wait_for_function("app.state.take === 'idle'")
    page.wait_for_function("$('lineStep').textContent === '40 %'")
    for tab in tabs:
        page.click(tab)
        assert said(page) == ["Saving the video", "40 %"], f"{tab}: {said(page)}"
    # The four steps in the PC's words, and a bar that never goes back from one to the next.
    page.click("#tabPerform")
    rig.camera.last.since -= 1000
    rig.camera.tick()
    page.wait_for_function("app.state.camera.cover")
    pads, bars, high = page.evaluate(PADS), [], set()
    page.add_style_tag(content=".bar { transition:none !important }")
    for step, words in enumerate(("Capturing the sound", "Setting the levels", "Framing", "Writing the video")):
        at(step)
        page.wait_for_function("words => $('lineText').textContent === words", arg=words)
        assert said(page) == [words, f"{step + 1} of 4", "Watch"] and page.is_hidden("#cover"), said(page)
        assert page.text_content("#filmSay") == f"{words}, step {step + 1} of 4."
        bars.append(page.evaluate("new DOMMatrix(getComputedStyle(document.querySelector('#coverLine .bar')).transform).a"))
        high.add(line.bounding_box()["height"])
        assert page.evaluate(PADS) == pads, f"A pad moved with the words {words!r}."
    assert [round(bar, 2) for bar in bars] == [.1, .35, .6, .85], bars
    assert len(high) == 1 and high.pop() >= 44
    # A phone that was locked, and one that loads the page anew, show where it is now.
    page.evaluate(HIDDEN, True)
    at_once = rig.camera.last.since = time.monotonic() - rig.camera.STEP * 1.2
    rig.camera.tick()
    page.evaluate(HIDDEN, False)
    page.wait_for_function("$('lineText').textContent === 'Setting the levels'")
    page.reload()
    page.wait_for_function("window.app && app.state.camera && $('lineText').textContent === 'Setting the levels'")
    assert at_once and said(page) == ["Setting the levels", "2 of 4", "Watch"], said(page)
    page.click("#tabMix")
    look(page, "tracker-mixer")
    page.click("#tabPerform")
    look(page, "tracker-stage")
    # What the PC waits for stands there without moving anything, on a small phone too, and a problem comes first.
    page.set_viewport_size({"width": 320, "height": 568})
    drawn(page)
    pads = page.evaluate(PADS)
    for text in ("The video goes on when Live stops", "The video goes on after this take", "The video of an earlier take comes first",
                 "Video saved. The finished video comes when the download tools are ready."):
        page.evaluate(f"text => ({NEWS})(s => {{ s.camera.cover.state = 'wait'; s.camera.cover.text = text; }})", text)
        drawn(page)
        assert said(page)[0] == text and page.evaluate("$('lineText').scrollHeight <= $('lineText').clientHeight + 1"), f"{text!r} is cut."
        assert page.evaluate(PADS) == pads, f"A pad moved with the words {text!r}."
    page.evaluate(f"({NEWS})(s => {{ s.storage_error = 'Your saved rig is damaged.'; }})")
    drawn(page)
    assert line.is_hidden() and page.inner_text("#planLine") == "Your saved rig is damaged."
    page.evaluate(f"({NEWS})(s => {{ s.storage_error = ''; }})")
    # That the camera phone is away counts for the next take. While the film still comes from it, it counts now.
    page.click("#tabSong")
    away = "The camera phone does not answer."
    page.evaluate(f"away => ({NEWS})(s => {{ s.camera.text = away; s.camera.ready = s.camera.here = false; }})", away)
    drawn(page)
    assert line.is_visible() and page.is_hidden("#planLine")
    page.evaluate(f"({NEWS})(s => {{ s.camera.state = 'sending'; s.camera.cover = null; }})")
    drawn(page)
    assert line.is_hidden() and page.inner_text("#takeHelp") == away and page.inner_text("#planAct") == "Connect"
    page.set_viewport_size({"width": 390, "height": 844})
    page.reload()
    page.wait_for_selector(".pad")

    # Closed while it is being made, it goes on. The finished one can be saved with one tap, or watched.
    page.wait_for_function("!$('coverLine').hidden")
    line.get_by_role("button", name="Watch").click()
    page.wait_for_selector("#cover", state="visible")
    assert line.is_hidden()
    page.click("#coverClose")
    at(4)
    page.wait_for_function("$('lineText').textContent === 'Video ready'")
    assert said(page) == ["Video ready", "Save video", "Watch"], said(page)
    page.click("#tabSong")
    look(page, "tracker-songs")
    page.click("#tabPerform")
    line.get_by_role("button", name="Watch").click()
    page.click("#tabMix")  # Another tab closes the preview, but that is no answer.
    assert said(page)[0] == "Video ready" and not rig.camera.last.seen
    page.click("#tabPerform")
    # A file that is gone keeps the page. The tap was an answer all the same.
    page.route("**/video?save", lambda route: route.fulfill(status=404, json={"error": "gone"}))
    here = page.url
    line.get_by_role("link", name="Save video").click()
    page.wait_for_function("$('coverLine').hidden")
    page.wait_for_timeout(200)
    assert page.url == here and page.is_visible(".pad"), page.url
    page.unroute("**/video?save")
    until(lambda: rig.camera.last.seen)
    page.click("#tabSong")
    rig.camera.last.seen = False
    rig.camera.tick()
    page.wait_for_function("$('lineText').textContent === 'Video ready' && !$('coverLine').hidden")
    page.click("#tabPerform")
    # Another phone closes it. Here a player may be at the pads, so the line waits for the next tab.
    pads = page.evaluate(PADS)
    rig.perform({"type": "coverSeen", "key": rig.camera.last.key})
    page.wait_for_function("app.state.camera.cover.seen")
    assert page.evaluate(PADS) == pads and line.is_visible(), "Another phone moved the pads of this one."
    page.click("#tabMix")
    assert line.is_hidden()
    page.click("#tabPerform")
    pads = page.evaluate(PADS)
    rig.perform({"type": "coverStyle", "style": "normal", "mix": 0})  # And a new wish of another phone brings it there with the next tab.
    page.wait_for_function("app.state.camera.cover.seen === false")
    assert page.evaluate(PADS) == pads and line.is_hidden(), "Another phone moved the pads of this one."
    page.click("#tabSong")
    assert said(page)[1] == "3 of 4", said(page)
    page.click("#tabPerform")
    at(4)
    page.wait_for_function("$('lineText').textContent === 'Video ready'")
    # Saved with one tap, from a keyboard too. The line is done, at once and on every tab.
    link = line.get_by_role("link", name="Save video")
    link.focus()
    page.evaluate("app.keys = true")
    with page.expect_download() as got:
        page.keyboard.press("Enter")
    assert got.value.suggested_filename.endswith(".webm"), got.value.suggested_filename
    page.wait_for_function("$('coverLine').hidden && document.activeElement !== document.body")
    until(lambda: rig.camera.last.seen)
    page.wait_for_function("app.state.camera.cover.seen")
    for tab in tabs:
        page.click(tab)
        assert line.is_hidden(), tab
    # The same from the preview: Close is an answer once the video is finished and the take is kept.
    rig.perform({"type": "coverStyle", "style": "studied", "mix": 0})
    page.wait_for_function("!$('coverLine').hidden")
    line.get_by_role("button", name="Watch").click()
    at(4)
    page.wait_for_function("$('coverText').textContent === 'Video ready'")
    page.click("#coverClose")
    until(lambda: rig.camera.last.seen)
    page.wait_for_function("$('coverLine').hidden")
    camera_gone(page)
    page.close()


def edited_take(browser, base):
    """The mix changed after the take. The page says so where there is room, and Live plays the take once more only after a tap."""
    rig = server.rig
    page = watch(browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True))
    page.set_default_timeout(8000)
    page.goto(base + "/")
    page.wait_for_selector(".pad")
    line = page.locator("#coverLine")
    film_take(page, STEP=.01)
    page.wait_for_function("app.state.camera.cover && app.state.camera.cover.state === 'ready'")
    page.wait_for_selector("#cover", state="visible")
    # Before Keep, Close only puts the video out of the way.
    page.click("#coverClose")
    tap(page, "#takeKeep")
    page.wait_for_function("app.state.take === 'idle' && !$('coverLine').hidden")
    assert said(page) == ["Video ready", "Save video", "Watch"], said(page)
    line.get_by_role("button", name="Watch").click()
    page.wait_for_selector("#cover", state="visible")
    rig.perform({"type": "setParam", "track": 0, "param": "volume", "value": .5})
    page.wait_for_function("app.state.takes[0].edited")
    # In the preview it stands instead of "Video ready", with the button beside Save video.
    again = page.locator("#coverRecapture")
    page.wait_for_function("$('coverText').textContent === 'Live set edited'")
    assert again.is_visible() and "once more" in page.inner_text("#coverHint"), page.inner_text("#coverHint")
    look(page, "edited-preview")
    page.set_viewport_size({"width": 844, "height": 390})
    drawn(page)
    assert page.evaluate("$('cover').scrollHeight <= $('cover').clientHeight"), "A button of the video is cut off sideways."
    page.set_viewport_size({"width": 390, "height": 844})
    page.click("#coverClose")
    # Outside only on Songs, and never while something plays.
    for tab, words in (("#tabPerform", []), ("#tabMix", []), ("#tabSong", ["Live set edited", "Re-capture audio"])):
        page.click(tab)
        page.wait_for_function("words => $('coverLine').hidden === !words.length", arg=words)
        assert said(page) == words, f"{tab}: {said(page)}"
    look(page, "edited-songs")
    tap(page, "#play")
    page.wait_for_function("Clock.playing() && $('coverLine').hidden")
    tap(page, "#play")
    page.wait_for_function("!Clock.playing() && !$('coverLine').hidden")
    # A tap: Live plays the take, Stop stands there, and the video goes through its steps once more. Two taps are one.
    page.evaluate(SENT.replace("sent.push", "ask(url, options, ms); sent.push"))
    page.evaluate("$('lineAct').click(); $('lineAct').click()")
    page.wait_for_function("takePhase() === 'playing'")
    assert page.evaluate("sent.map(s => [s.type, s.id])") == [["recapture", page.evaluate("app.state.takes[0].id")]], page.evaluate("sent")
    assert line.is_hidden() and page.inner_text("#takeListen") == "Stop"
    rig.camera.STEP = 1000
    page.wait_for_function("takePhase() === 'review' && app.state.camera.cover.step === 'audio'", timeout=15000)
    assert not page.evaluate("app.state.takes[0].edited")
    page.reload()
    page.wait_for_selector(".pad")
    page.wait_for_function("takePhase() === 'review'")
    tap(page, "#takeKeep")
    page.wait_for_function("!$('coverLine').hidden")
    assert said(page) == ["Capturing the sound", "1 of 4", "Watch"], said(page)
    rig.raw_tracks[0]["volume"] = .85
    camera_gone(page)
    page.close()


def stage_messages(browser, base):
    """A message on Stage hides neither Go nor the saved sounds nor what stands below them."""
    page = watch(browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True))
    page.set_default_timeout(5000)
    page.goto(base + "/")
    page.wait_for_selector(".pad")
    over = """row => $('toast').classList.contains('show') && document.querySelector(row).getBoundingClientRect().height > 0
        && $('toast').getBoundingClientRect().bottom > document.querySelector(row).getBoundingClientRect().top"""
    for width, height in ((390, 844), (844, 390)):
        page.set_viewport_size({"width": width, "height": height})
        drawn(page)
        for _ in range(2):  # On and off again.
            page.click("#layerBtn")
            assert not page.evaluate(over, ".strip-row"), f"{width}x{height}: a message hides the saved sounds."
        page.click("#queueBtn")
        page.locator('.pad[aria-pressed="false"]').first.click()
        page.wait_for_selector("#go")
        page.evaluate("notify('Not sent. Try again.')")
        assert not page.evaluate(over, ".step-footer"), f"{width}x{height}: a message hides Go."
        page.click("#drop")
        page.click("#queueBtn")
    page.evaluate("app.state.take = 'review'; app.state.take_info = {song: 'Northbound'}; render(); notify('Not sent. Try again.')")
    assert page.is_visible("#takeBar") and not page.evaluate(over, ".strip-row"), "While a take waits, a message hides the saved sounds."
    page.close()


def two_fingers(browser, base):
    """While one finger holds a fader, a tap of another one counts. A browser makes no click for it."""
    page = watch(browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True))
    page.set_default_timeout(5000)
    page.goto(base + "/")
    page.click("#tabMix")
    page.wait_for_selector(".v-fader")
    fingers = page.context.new_cdp_session(page)

    def touch(kind, **at):
        fingers.send("Input.dispatchTouchEvent", {"type": kind, "touchPoints": [
            {"id": number, "x": x, "y": y} for number, (x, y) in enumerate(at.values(), len(at) == 1 and "tap" in at)]})

    def middle(target):
        box = page.locator(target).first.bounding_box()
        return box["x"] + box["width"] / 2, box["y"] + box["height"] / 2

    page.evaluate("window.clicks = 0; document.addEventListener('click', () => clicks++, true)")
    # By their names: with a song in Live its own channel stands first.
    mute = '[aria-label="Mute Suitcase"]'
    x, y = middle('[aria-label="Grand Piano volume"]')
    for target, taps, done in ((mute, 1, "app.state.tracks[0].mute"),
                               ("#panicBtn", 2, "app.state.tracks.every(t => !t.arm)")):
        tap = middle(target)
        touch("touchStart", hold=(x, y))
        for step in range(5):
            touch("touchMove", hold=(x, y + 4 * step))
        page.wait_for_function("app.dragging === 1")
        page.evaluate("window.clicks = 0")
        for _ in range(taps):
            touch("touchStart", hold=(x, y + 16), tap=tap)
            touch("touchEnd", tap=tap)
        page.wait_for_function(done)
        assert page.evaluate("[app.dragging, clicks]") == [1, taps], f"{target}: the fader was let go, or a tap counted twice."
        touch("touchEnd")
        page.wait_for_function("app.dragging === 0")
        page.wait_for_timeout(100)
    page.evaluate("window.clicks = 0")
    page.touchscreen.tap(*middle(mute))
    page.wait_for_function("!app.state.tracks[0].mute")
    assert page.evaluate("clicks") == 1, "One tap counted twice."
    sounds_on(page)
    page.close()


# What the page sends to Live, with the time of each message. The PC would answer the same.
SENT = """() => { window.sent = []; const ask = request; request = (url, options, ms) => {
    if (url !== '/api/perform') return ask(url, options, ms);
    sent.push(Object.assign({at: performance.now()}, JSON.parse(options.body)));
    return new Promise(done => setTimeout(() => done({ok: true}), 2)); }; }"""
# A phone that is locked, or shows another app, and comes back.
HIDDEN = """hidden => { Object.defineProperty(document, 'visibilityState', {value: hidden ? 'hidden' : 'visible', configurable: true});
    document.dispatchEvent(new Event('visibilitychange')); }"""


# Another state from the PC, which only this page gets.
NEWS = """change => { const s = JSON.parse(JSON.stringify(app.state)); change(s); applyIncomingState(s); }"""


def queued(browser, base):
    """A queued sound stays the same track of Live when tracks move, and is dropped when it is gone."""
    page = watch(browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True))
    page.set_default_timeout(5000)
    page.goto(base + "/")
    page.wait_for_selector(".pad")
    page.evaluate(SENT)
    sound = page.evaluate("app.state.tracks[2]")
    page.click("#queueBtn")
    page.locator(f'.pad[data-index="{sound["index"]}"]').click()
    page.wait_for_selector("#go")
    # A new track in front moves every place by one. The one that is there now has the same name.
    page.evaluate(f"({NEWS})(s => {{ s.tracks.concat(s.mix_tracks).forEach(t => t.index++); s.tracks[1].raw_name = s.tracks[2].raw_name; }})")
    drawn(page)
    assert page.locator(".pad.queued").get_attribute("data-index") == str(sound["index"] + 1), "Another pad says Queued."
    page.click("#go")
    page.wait_for_function("sent.length === 1")
    tap = page.evaluate("sent[0]")
    assert [tap[k] for k in ("track", "identity", "expectedName")] == [sound["index"] + 1, sound["identity"], sound["raw_name"]], tap
    # Another track with its name, at its place, is not the one that was meant.
    page.locator(".pad").nth(2).click()
    page.wait_for_selector("#go")
    page.evaluate(f"({NEWS})(s => {{ s.tracks[2].identity = 'new'; }})")
    page.wait_for_selector("#go", state="detached")
    assert page.inner_text("#toast") == "The Live set changed. Queue the sound again."
    page.close()


def once(browser, base):
    """What must not happen twice carries a key. Without an answer the page asks once more, and nothing happens twice."""
    page = watch(browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True))
    page.set_default_timeout(5000)
    page.add_init_script("delete Crypto.prototype.randomUUID")  # Like every page on plain http.
    page.goto(base + "/")
    page.wait_for_selector(".pad")
    asked, way = [], []  # What the page asked for, and what becomes of the next requests on their way.

    def ask(route):
        asked.append((route.request.post_data_json["type"], route.request.headers.get("idempotency-key", ""), route.request.post_data))
        what = way.pop(0) if way else ""
        if what == "answer lost":  # The PC did it, and nobody hears of it.
            route.fetch()
        if what == "held":
            held.append(route)
        elif what:
            route.abort()
        else:
            route.continue_()

    def twice(kind):
        """Asked for twice with one key, and one step of the take on the PC."""
        until(lambda: len(asked) == 2 or page.evaluate("0"))
        assert asked[0][0] == kind and asked[0] == asked[1], asked
        assert re.fullmatch("[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", asked[0][1]), asked
        assert not page.locator("#toast.show").count(), page.inner_text("#toast")
        asked.clear()

    held = []
    page.route("**/api/perform", ask)
    way.append("held")
    tap(page, "#record")
    until(lambda: held or page.evaluate("0"))
    held[0].fetch()
    page.evaluate("app.sseOk = false")  # The live stream may be gone as well. The PC knows a tap by its words, too.
    held.pop().abort()
    title(page, "Recording")
    twice("recordTake")
    page.evaluate("app.sseOk = true")
    for kind, button, then in (("stopTake", "#takeStop", "Your take"), ("retake", "#takeRedo", "Recording"), ("stopTake", "#takeStop", "Your take")):
        page.wait_for_function("!app.takeBusy && Date.now() - app.takeSince > 420")
        way.append("answer lost")
        tap(page, button)
        title(page, then)
        twice(kind)
    page.wait_for_function("!app.takeBusy && Date.now() - app.takeSince > 420")
    tap(page, "#takeKeep")
    idle(page)
    assert [a[:2] for a in asked] == [("keepTake", "")], asked
    asked.clear()
    for kind in ("deleteTrack", "recapture"):
        way.append("answer lost")
        page.evaluate("type => perform({type: type})", kind)
        assert asked[0][0] == kind and asked[0][1] and asked[0] == asked[1], asked
        asked.clear()
    # Lost twice: then he has to look for himself.
    page.wait_for_function("!$('toast').classList.contains('show')")
    page.wait_for_function("!$('record').disabled")
    way += ["lost", "lost"]
    page.click("#record")
    page.wait_for_function("$('toast').classList.contains('show')")
    assert page.inner_text("#toast") in (page.evaluate("GONE"), "The PC is busy. Your tap may still count, so look before you tap again."), page.inner_text("#toast")
    assert [a[0] for a in asked] == ["recordTake"] * 2, asked
    # A take that Panic has overtaken must not begin afterwards.
    asked.clear()
    page.wait_for_function("!app.takeBusy && !$('record').disabled")
    way.append("held")
    page.click("#record")
    until(lambda: held or page.evaluate("0"))
    panic(page)
    held.pop().abort()
    page.wait_for_function("!app.takeBusy")
    assert [a[0] for a in asked] == ["recordTake", "panic"], f"A take that nobody waits for any more: {asked}"
    page.close()


# Where everything on the Mixer stands, however far it is scrolled.
SPOTS = """() => { const all = document.querySelector('.channels'); return Array.from(document.querySelectorAll('.rail, .channels, .ch-strip, .v-fader, .mix-foot, #autoWrite')).map(e => {
    const r = e.getBoundingClientRect(); return [e.id || e.className, r.left + (all !== e && all.contains(e) ? all.scrollLeft : 0), r.top, r.width, r.height].join(' '); }).join('\\n'); }"""


def drag(page, name, by):
    """A finger on a slider, from its value on. It stays there. Returns what lets it go."""
    drawn(page)
    fingers, slider = page.context.new_cdp_session(page), page.locator(f'[role=slider][aria-label="{name}"]')
    slider.evaluate("e => e.scrollIntoView({block: 'nearest', inline: 'nearest'})")
    page.wait_for_timeout(300)
    box = slider.bounding_box()
    low, high, now = (float(slider.get_attribute("aria-value" + end)) for end in ("min", "max", "now"))
    part, up = (now - low) / (high - low), box["height"] > box["width"]
    x, y = (box["x"] + box["width"] / 2, box["y"] + 12 + (1 - part) * (box["height"] - 24)) if up else (box["x"] + part * box["width"], box["y"] + box["height"] / 2)
    for kind, at in (("touchStart", 0), ("touchMove", by / 2), ("touchMove", by)):
        fingers.send("Input.dispatchTouchEvent", {"type": kind, "touchPoints": [{"x": x + (0 if up else at), "y": y + (at if up else 0)}]})
    return lambda: fingers.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})


def mixer_row(browser, base):
    """Auto Write, Undo and Redo always show where Live can do it. What comes and goes beside them has a place of its own, so nothing moves."""
    rig = server.rig
    rig.perform({"type": "reenableAutomation"})  # Another check may have moved what the song has written.
    rig.demo_live.done, rig.demo_live.undone = [], []
    page = watch(browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True))
    page.set_default_timeout(5000)
    page.goto(base + "/")
    page.click("#tabMix")
    auto, again, undo, redo = (page.locator("#" + name) for name in ("autoWrite", "reenable", "undoLive", "redoLive"))
    assert auto.get_attribute("aria-pressed") == "false" and auto.inner_text().split() == ["Auto", "Write", "Off"], auto.inner_text()
    assert not again.is_visible() and [undo.inner_text(), redo.inner_text()] == ["Undo", "Redo"]
    assert undo.is_disabled() and redo.is_disabled(), "There is nothing to take back yet."
    look(page, "mixer-row")
    page.set_viewport_size({"width": 390, "height": 844})
    # They are Live's own, for every change. A move of a finger is one step.
    volume = rig.raw_tracks[0]["volume"]
    drag(page, "Suitcase volume", 60)()
    page.wait_for_function("!$('undoLive').disabled")
    moved = rig.raw_tracks[0]["volume"]
    assert moved < volume and redo.is_disabled(), (volume, moved)
    for button, level in ((undo, volume), (redo, moved), (undo, volume)):
        button.click()
        page.wait_for_function("level => app.state.tracks[0].volume === level", arg=level)
        assert rig.raw_tracks[0]["volume"] == level
    assert undo.is_disabled() and redo.is_enabled()
    page.wait_for_function("level => document.querySelector('.v-fader').getAttribute('aria-valuenow') === level.toFixed(3)", arg=volume)
    # The first time that Auto Write goes on, a sentence says what it does.
    before = page.evaluate(SPOTS)
    auto.focus()
    page.keyboard.press("Enter")
    page.wait_for_selector("#autoWrite[aria-pressed=true]")
    said = page.locator("#toast")
    assert rig.get_snapshot()["automation"]["auto"] and "records" in said.inner_text(), said.inner_text()
    assert auto.inner_text().split()[-1] == "On" and page.evaluate("document.activeElement.id") == "autoWrite"
    assert page.evaluate(SPOTS) == before, "Something moved for the sentence."
    # It never hides: every tab says it, beside a Solo.
    chip = page.locator("#soloChip")
    assert chip.inner_text() == "Auto Write"
    page.click("#tabPerform")
    rig.perform({"type": "setParam", "track": 0, "param": "solo", "value": True})
    page.wait_for_function("$('soloChip').textContent === 'Solo, Auto Write'")
    for width, height in SIZES:
        check(page, f"auto-write-{width}x{height}", width, height)
        assert page.evaluate("$('soloChip').scrollWidth <= $('soloChip').parentNode.clientWidth"), f"{width}: its words are wider than the tab."
    # The words that come with it need room, so the top row is measured again.
    page.set_viewport_size({"width": 568, "height": 320})
    page.evaluate(f"({NEWS})(s => {{ s.automation.auto = false; s.mix_tracks.forEach(t => {{ t.solo = false; }}); }})")
    page.wait_for_function("$('soloChip').hidden && document.querySelector('.rail').className === 'rail'")
    page.evaluate(f"({NEWS})(s => {{ s.automation.auto = true; s.mix_tracks.forEach(t => {{ t.solo = t.index === 0; }}); }})")
    page.wait_for_function("!$('soloChip').hidden")
    assert page.evaluate("document.querySelector('.rail').scrollWidth <= innerWidth"), "The top row is wider than the screen."
    page.set_viewport_size({"width": 390, "height": 844})
    rig.perform({"type": "setParam", "track": 0, "param": "solo", "value": False})
    page.click("#tabMix")
    auto.click()
    page.wait_for_selector("#autoWrite[aria-pressed=false]")
    assert chip.is_hidden() and not rig.get_snapshot()["automation"]["auto"]
    page.reload()
    page.click("#tabMix")
    auto.click()
    page.wait_for_selector("#autoWrite[aria-pressed=true]")
    assert "records" not in said.inner_text(), "The sentence came again."
    auto.click()
    page.wait_for_selector("#autoWrite[aria-pressed=false]")

    # A move stops what the song has written there. The button for that comes while the finger is still down, and nothing moves.
    before, level = page.evaluate(SPOTS), rig.raw_tracks[3]["volume"]
    lift = drag(page, "Warm Pad volume", 40)
    page.wait_for_selector("#reenable")
    page.evaluate(f"({NEWS})(s => {{ s.undo = {{on:true, id:1, text:'Delete Organ'}}; }})")  # Another phone has deleted a track.
    drawn(page)
    assert undo.is_enabled() and undo.inner_text().split() == ["Undo", "Delete", "Organ"], "The offer waits for the finger."
    assert page.evaluate(SPOTS) == before, "The mixer moved under a finger."
    lift()
    page.wait_for_function("!app.dragging")
    assert again.inner_text() == "Re-enable automation" and rig.raw_tracks[3]["volume"] != level
    look(page, "mixer-overridden")
    page.set_viewport_size({"width": 390, "height": 844})
    again.click()
    page.wait_for_selector("#reenable", state="hidden")
    assert rig.raw_tracks[3]["volume"] == level and page.evaluate(SPOTS) == before, "What the song has written did not take over."

    # While a finger holds a fader no row comes or goes: neither a notice above nor the one with Stop below.
    lift = drag(page, "Grand Piano volume", 20)
    rig.perform({"type": "play"})
    page.wait_for_function("Clock.playing()")
    page.evaluate(f"({NEWS})(s => {{ s.recovered = 'Your saved sounds are back.'; }})")
    drawn(page)
    assert page.evaluate(SPOTS) == before, "A row came while a finger held a fader."
    lift()
    page.wait_for_function("!$('dock').hidden && $('rigNotice').offsetHeight")
    page.click("#noticeOk")
    rig.perform({"type": "stop"})
    page.wait_for_function("$('dock').hidden")
    # A finger that only rests on a fader sends nothing. What has waited for it comes all the same.
    page.evaluate("""() => { const fader = document.querySelector('.v-fader');
        fader.setPointerCapture = () => {};
        fader.dispatchEvent(new PointerEvent('pointerdown', {pointerId:9, button:0, clientY:9999, bubbles:true})); }""")
    camera = "s.camera = {ready:true, here:true, text:'', film:'Saving the video, 40 %', state:'sending', take:1, cover:null}"
    page.evaluate(f"({NEWS})(s => {{ {camera}; }})")
    drawn(page)
    assert page.evaluate("app.dragging") == 1 and page.locator("#coverLine").is_hidden(), "A line came while a finger held a fader."
    page.evaluate("document.querySelector('.v-fader').letGo()")
    assert page.locator("#coverLine").is_visible(), "What has waited for the finger never came."
    page.evaluate(f"({NEWS})(s => {{ s.camera = null; }})")
    page.wait_for_function("$('coverLine').hidden")
    # With large text the row wraps, and everything in it and in the tab can still be read or tapped.
    page.evaluate(f"({NEWS})(s => {{ s.automation = {{auto:true, armed:false, overridden:true}}; s.undo = {{on:true, id:1, text:'Delete Grand Piano'}}; s.redo = {{on:true, id:2, text:'Delete Finger Bass'}}; s.mix_tracks[0].solo = true; }})")
    page.wait_for_function("$('redoLive').textContent.includes('Bass')")
    page.evaluate(ENLARGE)
    for width, height in ((320, 568), (390, 844), (844, 390)):
        page.set_viewport_size({"width": width, "height": height})
        drawn(page)
        cut = page.evaluate("""() => { const inside = (e, box) => { const r = e.getBoundingClientRect(), b = box.getBoundingClientRect();
                return r.left >= b.left - 1 && r.right <= b.right + 1 && r.top >= b.top - 1 && r.bottom <= b.bottom + 1; };
            return Array.from(document.querySelectorAll('.mix-foot > *')).filter(b => b.scrollWidth > b.clientWidth + 1 || b.scrollHeight > b.clientHeight + 1 || !inside(b, document.body))
                .concat(inside($('soloChip'), $('tabMix')) ? [] : [$('soloChip')]).map(e => e.id || e.className); }""")
        assert not cut, f"Large text at {width}x{height}: {cut} does not fit."
        assert page.locator(".v-fader").first.bounding_box()["height"] >= 60, f"Large text at {width}x{height} leaves no fader."
        page.evaluate("notify('Finish the fader move first.')")  # A message covers no row, and sideways, where the row is a column, it stays at the bottom.
        said, row = page.locator("#toast").bounding_box(), page.locator(".mix-foot").bounding_box()
        assert said["y"] > height / 2 and (width > height or said["y"] + said["height"] <= row["y"]), f"{width}x{height}: the message is at {said}, the row at {row}."
    # A script from before version 3 can none of it, so the faders have the room.
    page.evaluate(f"({NEWS})(s => {{ s.automation = s.undo = s.redo = null; }})")
    page.wait_for_selector(".mix-foot", state="hidden")
    page.close()


def press(page, name):
    """A finger on the name of a channel. Returns what lets it go."""
    drawn(page)
    fingers, head = page.context.new_cdp_session(page), page.locator(f'.ch-pick[aria-label^="{name}"]')
    head.evaluate("e => e.scrollIntoView({block: 'nearest', inline: 'nearest'})")
    box = head.bounding_box()
    at = {"x": box["x"] + box["width"] / 2, "y": box["y"] + box["height"] / 2}
    fingers.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [at]})

    def lift(by=0):
        if by:
            fingers.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": [{**at, "x": at["x"] + by}]})
        fingers.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
    return lift


# The channel of a track. A song that an earlier check left in the set stands before all of them.
STRIP = "(index => Array.from(document.querySelectorAll('.ch-strip')).find(e => e.getAttribute('aria-label').indexOf(app.state.tracks[index].name + ',') === 0))"


def faders_together(browser, base):
    """Hold the name of a track, tap others, and one finger moves all their faders. Their balance stays, also through silence."""
    rig = server.rig
    level, start = (lambda index: rig.raw_tracks[index]["volume"]), {0: .85, 1: .8, 2: .75, 3: .7}
    for index, value in start.items():
        rig.raw_tracks[index]["volume"] = value
    rig.demo_live.done, rig.demo_live.undone = [], []
    page = watch(browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True))
    page.set_default_timeout(5000)
    page.goto(base + "/")
    page.click("#tabMix")
    done, picked = page.locator("#apart"), "Array.from(document.querySelectorAll('.ch-pick[aria-pressed=true]')).map(e => e.querySelector('.ch-name').textContent)"

    def same(*wanted):
        """The rig, the news of it and the faders on the page agree."""
        assert all(abs(level(index) - value) < .002 for index, value in enumerate(wanted)), (rig.raw_tracks, wanted)
        shown = f"() => [0, 1, 2, 3].map(i => [app.state.tracks[i].volume, +{STRIP}(i).querySelector('.v-fader').getAttribute('aria-valuenow')])"
        for _ in range(60):
            now = page.evaluate(shown)
            if all(abs(here - value) < .003 for value, pair in zip(wanted, now) for here in pair):
                return
            page.wait_for_timeout(50)
        raise AssertionError(f"{now} should be {wanted}")

    def rested():
        """The finger has left, and so has its last request."""
        page.wait_for_function("!app.dragging && Object.keys(app.moves).every(key => !app.moves[key].busy && !app.moves[key].timer)")

    # The first time a message says how it goes. A short tap says it again, and a finger that swipes picks nothing.
    hint = "$('toast').textContent === 'Hold a track name to move several faders together.'"
    assert page.evaluate(hint) and done.is_hidden()
    page.evaluate("notify('')")
    press(page, "Suitcase")()
    page.wait_for_function(hint)
    lift = press(page, "Suitcase")
    lift(-60)
    page.wait_for_timeout(600)
    assert page.evaluate(picked) == [], "A swipe picked a track."
    page.evaluate("document.querySelector('.channels').scrollLeft = 0")
    # It counts while the finger is still down, and the finger that leaves changes nothing any more.
    lift = press(page, "Suitcase")
    page.wait_for_selector(".ch-pick[aria-pressed=true]", timeout=1500)
    lift()
    drawn(page)
    assert page.evaluate(picked) == ["Suitcase"] and done.is_visible(), page.evaluate(picked)
    page.locator('.ch-pick[aria-label^="Dirty Clav"]').tap()
    assert page.evaluate(picked) == ["Suitcase", "Dirty Clav"] and done.inner_text().split("\n") == ["Done", "2 faders move together"], done.inner_text()
    look(page, "mixer-together")
    page.set_viewport_size({"width": 390, "height": 844})
    assert not page.locator("[data-role=main] .ch-pick").count(), "Main moves alone."

    # Both go by the same number of dB, and the others stay. It is one step for Undo.
    drag(page, "Suitcase volume", 60)()
    rested()
    down = start[0] - level(0)
    assert .05 < down < .3 and abs(start[2] - level(2) - down) < .001 and (level(1), level(3)) == (.8, .7), rig.raw_tracks
    same(level(0), .8, level(2), .7)
    page.click("#undoLive")
    page.wait_for_function("app.state.tracks[0].volume === .85")
    same(.85, .8, .75, .7)
    # A fade to the bottom and back. The balance comes back too, and it doesn't matter which of them leads.
    drag(page, "Suitcase volume", 900)()
    rested()
    same(0, .8, 0, .7)
    assert (level(0), level(2)) == (0, 0)
    drag(page, "Dirty Clav volume", -300)()
    rested()
    page.wait_for_function("app.state.tracks[2].volume > .4")
    assert level(2) > .45 and abs(level(0) - level(2) - .1) < .001, (level(0), level(2))
    # One that is at the top stays there and falls back into its distance.
    drag(page, "Dirty Clav volume", -900)()
    rested()
    same(1, .8, 1, .7)
    drag(page, "Dirty Clav volume", 150)()
    rested()
    page.wait_for_function("app.state.tracks[2].volume < .9")
    assert abs(level(0) - level(2) - .1) < .001, (level(0), level(2))

    # Under a finger that holds one of them nobody comes or goes, and another finger moves its own fader alone.
    for index, value in start.items():
        rig.perform({"type": "setParam", "track": index, "param": "volume", "value": value})
    same(.85, .8, .75, .7)
    first = drag(page, "Suitcase volume", 40)
    page.wait_for_timeout(200)  # Its last move has arrived too.
    page.evaluate("document.querySelector('.ch-pick[aria-label^=\"Grand Piano\"]').click()")
    assert page.evaluate(picked) == ["Suitcase", "Dirty Clav"], "The group changed under a finger."
    held = level(0)
    page.evaluate(f"() => {{ const fader = {STRIP}(2).querySelector('.v-fader');" + """ const box = fader.getBoundingClientRect(), y = v => box.top + 12 + (1 - v) * (box.height - 24);
        fader.setPointerCapture = () => {};
        const send = (kind, v) => fader.dispatchEvent(new PointerEvent(kind, {pointerId:77, button:0, clientX:box.left + 5, clientY:y(v), bubbles:true}));
        send('pointerdown', +fader.getAttribute('aria-valuenow')); send('pointermove', .5); send('pointerup', .5); }""")
    page.wait_for_function("Math.abs(app.state.tracks[2].volume - .5) < .01")
    assert level(0) == held, "The second finger took the fader of the first one along."
    first()
    rested()
    drag(page, "Suitcase volume", 20)()
    rested()
    page.wait_for_function("app.state.tracks[2].volume < .49")
    assert level(2) > .4 and abs((held - level(0)) - (.5 - level(2))) < .003, (held, level(0), level(2))  # Above .4 as many dB are as far everywhere.

    # One that was silent when it was picked stays silent, and moves nobody when it comes up.
    rig.perform({"type": "setParam", "track": 3, "param": "volume", "value": 0})
    page.wait_for_function("app.state.tracks[3].volume === 0")
    page.locator('.ch-pick[aria-label^="Warm Pad"]').tap()
    assert done.inner_text().split("\n")[1] == "3 faders move together"
    drag(page, "Suitcase volume", -40)()
    rested()
    page.wait_for_timeout(200)
    assert level(3) == 0
    others = level(0), level(2)
    drag(page, "Warm Pad volume", -200)()
    rested()
    page.wait_for_function("app.state.tracks[3].volume > .1")
    assert (level(0), level(2)) == others, "A silent track pushed the others up."

    # A track that is gone leaves. A tap lets one go, and Done all of them. The keyboard can do it too.
    page.evaluate(f"({NEWS})(s => {{ s.mix_tracks = s.mix_tracks.filter(t => t.index !== 3); s.tracks = s.tracks.filter(t => t.index !== 3); }})")
    page.wait_for_function("$('apart').textContent.includes('2 faders')")
    page.locator('.ch-pick[aria-label^="Dirty Clav"]').tap()
    assert page.evaluate(picked) == ["Suitcase"] and "Tap other names" in done.inner_text(), done.inner_text()
    drag(page, "Suitcase volume", 30)()
    rested()
    page.locator('.ch-pick[aria-label^="Grand Piano"]').focus()
    page.keyboard.press("Enter")
    assert page.evaluate(picked) == ["Suitcase", "Grand Piano"]
    done.click()
    assert page.evaluate(picked) == [] and done.is_hidden()
    page.locator('.ch-pick[aria-label^="Grand Piano"]').focus()
    page.keyboard.press("Enter")
    assert page.evaluate(picked) == ["Grand Piano"], "The keyboard has no way to hold a name."
    page.reload()
    page.click("#tabMix")
    assert page.evaluate(picked) == [] and not page.evaluate(hint), "The hint came again."
    page.close()


def sends_in_channel(browser, base):
    """Reverb and Delay stand in every channel, in the same area as its fader. Nothing has to be opened for them."""
    rig = server.rig
    page = watch(browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True))
    page.set_default_timeout(5000)
    page.goto(base + "/")
    page.click("#tabMix")
    strip = page.get_by_role("group", name="Suitcase, Upper")
    knobs = [strip.get_by_role("slider", name=f"Suitcase send {name}") for name in ("Reverb", "Delay")]
    assert strip.locator(".knob").all_inner_texts() == ["Reverb", "Delay"], strip.locator(".knob").all_inner_texts()
    # Upright they stand above the fader, sideways beside it. A finger hits each of them, and all faders stay level.
    inside = f"() => {{ const strip = {STRIP}(0);" + """ const box = e => e.getBoundingClientRect(), strips = Array.from(document.querySelectorAll('.ch-strip'));
        return {tops: new Set(strips.map(s => box(s.querySelector('.v-track')).top)).size, ends: new Set(strips.map(s => box(s.querySelector('.v-track')).bottom)).size,
            knobs: Array.from(strip.querySelectorAll('.knob'), k => [box(k).width, box(k).height].map(Math.round)),
            above: box(strip.querySelector('.ch-sends')).bottom <= box(strip.querySelector('.v-fader')).top + 1,
            beside: box(strip.querySelector('.ch-sends')).left >= box(strip.querySelector('.v-fader')).right - 1}; }"""
    for width, height, place in ((390, 844, "above"), (320, 568, "above"), (844, 390, "beside"), (568, 320, "beside"), (1050, 640, "above")):
        page.set_viewport_size({"width": width, "height": height})
        drawn(page)
        now = page.evaluate(inside)
        assert now["tops"] == now["ends"] == 1 and now[place] and min(min(k) for k in now["knobs"]) >= 44, f"{width}x{height}: {now}"
    page.set_viewport_size({"width": 390, "height": 844})
    drawn(page)
    # A finger turns a knob from where it is, up for more. While it holds, the knob says the value in the place of its name.
    page.evaluate("app.state.scale = null")
    rig.perform({"type": "setParam", "track": 0, "param": "send_a", "value": .3})
    page.wait_for_function("document.querySelector('[aria-label=\"Suitcase send Reverb\"]').getAttribute('aria-valuenow') === '0.300'")
    fingers, box = page.context.new_cdp_session(page), knobs[0].bounding_box()
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2

    def finger(kind, *at):
        fingers.send("Input.dispatchTouchEvent", {"type": kind, "touchPoints": [{"x": at[0], "y": at[1]}] if at else []})

    finger("touchStart", x, y + 10)
    page.wait_for_timeout(100)
    assert knobs[0].get_attribute("aria-valuenow") == "0.300", "The knob jumped to the finger."
    for up in (4, 24, 44):
        finger("touchMove", x, y + 10 - up)
    page.wait_for_function("app.dragging && Number(document.querySelector('.knob').getAttribute('aria-valuenow')) > .5")
    held = float(knobs[0].get_attribute("aria-valuenow"))
    assert held < .65 and knobs[0].inner_text() == f"{round(held * 100)} %", f"{held}: {knobs[0].inner_text()}"
    for up, low, high in ((170, .99, 1.01), (150, .85, .95)):  # Past the end and back: it answers at once.
        finger("touchMove", x, y + 10 - up)
        page.wait_for_function("([low, high]) => { const v = Number(document.querySelector('.knob').getAttribute('aria-valuenow')); return low < v && v < high; }",
                               arg=[low, high])
    finger("touchEnd")
    page.wait_for_function("!app.dragging")
    until(lambda: .85 < rig.raw_tracks[0]["send_a"] < .95 or page.evaluate("0"))
    assert knobs[0].inner_text() == "Reverb" and rig.raw_tracks[0]["send_b"] != rig.raw_tracks[0]["send_a"]
    # A finger that wipes sideways over a knob moves the row of channels. One that only taps gets told how it works.
    value, at = rig.raw_tracks[0]["send_a"], page.evaluate("document.querySelector('.channels').scrollLeft")
    finger("touchStart", x + 60, y)
    for by in range(0, 100, 20):
        finger("touchMove", x + 60 - by, y)
    finger("touchEnd")
    page.wait_for_function("at => document.querySelector('.channels').scrollLeft > at + 20", arg=at)
    assert rig.raw_tracks[0]["send_a"] == value
    page.evaluate("document.querySelector('.channels').scrollLeft = 0")
    # An iPhone tells of the first centimetre before it moves the row. That goes sideways, so it turns nothing.
    turned = page.evaluate("""() => { const knob = document.querySelector('.knob'), {left, top} = knob.getBoundingClientRect(), before = knob.getAttribute('aria-valuenow');
        knob.setPointerCapture = () => {};
        const send = (kind, x, y) => knob.dispatchEvent(new PointerEvent(kind, {pointerId: 78, button: 0, clientX: left + x, clientY: top + y, bubbles: true}));
        send('pointerdown', 40, 30); send('pointermove', 28, 36); send('pointermove', 16, 42);
        const wiped = knob.getAttribute('aria-valuenow'); send('pointercancel', 16, 42);
        send('pointerdown', 20, 30); send('pointermove', 22, 36); send('pointermove', 60, 44);
        const slanted = knob.getAttribute('aria-valuenow'); send('pointerup', 60, 44);
        return [wiped === before, slanted < before]; }""")
    assert turned == [True, True], f"A wipe turned the knob, or a finger that turns it may not leave its line: {turned}"
    knobs[1].tap()
    assert "up or down" in page.text_content("#toast")
    knobs[1].focus()
    before = rig.raw_tracks[0]["send_b"]
    page.keyboard.press("ArrowUp")
    until(lambda: abs(rig.raw_tracks[0]["send_b"] - before - .01) < .002 or page.evaluate("0"))
    assert "%" in knobs[1].inner_text(), "With the keyboard on it, a knob shows its value."
    knobs[1].blur()
    # Open, a channel shows no send twice. A third one is there, and what nobody has takes no place.
    strip.locator(".ch-open").click()
    assert strip.get_by_role("slider", name="Suitcase send Reverb").count() == 1 and not strip.locator(".ch-list").get_by_role("slider", name="send").count()
    strip.locator(".ch-open").click()
    page.evaluate(f"""({NEWS})(s => {{ const row = (index, more) => Object.assign({{index, identity:'x/' + index, role:'audio', name:'Row ' + index, volume:.6, pan:0, color:'#bbb'}}, more);
        s.send_names = ['Reverb', 'Delay', 'Room']; s.mix_tracks = [row(40, {{send_a:.1, send_b:.2, send_c:.3}}), row(41, {{role:'group'}})]; }})""")
    page.wait_for_selector("[data-role=group]")
    assert page.locator(".ch-open").all_inner_texts() == ["Sends", "Pan"], page.locator(".ch-open").all_inner_texts()
    page.locator(".ch-open").first.click()
    told = page.locator(".ch-list [role=slider]").evaluate_all("all => all.map(e => e.getAttribute('aria-label'))")
    assert told == ["Row 40 send Room", "Row 40 pan"] and page.locator(".knob").count() == 2, told
    top = page.evaluate("document.querySelector('.v-track').getBoundingClientRect().top")
    page.evaluate(f"({NEWS})(s => {{ s.mix_tracks = [Object.assign({{}}, s.mix_tracks[1])]; }})")
    page.wait_for_function("document.querySelectorAll('.ch-strip').length === 1")
    assert not page.locator(".ch-sends").count() and page.evaluate("document.querySelector('.v-track').getBoundingClientRect().top") < top - 40
    page.close()


# How much of each bar of a meter is lit, where its peak stands and which colour that has, all from 0 at the bottom to 1.
LIT = f"index => {{ const strip = {STRIP}(index)," + """ box = strip.querySelector('.meter').getBoundingClientRect(),
    part = e => Math.round(100 * (box.bottom - e.getBoundingClientRect().bottom) / box.height) / 100, peaks = strip.querySelectorAll('.meter-peak');
    return Array.from(strip.querySelectorAll('.meter-rest'), (rest, side) => [part(rest), part(peaks[side]), peaks[side].dataset.zone || '']); }"""


def meters(browser, base):
    """Every track has a dB meter of its own beside its fader, on the same scale. It costs nothing while nobody can see it."""
    rig, now = server.rig, {}
    levels, put = rig.levels, rig.levels.put
    page = watch(browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True))
    page.set_default_timeout(5000)
    page.add_init_script("window.frames = 0; const real = requestAnimationFrame; window.requestAnimationFrame = f => real(t => { frames++; f(t); });")

    def sounds(tracks):
        """So loud they are from now on. The demo says it 25 times a second, as Live does."""
        now.clear()
        now.update(tracks)

    def shows(index, *bars):
        """Each bar: how much is lit, where its peak stands, and which colour that has."""
        page.wait_for_function(f"""([index, bars]) => {{ const seen = ({LIT})(index);
            return seen.length === 2 && seen.every((b, i) => Math.abs(b[0] - bars[i][0]) < .011 && Math.abs(b[1] - bars[i][1]) < .011 && b[2] === bars[i][2]); }}""",
                               arg=[index, bars])

    with patch.object(rig.demo_live, "levels", lambda: dict(now)):
        until(lambda: not levels.eyes, 9)  # A page that an earlier check closed in silence is missed at the second ping.
        page.goto(base + "/")
        page.wait_for_selector(".pad")
        page.wait_for_timeout(300)
        assert not levels.eyes, "The Stage asks for levels that it doesn't show."
        page.click("#tabMix")
        until(lambda: levels.eyes == 1 or page.evaluate("0"))
        assert page.locator(".meter").count() == page.locator(".v-fader").count() >= 8
        # 0 dB of the meter is at the height of 0 dB of the fader. Each side has its own bar, and the colours say how near the end is.
        sounds({0: [0.0, -5.0], 1: [-6.5, -24.0], 2: [6.0, -70.0]})
        shows(0, [.85, .85, "over"], [.725, .725, "loud"])
        shows(1, [.69, .69, ""], [.35, .35, ""])
        shows(2, [1, 1, "over"], [0, 0, ""])
        assert page.evaluate(f"() => {{ const strip = {STRIP}(0);" + """ const box = e => e.getBoundingClientRect(), line = box(strip.querySelector('.v-unity'));
            const rest = box(strip.querySelector('.meter-rest')), track = box(strip.querySelector('.v-track')), bar = box(strip.querySelector('.meter'));
            return Math.abs(line.bottom - rest.bottom) < 4 && Math.abs(track.top - bar.top) < 1 && Math.abs(track.bottom - bar.bottom) < 1; }"""), "Fader and meter have different scales."
        page.wait_for_timeout(200)
        page.evaluate("frames = 0")
        page.wait_for_timeout(400)
        assert page.evaluate("frames") < 3, "A steady tone moves nothing, but the meters draw."
        look(page, "mixer-meters")
        page.set_viewport_size({"width": 390, "height": 844})
        # It falls softly, and its peak stays for a moment. What went over the end stays for longer.
        sounds({0: [-24.0, -24.0], 1: [-24.0, -24.0]})
        page.wait_for_function(f"({LIT})(0)[0][0] < .8")
        (lit, peak, zone), _ = page.evaluate(LIT, 0)
        assert .35 < lit < .8 and .84 < peak < .86 and zone == "over", (lit, peak, zone)
        shows(1, [.35, .35, ""], [.35, .35, ""])
        assert page.evaluate(LIT, 0)[0][2] == "over"
        shows(0, [.35, .35, ""], [.35, .35, ""])
        # A line that is dead shows no level that stands still. Silence costs nothing.
        levels.put = lambda shown: None
        shows(0, [0, 0, ""], [0, 0, ""])
        page.wait_for_timeout(600)  # The last hundredth goes slowly.
        page.evaluate("frames = 0")
        page.wait_for_timeout(400)
        assert page.evaluate("frames") < 3, "The meters draw although it is silent."
        levels.put = put
        # Under a finger they go on. Nothing else moves for them, and a new drawing of the page keeps them.
        sounds({})
        shows(1, [0, 0, ""], [0, 0, ""])
        lift = drag(page, "Suitcase volume", 20)
        place = f"{STRIP}(0).querySelector('.v-fader').getBoundingClientRect().toJSON()"
        before = page.evaluate(place)
        sounds({0: [-12.0, -12.0]})
        shows(0, [.55, .55, ""], [.55, .55, ""])
        assert page.evaluate(place) == before
        lift()
        page.wait_for_function("!app.dragging")
        assert page.evaluate(f"(render(), ({LIT})(0)[0][0])") > .5, "A new drawing of the Mixer starts its meters at the bottom."
        # No level costs the page a layout, and a channel that stands still costs nothing at all.
        moves = lambda index: page.evaluate(f"""() => {{ window.moves = 0; new MutationObserver(list => {{ moves += list.length; }}).observe({STRIP}({index}).querySelector('.meter'),
            {{attributes: true, subtree: true}}); }}""")  # noqa: E731
        moves(1)
        tools = page.context.new_cdp_session(page)
        tools.send("Performance.enable")
        layouts = lambda: next(m["value"] for m in tools.send("Performance.getMetrics")["metrics"] if m["name"] == "LayoutCount")  # noqa: E731
        before = layouts()
        for step in range(20):
            sounds({0: [-20.0 + step % 7, -20.0]})
            page.wait_for_timeout(30)
        cost = layouts() - before  # Twenty levels. The page may have a layout or two for something else.
        assert cost < 10 and page.evaluate("moves") == 0, (cost, page.evaluate("moves"))
        sounds({0: [-12.0, -12.0]})
        # What nobody can see is not drawn, and it is right as soon as it comes into sight.
        moves(7)
        sounds({0: [-12.0, -12.0], 7: [-12.0, -12.0]})
        shows(0, [.55, .55, ""], [.55, .55, ""])
        page.wait_for_timeout(200)
        assert page.evaluate("moves") == 0, "A meter out of sight is drawn."
        page.evaluate("document.querySelector('.channels').scrollLeft = 9999")
        shows(7, [.55, .55, ""], [.55, .55, ""])
        page.evaluate("document.querySelector('.channels').scrollLeft = 0")
        # The meter of a muted track steps back.
        dimmed = f"getComputedStyle({STRIP}(0).querySelector('.meter')).opacity"
        assert page.evaluate(dimmed) == "1"
        page.evaluate(f"({NEWS})(s => {{ s.tracks.concat(s.mix_tracks).forEach(t => {{ t.mute = t.index === 0; }}); }})")
        page.wait_for_function(f"+{dimmed} < .5")
        # Main is locked until somebody unlocks it. Its fader steps back for that, its meter doesn't.
        page.evaluate(f"({NEWS})(s => {{ s.mix_tracks.push({{index: -1, role: 'main', name: 'Main', raw_name: 'Main', identity: 'main', volume: .85, color: '#888'}}); }})")
        page.wait_for_selector("[data-role=main] .meter", state="attached")
        assert page.evaluate("""() => { const strip = document.querySelector('[data-role=main]'), seen = e => e === strip ? 1 : getComputedStyle(e).opacity * seen(e.parentNode);
            return strip.querySelector('.v-fader').inert && seen(strip.querySelector('.meter')) === 1 && seen(strip.querySelector('.v-cap')) < .6; }"""), "The lock dims the meter of Main."
        # A line that died without a word is renewed together with the main one.
        asked = []
        page.on("request", lambda r: asked.append(r.url) if r.url.endswith("/api/levels") else None)
        page.evaluate("connectSSE()")
        until(lambda: len(asked) == 1 and levels.eyes == 1 or page.evaluate("0"))
        # Whoever can't see them doesn't ask for them.
        page.evaluate(HIDDEN, True)
        until(lambda: not levels.eyes or page.evaluate("0"))
        page.evaluate(HIDDEN, False)
        until(lambda: levels.eyes == 1 or page.evaluate("0"))
        shows(0, [.55, .55, ""], [.55, .55, ""])
        page.click("#tabPerform")
        until(lambda: not levels.eyes or page.evaluate("0"))
        page.close()

        # With less motion a bar goes to each level at once, four times a second.
        page = watch(browser.new_context(viewport={"width": 390, "height": 844}, reduced_motion="reduce").new_page())
        page.set_default_timeout(5000)
        page.goto(base + "/")
        page.click("#tabMix")
        shows(0, [.55, .55, ""], [.55, .55, ""])
        page.evaluate(f"""() => {{ window.moves = 0; new MutationObserver(list => {{ moves += list.length; }}).observe({STRIP}(0).querySelector('.meter-rest'),
            {{attributes: true, attributeFilter: ['style']}}); }}""")
        began = time.monotonic()
        for step in range(50):
            sounds({0: [-20.0 + step % 7, -20.0]})
            page.wait_for_timeout(20)
        assert 2 <= page.evaluate("moves") <= (time.monotonic() - began) * 4 + 2, page.evaluate("moves")
        # An older script in Live says nothing about them. Then there is no empty meter, and the fader stands in the middle.
        page.evaluate(f"({NEWS})(s => {{ s.live.can = s.live.can.filter(c => c !== 'levels'); }})")
        page.wait_for_function("!document.querySelector('.meter')")
        assert page.evaluate("""() => { const strip = document.querySelector('.ch-strip').getBoundingClientRect(), cap = document.querySelector('.v-cap').getBoundingClientRect();
            return Math.abs((strip.left + strip.right) / 2 - (cap.left + cap.right) / 2) < 2; }""")
        until(lambda: not levels.eyes or page.evaluate("0"))
        page.close()


def channel_tools(browser, base):
    """Pan and Delete track are in the pane of their channel. What is deleted can come back."""
    rig = server.rig
    page = watch(browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True))
    page.set_default_timeout(5000)
    page.goto(base + "/")
    page.click("#tabMix")
    strip = page.get_by_role("group", name="Grand Piano, Upper")
    strip.locator(".ch-open").click()
    page.wait_for_function("document.querySelectorAll('.ch-list .h-bar').length > 3")
    page.locator(".ch-open").first.click()  # Two channels are open, and each says its own reason.
    assert page.evaluate("new Set(Array.from(document.querySelectorAll('.ch-list .help'), e => e.id)).size") == 2
    page.locator(".ch-open").first.click()
    names = strip.locator(".ch-list > :not([hidden])").evaluate_all("all => all.map(e => e.getAttribute('aria-label') || e.textContent)")
    assert names == ["Grand Piano pan", "Arm Grand Piano", "Instrument Rack", "Grand Piano Tone", "Grand Piano Drive", "Grand Piano Space",
                     "Grand Piano Motion", "Delete Grand Piano"], names
    look(page, "channel-tools")
    page.set_viewport_size({"width": 390, "height": 844})

    # The middle is drawn from the middle, and a finger finds it again.
    pan = strip.get_by_role("slider", name="Grand Piano pan")
    drawing = """e => { const t = e.querySelector('.h-bar-track').getBoundingClientRect(), f = e.querySelector('.h-bar-fill').getBoundingClientRect();
        return [(f.left - t.left) / t.width, (f.right - t.left) / t.width].map(n => Math.round(n * 100)); }"""
    assert [pan.get_attribute("aria-value" + end) for end in ("min", "max", "now", "text")] == ["-1", "1", "0.000", "Centre"]
    for value, said, drawn_as in ((-.5, "25 left", [25, 50]), (1, "50 right", [50, 100])):
        rig.perform({"type": "setParam", "track": 1, "param": "pan", "value": value})
        page.wait_for_function("said => document.querySelector('[aria-label=\"Grand Piano pan\"]').getAttribute('aria-valuetext') === said", arg=said)
        assert pan.locator(".num").inner_text() == said and pan.evaluate(drawing) == drawn_as, f"{value}: {pan.evaluate(drawing)}"
    kept = page.evaluate("(window.kept = document.querySelector('.ch-strip'), true)")
    rig.perform({"type": "setParam", "track": 1, "param": "pan", "value": -.5})
    page.wait_for_function("document.querySelector('[aria-label=\"Grand Piano pan\"]').getAttribute('aria-valuetext') === '25 left'")
    assert kept and page.evaluate("kept.isConnected"), "A new pan drew the mixer again."
    width = pan.bounding_box()["width"]
    drag(page, "Grand Piano pan", width / 4 + 3)()
    until(lambda: rig.raw_tracks[1]["pan"] == 0 or page.evaluate("0"))  # Three pixels beside the middle.
    pan.focus()
    page.keyboard.press("ArrowRight")
    until(lambda: rig.raw_tracks[1]["pan"] == .02 or page.evaluate("0"))
    page.keyboard.press("ArrowLeft")
    until(lambda: rig.raw_tracks[1]["pan"] == 0 or page.evaluate("0"))

    # Delete track: off with the reason beside it while Live plays or records. The question belongs to the moment before.
    delete = strip.get_by_role("button", name="Delete Grand Piano")
    why = strip.locator(".ch-del + .help")
    assert delete.inner_text() == "Delete track" and delete.is_enabled() and why.is_hidden()
    delete.click()
    assert delete.inner_text() == "Delete?"
    rig.perform({"type": "play"})
    page.wait_for_function("document.querySelector('.ch-del').disabled && document.querySelector('.ch-del').textContent === 'Delete track'", timeout=1500)
    assert why.is_visible() and why.inner_text() == "Stop Live first." and delete.get_attribute("aria-describedby") == why.get_attribute("id")
    look(page, "delete-off")
    page.set_viewport_size({"width": 390, "height": 844})
    rig.perform({"type": "stop"})
    page.wait_for_function("!document.querySelector('.ch-del').disabled && document.querySelector('.ch-del').textContent === 'Delete track'")
    for kind, off in (("play", True), ("stop", False)):  # Also when nothing was asked and nothing else has changed.
        rig.perform({"type": kind})
        page.wait_for_function("off => document.querySelector('.ch-del').disabled === off", arg=off)
    for phase, off in (("countIn", True), ("recording", True), ("review", False)):
        page.evaluate(f"({NEWS})(s => {{ s.take = '{phase}'; s.take_info = {{playing:false}}; }})")
        page.wait_for_function("off => document.querySelector('.ch-del').disabled === off", arg=off)
    page.evaluate(f"({NEWS})(s => {{ s.take = 'idle'; s.take_info = null; }})")
    # A finger on a fader holds the screen still, so a question could not show, and a second tap would delete unasked.
    lift = drag(page, "Suitcase volume", 20)
    page.evaluate("document.querySelector('.ch-del').click()")
    page.wait_for_timeout(450)
    page.evaluate("document.querySelector('.ch-del').click()")
    lift()
    page.wait_for_function("!app.dragging")
    assert not page.evaluate("app.asking") and 1 in rig.raw_tracks
    rig.raw_tracks[0]["volume"] = .85
    delete.dblclick()
    assert delete.inner_text() == "Delete?" and 1 in rig.raw_tracks, "A double tap deleted a track."
    look(page, "delete-asks")
    page.set_viewport_size({"width": 390, "height": 844})
    page.wait_for_timeout(450)
    if delete.inner_text() != "Delete?":  # The pictures took longer than the question waits.
        delete.click()
        page.wait_for_timeout(450)
    delete.click()
    undo, redo = page.locator("#undoLive"), page.locator("#redoLive")
    page.wait_for_function("$('undoLive').textContent.includes('Grand Piano')")
    assert 1 not in rig.raw_tracks and undo.inner_text().split("\n") == ["Undo", "Delete Grand Piano"], undo.inner_text()
    assert page.inner_text("#newsSay") == "Grand Piano deleted. Undo brings it back."
    look(page, "mixer-undo")
    page.set_viewport_size({"width": 390, "height": 844})
    undo.click()
    strip.wait_for()
    assert [t["raw_name"] for t in rig.raw_tracks.values()][:3] == ["Suitcase", "Grand Piano", "Dirty Clav"]
    page.wait_for_function("$('redoLive').textContent.includes('Grand Piano')")
    assert undo.inner_text() == "Undo" and redo.inner_text().split("\n") == ["Redo", "Delete Grand Piano"], redo.inner_text()
    look(page, "mixer-redo")
    page.set_viewport_size({"width": 390, "height": 844})
    # What must stay can't be deleted. Everything that Live pans has it, and Main stays locked with all it has.
    page.evaluate(f"""({NEWS})(s => {{ const row = (index, role) => ({{index, identity:'x/' + index, role, name:role, volume:.6, pan:0, color:'#bbb'}});
        s.mix_tracks = [row(40, 'backing'), row(41, 'group'), row(-2, 'return'), row(-1, 'main'), Object.assign(row(42, 'audio'), {{removable:true, send_a:0}})]; }})""")
    page.wait_for_selector("[data-role=main]")
    assert page.locator(".ch-open").all_inner_texts() == ["Pan"] * 5, page.locator(".ch-open").all_inner_texts()
    for role, inside in (("backing", ["pan"]), ("main", ["pan"]), ("audio", ["pan", "Delete audio"])):
        page.locator(f"[data-role={role}] .ch-open").click()
        told = page.locator(f"[data-role={role}] .ch-list > [aria-label]").evaluate_all("all => all.map(e => e.getAttribute('aria-label'))")
        assert [n.replace(role + " ", "") if not n.startswith("Delete") else n for n in told] == inside, f"{role}: {told}"
    main = page.locator("[data-role=main]")
    assert main.locator("[role=slider]").evaluate_all("all => all.map(e => e.inert)") == [True, True]
    main.locator(".main-lock").click()
    assert main.locator("[role=slider]").evaluate_all("all => all.map(e => e.inert)") == [False, False]
    page.close()


def faders(browser, base):
    """What Live hears of a finger on a slider: up to 60 values a second, always the last one, and when the finger came and left."""
    page = watch(browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True))
    page.set_default_timeout(5000)
    page.goto(base + "/")
    page.click("#tabMix")
    page.locator(".ch-open").nth(1).click()
    page.wait_for_function("document.querySelectorAll('.ch-list .h-bar').length > 2")
    page.wait_for_timeout(400)  # It scrolls until the open channel is in sight.
    page.evaluate(SENT)
    fingers = page.context.new_cdp_session(page)

    def touch(kind, *at):
        fingers.send("Input.dispatchTouchEvent", {"type": kind, "touchPoints": [{"x": at[0], "y": at[1]}] if at else []})

    def told():
        return page.evaluate("sent.map(m => [m.touch, m.value])")

    def last():
        """The last thing Live hears: the finger is gone, and the value is the one on the screen."""
        page.wait_for_function("sent.length && sent[sent.length - 1].touch === 0 && !app.dragging")
        page.wait_for_timeout(60)
        assert [m[0] for m in told()].count(0) == 1, f"The finger left more than once: {told()}"
        return told()[-1][1]

    volume, knob = '[aria-label="Grand Piano volume"]', '[aria-label="Grand Piano Tone"]'
    # Quick moves, by keyboard because it can be faster than a screen.
    page.evaluate("""name => new Promise(done => { const fader = document.querySelector(name); let left = 60; window.begun = performance.now();
        const timer = setInterval(() => { fader.dispatchEvent(new KeyboardEvent('keydown', {key: 'ArrowDown', bubbles: true}));
            if (!--left) { clearInterval(timer); setTimeout(done, 80); } }, 8); })""", volume)
    times, shown = page.evaluate("sent.map(m => m.at)"), page.evaluate("name => Number(document.querySelector(name).getAttribute('aria-valuenow'))", volume)
    close = min(b - a for a, b in zip(times, times[1:]))
    rate = 1000 * (len(times) - 1) / (times[-1] - times[0])
    assert close > 15.5 and 30 <= rate <= 61, f"{rate:.0f} values a second, two of them {close:.1f} ms apart."
    assert abs(told()[-1][1] - shown) < .001, f"Live got {told()[-1][1]}, and the fader shows {shown}."

    for name, across in ((volume, False), (knob, True)):
        page.locator(name).scroll_into_view_if_needed()
        box, value = page.locator(name).bounding_box(), page.evaluate("""name => { const e = document.querySelector(name), n = a => Number(e.getAttribute(a));
            return (n('aria-valuenow') - n('aria-valuemin')) / (n('aria-valuemax') - n('aria-valuemin')); }""", name)
        at = ((box["x"] + value * box["width"], box["y"] + box["height"] / 2) if across else
              (box["x"] + box["width"] / 2, box["y"] + 12 + (1 - value) * (box["height"] - 24)))

        def slide(by):
            return (at[0] + by, at[1]) if across else (at[0], at[1] + by)

        for end in ("touchEnd", "touchCancel", "hidden"):
            page.evaluate("sent.length = 0")
            touch("touchStart", *slide(0))
            for step in (4, 8, 12):
                touch("touchMove", *slide(step))
            page.wait_for_function("sent.length > 1")
            if end == "touchEnd":  # The finger rests, and Live hears once a second that it is still there.
                page.wait_for_timeout(100)
                moves = len(told())
                page.wait_for_timeout(2100)
                assert told()[moves:] == [told()[moves - 1]] * 2, f"{name}: a finger that rests says {told()[moves:]}."
            assert {m[0] for m in told()} == {1}, f"{name}: {told()}"
            if end == "hidden":
                page.evaluate(HIDDEN, True)
            else:
                touch(end)
            value = last()
            assert value == told()[-2][1], f"{name}, {end}: the finger left at {told()[-2][1]}, and Live got {value}."
            if end == "hidden":
                page.evaluate(HIDDEN, False)
                touch("touchMove", *slide(30))
                page.wait_for_timeout(60)
                assert told()[-1] == [0, value], "A finger moves a fader that the page has let go."
                touch("touchEnd")
            touch("touchStart", *slide(12))  # Back to where it was.
            touch("touchMove", *slide(0))
            touch("touchEnd")
            page.wait_for_function("!app.dragging")
            page.wait_for_timeout(60)
        # A finger that never meets the value moves nothing, so Live hears nothing of it.
        page.evaluate("sent.length = 0")
        touch("touchStart", *slide(-60 if across or value > .5 else 60))
        touch("touchMove", *slide(-62 if across or value > .5 else 62))
        touch("touchEnd")
        page.wait_for_timeout(60)
        assert not told(), f"{name}: {told()}"

    # Something that makes a held fader another size does not change its value.
    page.evaluate("sent.length = 0")
    box = page.locator(volume).bounding_box()
    value = float(page.get_attribute(volume, "aria-valuenow"))
    x, y = box["x"] + box["width"] / 2, box["y"] + 12 + (1 - value) * (box["height"] - 24)
    touch("touchStart", x, y)
    page.wait_for_function("app.dragging === 1")
    value = page.get_attribute(volume, "aria-valuenow")
    page.evaluate("document.querySelector('.mixer-page').style.paddingTop = '60px'")
    assert page.locator(volume).bounding_box()["y"] > box["y"] + 20
    touch("touchMove", x + 2, y)
    page.wait_for_timeout(60)
    assert page.get_attribute(volume, "aria-valuenow") == value, "A strip above a held fader changed its value."
    touch("touchEnd")
    page.close()


def light(browser, base):
    """What the page does not do: lay itself out for every level, write what stays the same, build a tab for a percent, or ask while nobody looks."""
    rig = server.rig
    page = watch(browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True))
    page.set_default_timeout(5000)
    page.goto(base + "/")
    page.click("#tabMix")
    page.locator(".ch-open").nth(1).click()
    page.wait_for_function("document.querySelectorAll('.ch-list .h-bar').length > 2")
    # A level moves the fill and the cap, or turns the hand of a knob, and nothing gets another size.
    looks = """name => { const e = document.querySelector(name), hand = e.querySelector('.knob-hand');
        if (hand) return {size: [e.offsetWidth, e.offsetHeight], part: (hand.transform.baseVal[0].angle + 135) / 270};
        const track = e.querySelector('.v-track, .h-bar-track').getBoundingClientRect(),
        fill = e.querySelector('.v-fill, .h-bar-fill'), box = fill.getBoundingClientRect(), cap = e.querySelector('.v-cap'), up = track.height > track.width;
        const at = cap && cap.getBoundingClientRect();
        return {size: [fill.offsetWidth, fill.offsetHeight], part: up ? box.height / track.height : box.width / track.width,
            cap: at && (track.bottom - (at.top + at.bottom) / 2) / track.height}; }"""
    track = next(i for i, t in rig.raw_tracks.items() if t["raw_name"] == "Grand Piano")
    for name, param in (('[aria-label="Grand Piano volume"]', "volume"), ('[aria-label="Grand Piano send Reverb"]', "send_a")):
        seen = []
        for value in (.25, .75):
            rig.perform({"type": "setParam", "track": track, "param": param, "value": value})
            page.wait_for_function("([name, value]) => Number(document.querySelector(name).getAttribute('aria-valuenow')) === value", arg=[name, value])
            seen.append(page.evaluate(looks, name))
            assert abs(seen[-1]["part"] - value) < .02 and (param != "volume" or abs(seen[-1]["cap"] - value) < .02), f"{name} at {value}: {seen[-1]}"
        assert seen[0]["size"] == seen[1]["size"], f"{name} gets another size with every level: {seen}"
    # While a song plays only the meters move on the Mixer, so nothing else is written there.
    rig.perform({"type": "play"})
    page.wait_for_function("Clock.playing() && !$('dock').hidden && !justTurned()")
    page.wait_for_timeout(700)
    wrote = page.evaluate("""() => new Promise(done => { const wrote = new Set();
        const look = new MutationObserver(list => list.forEach(m => {  // The same attribute again costs nothing.
            if ((!m.attributeName || m.oldValue !== m.target.getAttribute(m.attributeName)) && !m.target.closest?.('.meter'))
                wrote.add((m.target.id || m.target.className || m.target.parentNode && m.target.parentNode.id) + ' ' + (m.attributeName || m.type));
        }));
        look.observe(document.body, {subtree: true, childList: true, characterData: true, attributes: true, attributeOldValue: true});
        setTimeout(() => { look.disconnect(); done(Array.from(wrote)); }, 1200); })""")
    assert not wrote, f"Every tick of the clock writes what stays the same: {wrote}"
    rig.perform({"type": "stop"})
    page.wait_for_function("!Clock.playing()")
    # Every percent of a video changes its own line only.
    for tab, thing in (("#tabMix", ".ch-strip"), ("#tabPerform", ".pad")):
        page.click(tab)
        page.wait_for_selector(thing)
        page.evaluate("""thing => { window.kept = document.querySelector(thing); window.draws = 0;
            [10, 20, 30].forEach(p => applyIncomingState(Object.assign({}, app.state, {camera: {ready: true, here: true, text: '', film: '', state: 'done', take: 1,
                cover: {key: 'k', state: 'making', preview: 0, text: 'Writing the video, ' + p + ' %', step: 'export', percent: p, sound_ms: 0,
                    style: 'studied', mix: 0, again: false, sound: 'raw', sounds: [], job: 0, seen: false}}}))); }""", thing)
        drawn(page)
        assert page.evaluate("kept.isConnected"), f"{thing}: a percent of the video drew the tab again."
    page.close()

    # A phone in the pocket asks nothing.
    page = browser.new_context(viewport={"width": 390, "height": 844}).new_page()
    page.set_default_timeout(5000)
    page.add_init_script("""window.EventSource = undefined; const soon = ms => ms === 1500 ? 100 : ms, wait = setTimeout, every = setInterval;
        window.setTimeout = (what, ms) => wait(what, soon(ms)); window.setInterval = (what, ms) => every(what, soon(ms));""")
    page.goto(base + "/")
    page.wait_for_selector(".pad")
    asked = []
    page.on("request", lambda r: asked.append(r.url.split("/api/")[-1]))
    page.click("#camBtn")
    until(lambda: {"camera", "state?songs=1"} <= set(asked) or page.evaluate("0"))
    page.evaluate(HIDDEN, True)
    page.wait_for_timeout(200)  # What was on its way comes back.
    asked.clear()
    page.wait_for_timeout(500)
    assert not asked, f"A page that nobody sees asks for {set(asked)}."
    page.evaluate(HIDDEN, False)
    until(lambda: {"camera", "state?songs=1"} <= set(asked) or page.evaluate("0"))
    page.close()


def deliberate(browser, base):
    """Panic ends everything, so one slip never does it. A second tap does, and so does holding it for a moment."""
    page = watch(browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True))
    page.set_default_timeout(5000)
    page.goto(base + "/")
    page.wait_for_selector(".pad")
    button, sent = page.locator("#panicBtn"), []
    page.on("request", lambda r: sent.append(r.post_data_json["type"]) if r.url.endswith("/api/perform") else None)
    fingers = page.context.new_cdp_session(page)
    box = button.bounding_box()
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2

    def finger(kind, *at):
        fingers.send("Input.dispatchTouchEvent", {"type": kind, "touchPoints": [{"x": at[0], "y": at[1]}] if at else []})

    def quiet(times):
        """Everything is off, by that many commands, and the button is back to its word."""
        page.wait_for_function("app.state.tracks.every(t => !t.arm)")
        assert sent.count("panic") == times and button.inner_text().strip() == "Panic", f"{sent}, {button.inner_text()}"
        sounds_on(page)

    sounds_on(page, off=False)
    # One tap asks, in words for a screen reader too. The question ends by itself, and nothing happened.
    button.tap()
    assert button.inner_text().strip() == "Again" and "again" in button.get_attribute("aria-label").lower()
    assert "again" in page.text_content("#toast").lower()
    assert button.bounding_box() == box, "The question moves the button away from the finger."
    page.wait_for_function("$('panicBtn').innerText.trim() === 'Panic'")
    assert not page.evaluate("$('toast').classList.contains('show')"), "The message still asks for a second tap, but Panic forgot the first."
    assert "panic" not in sent and page.evaluate("app.state.tracks.some(t => t.arm)"), "One tap stopped everything."
    button.tap()
    button.tap()
    quiet(1)
    # Held: it works while the finger is still down, and letting go asks nothing.
    finger("touchStart", x, y)
    page.wait_for_function("app.state.tracks.every(t => !t.arm)")
    page.evaluate("window.clicks = 0; document.addEventListener('click', () => clicks++, true)")
    finger("touchEnd")
    page.wait_for_function("clicks === 1")
    quiet(2)
    # A finger that trembles holds it too.
    finger("touchStart", x, y)
    finger("touchMove", x + 6, y + 9)
    finger("touchMove", x + 6, y + 18)
    page.wait_for_function("app.state.tracks.every(t => !t.arm)")
    finger("touchEnd")
    quiet(3)
    # A finger that slides away takes it back.
    finger("touchStart", x, y)
    finger("touchMove", x - 60, y + 60)
    page.wait_for_timeout(600)  # Longer than a hold takes.
    finger("touchEnd")
    assert sent.count("panic") == 3 and button.inner_text().strip() == "Panic", "Sliding away from Panic did not take it back."
    # By keyboard: a key that is held down is one tap.
    button.focus()
    page.keyboard.down("Enter")
    page.keyboard.down("Enter")
    page.keyboard.down("Enter")
    assert sent.count("panic") == 3 and button.inner_text().strip() == "Again"
    page.keyboard.up("Enter")
    page.keyboard.press("Enter")
    quiet(4)
    page.close()


def first_taps(browser, base):
    """What somebody taps first gets an answer, and nothing starts, jumps or gets lost behind his back."""
    rig, songs = server.rig, server.rig.songs
    page = watch(browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True))
    page.set_default_timeout(5000)
    page.goto(base + "/")

    def toast():
        return page.evaluate("$('toast').classList.contains('show') ? $('toast').textContent : ''")

    def read(name):
        song_tab(page)
        if page.is_visible("#songChart"):
            page.click("#songBack")
            page.wait_for_selector("#songForm", state="visible")
        page.wait_for_timeout(450)  # The second tap of a double tap opens nothing.
        page.locator("#lists .pick", has_text=name).first.click()
        page.wait_for_selector(".map .bar")

    # A sound that is on stays on, and says how to turn it off.
    for bus in page.evaluate("app.state.buses.map(b => b.id)"):  # One sound per keyboard.
        page.evaluate("bus => { var t = app.state.tracks.find(t => t.bus === bus); if (t) trigger(trackIntent(t, {type:'selectPatch', exclusive:true}), t.name); }", bus)
    page.wait_for_timeout(300)
    page.locator('.pad[aria-pressed="true"]').first.click()
    assert "Layer" in toast(), "A tap on a sound that is on says nothing."

    # A song that never played: a bar says what comes first, and slower opens the song and adds up quick taps.
    active = (songs.active or {}).get("title")
    first, second, third = [s["title"] for s in songs.home()["set"]["songs"]
                            if s["state"] in ("offline", "prepared") and s["title"] != active][:3]
    read(first)
    assert page.evaluate("Song.other()")
    page.click("#bar3")
    assert "Tap Play first" in toast(), "A bar of a song that isn't in Live says nothing."
    page.click("#tSound")
    bpm = page.evaluate("parseFloat($('songBpm').textContent)")
    for _ in range(3):
        page.click('#panel [data-act="speed"][data-value="-2"]')
    page.wait_for_function("bpm => !Song.other() && Math.abs(app.state.tempo - bpm + 6) < .6", arg=bpm, timeout=10000)
    assert not rig.is_playing, "Practice tempo started the song."
    page.click('#panel [data-act="speed"][data-value="original"]')
    page.wait_for_function("bpm => Math.abs(app.state.tempo - bpm) < .6", arg=bpm)
    page.click("#tSound")

    # A part has its own start. Its loop never shows the bar behind it, and Back to start asks first.
    page.locator('#sectionStrip [data-act="section"]').first.click()
    while page.evaluate("Song.part().end - Song.part().start") > 8:
        page.click('[data-act="nudge"][data-step="-1"]')
    page.click("#options")
    assert not page.is_visible("#from"), "Record settings offers a start that a chosen part doesn't use."
    page.click("#options")
    page.evaluate("""() => { window.past = 0; (function look() {
        var loop = app.state.looping;
        if (loop && Clock.playing() && bar() >= loop[1]) past++;
        requestAnimationFrame(look); })();
        function bar() { var at = document.querySelector('.map .bar.at'); return at ? Number(at.dataset.beat) : -1; } }""")
    page.click("#repeat")
    page.wait_for_function("Clock.playing() && app.state.looping")
    turns = page.evaluate("(app.state.looping[1] - app.state.looping[0]) * 60000 / app.state.tempo * 2.5")
    page.wait_for_timeout(turns)
    assert not page.evaluate("past"), "At the turn of a loop the chart shows the bar behind it."
    page.click("#options")
    page.click("#toStart")
    assert page.inner_text("#toStart") == "Restart?" and page.evaluate("Boolean(app.state.looping)"), "Back to start cut the song off."
    page.click("#options")
    page.click("#play")
    page.wait_for_function("!Clock.playing()")

    # Stop counts right after the count-in. A waiting take says so, also to who wants another tempo or part.
    page.wait_for_timeout(450)
    page.click("#record")
    page.wait_for_function("takePhase() === 'recording'", timeout=15000)
    page.click("#takeStop")
    until(lambda: rig.performance.take != "recording")
    page.wait_for_function("takePhase() === 'review'", timeout=10000)
    page.wait_for_function("$('rangeText').textContent === 'Keep or redo the take first'")
    page.click("#tSound")
    page.click('#panel [data-act="speed"][data-value="slow"]')
    assert "Keep or redo" in toast(), "Practice tempo is dead without a word."
    over = page.evaluate("$('toast').getBoundingClientRect().bottom - $('takeBar').getBoundingClientRect().top")
    assert -40 < over <= 0, "A message covers the take bar, or stands far from it."
    page.click("#tSound")
    page.wait_for_function("!$('takeKeep').disabled && Date.now() - app.takeSince > 450")  # Not the second tap of a double tap.
    page.click("#takeKeep")
    page.wait_for_function("takePhase() === 'idle'")

    # Record on a song that is only read opens it first. Another tab or Panic takes that back.
    soon = songs._soon
    songs._soon = lambda wait, then, *more: soon(2 if then == songs._loaded else wait, then, *more)
    try:
        for name, away in ((second, "#tabMix"), (third, "#panicBtn")):
            read(name)
            page.click("#record")
            page.wait_for_function("$('songState').textContent.indexOf('Opening') === 0")
            (panic(page) if away == "#panicBtn" else page.click(away))
            until(lambda: (songs.active or {}).get("title") == name, 8)  # It opens, and that is all.
            page.wait_for_timeout(700)
            assert rig.performance.take == "idle" and not rig.is_playing, f"{away} did not take Record back."
    finally:
        songs._soon = soon
    sounds_on(page)

    # A title that did not arrive waits in its field, also when the player looked elsewhere meanwhile.
    song_tab(page)
    if page.is_visible("#songChart"):
        page.click("#songBack")
    page.wait_for_selector("#songForm", state="visible")
    page.fill("#songInput", "My new title")
    page.route("**/api/songs", lambda route: route.abort() if route.request.method == "POST" else route.continue_())
    page.click("#songLoad")
    page.click("#tabMix")
    page.wait_for_function("/doesn’t answer|may still count/.test($('toast').textContent)", timeout=15000)
    page.unroute_all()
    song_tab(page)
    if page.is_visible("#songChart"):
        page.click("#songBack")
    page.wait_for_function("$('songInput').value === 'My new title'")
    page.fill("#songInput", "")

    # Every channel opens and closes in sight, and the focus stays on its button.
    page.click("#tabMix")
    for width, height in ((390, 844), (667, 375)):
        page.set_viewport_size({"width": width, "height": height})
        for number in range(page.locator(".ch-open").count()):
            button = page.locator(".ch-open").nth(number)
            button.scroll_into_view_if_needed()
            for wide in (True, False):
                button.click()
                page.wait_for_timeout(350)
                seen = page.evaluate("""() => { var b = document.activeElement, r = b.closest('.ch-strip').getBoundingClientRect(), box = document.querySelector('.channels').getBoundingClientRect();
                    return b.matches('.ch-open') && r.left >= box.left - 1 && r.right <= box.right + 1; }""")
                assert seen, f"Channel {number} is out of sight {'open' if wide else 'closed'} at {width}x{height}."
    page.set_viewport_size({"width": 390, "height": 844})
    page.close()


def heard(browser, base):
    """What a screen reader hears: every control has a name of its own, and news is said once."""
    page = watch(browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True))
    page.set_default_timeout(5000)
    page.goto(base + "/")
    # A screen reader jumps from heading to heading and from landmark to landmark.
    assert page.get_by_role("heading", level=1).all_inner_texts() == ["Third Hand"]
    assert page.get_by_role("banner").get_by_role("button", name="Settings").is_visible()
    assert page.get_by_role("region", name="Transport").get_by_role("button", name="Record").is_visible()
    page.click("#tabMix")
    for number in range(page.locator(".ch-open").count()):
        page.locator(".ch-open").nth(number).click()
    unnamed = """box => { var seen = {}; return Array.from(document.querySelectorAll(box + ' button, ' + box + ' [role=slider]'))
        .filter(b => b.offsetParent).map(b => b.getAttribute('aria-label') || b.textContent).filter(n => seen[n] || !(seen[n] = 1)); }"""
    assert not page.evaluate(unnamed, ".channels"), page.evaluate(unnamed, ".channels")
    assert page.locator('.channels [role="group"][aria-label]').count() == page.locator(".ch-strip").count()
    fader = page.locator(".v-fader").first
    fader.focus()
    before = float(fader.get_attribute("aria-valuenow"))
    page.keyboard.press("PageDown")
    page.wait_for_function("was => Math.abs(document.activeElement.getAttribute('aria-valuenow') - was + .1) < .02", arg=before)
    page.keyboard.press("PageUp")
    page.evaluate("app.open = {}; render()")
    page.click("#cfgBtn")
    page.wait_for_selector("#tHap")
    for name in ("Vibrate on tap", "Keep screen awake"):
        assert page.locator(f'#dialog button[aria-label="{name}"][aria-pressed]').count() == 1, name
    assert page.locator('#thDark[aria-pressed="true"], #thLight[aria-pressed="true"]').count() == 1
    page.keyboard.press("Escape")

    page.click("#tabPerform")
    page.evaluate("linkLost()")
    assert page.evaluate("$('newsSay').textContent === GONE"), "On Stage a lost connection is silent."
    page.wait_for_function("$('newsSay').textContent === 'Connected again.'", timeout=10000)
    # A song that somebody waits for is announced on every tab.
    song_tab(page)
    if page.is_visible("#songChart"):
        page.click("#songBack")
    page.wait_for_selector("#songForm", state="visible")
    page.fill("#songInput", "Quiet Harbour")
    page.click("#songLoad")
    page.wait_for_function("$('songInput').value === ''")
    page.click("#tabPerform")
    page.wait_for_function("/ (is ready|did not download)\\.$/.test($('newsSay').textContent)", timeout=30000)
    page.close()


def deleted(browser, base):
    """A song is deleted on its own page, with two taps. It leaves the list, Live and this PC, and its takes are asked about."""
    rig, songs = server.rig, server.rig.songs
    rig.perform({"type": "stop"})
    songs.do({"do": "close"})
    page = watch(browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True))
    page.set_default_timeout(5000)
    page.goto(base + "/")
    song_tab(page)
    gone, panel = page.locator("#panel [data-act=gone]"), page.locator("#panel")

    def settings(name):
        if page.is_visible("#songBack"):
            page.click("#songBack")
        page.locator(".pick", has_text=name).click()
        page.wait_for_function("name => $('songTitle').textContent === name", arg=name)
        page.wait_for_timeout(420)
        if not gone.is_visible():  # The panel stays open while the list is looked at.
            page.click("#tSound")
        gone.wait_for()

    def sure():
        gone.click()
        page.wait_for_timeout(450)  # An answer counts from 0.4 s on.
        gone.click()

    # One tap only asks, the second one of a double tap is no answer, and no answer is a no.
    settings("Glass Elevator")
    assert gone.inner_text() == "Delete song" and "A deleted song leaves every list, Live and this PC." in panel.inner_text()
    gone.scroll_into_view_if_needed()
    place = gone.bounding_box()
    gone.dblclick()
    assert gone.inner_text() == "Delete?" and gone.bounding_box() == place, "The question moved away from the finger."
    assert "Delete Glass Elevator?" in page.text_content("#say")
    look(page, "delete")
    gone.filter(has_text="Delete song").wait_for()
    sure()
    page.wait_for_selector("#songForm", state="visible")
    page.wait_for_function("!$('lists').textContent.includes('Glass Elevator')")

    # What Live plays stays, and the page says why.
    songs.do({"do": "play", "item": next(s["id"] for s in songs.home()["set"]["songs"] if s["title"] == "Cold Coffee")})
    page.wait_for_function("$('songState').textContent === 'Playing'")
    settings("Cold Coffee")
    sure()
    page.wait_for_function("document.body.innerText.includes('Live is playing. Stop it first.')")
    assert songs.active["title"] == "Cold Coffee" and page.is_visible("#songTitle")
    rig.perform({"type": "stop"})

    # A song with a take asks once more, with the words of Live. Whoever leaves is not one tap away from deleting it.
    rig.perform({"type": "recordTake", "bars": 0})
    until(lambda: rig.performance.take == "recording", 5)
    rig.perform({"type": "stopTake"})
    until(lambda: rig.performance.take == "review", 5)
    rig.perform({"type": "keepTake"})
    idle(page)
    settings("Cold Coffee")
    gone.scroll_into_view_if_needed()
    place = gone.bounding_box()
    sure()
    gone.filter(has_text="Delete anyway").wait_for()
    assert re.search(r"This song has \d+ takes?\. (It stays|They stay) in Live, muted\.", panel.inner_text()), panel.inner_text()
    assert gone.bounding_box() == place, "The question moved away from the finger."
    look(page, "delete-takes")
    page.click("#tSound")
    page.click("#tSound")
    assert gone.inner_text() == "Delete song"
    sure()
    gone.filter(has_text="Delete anyway").wait_for()
    page.wait_for_timeout(450)
    gone.click()
    page.wait_for_function("!$('lists').textContent.includes('Cold Coffee')")
    assert songs.active is None and page.locator("#songForm").is_visible()
    page.close()


def by_keyboard(browser, base):
    """Nobody who uses a keyboard is thrown back to the start of the page, and the chart is one stop."""
    page = watch(browser.new_page(viewport={"width": 390, "height": 844}))
    page.set_default_timeout(5000)
    page.goto(base + "/")
    song_tab(page)

    def press(target, key="Enter"):
        page.focus(target)
        page.keyboard.press(key)
        page.wait_for_timeout(120)
        assert page.evaluate("document.activeElement !== document.body && Boolean(document.activeElement.offsetParent)"), f"{target} lost the focus."

    for target in ("#songMenu", "[data-act=sets]", "#lists [data-act=menu]", "[data-act=editSet]", "[data-act=pickSong]", "[data-act=putSong]",
                   "[data-act=undoSet]", "[data-act=nameSet]", "[data-act=keepName]", "[data-act=editSet]"):
        press(target)
        page.wait_for_timeout(300)  # Rows that just appeared ignore a double tap.
    press('.row:has-text("Northbound") .pick')
    page.wait_for_selector(".map .bar")
    page.focus("#songBack")
    way = []
    while "play" not in way and len(way) < 25:
        page.keyboard.press("Tab")
        way.append(page.evaluate("document.activeElement.id"))
    assert "play" in way and len([i for i in way if i.startswith("bar") and i != "bars"]) == 1, f"The chart is in the way of a keyboard: {way}"
    page.focus("#bar0")
    for key, bar in (("ArrowRight", "bar1"), ("ArrowDown", "bar5"), ("ArrowUp", "bar1"), ("ArrowLeft", "bar0")):
        page.keyboard.press(key)
        assert page.evaluate("document.activeElement.id") == bar, f"{key} went to the wrong bar."
    for target in ("#tSound", "#panel [data-act=editing]", "#bar2", "#panel [data-act=cancelEdit]", "#tEdit", "#tSound", "#panel [data-act=keyPanel]",
                   "#panel [data-act=sound]", "#tShift", "#tShift", "#tBalance", "#tBalance",
                   '#sectionStrip [data-value="1"]', '[data-act=nudge][data-step="1"]', "[data-act=whole]"):
        press(target)
    page.click("#tabPerform")
    was = page.get_attribute("#keyUp", "aria-label")
    press("#keyUp")
    page.wait_for_function("was => $('keyUp').getAttribute('aria-label') !== was && document.activeElement.id === 'keyUp'", arg=was)
    server.rig.perform({"type": "transpose", "step": -1})
    page.close()


def answers(browser, base):
    """What Live asks after a tap, and what must not get lost while a new song gets ready or the network drops."""
    rig, songs = server.rig, server.rig.songs
    page = watch(browser.new_page(viewport={"width": 390, "height": 560}, has_touch=True))
    page.set_default_timeout(8000)
    page.add_init_script("""const real = setTimeout;
        window.setTimeout = (what, ms) => real(what, ms === 10000 ? 50 : ms);""")  # Ten seconds pass at once.
    page.goto(base + "/")
    page.click("#tabSong")

    # The question stands below the song that was tapped, also far down in the list.
    row, ask = page.locator(".row", has_text="Borrowed Time"), page.locator(".line.asks")
    row.locator(".do").click()
    ask.locator("[data-act=activate]").wait_for()
    look(page, "asks")
    line, room = ask.bounding_box(), page.locator("#lists").bounding_box()
    assert line["y"] >= room["y"] and line["y"] + line["height"] <= room["y"] + room["height"] + 1, (line, room)
    ask.locator("[data-act=cancel]").click()
    ask.wait_for(state="detached")

    # Record opens the song of the chart first. However long the player thinks about the question, its answer records.
    row.locator(".pick").click()
    page.wait_for_selector(".map .bar")
    page.click("#options")
    assert page.inner_text("#takeHelp") == "Opens Borrowed Time in Live and records it from the start.", page.inner_text("#takeHelp")
    page.click("#options")
    page.click("#record")
    go = page.locator("#nextLine [data-act=activate]")
    go.wait_for()
    page.wait_for_timeout(200)
    assert go.inner_text() == "Record anyway"
    go.tap()
    page.wait_for_function("app.state.take !== 'idle'")
    assert songs.active["title"] == "Borrowed Time"
    for step in ("stopTake", "keepTake", "stop"):
        rig.perform({"type": step})
    page.wait_for_function("app.state.take === 'idle' && !Clock.playing()")

    # A song gets ready while a chord is changed. The chord stays, and Live has the new song all the same.
    page.click("#songBack")
    page.fill("#songInput", "late arrival")
    page.click("#songLoad")
    page.wait_for_selector(".row[data-job]")
    row.locator(".pick").click()
    page.click("#tSound")
    page.click("#panel [data-act=editing]")
    page.click("#bar4")
    page.click("[data-act=quality][data-value=min7]")
    page.wait_for_function("$('playWhat').textContent === 'Late Arrival' || app.state.is_playing || $('songState').textContent === 'Tap Play to start it'")
    assert songs.active["title"] == "Late Arrival"
    assert page.inner_text("#songTitle") == "Borrowed Time" and page.locator("#panel").is_visible()
    page.click("[data-act=saveEdit]")
    page.wait_for_function("$('panel').hidden && $('bar4').textContent.includes('m7')")

    # One download fails and the next one works. The tab says so, also on a page that was just opened.
    page.click("#songBack")
    for title in ("fail to load", "good one"):
        page.fill("#songInput", title)
        page.click("#songLoad")
    page.reload()
    page.wait_for_function("/%$/.test($('tabSong').textContent)")
    page.wait_for_function("$('tabSong').textContent === 'Songs failed'")
    page.click("#tabSong")
    page.locator(".row.bad", has_text="fail to load").wait_for()

    # A lost request is not a video that this phone can't show.
    asked = []

    def preview(route):
        asked.append(route.request.headers.get("range"))
        if len(asked) < 3:
            route.abort("internetdisconnected")
        else:
            route.fulfill(status=200, content_type="video/mp4", body=b"no video")

    page.route("**/api/cover/*/plan", lambda route: route.fulfill(
        json={"plans": dict.fromkeys(("normal", "downbeats", "studied"), [
            {"start": 0, "end": 5, "fade_in": 0, "fade_out": 1, "aim": [0.5, 0.5], "keyframes": [[0, 1], [5, 1]]}]), "late": 0}))
    page.route("**/api/cover/*/preview*", preview)
    page.evaluate("""() => { app.state.camera = {ready:true, text:'', film:'', state:'done',
        cover:{key:'k1', state:'making', preview:1, text:'Making the video, 10 %', sound_ms:0, style:'studied', mix:0, again:false}};
        updateTake(); }""")
    # Wait for the actual range probe, which can take longer than 500 ms on a busy PC.
    with page.expect_event("requestfailed", predicate=lambda req: "/preview" in req.url
                           and req.headers.get("range") == "bytes=0-99"):
        page.click("#lineAct")
    assert len(asked) == 2 and page.inner_text("#coverText") == "Making the video, 10 %", asked
    page.wait_for_function("$('coverText').textContent.startsWith('This phone can’t show the camera’s video.')")
    page.close()


def whole(browser, base):
    """The page with the real library, queue and loading. Only YouTube, the audio work and Live are stand-ins."""
    sys.path.insert(1, str(Path(__file__).resolve().parent))
    import library
    import studio
    from test_requests import Live
    from test_worker import WorkerFolder, behave, ready_studio
    rig, live, demo = server.rig, Live(), server.rig.songs
    found = [dict(id=c * 11, title=t, channel=a, duration=s) for c, t, a, s in (
        ("a", "Fan cover of Mirrors", "Somebody", 300), ("b", "Mirrors (Official Video)", "Justin Timberlake", 484))]
    sent, place, over = rig.send_osc, rig.performance.song_time, threading.Event()
    with WorkerFolder() as folder, patch.object(studio, "WINDOWS", True), \
            patch.object(studio, "STEM", None):
        root = Path(folder)
        plan = dict(seconds=8, step=0.15, entries={"mirors justin timberlak": found})
        tools = ready_studio(root / "app", stay=["*", "downloading"], **plan)  # A slow computer shows a step late, so each one waits for it.
        rig.perform({"type": "stop"})
        rig.send_osc = live.send  # Before Songs, which keeps it.
        songs = server.Songs(rig, library.Library(root / "app" / "library", root / "Music"), tools)
        songs.carrier.drives = lambda: []
        errors = []

        def turn():
            """Live answers, as it would over the network."""
            count = 0
            while not over.wait(0.03):
                count += 1
                with rig.lock:
                    for address, args in live.answer():
                        if address == "/live/song/get/is_playing":
                            rig.is_playing = bool(args[0])
                        songs.receive(address, args)
                    if count % 10 == 0:
                        songs.poll()
                    if rig.is_playing:  # A Live that stands still while it plays is one that the page waits for.
                        rig.performance.song_time += .06
                rig._changed.set()

        rig.use_songs(songs)
        songs.log = lambda error, **more: errors.append(repr(error))
        songs.library.open()
        thread = threading.Thread(target=turn, daemon=True)
        thread.start()
        page = watch(browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True))
        page.set_default_timeout(15000)
        try:
            page.goto(base + "/")
            page.click("#tabSong")
            page.locator("#lists .note", has_text="Type a song on top").wait_for()
            page.fill("#songInput", "mirors justin timberlak")
            page.keyboard.press("Enter")
            page.locator("#lists .state", has_text="Downloading").wait_for()
            behave(tools, stay=["*", "beat"], **plan)
            page.wait_for_function("$('songState') && $('songState').textContent === 'Ready in Live'")
            assert page.inner_text("#songTitle") == "Mirrors", page.inner_text("#songTitle")
            assert live.active["bpm"] == 120 and live.active["meter"] == [4, 4] and not live.playing
            live.playing, live.plays = True, live.plays + 1  # The player taps Play in Live itself.
            page.wait_for_function("$('songState').textContent === 'Playing'")
            page.click("#songBack")
            page.fill("#songInput", "second song")
            page.click("#songLoad")
            row = page.locator("#lists .row", has_text="Second Song")
            row.locator(".do", has_text="Play").wait_for()
            page.wait_for_function("!document.querySelector('#lists').textContent.includes('Adding')")
            assert live.playing and live.active["title"] == "Mirrors" and len(live.files) == 2, "A new song disturbed Live."
            behave(tools, **plan)  # From here on the finished versions come, each as a muted track more.
            row.locator(".do").click()
            row.locator(".do", has_text="Switch?").wait_for()
            page.wait_for_timeout(420)  # Longer than a double tap.
            row.locator(".do", has_text="Switch?").click()  # Another song plays, so it asks once.
            page.wait_for_function("$('songTitle').textContent === 'Second Song' && $('songState').textContent === 'Playing'")
            assert live.playing and live.active["title"] == "Second Song"
            assert not errors, errors
        finally:
            page.close()
            over.set()
            thread.join()
            rig.send_osc, rig.is_playing, rig.performance.song_time = sent, False, place
            rig.use_songs(demo)
            songs.close()


def setlists(browser, base):
    """Lists from the phone: every change, every slip that was thought of, a bad link and a second phone."""
    songs = server.rig.songs
    songs.close()
    songs = server.rig.songs = server.DemoSongs(server.rig)
    songs.changed = lambda what: server.rig._changed.set()
    calm = (songs.active, songs.next, server.rig.is_playing)
    pages = []
    for _ in range(2):
        page = watch(browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True).new_page())
        page.set_default_timeout(5000)
        page.goto(base + "/")
        page.wait_for_selector(".pad")
        page.click("#tabSong")
        page.wait_for_selector(".row .pick")
        pages.append(page)
    page, other = pages
    tapped = []
    page.on("request", lambda r: tapped.append(r.post_data_json) if r.method == "POST" else None)

    def titles(p):
        return p.locator("#lists .row .pick b").all_inner_texts()

    def both(text):
        """The change is on both phones, and Live was left alone."""
        page.locator(".guide", has_text=text).wait_for()
        page.wait_for_function("!document.querySelector('.guide').textContent.includes('Saving')")
        rows = [r["title"] for r in songs.home()["set"]["songs"]]
        for p in pages:  # Recent songs may follow below.
            p.wait_for_function("""wanted => { const got = Array.from(document.querySelectorAll('#lists .row .pick b'), b => b.textContent);
                return wanted.every((title, i) => got[i] === title); }""", arg=rows)
        assert (songs.active, songs.next, server.rig.is_playing) == calm, "Editing a list changed something in Live."

    def turn(selector):
        """To another sheet. Its rows take no taps for the first moment."""
        page.click(selector)
        page.wait_for_timeout(450)

    def show(name):
        look(page, name)
        for width in (390, 320):
            page.set_viewport_size({"width": width, "height": 568})
            cut = page.evaluate("""Array.from(document.querySelectorAll('#lists button, #songLoad'))
                .filter(b => b.scrollWidth > b.clientWidth + 1).map(b => b.textContent)""")
            assert not cut, f"{name} at {width}: {cut} are cut off"
        page.set_viewport_size({"width": 390, "height": 844})

    def edit():
        menu(page, "Edit the list")
        page.wait_for_selector(".guide")
        page.wait_for_timeout(450)

    def lists():
        menu(page, "Lists")
        page.wait_for_selector(".guide")
        page.wait_for_timeout(450)

    start = titles(page)
    assert len(start) == 18
    # A double tap on a song picks it and lets go of it again.
    edit()
    assert page.locator("#songForm").is_hidden()
    show("set-edit")
    page.dblclick('.pick[data-value="i_4"]')
    page.locator(".guide", has_text="Tap a song to move it").wait_for()
    assert not tapped, f"A slip on a song did {tapped}"
    before = page.locator('.pick[data-value="i_4"]').bounding_box()
    page.click('.pick[data-value="i_4"]')
    page.wait_for_selector(".put")
    assert page.locator('.pick[data-value="i_4"]').bounding_box() == before, "Picking a song moved the rows."
    show("set-picked")

    # Two taps move a song to any place. Undo brings it back.
    page.click('.put[data-value="1"]')
    both("Moved to 02: Second Street Shuffle.")
    assert titles(page)[:3] == [start[0], start[4], start[1]]
    page.click('[data-act="undoSet"]')
    page.wait_for_function("!document.querySelector('[data-act=undoSet]')")
    assert titles(page) == start

    # A double tap on Take out takes one song out, not two, and doesn't undo it either.
    page.click('.pick[data-value="i_2"]')
    page.dblclick('[data-act="outSong"]')
    both("Took out After Hours.")
    assert titles(page) == start[:2] + start[3:]

    # The answer to a tap gets lost: the phone asks again, and the PC does it once.
    page.route("**/api/songs", lambda route: (route.fetch(), route.abort()), times=1)
    page.click('.pick[data-value="i_3"]')
    page.click('[data-act="outSong"]')
    both("Took out Paper Lanterns.")
    assert len(titles(page)) == 16
    # While a slow PC hasn't answered, further taps wait.
    held = []
    page.route("**/api/songs", lambda route: held.append(route), times=1)
    page.click('.pick[data-value="i_0"]')
    page.click('.put[data-value="3"]')
    page.locator(".guide", has_text="Saving…").wait_for()
    count = len(tapped)
    page.click('[data-act="outSong"]')
    assert len(tapped) == count
    held[0].continue_()
    page.wait_for_function("document.querySelector('.guide').textContent.includes('Moved to 04: Northbound.')")

    # The other phone loses an answer, and still ends up with the same setlist.
    other.route("**/api/songs", lambda route: route.abort(), times=1)
    page.click('.pick[data-value="i_6"]')
    page.click('[data-act="outSong"]')
    both("Took out Harbour Lights")
    # It plays a song: that must not pull the sheet away here, where a tap would then jump in the song.
    other.locator(".row", has_text="Sundial").locator(".do").click()
    other.wait_for_selector(".map .bar")
    page.wait_for_function("app.state.is_playing && Clock.playing()")
    assert page.locator(".guide").is_visible()
    server.rig.perform({"type": "stop"})
    songs.do({"do": "close"})
    other.wait_for_selector("#songForm:not([hidden])")

    # Rename, make one, fill it and go back, with double taps where a song row appears next.
    page.click('[data-act="nameSet"]')
    assert page.input_value("#songInput") == "My songs"
    show("set-name")
    page.fill("#songInput", "Saturday")
    page.click("#songLoad")
    both("Renamed My songs to Saturday.")
    turn('[data-act="editSet"]')
    lists()
    page.fill("#songInput", "Friday")
    page.keyboard.press("Enter")
    page.locator("#lists .note", has_text="Type a song on top").wait_for()
    show("set-new")
    page.fill("#songInput", "Sundial")
    page.keyboard.press("Enter")
    page.wait_for_selector(".map .bar", timeout=8000)  # A saved song: at once in Live, with its chart.
    other.wait_for_selector(".map .bar")  # On the other phone too.
    for p in pages:
        p.click("#songBack")
    page.wait_for_function("document.querySelectorAll('#lists .row').length === 1")
    calm = (songs.active, songs.next, server.rig.is_playing)
    lists()
    show("set-all")
    assert not page.locator('[data-act="undoSet"]').count(), "Undo is offered where nobody sees what it does."
    page.locator(".row", has_text="Saturday").dblclick()
    page.locator("#lists .head", has_text="Saturday").wait_for()
    page.evaluate("document.querySelector('#lists .row .pick').click()")  # The second tap, just as the songs appear.
    other.locator("#lists .head", has_text="Saturday").wait_for()
    page.wait_for_timeout(300)
    assert not any(t["do"] not in ("set", "grab") for t in tapped), "A double tap on a list played a song."

    # Deleting is one tap at the end of the sheet, and one tap brings everything back.
    kept = titles(page)
    edit()
    page.click('[data-act="deleteSet"]')
    page.locator(".guide", has_text="Deleted Saturday.").wait_for()
    other.locator("#lists .row", has_text="Sundial").wait_for()
    page.click('[data-act="undoSet"]')
    page.locator(".row.on", has_text="Saturday").wait_for()
    turn('#lists [data-act="menu"]')
    turn('[data-act="back"]')
    assert titles(page) == kept
    songs.do({"do": "close"})  # With a song, the band sees its chart instead.
    band = browser.new_page()
    band.goto(base + "/band")
    band.wait_for_selector("#cues", state="visible")
    assert not band.locator("[data-act$=Set], [data-act$=Song]").count(), "Bandmates got controls."
    for p in (band, page, other):
        p.close()


def late_answer(browser, base):
    """An answer held up on a bad link must not replace newer news from the PC."""
    page = browser.new_page(viewport={"width": 390, "height": 844})
    page.set_default_timeout(5000)
    page.goto(base + "/")
    page.wait_for_selector(".pad")
    panic(page)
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


def band_after_update(browser, base):
    """A band page that stays open loads the new version by itself, like the player's page."""
    band = watch(browser.new_page(viewport={"width": 768, "height": 1024}))
    band.goto(base + "/band")
    band.wait_for_function("app.page")
    band.evaluate("window.before = true")
    server.rig.page, was = "another", server.rig.page
    try:
        server.rig._schedule_broadcast(immediate=True)
        band.wait_for_function("!window.before && app.page === 'another'", timeout=10000)
    finally:
        server.rig.page = was
    band.close()


def new_version(page, base):
    """The window on the PC tells about a newer Third Hand, quietly, and can be told to stop looking."""
    assert page.locator("#versions").is_hidden(), "The demo speaks of new versions, and it never looks."
    told = {"on": True, "release": "", "page": "", "file": "ThirdHand-Setup.exe", "state": ""}
    asked = []

    def network(route):
        route.fulfill(json=dict(route.fetch().json(), versions=told))

    def choose(route):
        asked.append(route.request.url.rsplit("/", 1)[-1])
        if asked[-1] != "versions-now":
            told.update(on=asked[-1] == "versions-on", release="", page="", state="")
        route.fulfill(json={"ok": True})

    page.route("**/api/network", network)
    page.route("**/api/local/versions-*", choose)
    page.goto(base + "/connect")
    page.get_by_text("Updates itself", exact=True).wait_for()
    assert page.locator("#newRow").is_hidden(), "It announces a version that isn't there."
    check(page, "versions-none", 964, 721)
    told.update(release="2.0.0 beta 5", page="https://github.com/brahimxallal/Third-Hand/releases/tag/v2.0.0-beta.5",
                state="ready")
    page.evaluate("refresh()")
    page.get_by_text("Third Hand 2.0.0 beta 5 is out").wait_for()
    link = page.locator("#newPage")
    assert link.get_attribute("href") == told["page"] and link.get_attribute("rel") == "noopener noreferrer"
    assert link.bounding_box()["height"] >= 40
    check(page, "version-ready", 964, 721)
    check(page, "version-ready-narrow")
    page.click("#newNow")
    for state, title, words, linked in (
            ("waiting", "is out", "when nothing is playing", True), ("installing", "is out", "comes back by itself", False),
            ("failed", "is out", "could not install it", True), ("refused", "is out", "keeps working", False),
            ("manual", "is out", "Download ThirdHand-Setup.exe", True), ("updated", "was updated", "as they were", True)):
        told["state"] = state
        page.evaluate("refresh()")
        page.locator("#newHow", has_text=words).wait_for()
        assert title in page.locator("#newName").inner_text() and page.locator("#newNow").is_hidden(), state
        assert link.is_visible() == linked, state
        check(page, "version-" + state, 964, 721)
    page.click("#versions summary")
    check(page, "versions-open", 964, 721)
    page.click("#versionsTurn")
    page.get_by_text("Doesn’t update itself").wait_for()
    assert page.locator("#newRow").is_hidden(), "It still announces a version after it was turned off."
    page.click("#versionsTurn")
    page.get_by_text("Updates itself", exact=True).wait_for()
    assert asked == ["versions-now", "versions-off", "versions-on"], asked
    told["file"] = "ThirdHand.exe"
    page.evaluate("refresh()")
    page.get_by_text("Looks for new versions once a day").wait_for()
    assert "replace this copy yourself" in page.locator("#versionsHow").inner_text()
    # After an update this window still has the page of the version before.
    page.route("**/api/health", lambda route: route.fulfill(json=dict(route.fetch().json(), release="9.9.9")))
    page.evaluate("window.before = true")
    page.evaluate("refresh()")
    page.wait_for_function("!window.before")
    page.unroute_all()


def own_wifi(page, base):
    """Where no Wi-Fi is, one click makes one, and two codes bring a phone in. The second one comes by itself."""
    off = {"on": False, "starting": False, "name": "", "password": "", "phones": 0, "reason": "", "why": ""}
    on = {**off, "on": True, "name": "Third Hand K7", "password": "abcdefgh2345"}
    own = {"kind": "hotspot", "label": "Wi-Fi of this PC", "ip": "192.168.137.1", "url": "http://192.168.137.1:8765", "priority": 1}
    home = {"kind": "wifi", "label": "Wi-Fi", "ip": "192.168.1.20", "url": "http://192.168.1.20:8765", "priority": 0}
    told, asked, answers = {"endpoints": [], "link": "no_network", "wifi": off}, [], []

    def click(route):
        asked.append(route.request.url.rsplit("/", 1)[-1])
        status, change = answers.pop(0)
        told.update(change)
        route.fulfill(status=status, json={"ok": status == 200, "error": {"code": "refused", "message": told["wifi"]["why"]}})

    page.route("**/api/network", lambda route: route.fulfill(json=dict(route.fetch().json(), **told)))
    page.route("**/api/health", lambda route: route.fulfill(json=dict(route.fetch().json(), demo=False, platform="Windows")))
    page.route("**/api/local/wifi-*", click)
    page.route("**/api/qr.svg*", lambda route: route.fulfill(body=server.qr_svg(route.request.url), content_type="image/svg+xml"))
    page.set_viewport_size({"width": 964, "height": 721})
    page.goto(base + "/connect")
    page.get_by_text("No Wi-Fi here?").wait_for()
    check(page, "wifi-offer", 964, 721)
    check(page, "wifi-offer-narrow")
    # A mixer on a cable is no way for a phone. Whoever knows better gets the code with one more click.
    cable = {"kind": "ethernet", "label": "Cable", "ip": "10.0.0.5", "url": "http://10.0.0.5:8765", "priority": 4}
    told.update(endpoints=[cable], link="ready")
    page.evaluate("refresh()")
    page.locator("#next", has_text="Show the code for Cable").wait_for()
    assert page.locator("#wifiOn").is_visible() and page.locator("#code").is_hidden()
    check(page, "wifi-cable", 964, 721)
    check(page, "wifi-cable-narrow")
    page.click("#next")
    page.get_by_text("Scan with your phone").wait_for()
    assert page.locator("#code").is_visible() and page.locator("#wifiOn").is_hidden()
    told.update(endpoints=[], link="no_network")
    page.evaluate("refresh()")
    page.get_by_text("No Wi-Fi here?").wait_for()
    why = "Wi-Fi is turned off on this PC. Turn it on, then try again."
    answers.append((409, {"wifi": {**off, "reason": "off", "why": why}}))
    page.click("#wifiOn")
    page.locator("#wifiOn", has_text="Try again").wait_for()
    assert page.locator("body").inner_text().count(why) == 1, "The same reason is shown twice."
    check(page, "wifi-reason", 964, 721)
    page.set_viewport_size({"width": 964, "height": 721})
    answers.append((200, {"wifi": on}))
    page.click("#wifiOn")
    page.get_by_text("Step 1 of 2: join the Wi-Fi").wait_for()
    assert "role=wifi" in page.locator("#code").get_attribute("src") and page.locator("#next").is_hidden()
    told.update(endpoints=[own], link="ready")
    page.locator("#next", has_text="Already joined").wait_for(timeout=3000)
    check(page, "wifi-join", 964, 721)
    check(page, "wifi-join-narrow")
    page.click("#manual summary")
    assert page.locator("#pin").inner_text() == on["password"] and page.locator("#address").is_hidden()
    check(page, "wifi-by-hand", 964, 721)
    check(page, "wifi-by-hand-narrow")
    page.click("#manual summary")
    told["wifi"] = {**on, "phones": 1}
    page.get_by_text("Step 2 of 2: open Third Hand").wait_for(timeout=3000)  # Nobody has to click for it.
    assert "role=control" in page.locator("#code").get_attribute("src")
    check(page, "wifi-open", 964, 721)
    page.click("#next")
    page.get_by_text("Step 1 of 2: join the Wi-Fi").wait_for()
    page.click("#next")
    page.click("#band")
    page.get_by_text("Step 1 of 2: join the Wi-Fi").wait_for()
    page.click("#next")
    page.get_by_text("Step 2 of 2: open the band view").wait_for()
    answers.append((200, {"wifi": off, "endpoints": [home]}))
    page.click("#wifiOff")
    page.get_by_text("Share with your band").wait_for()
    assert page.locator("#wifiText").is_hidden() and page.locator("#next").is_hidden()
    page.click("#control")
    # A Wi-Fi that keeps the devices apart: the same button is under the other ways.
    page.get_by_text("Other ways to connect").click()
    check(page, "wifi-other-ways", 964, 1100)
    answers.append((200, {"wifi": on, "endpoints": [home, own]}))
    page.set_viewport_size({"width": 964, "height": 721})
    page.click("#wifiOnToo")
    page.get_by_text("Step 1 of 2: join the Wi-Fi").wait_for()
    assert page.evaluate("scrollY") == 0, "The code is out of sight."
    page.select_option("#network", home["url"])
    page.get_by_text("Scan with your phone").wait_for()
    assert page.locator("#next").is_hidden() and asked == ["wifi-on", "wifi-on", "wifi-off", "wifi-on"], asked
    page.unroute_all()


def one_error(page, base):
    """A waiting AbletonOSC update is explained once, also after Check again."""
    message = "Close Ableton Live to finish the update of AbletonOSC. Then open it again."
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

    # Live still answers with the older script. That isn't ready, and a script somebody changed needs Repair in sight.
    def answers(status, ok):
        def health(route):
            data = route.fetch().json()
            data.update(demo=False, osc_connected=True, bridge=True, tracks=8, osc_install=dict(waiting, status=status, ok=ok))
            route.fulfill(json=data)
        return health

    page.route("**/api/health", answers("live_running", False))
    page.goto(base + "/connect")
    page.wait_for_function("document.getElementById('headline').textContent === 'Close Live to finish'")
    assert "update is waiting" in page.inner_text("#osc") and "close it" in page.inner_text("#guidance")
    page.unroute_all()
    page.route("**/api/health", answers("updated", True))
    page.reload()
    page.wait_for_function("document.getElementById('headline').textContent === 'Ready to play'")
    assert "open it again" not in page.inner_text("#library"), "Asks for what the player has just done."
    page.unroute_all()
    page.route("**/api/health", answers("custom_script", True))
    page.reload()
    page.wait_for_function("document.getElementById('fix').offsetParent && document.getElementById('fix').textContent === 'Repair'")
    assert "was preserved" in page.inner_text("#library"), page.inner_text("#library")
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
    stage_page.evaluate("perform({type: 'recordTake', bars: 0, from: 'start', clapper: false})")
    title(stage_page, "Recording")
    relay.open.clear()
    stage_page.get_by_text("Reconnecting to Third Hand").wait_for(timeout=12000)
    title(stage_page, "The PC doesn’t answer")
    assert stage_page.locator("#takeLine").inner_text() == "Recording goes on in Live by itself."
    assert stage_page.locator("#takeBar button:visible").all_inner_texts() == ["Stop"], "Offline, a take keeps Stop and nothing else."
    assert stage_page.locator("#bpmUnit").inner_text() == "Offline"
    stage_page.click("#fsBtn")
    stage_page.wait_for_function("document.fullscreenElement && $('fsBtn').getAttribute('aria-pressed') === 'true'")
    band_page.get_by_text("Offline").wait_for(timeout=8000)
    relay.open.set()
    stage_page.wait_for_selector(".pad", timeout=15000)
    title(stage_page, "Recording")
    tap(stage_page, "#takeStop")
    title(stage_page, "Your take")
    tap(stage_page, "#takeKeep")
    idle(stage_page)
    stage_page.evaluate("perform({type: 'jumpLocator', index: 2})")  # The band view shows its notes.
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
            if time.monotonic() >= deadline:
                print(page.evaluate("fetch('/api/state').then(r => r.json()).then(s => [s.song_time, app.state.song_time, s.is_playing])"))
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
        page.on("request", lambda r: asked.append(r.url) if r.url.endswith("/api/state?songs=1") and r.resource_type == "fetch"
                else None)
        page.evaluate("perform({type: 'selectPatch', track: 1})")
        page.wait_for_timeout(300)
        assert page.locator('.pad[data-index="1"]').get_attribute("aria-pressed") == "false", "Nothing was lost."
        page.evaluate("perform({type: 'setParam', track: 5, param: 'volume', value: 0.2})")
        page.wait_for_selector('.pad[data-index="1"][aria-pressed=true]')
        assert len(asked) == 1, f"The page asked for the state {len(asked)} times."
        same()

        page.evaluate("Song.now({seq: 5000, active: {rendition: 'r', title: 'Old Song', rev: ''}, next: null, live: null,"
                      " studio: null, jobs: []})")  # A long evening with many songs.
        assert page.evaluate("Song.title()") == "Old Song"
        run = page.evaluate("app.state.run")
        pc.kill()
        pc.wait()
        page.get_by_text("Reconnecting to Third Hand").wait_for()
        pc = start()
        page.wait_for_function(f"app.state.run !== '{run}' && app.sseOk")
        page.wait_for_selector(".pad")
        page.evaluate("perform({type: 'selectPatch', track: 3})")
        page.wait_for_selector('.pad[data-index="3"][aria-pressed=true]')
        same()
        assert page.evaluate("Song.title()") == "", "News about songs from the new start was ignored."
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
        watch(page)
        page.set_default_timeout(5000)
        stage(page, base)
        late_answer(browser, base)
        phone(browser, port, server.http_srv.pairing)
        pin(browser, base, port)
        one_error(page, base)
        dead_link(browser, port, server.http_srv.pairing)
        pairing(page, base)
        new_version(page, base)
        own_wifi(page, base)
        band_after_update(browser, base)
        double_taps(page, base)
        in_sight(page, base)
        stream(browser)
        songs(browser, base)
        titles(browser, base)
        unheard(browser, base)
        chords_later(browser, base)
        at_the_turn(browser, base)
        steady(browser, base)
        balance(browser, base)
        balance_use(browser, base)
        in_reach(browser, base)
        whole(browser, base)
        same_song(browser, base)
        slips(browser, base)
        asks_first(browser, base)
        by_finger(browser, base)
        kept(browser, base)
        stays_true(browser, base)
        by_keyboard(browser, base)
        stage_transport(browser, base)
        stage_camera(browser, base)
        camera_sheet(browser, base)
        safety(browser, base)
        full_screen(browser, base)
        health(browser, base)
        demo_camera(browser, base)
        two_sounds(browser, base)
        tracker(browser, base)
        edited_take(browser, base)
        calm(browser, base)
        stage_messages(browser, base)
        two_fingers(browser, base)
        queued(browser, base)
        once(browser, base)
        mixer_row(browser, base)
        faders_together(browser, base)
        channel_tools(browser, base)
        sends_in_channel(browser, base)
        meters(browser, base)
        faders(browser, base)
        light(browser, base)
        deliberate(browser, base)
        first_taps(browser, base)
        heard(browser, base)
        setlists(browser, base)
        answers(browser, base)
        deleted(browser, base)
        assert not ERRORS, ERRORS
        browser.close()
    print("UI check passed.")


if __name__ == "__main__":
    main()
