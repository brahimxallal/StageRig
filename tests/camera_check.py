"""Film a take of the demo with a real browser: python tests/camera_check.py [screenshot-folder]

Chrome's test picture stands in for the camera of the phone, and a small synthesizer for Live. It shows that the pages,
the secure connection, the video and its zooms work together. It says nothing about Safari on an iPhone, which only the
camera test in the Third Hand window can. Needs `pip install playwright cryptography numpy imageio-ffmpeg`.
STAGERIG_BROWSER works as in ui_check.py. With the path of MediaMTX for this computer in STAGERIG_MEDIAMTX it films live as well.
"""
import atexit
import functools
import hashlib
import json
import os
import re
import select
import shutil
import socket
import sys
import tempfile
import threading
import time
import wave
from pathlib import Path
from unittest.mock import patch

import numpy as np
from imageio_ffmpeg import get_ffmpeg_exe
from playwright.sync_api import TimeoutError, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import cover_plan
import server

SHOTS = Path(sys.argv[1]) if len(sys.argv) > 1 else None
FAKE = ["--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream"]


# The list of apps that a phone opens after a tap on Save video. Only the system can show it, so this notes what it gets.
SHARE = """window.shared = []; window.shareAnswer = null;
navigator.canShare = data => Boolean(data.files);
navigator.share = async data => {
    if (window.shareAnswer) throw new DOMException('', window.shareAnswer);
    const file = data.files[0], bytes = new Uint8Array(await crypto.subtle.digest('SHA-256', await file.arrayBuffer()));
    window.shared.push([file.name, file.type, Array.from(bytes, b => b.toString(16).padStart(2, '0')).join('')]);
};"""


# Everything that stood on the tally, in its order: the phase, the words, and the two colours. The numbers in it are left out.
# What a screen reader heard meanwhile. And what was wrong with the look: letters that are cut off or too small, or a border in another colour.
# An eye with normal sight reads 5 minutes of arc, 4.4 mm at three metres. On the smallest iPhones, 58 mm wide, 0.11 of the short side is 6 mm.
TALLY = """window.tally = []; window.heard = []; window.wrong = [];
window.measure = () => {
    const [band, step, word, edge] = ['tally', 'step', 'word', 'edge'].map(id => document.getElementById(id)), all = band.getBoundingClientRect();
    const inside = [step, word].every(one => {
        const box = one.getBoundingClientRect();
        return !one.textContent || box.left >= all.left && box.right <= all.right && box.top >= all.top && box.bottom <= all.bottom;
    });
    const high = .7 * parseFloat(getComputedStyle(word).fontSize) / Math.min(innerWidth, innerHeight);
    const around = !edge.hidden && getComputedStyle(edge).borderTopColor === getComputedStyle(band).backgroundColor;
    if (!band.hidden && !(inside && high >= .11 && around)) window.wrong.push([band.textContent, innerWidth, innerHeight, inside, high, around]);
};
addEventListener('DOMContentLoaded', () => new MutationObserver(() => {
    const band = document.getElementById('tally'), look = getComputedStyle(band), said = band.hidden ? '' :
        [document.body.className.split(' ')[0], band.textContent.replace(/[0-9]+/g, '#'), look.backgroundColor, look.color].join('|');
    if (said && said !== window.tally[window.tally.length - 1]) window.tally.push(said);
    window.measure();
    const words = document.getElementById('words').textContent;
    if (words !== window.heard[window.heard.length - 1]) window.heard.push(words);
}).observe(document.body, {attributes: true, subtree: true, childList: true, characterData: true}));"""
GREEN, AMBER, RED, BLUE, CYAN, ORANGE = ("rgb(34, 197, 94)", "rgb(245, 183, 0)", "rgb(198, 40, 40)", "rgb(37, 99, 235)", "rgb(34, 211, 238)", "rgb(255, 107, 44)")
DARK, WHITE = "rgb(17, 18, 20)", "rgb(255, 255, 255)"


def told(phone, *wanted):
    """These lines stood there one after the other, with others between them. Each in its colours, which are 4.5 to 1 at least."""
    seen, at = phone.evaluate("window.tally"), 0
    for line in wanted:
        assert line in seen[at:], (line, seen)
        at = seen.index(line, at) + 1
    for line in seen:
        colours = [map(int, re.findall(r"\d+", colour)) for colour in line.split("|")[2:]]
        light = [sum(share * (n / 3294.6 if n <= 10 else ((n / 255 + .055) / 1.055) ** 2.4) for share, n in zip((.2126, .7152, .0722), colour))
                 for colour in colours]
        assert (max(light) + .05) / (min(light) + .05) >= 4.5, line
    assert not phone.evaluate("window.wrong"), phone.evaluate("window.wrong")
    heard = phone.evaluate("window.heard")
    assert not [words for words in heard if "%" in words or re.search(r"\d:\d", words)] and len(heard) < 40, heard


