"""A small Wi-Fi that this PC opens itself, for places without one. It has no internet and needs none.

Windows lets a program do that with Wi-Fi Direct: the PC owns the group, and with its "legacy settings" ordinary phones join it by name and
password, like any other Wi-Fi. Windows gives them their addresses. It lasts as long as this program holds it.
https://learn.microsoft.com/samples/microsoft/windows-classic-samples/wifi-direct-legacy/"""

import contextlib
import functools
import json
import os
import re
import secrets
import threading
import time

from connectivity import has_wifi_card

LETTERS = "abcdefghjkmnpqrstuvwxyz23456789"  # Nobody mixes up a 1 with an l, or a 0 with an O.
# What the player reads if it doesn't work.
WHY = {
    "none": "This PC has no Wi-Fi of its own. Use the hotspot of your phone instead.",
    "off": "Wi-Fi is turned off on this PC. Turn it on, then try again.",
    "busy": "Something else is using the Wi-Fi card, usually the hotspot of Windows. Turn that off, then try again.",
    "failed": "This PC can't open a Wi-Fi. Use the hotspot of your phone instead.",
    "missing": "A part of Third Hand is missing. Install Third Hand again. Your saved rig stays.",
}


def _word(length):
    return "".join(secrets.choice(LETTERS) for _ in range(length))


class WindowsWifi:
    """The Wi-Fi as Windows opens it. told gets "on", a word of WHY, "joined" or "left", from threads of Windows."""

    def __init__(self, name, password, told):
        import winrt.windows.devices.wifidirect as direct  # Only Windows has it.
        from winrt.windows.security.credentials import PasswordCredential

        self._direct, self._told, self._phones, self._lock = direct, told, {}, threading.Lock()
        self._over, self._deaf = False, []  # What makes Windows forget who listens here. Otherwise the two hold each other for ever.
        door, self._sign = direct.WiFiDirectConnectionListener(), direct.WiFiDirectAdvertisementPublisher()
        try:
            self._deaf.append(functools.partial(door.remove_connection_requested, door.add_connection_requested(self._asked)))
            self._deaf.append(functools.partial(self._sign.remove_status_changed, self._sign.add_status_changed(self._changed)))
            what, key = self._sign.advertisement, PasswordCredential()
            what.is_autonomous_group_owner_enabled = True  # The Wi-Fi is there before the first phone is.
            phones, key.password = what.legacy_settings, password
            phones.is_enabled, phones.ssid, phones.passphrase = True, name, key
            self._sign.start()
        except BaseException:
            self.close()
            raise

    def _changed(self, _, news):
        status, error = self._direct.WiFiDirectAdvertisementPublisherStatus, self._direct.WiFiDirectError
        if news.status == status.STARTED:
            self._told("on")
        elif news.status in (status.ABORTED, status.STOPPED):
            self._told({error.RADIO_NOT_AVAILABLE: "off", error.RESOURCE_IN_USE: "busy"}.get(news.error, "failed"))

    def _asked(self, _, news):
        threading.Thread(target=self._let_in, args=(news.get_connection_request(),), name="own-wifi-phone", daemon=True).start()

    def _let_in(self, request):
        """The phone knew the password. Windows still throws it out after a while if nobody asks for it here and holds it."""
        try:
            who = request.device_information.id
            phone = self._direct.WiFiDirectDevice.from_id_async(who).get()
        except OSError:
            phone = None
        if phone is None:
            with contextlib.suppress(OSError):
                request.close()  # That is a no, and the phone may ask again.
            return
        deaf = functools.partial(phone.remove_connection_status_changed,
                                 phone.add_connection_status_changed(functools.partial(self._left, who, phone)))
        with self._lock:
            over, before = self._over, self._phones.get(who)
            if not over:
                self._phones[who] = phone, deaf
        if over:  # The Wi-Fi ended while the phone came in.
            self._end(deaf, phone.close)
            return
        if before:  # Only its old listener goes. Closing the phone would throw it out again.
            self._end(before[1])
        else:
            self._told("joined")
        self._left(who, phone)  # It could have gone meanwhile.

    def _left(self, who, phone, *_):
        if phone.connection_status == self._direct.WiFiDirectConnectionStatus.CONNECTED:
            return
        with self._lock:
            held, deaf = self._phones.get(who, (None, None))
            if held is not phone:  # It is back already, or this was said before.
                return
            del self._phones[who]
        self._end(deaf)
        self._told("left")

    def close(self):
        with self._lock:
            self._over, phones, self._phones = True, list(self._phones.values()), {}
        self._end(*self._deaf, *(end for phone, deaf in phones for end in (deaf, phone.close)), self._sign.stop)

    @staticmethod
    def _end(*parts):
        """Everything is let go, also if one part of it complains."""
        for end in parts:
            with contextlib.suppress(OSError):
                end()


