"""Film a take of the demo with a real browser: python tests/camera_check.py [screenshot-folder]

Chrome's test picture stands in for the camera of the phone. It shows that the pages, the secure connection and the
video work together. It says nothing about Safari on an iPhone, which only the camera test in the StageRig window can.
Needs `pip install playwright cryptography`. STAGERIG_BROWSER works as in ui_check.py.
"""
import json
import os
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import server

SHOTS = Path(sys.argv[1]) if len(sys.argv) > 1 else None
FAKE = ["--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream"]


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


def main():
    folder = Path(tempfile.mkdtemp())
    here = [{"kind": "wifi", "label": "Wi-Fi LAN", "ip": "127.0.0.1", "url": "http://127.0.0.1:0"}]
    with patch.object(server, "RUNTIME_DIR", str(folder)), patch.object(server, "DEMO", True), \
            patch.object(server, "HTTP_PORT", 0), patch.object(server, "cached_endpoints", lambda port: here), \
            patch.object(server.Path, "home", return_value=folder), sync_playwright() as p:
        server.rig = rig = server.RigController()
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

        # The camera phone, upright and then on its side.
        secure = f"https://127.0.0.1:{port}"
        context = browser.new_context(ignore_https_errors=True, viewport={"width": 390, "height": 844})
        phone = watch(context.new_page())
        phone.goto(secure + "/")
        title(phone, "Scan the code")
        shot(phone, "no-code")
        phone.goto(f"{secure}/pair/{rig.camera.code}")
        title(phone, "Ready")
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
        time.sleep(1)
        player.click("#takeStop")
        until(lambda: film.state == "done", "the whole video")
        player.wait_for_function("document.getElementById('takeFilm').textContent === 'Video saved'")
        shot(player, "player-saved")
        title(phone, "Ready")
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
        assert (width, height) == (1920, 1080) and abs(seconds - rig.camera.test.seconds) < 0.5 and light > 0, (width, height, seconds, light)
        window.locator("#camRow").scroll_into_view_if_needed()
        shot(window, "window-test")

        # A camera that is gone leaves the choice to the player.
        phone.evaluate("Object.defineProperty(document, 'hidden', {value: true}); document.dispatchEvent(new Event('visibilitychange'))")
        until(lambda: rig.camera.trouble(), "the phone to say that it is hidden")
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
        print(json.dumps({"frames": film.facts["frames"], "skipped": film.facts["skipped"],
                          "pause": round(film.facts["pause"], 3), "unsure": film.facts["unsure"]}))
        print("camera check passed")
        server.camera_off()
    os._exit(0)


if __name__ == "__main__":
    main()