def turned(phone):
    """The letters are big in every way to hold a phone, a big one and the smallest."""
    before = phone.viewport_size
    for width, height in ((667, 375), (568, 320), (390, 844), (320, 568)):
        phone.set_viewport_size({"width": width, "height": height})
        phone.evaluate("() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(() => done(window.measure()))))")
    phone.set_viewport_size(before)


def offered(phone):
    # The page allows no text as code, so what is waited for has to be a function.
    phone.wait_for_function("() => document.getElementById('go').textContent === 'Save video'", timeout=20000)
    phone.wait_for_function("() => document.getElementById('clip').currentTime > 0")  # It shows what it saves.


def on_the_phone(phone, video, count):
    """Save the finished video on the camera phone, and compare it with the file on the PC."""
    offered(phone)
    time.sleep(1.6)  # A second tap right after the first one doesn't count.
    phone.click("#go")
    phone.wait_for_function("count => window.shared.length === count", arg=count)
    name, kind, digest = phone.evaluate("window.shared")[-1]
    assert (name, kind) == (video.name, "video/mp4"), (name, kind)
    assert digest == hashlib.sha256(video.read_bytes()).hexdigest(), "The phone got another video than the PC has."
    title(phone, "Video saved")
    assert phone.inner_text("#go") == "Save again" and phone.is_hidden("#clip") and phone.is_visible("#picture")


# An iPhone with iOS 16, on which a page may keep the screen on only after a tap, and whose lock ends when the page is left.
SLEEPY = """window.locks = []; let tapped = false;
addEventListener('click', () => tapped = true, true);
navigator.wakeLock.request = async () => {
    if (!tapped || document.hidden) throw new DOMException('Not now', 'NotAllowedError');
    const lock = new EventTarget();
    lock.release = async () => setTimeout(() => lock.dispatchEvent(new Event('release')), 300);
    window.locks.push(lock);
    return lock;
};
window.away = yes => {
    Object.defineProperty(document, 'hidden', {value: yes, configurable: true});
    Object.defineProperty(document, 'visibilityState', {value: yes ? 'hidden' : 'visible', configurable: true});
    document.dispatchEvent(new Event('visibilitychange'));
};"""


def odd_phones(browser, secure):
    """A page that was put on the Home Screen, on a phone whose owner wants less motion, and a phone whose screen goes dark."""
    context = browser.new_context(ignore_https_errors=True, viewport={"width": 844, "height": 390}, reduced_motion="reduce")
    context.add_init_script("Object.defineProperty(navigator, 'standalone', {value: true});" + SMALL_CAMERA)
    page = context.new_page()
    scan(page, secure)
    assert "Open this page in Safari." in page.inner_text("#text"), page.inner_text("#text")
    context.set_offline(True)
    page.wait_for_function("() => document.body.className.includes('lost')", timeout=20000)
    assert page.evaluate("getComputedStyle(document.getElementById('edge')).animationName") == "none"
    context.close()
    context = browser.new_context(ignore_https_errors=True, viewport={"width": 844, "height": 390},
                                  user_agent="Mozilla/5.0 (iPhone; CPU iPhone OS 16_7 like Mac OS X) Version/16.6 Safari/604.1")
    context.add_init_script(SLEEPY + SMALL_CAMERA)
    page = context.new_page()
    scan(page, secure)
    assert "Tap the screen once, so that it stays on." in page.inner_text("#text"), page.inner_text("#text")
    page.mouse.click(400, 100)
    page.wait_for_function("() => !document.getElementById('text').textContent.includes('Tap the screen')")
    page.evaluate("[window.away(true), window.away(false)]")  # Back before the end of the lock is told.
    page.wait_for_function("() => window.locks.length === 2")
    context.close()


def shot(page, name):
    wide = page.evaluate("document.documentElement.scrollWidth > innerWidth + 1")
    assert not wide, f"{name}: content is wider than the screen"
    if SHOTS:
        page.screenshot(path=SHOTS / f"camera-{name}.png")


def until(true, what, seconds=20):
    end = time.monotonic() + seconds
    while not true():
        assert time.monotonic() < end, f"Waited too long for {what}"
        time.sleep(0.05)