class OwnWifi:
    """Opens it on a click. Who used it before gets it back without one, in a place where phones have no other way to this PC."""

    PATIENCE = 20  # Seconds for Windows to say whether it works.
    PAUSE = 5  # Seconds between two looks at the other ways.
    ALONE = 20  # Seconds without another way until it opens by itself. A PC that has just started still looks for its Wi-Fi.
    AGAIN = 30  # Seconds until it is tried again by itself.
    REST = 600  # Seconds that one in which somebody played stays beside another network. Between two songs a phone sleeps.
    LAST = 3  # Seconds that Third Hand waits at its end. What a card doesn't let go until then ends with the program.

    def __init__(self, path, log, ways, plays, make=WindowsWifi, card=has_wifi_card, clock=time.monotonic):
        """path: where name and password are kept, so that phones know it again. ways: ConnectivityMonitor.likely. plays: whether
        somebody plays in it now."""
        self._path, self._log, self._ways, self._plays = path, log, ways, plays
        self._make, self._card, self.clock = make, card, clock
        self.name = self.password = self.why = ""
        self.state, self.phones, self.wanted = "off", 0, False  # Or "starting", or "on". wanted: he used it, and didn't end it.
        self._wifi, self._turn, self._by_itself, self._alone, self._again, self._watching = None, 0, False, None, 0.0, False
        self._played = None  # When somebody last played in it.
        self._one, self._count = threading.Lock(), threading.Lock()  # One change at a time, and what Windows says meanwhile.
        self._said, self._closed, self._noted = threading.Event(), threading.Event(), set()

    def start(self):
        try:
            kept = json.loads(self._path.read_text(encoding="ascii"))
            if re.fullmatch(r"Third Hand [A-Z2-9]{2}", kept["name"]) and re.fullmatch(r"[a-z2-9]{12}", kept["password"]):
                self.name, self.password, self.wanted = kept["name"], kept["password"], kept["on"] is True
            else:
                self._log("own-wifi-renewed", level="warn", reason="the saved file is damaged")
        except FileNotFoundError:
            pass  # Nobody has used it yet.
        except (OSError, ValueError, TypeError, KeyError) as error:
            self._log("own-wifi-renewed", level="warn", reason=type(error).__name__)  # Its message could name the password.
        if self.wanted:
            self._look_after()

    def close(self):
        self._closed.set()
        self._said.set()  # Nobody waits for Windows any more.
        last = threading.Thread(target=self._end, name="own-wifi-end", daemon=True)
        last.start()
        last.join(self.LAST)

    def _end(self):
        with self._one:
            self._drop()

    def page(self):
        """What the window on this PC shows. Nobody else may see it, because the password is in it. None: there is no Wi-Fi card."""
        state = self.state
        if state == "off" and not self._card():
            return None
        on = state == "on"
        return {"on": on, "starting": state == "starting", "name": self.name if on else "", "password": self.password if on else "",
                "phones": self.phones, "reason": self.why, "why": WHY.get(self.why, "")}

    def code(self):
        """What a phone's camera has to read to join. Nothing in name and password needs a backslash."""
        return f"WIFI:T:WPA;S:{self.name};P:{self.password};;"

    def open(self, by_itself=False):
        """Returns "" as soon as phones can join, or what is in the way, a word of WHY."""
        with self._one:
            if self.state == "on":
                self._by_itself = self._by_itself and by_itself
                return ""
            self._drop()  # One that Windows has ended.
            if not self.name:
                self._new_key()
            self.state, self.why = "starting", ""
            self._said.clear()
            told = functools.partial(self._told, self._turn)
            try:
                self._wifi = self._make(self.name, self.password, told)
                if not self._said.wait(self.PATIENCE):
                    told("failed")
            except Exception as error:  # Windows has many of them, and for the player each one means the same.
                self._note("own-wifi-error", f"{type(error).__name__}: {error}")
                told("missing" if isinstance(error, ImportError) else "failed")
            if self.state != "on":
                self._drop()
                return self.why or "failed"
            self._by_itself = by_itself
            if not self.wanted:
                self._remember(True)
            self._look_after()
            return ""

    def shut(self):
        """By hand. From now on it doesn't come by itself any more."""
        with self._one:
            self._drop()
            self.why = ""
            if self.wanted:
                self._remember(False)
        self._note("own-wifi", "turned off")

    def forget(self):
        """A new name and a new password. Who knew the old one stays outside."""
        with self._one:
            if not self.name:
                return
            on, by_itself = self.state == "on", self._by_itself
            self._drop()
            self._new_key()
            self._remember(self.wanted)
        if on:
            self.open(by_itself)

    def look(self):
        """Opens it where phones have had no other way for a while. One that came like this goes as soon as nobody needs it."""
        others = any(kind != "hotspot" or self.state != "on" for kind in self._ways())
        now = self.clock()
        if self.state == "on" and self._plays():
            self._played = now
        if others:
            self._alone = None
            if self.state == "on" and self._by_itself and (self._played is None or now - self._played >= self.REST):
                with self._one:
                    self._drop()
                self._note("own-wifi", "not needed any more")
        elif self._alone is None:
            self._alone = now
        elif (self.wanted and self.state == "off" and now - self._alone >= self.ALONE and now >= self._again
              and self.open(by_itself=True)):
            self._again = now + self.AGAIN

    def _look_after(self):
        if not self._watching:
            self._watching = True
            threading.Thread(target=self._watch, name="own-wifi", daemon=True).start()

    def _watch(self):
        while not self._closed.wait(self.PAUSE):
            try:
                self.look()
            except Exception as error:  # Nothing may end this thread.
                self._note("own-wifi-error", f"{type(error).__name__}: {error}")

    def _new_key(self):
        self.name, self.password = "Third Hand " + _word(2).upper(), _word(12)

    def _remember(self, wanted):
        self.wanted = wanted
        part = self._path.with_suffix(".tmp")
        try:
            with open(part, "w", encoding="ascii", opener=lambda p, f: os.open(p, f, 0o600)) as out:
                json.dump({"name": self.name, "password": self.password, "on": wanted}, out)
            os.replace(part, self._path)
        except OSError as error:  # Then it has another password next time.
            self._log("own-wifi-not-saved", level="warn", reason=type(error).__name__)

    def _told(self, turn, what):
        with self._count:
            if turn != self._turn:  # One that is gone has no say any more.
                return
            if what in ("joined", "left"):
                self.phones = max(0, self.phones + (1 if what == "joined" else -1))
                return
            if what == "on":
                self.state, self.why = "on", ""
            else:
                self.state, self.phones, self.why = "off", 0, what if what == "missing" or self._card() else "none"
        self._note("own-wifi", self.why or "on")
        self._said.set()

    def _note(self, event, reason):
        """For the log. What it tries again and again stands there once, until something else happens."""
        if reason in ("on", "turned off", "not needed any more"):
            self._noted.clear()
        if (event, reason) not in self._noted:
            self._noted.add((event, reason))
            self._log(event, level="warn" if event == "own-wifi-error" else "info", reason=reason)

    def _drop(self):
        with self._count:
            self._turn += 1
            wifi, self._wifi, self.state, self.phones = self._wifi, None, "off", 0
        if wifi:
            try:
                wifi.close()
            except Exception as error:
                self._note("own-wifi-error", f"{type(error).__name__}: {error}")
