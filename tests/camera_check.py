"""Film a take of the demo with a real browser: python tests/camera_check.py [screenshot-folder]

Chrome's test picture stands in for the camera of the phone, and a small synthesizer for Live. It shows that the pages,
the secure connection, the video and its zooms work together. It says nothing about Safari on an iPhone, which only the
camera test in the Third Hand window can. Needs `pip install playwright cryptography numpy imageio-ffmpeg`.
STAGERIG_BROWSER works as in ui_check.py.
"""
import hashlib
import json
import os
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
from playwright.sync_api import sync_playwright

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
    page.wait_for_function("text => document.getElementById('title').textContent === text", arg=text, timeout=20000)


def tried(browser, secure, code, weakness):
    """What the page says on a phone with such a weakness, and the size it films in."""
    context = browser.new_context(ignore_https_errors=True, viewport={"width": 844, "height": 390})
    context.add_init_script(weakness)
    page = context.new_page()
    page.goto(f"{secure}/pair/{code}")
    title(page, "Ready")
    found = page.inner_text("#text"), server.rig.camera.told["width"], server.rig.camera.view()["text"]
    context.close()
    return found


# A camera that has no 4K, and an encoder that says it can do 4K, takes the pictures and never gives one back.
SMALL_CAMERA = """const media = navigator.mediaDevices, real = media.getUserMedia.bind(media);
media.getUserMedia = wanted => wanted.video.width && wanted.video.width.exact === 3840 ?
    Promise.reject(new OverconstrainedError('width')) :
    real({video: {width: {exact: 1920}, height: {exact: 1080}}});"""
SILENT_ENCODER = """const encode = VideoEncoder.prototype.encode;
VideoEncoder.prototype.encode = function(frame, how) { if (frame.codedWidth < 3840) encode.call(this, frame, how); };"""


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


def main():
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
        text, width, player_reads = tried(browser, secure, rig.camera.code, SMALL_CAMERA)
        assert width == 1920 and "Films in Full HD" in text and "This camera can’t do 4K." in text, (text, width)
        assert player_reads == "Camera ready. This camera can't do 4K.", player_reads
        text, width, player_reads = tried(browser, secure, rig.camera.code, SILENT_ENCODER)
        assert width == 1920 and "This phone can’t keep up in 4K." in text, (text, width)

        # The camera phone, upright and then on its side.
        context = browser.new_context(ignore_https_errors=True, viewport={"width": 390, "height": 844},
                                      user_agent="Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) Safari/604.1")
        context.add_init_script(SHARE)
        phone = watch(context.new_page())
        phone.goto(secure + "/")
        title(phone, "Scan the code")
        shot(phone, "no-code")
        phone.goto(f"{secure}/pair/{rig.camera.code}")
        title(phone, "Ready")
        size = rig.camera.told["width"], rig.camera.told["height"]  # A slow computer may not keep up in 4K.
        assert ("Films in 4K" in phone.inner_text("#text")) == (size == (3840, 2160)), size
        shot(phone, "ready-upright")
        phone.set_viewport_size({"width": 844, "height": 390})
        shot(phone, "ready")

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
        shot(player, "player-recording")

        # The Wi-Fi goes away in the middle of the take, and nothing gets lost.
        film = next(iter(rig.camera.films.values()))
        until(lambda: film.size, "the first piece")
        context.set_offline(True)
        phone.wait_for_function("() => document.getElementById('text').textContent.includes('films on')", timeout=20000)
        shot(phone, "no-wifi")
        time.sleep(2)
        context.set_offline(False)
        until(lambda: film.seconds > 11, "a take that is long enough")
        rig.camera.wants_sound(film.key)
        player.click("#takeStop")
        until(lambda: film.state == "done", "the whole video")
        player.wait_for_function("document.getElementById('takeFilm').textContent === 'Saving the sound'")
        shot(player, "player-saving")
        title(phone, "Ready")

        # Live hands over its sound, and the take opens on the phone that started it, long before the video is ready.
        stopped = time.monotonic()
        rig.camera.take_sound(film.key, live_plays(folder, film.facts["began"] - film.wall + .4, film.seconds - 1), 0,
                              lambda: None)
        player.wait_for_selector("#cover", timeout=20000)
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
        player.wait_for_selector("#coverSave:not(.off)", timeout=60000)
        ready = time.monotonic() - stopped
        assert player.inner_text("#coverText") == "Video ready", player.inner_text("#coverText")
        shot(player, "player-ready-video")
        width, height, seconds, light = plays(player, f"/api/cover/{film.key}/video")
        assert (width, height) == (1080, 1920) and abs(seconds - plan["end"] + plan["start"]) < .1, seconds
        with player.expect_download() as download:
            player.click("#coverSave")
        assert download.value.suggested_filename.endswith(" cover.mp4"), download.value.suggested_filename

        # The phone that filmed gets it by itself. A list that is closed without a choice changes nothing.
        title(phone, "Your video is ready")
        shot(phone, "video-ready")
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
        player.wait_for_selector("#coverSave:not(.off)", timeout=60000)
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
        until(lambda: rig.camera.covers.view(film.key)["state"] == "ready", "the video with its sound moved", 60)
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

        assert film.facts["skipped"] < film.facts["frames"] / 5, film.facts
        assert film.facts["pause"] < 1, film.facts
        assert film.facts["unsure"] < 0.02, film.facts

        # The camera test shows its result and the video in the window on the PC.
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

        # A camera that is gone leaves the choice to the player.
        phone.evaluate("Object.defineProperty(document, 'hidden', {value: true}); document.dispatchEvent(new Event('visibilitychange'))")
        until(lambda: rig.camera.trouble(), "the phone to say that it is hidden")
        player.click("#takeKeep")
        player.wait_for_selector("#record")

        # A kept take opens from the list with its video, and gets another edit.
        if not player.locator("#takesOpen").is_visible():
            player.click("#options")
        player.click("#takesOpen")
        player.wait_for_selector("#takesList li")
        assert "with video" in player.inner_text("#takesList li:first-child"), player.inner_text("#takesList")
        shot(player, "player-takes")
        player.click("#takesList li:first-child [data-do=play]")
        player.wait_for_selector("#cover")
        assert player.evaluate("app.state.camera.cover.key") == film.key
        assert player.evaluate("app.state.camera.take === app.state.takes[0].id")
        player.click("#coverStyles button:has-text('Normal')")
        until(lambda: rig.camera.covers.style == "normal", "another edit of the old take")
        until(lambda: rig.camera.covers.view(film.key)["state"] == "ready", "the video of the old take", 60)
        shot(player, "player-old-take")
        player.click("#coverClose")
        time.sleep(0.5)
        player.click("#takeKeep")
        player.wait_for_selector("#record")
        time.sleep(0.5)  # A tap right after another one doesn't count.
        player.click("#record")
        player.wait_for_selector("#takeSound")
        shot(player, "player-no-camera")
        time.sleep(0.5)
        player.click("#takeSound")
        until(lambda: rig.performance.take in ("countIn", "recording"), "a take without the camera")
        browser.close()
        assert not errors, errors
        print(json.dumps({"size": size, "codec": film.facts["codec"], "opened": round(opened, 1), "ready": round(ready, 1), "frames": film.facts["frames"], "skipped": film.facts["skipped"],
                          "pause": round(film.facts["pause"], 3), "unsure": film.facts["unsure"]}))
        print("camera check passed")
        server.camera_off()
    os._exit(0)


if __name__ == "__main__":
    main()