def title(page, text):
    try:
        page.wait_for_function("text => document.getElementById('title').textContent === text", arg=text, timeout=20000)
    except TimeoutError as e:
        raise AssertionError(f"Waited for {text!r}, and there stands {page.inner_text('body')!r}") from e


def scan(page, secure):
    """A phone reads the code, and the page and the PC know that it can film."""
    camera = server.rig.camera
    camera.told = {}  # What the phone before said.
    page.goto(f"{secure}/pair/{camera.code}")
    page.wait_for_selector(".ready #tally", timeout=20000)  # The title may tell of a video that is there to be saved.
    until(lambda: camera.told.get("state") == "ready", "the phone to say that it can film")
    return camera.told["width"], camera.told["height"]


def tried(browser, secure, weakness):
    """What the page says on a phone with such a weakness, and the size it films in."""
    context = browser.new_context(ignore_https_errors=True, viewport={"width": 844, "height": 390})
    context.add_init_script(weakness)
    page = context.new_page()
    width, _ = scan(page, secure)
    found = page.text_content("#word") + " " + page.inner_text("#text"), width, server.rig.camera.view()["text"]
    context.close()
    return found


# What Safari's recorder does wrong, put on top of the one of Chrome. If it is stopped while it fetches a slice, that comes empty, and so does
# the last one if the camera ends before the recorder. Without slices a film stops after a while, and with sound its pictures get the times of that.
SAFARI = """window.faults = [];
window.slice = () => running.forEach(one => one.requestData());
const Real = MediaRecorder, running = new Set(), stopTrack = MediaStreamTrack.prototype.stop;
window.MediaRecorder = class extends Real {
    constructor(stream, options) {
        super(stream, options);
        if (stream.getAudioTracks().length) window.faults.push('sound');
        if (!options.videoBitsPerSecond) window.faults.push('no rate');
        this.addEventListener('stop', () => running.delete(this));
    }
    set ondataavailable(given) {
        super.ondataavailable = e => {
            this.free = true;
            given.call(this, this.lost ? {data: new Blob()} : e);
            this.free = false;
        };
    }
    start(every) {
        if (!every) window.faults.push('no slices');
        running.add(this);
        super.start(every);
    }
    stop() {
        this.lost = !this.free;
        super.stop();
    }
};
MediaStreamTrack.prototype.stop = function() {
    if (Array.from(running).some(one => one.stream.getTracks().some(track => track.id === this.id))) window.faults.push('camera first');
    stopTrack.call(this);
};"""
# A camera that has no 4K, and a recorder that says it can do 4K, takes the pictures and never gives one back.
SMALL_CAMERA = """const media = navigator.mediaDevices, real = media.getUserMedia.bind(media);
media.getUserMedia = wanted => wanted.video.width && wanted.video.width.exact === 3840 ?
    Promise.reject(new OverconstrainedError('width')) :
    real({video: {width: {exact: 1920}, height: {exact: 1080}}});"""
SILENT_RECORDER = """const start = MediaRecorder.prototype.start;
MediaRecorder.prototype.start = function(every) {
    const given = this.ondataavailable;
    if (document.getElementById('picture').videoWidth === 3840) this.ondataavailable = () => given.call(this, {data: new Blob()});
    start.call(this, every);
};"""


def plays(page, path):
    """The browser opens the video and finds its size, length and a picture that is not black."""
    return page.evaluate("""async address => {
        const video = document.createElement('video');
        video.muted = true;
        video.src = address;
        await new Promise((done, failed) => { video.onloadeddata = done; video.onerror = () => failed(video.error.message); });
        const shown = new Promise(done => video.requestVideoFrameCallback(done));
        await video.play();
        await shown;
        const canvas = document.createElement('canvas');
        canvas.width = canvas.height = 8;
        const paint = canvas.getContext('2d');
        paint.drawImage(video, 0, 0, 8, 8);
        const light = paint.getImageData(0, 0, 8, 8).data.filter((n, i) => i % 4 < 3).reduce((sum, n) => sum + n, 0);
        return [video.videoWidth, video.videoHeight, video.duration, light];
    }""", path)


def live_plays(folder, began, seconds):
    """What the bridge hands over after a take: the sound that Live recorded, the played notes, and when that was.
    Steady playing at 120 beats a minute, and a run in the fourth bar."""
    notes = [[n / 2, 60 + [0, 4, 7, 4][n % 4], 78 + n % 5, .4] for n in range(int(seconds * 4) - 4) if not 24 <= n < 28]
    notes += [[12 + n / 6, 64 + 2 * n, 95 + n, .15] for n in range(12)]
    rate = 48000
    data = np.zeros(int(seconds * rate))
    for beat, pitch, velocity, length in notes:
        t = np.arange(int(rate * length)) / rate
        at = int(beat / 2 * rate)
        tone = np.sin(2 * np.pi * 440 * 2 ** ((pitch - 69) / 12) * t) * np.exp(-4 * t) * velocity / 400
        data[at:at + len(t)] += tone[:len(data) - at]
    with wave.open(str(folder / "live.wav"), "wb") as out:
        out.setparams((1, 2, rate, 0, "NONE", ""))
        out.writeframes((data * 32767).astype("<i2").tobytes())
    (folder / "stagerig-notes-check.json").write_text(json.dumps(sorted(notes)))
    return {"file": str(folder / "live.wav"), "notes": str(folder / "stagerig-notes-check.json"), "bar": 4, "start": 0,
            "end": seconds * 2, "marker": 0, "warped": False, "tempo": 120, "warps": [], "length": len(data), "rate": rate,
            "times": [[beat, began + beat / 2] for beat in range(int(seconds * 2))]}


# Chrome makes a live picture of this size on any computer, but no 4K.
TINY_CAMERA = SMALL_CAMERA.replace("1920", "1280").replace("1080", "720")


class Way(threading.Thread):
    """The way of a live picture through the network, which can lose everything for a while."""

    def __init__(self, port):
        super().__init__(daemon=True)
        self.port, self.lost = port, False
        self.phone, self.pc = (socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(2))
        for end in (self.phone, self.pc):
            end.bind(("127.0.0.1", 0))
        self.start()

    def run(self):
        phone = None
        while True:
            for end in select.select([self.phone, self.pc], [], [])[0]:
                data, where = end.recvfrom(1 << 16)
                if end is self.phone:
                    phone = where
                if not self.lost and end is self.phone:
                    self.pc.sendto(data, ("127.0.0.1", self.port))
                elif not self.lost and phone:
                    self.phone.sendto(data, phone)


def live(browser, secure, watch):
    """The other way: the phone sends its picture, and MediaMTX writes it down here."""
    camera, ways = server.rig.camera, []
    ask = camera.whip.post

    def through_the_network(offer):
        """Both ends know nothing but this way of each other."""
        status, answer, word = ask(re.sub(rb"a=candidate:.*\r\n", b"", offer))
        ways.append(Way(camera.whip.port))
        return status, answer.replace(b" %d typ host" % camera.whip.port, b" %d typ host" % ways[-1].phone.getsockname()[1]), word
    camera.whip.post = through_the_network
    context = browser.new_context(ignore_https_errors=True, viewport={"width": 844, "height": 390})
    context.add_init_script(TINY_CAMERA + TALLY)
    phone = watch(context.new_page())
    scan(phone, secure)  # It can film in pieces long before the live picture has proven itself.
    since = time.monotonic()
    until(camera._live, "a live picture that arrives as it should", 40)
    proven = time.monotonic() - since

    def filmed(seconds, happens=lambda: None):
        film = camera.films[camera.roll("Live")]
        until(lambda: film.state == "filming", "the first picture")
        time.sleep(seconds)
        happens()
        camera.cut(film.key)
        until(lambda: film.state in ("done", "short"), "the film")
        return film

    film = filmed(4)
    assert (film.way.name, film.state) == ("whip", "done"), (film.way.name, film.why)
    assert film.facts["missing"] < film.facts["frames"] / 10 and film.facts["pause"] < .5, film.facts
    assert film.facts["unsure"] < .02 and film.switched < film.facts["began"] < film.seen, (film.facts, film.switched, film.seen)

    # The network loses everything for a while. The film goes on when it is back, on a slow computer too late, and the next one comes in pieces.
    def lose():
        for ways[-1].lost in (True, False):
            time.sleep(2.5)

    film = filmed(3, lose)
    assert film.way.name == "whip" and (film.facts["pause"] > 1 or film.why == "broke"), (film.facts, film.why)
    film = filmed(3)
    assert (film.way.name, film.state) == ("pieces", "done"), (film.way.name, film.why)
    until(camera._live, "the live picture once more", 40)

    # The connection ends in the middle of a take. What came until then is kept, and the player reads why it is short.
    film = filmed(3, lambda: [phone.evaluate("Object.defineProperty(document, 'hidden', {value: true}); document.dispatchEvent(new Event('visibilitychange'))"),
                              until(lambda: not camera.roll_key, "the end of the film")])
    assert (film.way.name, film.state, film.why) == ("whip", "short", "hidden") and film.seconds > 2, (film.way.name, film.state, film.why)
    context.close()
    return round(proven, 1)


def main():
    atexit.register(lambda: server.camera_off())  # MediaMTX would outlive a check that failed.
    folder = Path(tempfile.mkdtemp())
    (folder / "bin").mkdir()
    shutil.copy(get_ffmpeg_exe(), folder / "bin" / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg"))
    os.environ["PATH"] = str(folder / "bin") + os.pathsep + os.environ["PATH"]
    here = [{"kind": "wifi", "label": "Wi-Fi LAN", "ip": "127.0.0.1", "url": "http://127.0.0.1:0"}]
    with patch.object(server, "RUNTIME_DIR", str(folder)), patch.object(server, "DEMO", True), \
            patch.object(server, "HTTP_PORT", 0), patch.object(server, "cached_endpoints", lambda port: here), \
            patch.object(server.Path, "home", return_value=folder), sync_playwright() as p:
        server.rig = rig = server.RigController()
        rig.studio_python = lambda: [sys.executable]
        http = server.StageHTTPServer(("127.0.0.1", 0), server.Handler)
        server.HTTP_PORT = http.server_port
        here[0]["url"] = base = f"http://127.0.0.1:{http.server_port}"
        threading.Thread(target=http.serve_forever, daemon=True).start()

        which = os.environ.get("STAGERIG_BROWSER", "")
        choose = {"executable_path": which} if os.path.sep in which else {} if which == "chromium" else {"channel": "chrome"}
        browser = p.chromium.launch(args=FAKE, **choose)
        errors = []

        def watch(page):
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.set_default_timeout(10000)
            return page

        # The window on the PC. The demo has no camera, so this part runs as if it were not the demo.
        window = watch(browser.new_page(viewport={"width": 980, "height": 900}))
        network = {}
        window.route("**/api/network", lambda route: route.fulfill(
            json=dict(network, port=server.HTTP_PORT, endpoints=here, camera=server.camera_window())))
        window.goto(base + "/connect")
        window.click("#camera")
        window.wait_for_selector("#camOn")
        shot(window, "window-off")
        # Windows hands out ports in order, so the browser may already have the one that would be next.
        with socket.create_server(("127.0.0.1", 0)) as free:
            port = free.getsockname()[1]
        server.camera_port = lambda: port
        answer = server.camera_on()
        assert answer == {"ok": True}, answer
        window.wait_for_selector("#steps", timeout=8000)
        window.wait_for_function("document.getElementById('code').naturalWidth > 0")
        shot(window, "window-code")

        # Less than 4K is said on the phone and to the player.
        secure = f"https://127.0.0.1:{port}"
        text, width, player_reads = tried(browser, secure, SMALL_CAMERA)
        assert width == 1920 and "READY · 1080p" in text and "This camera can’t do 4K." in text, (text, width)
        assert player_reads == "Camera ready. This camera can't do 4K.", player_reads
        text, width, player_reads = tried(browser, secure, SILENT_RECORDER)
        assert width == 1920 and "This phone can’t keep up in 4K." in text, (text, width)

        odd_phones(browser, secure)

        # The camera test, in the best that this computer can film, shows its result and the video in the window on the PC.
        context = browser.new_context(ignore_https_errors=True, viewport={"width": 844, "height": 390})
        phone = watch(context.new_page())
        size = scan(phone, secure)  # A slow computer may not keep up in 4K.
        assert ("READY · 4K" in phone.text_content("#word")) == (size == (3840, 2160)), size
        rig.camera.roll(test=True)
        title(phone, "Recording")
        time.sleep(4)
        rig.camera.cut(rig.camera.test.key)
        until(lambda: rig.camera.test.state == "done", "the test video")
        window.wait_for_selector("#camVideo", timeout=8000)
        width, height, seconds, light = plays(window, "/api/local/camera-test.mp4")
        assert (width, height) == size and abs(seconds - rig.camera.test.seconds) < 0.5 and light > 0, (width, height, seconds, light)
        window.locator("#camRow").scroll_into_view_if_needed()
        shot(window, "window-test")
        context.close()

        # The camera phone, upright and then on its side.
        context = browser.new_context(ignore_https_errors=True, viewport={"width": 390, "height": 844},
                                      user_agent="Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) Safari/604.1")
        context.add_init_script(SHARE + SAFARI + SMALL_CAMERA + TALLY)
        phone = watch(context.new_page())
        phone.goto(secure + "/")
        title(phone, "Scan the code")
        shot(phone, "no-code")
        scan(phone, secure)
        shot(phone, "ready-upright")
        phone.set_viewport_size({"width": 844, "height": 390})
        shot(phone, "ready")
        turned(phone)

        # One tap on Record films the take.
        player = watch(browser.new_page(viewport={"width": 390, "height": 844}))
        player.goto(base + "/")
        player.click("#tabSong")
        player.wait_for_function("document.getElementById('takeHelp').textContent.includes('Camera ready.')")
        shot(player, "player-ready")
        player.click("#record")
        title(phone, "Recording")
        until(lambda: rig.performance.take == "recording", "the take")
        player.wait_for_function("document.getElementById('takeFilm').textContent === 'Filming'")
        shot(phone, "recording")
        turned(phone)
        shot(player, "player-recording")

        # The Wi-Fi goes away in the middle of the take, and nothing gets lost.
        film = next(iter(rig.camera.films.values()))
        until(lambda: film.size, "the first piece")
        context.set_offline(True)
        phone.wait_for_function("() => document.getElementById('text').textContent.includes('films on')", timeout=20000)
        moves = set(phone.evaluate("document.getAnimations().flatMap(one => one.effect.getKeyframes().flatMap(Object.keys))"))
        assert moves == {"opacity", "offset", "computedOffset", "easing", "composite"}, moves  # A hot phone draws nothing anew for it.
        shot(phone, "no-wifi")
        turned(phone)
        time.sleep(2)
        context.set_offline(False)
        until(lambda: film.seconds > 11, "a take that is long enough")
        rig.camera.wants_sound(film.key)
        player.click("#takeStop")
        until(lambda: film.cut, "the end of the take")
        over = time.time()
        phone.evaluate("window.slice()")  # Also when one comes right now, the film goes on for a moment.
        until(lambda: film.state == "done", "the whole video")
        player.wait_for_function("document.getElementById('takeFilm').textContent === 'Saving the sound'")
        shot(player, "player-saving")
        title(phone, "Editing: capturing the sound")
        shot(phone, "editing")
        turned(phone)

        # Live hands over its sound, and the take opens on the phone that started it, long before the video is ready.
        stopped = time.monotonic()
        rig.camera.take_sound(film.key, live_plays(folder, film.facts["began"] - film.wall + .4, film.seconds - 1), 0,
                              lambda: None)
        try:
            player.wait_for_selector("#cover", timeout=60000)  # A few seconds on a PC. The test machines have no card and film beside it.
        except Exception:
            print("The take did not open:", rig.camera.view()["cover"], rig.performance.take, flush=True)
            raise
        player.wait_for_function("document.getElementById('coverVideo').readyState > 1")
        opened = time.monotonic() - stopped
        shot(player, "player-watch")
        made = rig.camera.covers.known[film.key].shown
        plan, look = made["plans"]["studied"][0], """() => new Promise(done => {
            const video = document.getElementById('coverVideo'), seen = [];
            const look = () => {
                seen.push([video.currentTime, new DOMMatrix(getComputedStyle(video).transform).a]);
                video.paused ? done(seen) : requestAnimationFrame(look);
            };
            look();
        })"""
        assert any(zoom > 1 for _, zoom in plan["keyframes"]), made
        player.click("#coverPlay")
        moved = player.evaluate(look)
        begin = made["late"] + plan["start"]
        assert max(zoom for _, zoom in moved) > 1.05, moved[::20]
        for now, zoom in moved[1:-1]:  # The page draws a picture later than it reads the clock, at most.
            right = [cover_plan.zoom_at(plan["keyframes"], now - begin - late) for late in (0, .05, .1)]
            assert min(right) - .003 <= zoom <= max(right) + .003, (now - begin, zoom, right)
        assert abs(moved[-2][0] - made["late"] - plan["end"]) < .3, moved[-2]
        player.wait_for_selector("#coverSave:not(.off)", timeout=120000)
        ready = time.monotonic() - stopped
        assert player.inner_text("#coverText") == "Video ready", player.inner_text("#coverText")
        shot(player, "player-ready-video")
        width, height, seconds, light = plays(player, f"/api/cover/{film.key}/video")
        assert (width, height) == (1080, 1920) and abs(seconds - plan["end"] + plan["start"]) < .1, seconds
        with player.expect_download() as download:
            player.click("#coverSave")
        assert download.value.suggested_filename.endswith(" cover.mp4"), download.value.suggested_filename

        # The phone that filmed gets it by itself. A list that is closed without a choice changes nothing.
        told(phone, f"ready|READY · #p|{GREEN}|{DARK}", f"count_in|COUNT-IN|{AMBER}|{DARK}", f"recording|REC · #:#|{RED}|{WHITE}", f"lost|RECONNECTING…|{ORANGE}|{DARK}",
             f"recording|REC · #:#|{RED}|{WHITE}", f"uploading|UPLOADING #%|{BLUE}|{WHITE}", f"editing|EDITING:CAPTURING AUDIO|{BLUE}|{WHITE}",
             f"editing|EDITING:AUTO-LEVELING|{BLUE}|{WHITE}", f"editing|EDITING:AUTO-FRAMING|{BLUE}|{WHITE}", f"editing|EDITING:EXPORTING HD|{BLUE}|{WHITE}",
             f"saved|SAVED & READY|{CYAN}|{DARK}")
        title(phone, "Your video is ready")
        shot(phone, "video-ready")
        turned(phone)
        phone.set_viewport_size({"width": 390, "height": 844})
        shot(phone, "video-ready-upright")
        phone.evaluate("window.shareAnswer = 'AbortError'")
        phone.click("#go")
        title(phone, "Not saved yet")
        assert phone.inner_text("#go") == "Save video"
        phone.evaluate("window.shareAnswer = null")
        on_the_phone(phone, rig.camera.covers.done[film.key].out, 1)
        shot(phone, "video-saved-upright")
        phone.set_viewport_size({"width": 844, "height": 390})
        shot(phone, "video-saved")

        # Another edit plays at once from its start, and the finished video follows with the same moves.
        for tap, style in (("Normal", "normal"), ("Downbeats", "downbeats"), ("Downbeats", "downbeats")):
            before = rig.camera.covers.known[film.key].mix
            player.click(f"#coverStyles button:has-text('{tap}')")
            until(lambda: rig.camera.covers.style == style, "the new style on the PC")
            assert player.locator("#coverStyles [aria-pressed=true]").inner_text().strip() == tap
            assert not player.evaluate("document.getElementById('coverVideo').paused")
            assert player.locator("#coverSave.off").count() == 1  # That one is not made yet.
        many = len(made["plans"]["downbeats"])
        assert many == 1 or rig.camera.covers.known[film.key].mix == (before + 1) % many
        shot(player, "player-styles")
        plan = made["plans"]["downbeats"][rig.camera.covers.known[film.key].mix % many]
        moved, begin = player.evaluate(look), made["late"] + plan["start"]
        for now, zoom in moved[5:-1]:
            right = [cover_plan.zoom_at(plan["keyframes"], now - begin - late) for late in (0, .05, .1)]
            assert min(right) - .003 <= zoom <= max(right) + .003, (now - begin, zoom, right)
        player.wait_for_selector("#coverSave:not(.off)", timeout=120000)
        assert rig.camera.covers.view(film.key)["preview"] == 1
        assert json.loads(film.path.with_suffix(".json").read_text())["cover"]["plan"] == plan
        on_the_phone(phone, rig.camera.covers.done[film.key].out, 2)

        # The player hears it a little late, and gets it again with the sound moved.
        player.click("#coverSync")
        for width, height in ((320, 568), (375, 553), (844, 390), (390, 844)):
            player.set_viewport_size({"width": width, "height": height})
            for button in ("#soundEarlier", "#soundLater", "#coverSync", "#coverClose"):
                player.click(button, trial=True, timeout=2000)  # In reach, and nothing lies on top.
        player.click("#soundEarlier")
        player.wait_for_function("document.getElementById('soundMs').textContent === '-10 ms'")
        phone.wait_for_function("() => !document.getElementById('go').textContent")  # The old one is not offered any more.
        shot(player, "player-sync")
        until(lambda: rig.camera.covers.view(film.key)["state"] == "ready", "the video with its sound moved", 120)
        assert rig.camera.covers.view(film.key)["preview"] == 2
        on_the_phone(phone, rig.camera.covers.done[film.key].out, 3)
        player.set_viewport_size({"width": 844, "height": 390})
        shot(player, "player-watch-side")
        player.set_viewport_size({"width": 390, "height": 844})
        player.click("#tabMix")  # Another tab closes the video, and Watch opens it again.
        assert not player.is_visible("#cover") and player.is_visible("#workspace")
        player.click("#tabSong")
        player.click("#takeListen")
        player.wait_for_selector("#cover")
        player.click("#coverClose")
        assert not player.is_visible("#cover")

        # A phone that can't show what the camera made says so, and opens the finished video.
        player.route("**/api/cover/*/preview*", lambda route: route.fulfill(status=200, content_type="video/mp4", body=b"no video"))
        player.reload()
        player.click("#tabSong")
        player.click("#takeListen")
        player.wait_for_function("(document.getElementById('coverVideo').getAttribute('src') || '').includes('/video?')")
        player.wait_for_function("document.getElementById('coverVideo').readyState > 1")
        player.click("#coverPlay")
        player.wait_for_function("document.getElementById('coverVideo').currentTime > .3")
        assert player.evaluate("document.getElementById('coverVideo').videoWidth") == 1080
        shot(player, "player-watch-finished")
        player.set_viewport_size({"width": 844, "height": 390})
        player.click("#coverSync")
        player.click("#coverClose")
        player.click("#takeListen")
        assert player.is_visible("#coverStyles") and player.is_hidden("#coverShift"), "The next video opens without its three styles."
        player.set_viewport_size({"width": 390, "height": 844})
        player.click("#coverClose")

        late = film.facts["began"] + film.seconds - over
        assert late > .4, f"The video ends {late:.2f} s after its take."
        assert film.facts["missing"] < film.facts["frames"] / 5, film.facts
        assert film.facts["pause"] < 1, film.facts
        assert film.facts["unsure"] < 0.02, film.facts

        # A phone whose page is put aside still hands over what it has filmed, and the choice is the player's.
        rig.camera.roll(test=True)
        title(phone, "Recording")
        time.sleep(3)
        phone.evaluate("Object.defineProperty(document, 'hidden', {value: true}); document.dispatchEvent(new Event('visibilitychange'))")
        until(lambda: rig.camera.test.state == "short", "the film of the page that was put aside")
        assert rig.camera.test.why == "hidden" and rig.camera.test.path, rig.camera.test.why
        until(lambda: rig.camera.trouble(), "the phone to say that it is hidden")
        player.click("#takeKeep")
        player.wait_for_selector("#record")

        # A kept take opens from the list with its video, also when the news of it comes before the answer to the tap. It gets another edit.
        if not player.locator("#takesOpen").is_visible():
            player.click("#options")
        player.click("#takesOpen")
        player.wait_for_selector("#takesList li")
        assert "with video" in player.inner_text("#takesList li:first-child"), player.inner_text("#takesList")
        shot(player, "player-takes")

        def news_first(route):
            answer = route.fetch()
            until(lambda: rig.performance.take == "review", "the old take in Live")
            time.sleep(.5)
            route.fulfill(response=answer)
        player.route("**/api/perform", news_first, times=1)
        player.click("#takesList li:first-child [data-do=play]")
        player.wait_for_selector("#cover")
        assert player.evaluate("app.state.camera.cover.key") == film.key
        assert player.evaluate("app.state.camera.take === app.state.takes[0].id")
        player.click("#coverStyles button:has-text('Normal')")
        until(lambda: rig.camera.covers.style == "normal", "another edit of the old take")
        until(lambda: rig.camera.covers.view(film.key)["state"] == "ready", "the video of the old take", 120)
        shot(player, "player-old-take")
        player.click("#coverClose")
        time.sleep(0.5)
        player.click("#takeKeep")
        player.wait_for_selector("#record")
        time.sleep(0.5)  # A tap right after another one doesn't count.
        player.click("#record")
        player.wait_for_selector("#camSkip")
        shot(player, "player-no-camera")
        time.sleep(0.5)
        player.click("#camSkip")
        until(lambda: rig.performance.take in ("countIn", "recording"), "a take without the camera")
        assert not phone.evaluate("window.faults"), phone.evaluate("window.faults")
        context.close()
        proven = None
        if os.environ.get("STAGERIG_MEDIAMTX"):
            server.camera_off()
            with patch.object(server, "Whip", functools.partial(server.Whip, command=[os.environ["STAGERIG_MEDIAMTX"]])):
                assert server.camera_on() == {"ok": True}
            proven = live(browser, secure, watch)
        browser.close()
        assert not errors, errors
        print(json.dumps({"size": size, "codec": film.facts["codec"], "opened": round(opened, 1), "ready": round(ready, 1), "frames": film.facts["frames"], "missing": film.facts["missing"],
                          "pause": round(film.facts["pause"], 3), "unsure": film.facts["unsure"], "live": proven}))
        print("camera check passed", flush=True)  # What still waits to be written is lost below.
        server.camera_off()
    os._exit(0)


if __name__ == "__main__":
    main()
