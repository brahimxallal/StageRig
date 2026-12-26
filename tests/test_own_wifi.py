"""The Wi-Fi that this PC opens itself. An invented Wi-Fi card, and on Windows the real question to Windows."""

import importlib.util
import json
import os
import sys
import tempfile
import threading
import time
import types
import unittest
from enum import IntEnum
from pathlib import Path
from unittest.mock import Mock, patch

import server
import test_pages
from own_wifi import WHY, OwnWifi, WindowsWifi
from test_connectivity import bluetooth, cable, hotspot, tunnel, until, wifi
from test_pages import monitor


class Card:
    """A Wi-Fi card that answers what the test wants."""

    def __init__(self, says="on"):
        self.says, self.opened = says, []

    def __call__(self, name, password, told):
        one = types.SimpleNamespace(name=name, password=password, told=told, close=Mock())
        self.opened.append(one)
        if isinstance(self.says, Exception):
            raise self.says
        if self.says:
            told(self.says)
        return one


class Case(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name, "own-wifi.json")
        self.now, self.log, self.ways, self.plays, self.card = 1000.0, Mock(), [], False, Card()

    def pc(self, card=True):
        """Third Hand has just started on this PC."""
        self.card.opened.clear()
        one = OwnWifi(self.path, self.log, self.likely, lambda: self.plays, self.card, lambda: card, lambda: self.now)
        one.PATIENCE = .05
        one.start()
        self.addCleanup(one.close)
        return one

    def likely(self):
        net = monitor(*self.ways)
        net.ways()
        return net.likely()

    def used_before(self):
        one = self.pc()
        one.open()
        one.close()
        return self.pc()

    def alone(self, pc, seconds):
        """The time goes by, and nobody can reach this PC."""
        pc.look()
        self.now += seconds
        pc.look()


class OwnWifiTests(Case):
    def test_one_click_opens_it_with_a_name_and_a_password_of_its_own(self):
        pc = self.pc()
        self.assertEqual(pc.page(), {"on": False, "starting": False, "name": "", "password": "", "phones": 0, "reason": "", "why": ""})
        self.assertEqual(pc.open(), "")
        page = pc.page()
        self.assertTrue(page["on"])
        self.assertRegex(page["name"], r"^Third Hand [A-HJKMNP-Z2-9]{2}$")  # Nobody mixes up a 1 with an l, or a 0 with an O.
        self.assertRegex(page["password"], r"^[a-hjkmnp-z2-9]{12}$")
        one, = self.card.opened
        self.assertEqual((one.name, one.password), (page["name"], page["password"]))
        self.assertEqual(pc.code(), f"WIFI:T:WPA;S:{page['name']};P:{page['password']};;")

    def test_a_second_click_opens_nothing_twice(self):
        pc = self.pc()
        self.assertEqual((pc.open(), pc.open(), len(self.card.opened)), ("", "", 1))

    def test_a_phone_that_joined_once_knows_it_again(self):
        pc = self.pc()
        pc.open()
        before = pc.page()
        pc.close()
        self.card.opened[0].close.assert_called_once_with()
        pc = self.pc()
        pc.open()
        self.assertEqual(pc.page(), before)
        if os.name == "posix":
            self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_every_pc_has_its_own_password(self):
        found = set()
        for _ in range(20):
            self.path.unlink(missing_ok=True)
            pc = self.pc()
            pc.open()
            found.add(pc.password)
        self.assertEqual(len(found), 20)

    def test_a_damaged_file_means_a_new_password_and_no_word_about_what_was_in_it(self):
        good = {"name": "Third Hand K7", "password": "abcdefgh2345", "on": True}
        for text in ("", "[]", "{", json.dumps({**good, "password": "secret"}), json.dumps({**good, "name": "secret;P:x"}), json.dumps({**good, "name": 7})):
            with self.subTest(text):
                self.path.write_text(text, encoding="utf-8")
                pc = self.pc()
                self.alone(pc, 1000)  # It doesn't know any more that it was used, so nothing opens by itself.
                self.assertEqual((pc.name, self.card.opened), ("", []))
                self.assertEqual(pc.open(), "")
                self.assertNotIn("secret", str(self.log.mock_calls))

    def test_phones_that_join_and_leave_are_counted(self):
        pc = self.pc()
        pc.open()
        told, seen = self.card.opened[0].told, []
        for what in ("joined", "joined", "left", "left", "left", "joined"):
            told(what)
            seen.append(pc.page()["phones"])
        self.assertEqual(seen, [1, 2, 1, 0, 0, 1])

    def test_what_is_in_the_way_is_a_plain_sentence(self):
        for says, card, reason in (("off", True, "off"), ("busy", True, "busy"), ("failed", True, "failed"), ("", True, "failed"),
                                   (OSError("0x80070005"), True, "failed"), (ImportError("winrt"), True, "missing"),
                                   ("off", False, "none"), ("failed", False, "none"), (OSError("odd"), False, "none")):
            with self.subTest(says=says, card=card):
                self.card.says = says
                pc = self.pc(card)
                self.assertEqual(pc.open(), reason)
                self.assertRegex(WHY[reason], r"^[A-Z].*\.$")
                page = pc.page()
                if card:
                    self.assertEqual((page["on"], page["starting"], page["reason"], page["why"]), (False, False, reason, WHY[reason]))
                else:
                    self.assertIsNone(page)  # Then the window doesn't offer it.
                self.assertFalse(self.path.exists())  # And it never comes by itself.
                if not isinstance(says, Exception):
                    self.card.opened[0].close.assert_called_once_with()

    def test_the_next_click_can_work(self):
        self.card.says = "off"
        pc = self.pc()
        pc.open()
        self.card.says = "on"
        self.assertEqual((pc.open(), pc.page()["why"]), ("", ""))

    def test_it_ends_with_one_click_and_stays_away(self):
        pc = self.pc()
        pc.open()
        pc.shut()
        self.card.opened[0].close.assert_called_once_with()
        self.assertFalse(pc.page()["on"])
        self.assertEqual(pc.page()["password"], "")
        self.alone(pc, 1000)
        self.assertEqual(len(self.card.opened), 1)
        self.alone(self.pc(), 1000)
        self.assertEqual(self.card.opened, [])

    def test_where_no_network_is_it_comes_by_itself_if_it_was_used_before(self):
        pc = self.used_before()
        self.alone(pc, pc.ALONE - 1)
        self.assertEqual(self.card.opened, [])  # The PC may still be looking for its Wi-Fi.
        self.now += 1
        pc.look()
        self.assertTrue(pc.page()["on"])

    def test_it_never_comes_by_itself_if_nobody_wanted_it_before(self):
        self.alone(self.pc(), 1000)
        self.assertEqual(self.card.opened, [])

    def test_it_stays_away_while_phones_have_another_way(self):
        for way in (wifi("192.168.1.20"), cable("10.0.0.5"), bluetooth(), hotspot()):
            with self.subTest(way.model):
                self.ways = [way]
                self.alone(self.used_before(), 1000)
                self.assertEqual(self.card.opened, [])
        # The other end of the first one is somewhere on the internet, and on the second one hangs a mixer.
        for way in (tunnel("100.101.1.1"), cable("10.0.0.5", gateway=False)):
            with self.subTest(way.model):
                self.ways = [way]
                self.alone(self.used_before(), 1000)
                self.assertEqual(len(self.card.opened), 1)

    def test_a_short_gap_is_no_reason(self):
        pc = self.used_before()
        self.alone(pc, pc.ALONE - 1)
        self.ways = [wifi("192.168.1.20")]
        pc.look()
        self.ways = []
        self.alone(pc, pc.ALONE - 1)
        self.assertEqual(self.card.opened, [])

    def test_one_that_came_by_itself_goes_as_soon_as_nobody_needs_it(self):
        pc = self.used_before()
        self.alone(pc, pc.ALONE)
        self.ways = [hotspot()]  # That is itself.
        pc.look()
        self.assertTrue(pc.page()["on"])
        # A phone that only sits in it goes back into the Wi-Fi of the house, which has internet.
        self.card.opened[0].told("joined")
        self.ways = [hotspot(), wifi("192.168.1.20")]
        pc.look()
        self.assertFalse(pc.page()["on"])
        self.card.opened[0].close.assert_called_once_with()
        self.ways = []
        self.alone(pc, pc.ALONE)
        self.assertEqual(len(self.card.opened), 2)

    def test_one_in_which_somebody_plays_stays_also_between_two_songs(self):
        pc = self.used_before()
        self.alone(pc, pc.ALONE)
        self.ways, self.plays = [hotspot(), wifi("192.168.1.20")], True
        pc.look()
        self.plays = False  # The phone sleeps in a pocket.
        self.now += pc.REST - 1
        pc.look()
        self.assertTrue(pc.page()["on"])
        self.now += 1
        pc.look()
        self.assertFalse(pc.page()["on"])

    def test_one_that_was_clicked_stays_beside_another_network(self):
        """A guest Wi-Fi often keeps phones and PC apart."""
        self.ways = [wifi("192.168.1.20")]
        pc = self.pc()
        pc.open()
        self.alone(pc, 1000)
        self.assertTrue(pc.page()["on"])
        pc = self.used_before()
        self.ways = []
        self.alone(pc, pc.ALONE)
        pc.open()  # It came by itself, and now he clicks.
        self.ways = [wifi("192.168.1.20")]
        pc.look()
        self.assertTrue(pc.page()["on"])

    def test_what_does_not_work_by_itself_is_tried_again_after_a_while(self):
        pc = self.used_before()
        self.card.says = "off"
        self.alone(pc, pc.ALONE)
        self.assertEqual((len(self.card.opened), pc.page()["reason"]), (1, "off"))
        for _ in range(pc.AGAIN // 10 - 1):
            self.now += 10
            pc.look()
        self.assertEqual(len(self.card.opened), 1)
        self.card.says = "on"
        self.now += 10
        pc.look()
        self.assertTrue(pc.page()["on"])

    def test_windows_can_end_it_and_it_comes_back(self):
        pc = self.pc()
        pc.open()
        self.card.opened[0].told("joined")
        self.card.opened[0].told("busy")
        page = pc.page()
        self.assertEqual((page["on"], page["phones"], page["reason"]), (False, 0, "busy"))
        self.alone(pc, pc.ALONE)
        self.card.opened[0].close.assert_called_once_with()
        self.assertTrue(pc.page()["on"])

    def test_one_that_is_gone_has_no_say_any_more(self):
        pc = self.pc()
        pc.open()
        pc.shut()
        pc.open()
        for what in ("joined", "busy"):
            self.card.opened[0].told(what)
        self.assertEqual((pc.page()["on"], pc.page()["phones"]), (True, 0))

    def test_whoever_forgets_the_phones_gets_a_new_name_and_password(self):
        pc = self.pc()
        pc.forget()
        self.assertEqual((pc.name, self.path.exists()), ("", False))  # Nobody ever used it.
        pc.open()
        before = pc.page()
        pc.forget()
        after = pc.page()
        self.assertTrue(after["on"])
        self.assertNotEqual((after["name"], after["password"]), (before["name"], before["password"]))
        self.assertEqual(self.card.opened[1].password, after["password"])
        pc.shut()
        pc.forget()
        self.assertEqual((pc.page()["on"], len(self.card.opened)), (False, 2))

    def test_an_error_at_the_end_stops_nothing(self):
        pc = self.pc()
        pc.open()
        self.card.opened[0].close.side_effect = OSError("gone")
        pc.shut()
        self.assertEqual((pc.page()["on"], pc.open()), (False, ""))

    def test_the_thread_that_looks_after_it_survives_an_error(self):
        self.path.write_text(json.dumps({"name": "Third Hand K7", "password": "abcdefgh2345", "on": True}), encoding="utf-8")
        pc = OwnWifi(self.path, self.log, Mock(side_effect=[OSError("odd"), [], []] + [[]] * 1000), lambda: False, self.card, lambda: True)
        pc.PAUSE = pc.ALONE = .01
        pc.start()
        self.addCleanup(pc.close)
        self.assertTrue(until(lambda: self.card.opened and pc.page()["on"]))
        self.assertEqual(self.card.opened[0].name, "Third Hand K7")

    def test_the_end_does_not_wait_for_a_wifi_card_that_hangs(self):
        pc, hangs = self.pc(), threading.Event()
        self.addCleanup(hangs.set)
        pc.LAST = .05
        pc.open()
        self.card.opened[0].close.side_effect = lambda: hangs.wait(3)
        began = time.monotonic()
        pc.close()
        self.assertLess(time.monotonic() - began, 2)

    def test_trying_again_and_again_does_not_fill_the_log(self):
        pc = self.used_before()
        self.card.says = "off"
        self.alone(pc, pc.ALONE)
        told = len(self.log.mock_calls)
        for _ in range(5):
            self.now += pc.AGAIN
            pc.look()
        self.assertEqual((len(self.card.opened), len(self.log.mock_calls)), (6, told))
        self.card.says = OSError("odd")
        for _ in range(5):
            self.now += pc.AGAIN
            pc.look()
        self.assertEqual((len(self.card.opened), len(self.log.mock_calls)), (11, told + 2))  # What it was, and what it means.

    def test_the_log_knows_that_it_is_open_and_no_password(self):
        pc = self.pc()
        pc.open()
        told = str(self.log.mock_calls)
        self.assertIn("own-wifi", told)
        self.assertNotIn(pc.password, told)


class Status(IntEnum):
    CREATED, STARTED, STOPPED, ABORTED = range(4)


class Error(IntEnum):
    SUCCESS, RADIO_NOT_AVAILABLE, RESOURCE_IN_USE = range(3)


class Link(IntEnum):
    DISCONNECTED, CONNECTED = range(2)


class WindowsTests(unittest.TestCase):
    """What is asked of Windows. The names are those of PyWinRT 4.2.1."""

    def setUp(self):
        self.direct, keys = Mock(), Mock()
        self.direct.WiFiDirectAdvertisementPublisherStatus, self.direct.WiFiDirectError = Status, Error
        self.direct.WiFiDirectConnectionStatus = Link
        self.sign, self.door = self.direct.WiFiDirectAdvertisementPublisher(), self.direct.WiFiDirectConnectionListener()
        self.key = keys.PasswordCredential()
        names = ("winrt", "winrt.windows", "winrt.windows.devices", "winrt.windows.security")
        modules = {**{name: types.ModuleType(name) for name in names}, "winrt.windows.devices.wifidirect": self.direct,
                   "winrt.windows.security.credentials": keys}
        patcher = patch.dict(sys.modules, modules)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.told = []

    def open(self):
        return WindowsWifi("Third Hand K7", "abcdefgh2345", self.told.append)

    def phone(self, accept=None, who="iPhone"):
        """A phone knows the password and wants to come in."""
        request, phone = Mock(), Mock(connection_status=Link.CONNECTED)
        request.device_information.id = who
        coming = self.direct.WiFiDirectDevice.from_id_async.return_value
        coming.get.side_effect = accept or [phone]
        self.door.add_connection_requested.call_args[0][0](self.door, Mock(get_connection_request=lambda: request))
        return request, phone

    def test_ordinary_phones_may_join_with_this_name_and_password(self):
        ready = []
        what = self.sign.advertisement
        self.sign.start.side_effect = lambda: ready.append((
            what.is_autonomous_group_owner_enabled, what.legacy_settings.is_enabled, what.legacy_settings.ssid,
            what.legacy_settings.passphrase is self.key and self.key.password,
            self.door.add_connection_requested.called, self.sign.add_status_changed.called))
        self.open()
        self.assertEqual(ready, [(True, True, "Third Hand K7", "abcdefgh2345", True, True)])

    def test_windows_says_how_it_went(self):
        self.open()
        said = self.sign.add_status_changed.call_args[0][0]
        for status, error in ((Status.CREATED, 0), (Status.STARTED, 0), (Status.ABORTED, Error.RADIO_NOT_AVAILABLE),
                              (Status.ABORTED, Error.RESOURCE_IN_USE), (Status.ABORTED, Error.SUCCESS), (Status.STOPPED, 0)):
            said(self.sign, Mock(status=status, error=error))
        self.assertEqual(self.told, ["on", "off", "busy", "failed", "failed"])

    def test_every_phone_is_let_in_and_held_until_it_leaves(self):
        """Who isn't let in this way is thrown out by Windows after a while."""
        self.open()
        request, phone = self.phone()
        self.assertTrue(until(lambda: phone.add_connection_status_changed.called))
        self.direct.WiFiDirectDevice.from_id_async.assert_called_once_with("iPhone")
        request.close.assert_not_called()  # That would be a no.
        changed = phone.add_connection_status_changed.call_args[0][0]
        changed(phone, None)
        self.assertEqual(self.told, ["joined"])
        phone.connection_status = Link.DISCONNECTED
        changed(phone, None)
        changed(phone, None)
        self.assertEqual(self.told, ["joined", "left"])
        # Otherwise the phone and the one who listens to it hold each other for ever.
        phone.remove_connection_status_changed.assert_called_once_with(phone.add_connection_status_changed.return_value)

    def test_a_phone_that_is_back_before_anybody_noticed_is_still_one_phone(self):
        """Closing what belonged to its last visit would throw it out again."""
        self.open()
        seen = []
        for _ in range(2):
            seen.append(self.phone()[1])
            self.assertTrue(until(lambda: seen[-1].add_connection_status_changed.called))
        seen[0].connection_status = Link.DISCONNECTED
        seen[0].add_connection_status_changed.call_args[0][0](seen[0], None)
        self.assertEqual(self.told, ["joined"])
        self.phone(who="Pixel")
        self.assertTrue(until(lambda: self.told == ["joined", "joined"]))
        for phone in seen:
            phone.close.assert_not_called()
        seen[0].remove_connection_status_changed.assert_called_once_with(seen[0].add_connection_status_changed.return_value)
        seen[1].remove_connection_status_changed.assert_not_called()

    def test_a_phone_that_comes_in_at_the_end_is_let_go(self):
        ended, late = threading.Event(), Mock(connection_status=Link.CONNECTED)
        self.addCleanup(ended.set)
        one = self.open()
        self.phone(accept=lambda: ended.wait(5) and late)
        one.close()
        ended.set()
        self.assertTrue(until(lambda: late.close.called))
        self.assertEqual(late.remove_connection_status_changed.call_count, late.add_connection_status_changed.call_count)
        self.assertEqual(self.told, [])

    def test_whoever_cannot_start_leaves_nobody_behind_who_listens(self):
        """It is tried again and again."""
        for fails in (self.sign.start, self.sign.add_status_changed):
            with self.subTest(fails._mock_name or fails):
                self.door.reset_mock()
                fails.side_effect = OSError("odd")
                self.assertRaises(OSError, self.open)
                self.door.remove_connection_requested.assert_called_once_with(self.door.add_connection_requested.return_value)

    def test_a_phone_that_left_while_it_was_let_in_does_not_stay_in_the_count(self):
        self.open()
        self.phone(accept=[Mock(connection_status=Link.DISCONNECTED)])
        self.assertTrue(until(lambda: self.told == ["joined", "left"]))

    def test_a_phone_that_windows_cannot_let_in_can_try_again(self):
        self.open()
        for accept in ([OSError("timeout")], [None]):
            request, _ = self.phone(accept)
            self.assertTrue(until(lambda: request.close.called))
        self.assertEqual(self.told, [])
        self.phone()
        self.assertTrue(until(lambda: self.told == ["joined"]))

    def test_the_end_lets_go_of_everything(self):
        one = self.open()
        _, phone = self.phone()
        self.assertTrue(until(lambda: phone.add_connection_status_changed.called))
        phone.close.side_effect = OSError("gone")
        one.close()
        phone.close.assert_called_once_with()
        phone.remove_connection_status_changed.assert_called_once_with(phone.add_connection_status_changed.return_value)
        self.sign.stop.assert_called_once_with()
        self.door.remove_connection_requested.assert_called_once_with(self.door.add_connection_requested.return_value)
        self.sign.remove_status_changed.assert_called_once_with(self.sign.add_status_changed.return_value)


@unittest.skipUnless(sys.platform == "win32" and importlib.util.find_spec("winrt"), "only Windows has it")
class RealWindowsTests(Case):
    def test_windows_answers_with_something_that_the_window_can_explain(self):
        """The machine that runs this may have no Wi-Fi at all. Then this is the test of what the window says about it."""
        pc = OwnWifi(self.path, self.log, list, lambda: False)
        self.addCleanup(pc.close)
        reason = pc.open()
        self.assertIn(reason, ("", "none", "off", "busy", "failed"), self.log.mock_calls)
        # What Windows itself refuses is a WinError. Everything else is a mistake of ours.
        wrong = [told for told in self.log.mock_calls if told.args[0] == "own-wifi-error" and "[WinError " not in told.kwargs["reason"]]
        self.assertEqual(wrong, [])


class ServerTests(test_pages.PageCase):
    def setUp(self):
        super().setUp()
        self.card = Card()
        self.wifi = OwnWifi(Path(self.folder, "own-wifi.json"), Mock(), list, lambda: False, self.card, lambda: True)
        self.addCleanup(self.wifi.close)
        self.steps = Mock()
        self.steps.firewall.return_value = True
        for target in (patch.object(server, "own_wifi", self.wifi), patch.object(server, "ensure_firewall", self.steps.firewall)):
            target.start()
            self.addCleanup(target.stop)

    def on_a_real_pc(self):
        return patch.multiple(server, DEMO=False, http_srv=self.http, camera_window=lambda: None)

    def shown(self):
        return self.answer("GET", "/api/network", who="pc")[1]["wifi"]

    def test_the_demo_leaves_the_wifi_card_alone(self):
        self.assertIsNone(self.shown())
        self.assertEqual(self.answer("POST", "/api/local/wifi-on", {}, who="pc")[0], 409)
        self.assertEqual(self.card.opened, [])

    def test_one_click_opens_it_and_another_one_ends_it(self):
        with self.on_a_real_pc():
            self.assertFalse(self.shown()["on"])
            self.assertEqual(self.answer("POST", "/api/local/wifi-on", {}, who="pc"), (200, {"ok": True}))
            self.steps.firewall.assert_called_once_with(by_hand=True)
            self.assertEqual((self.shown()["on"], self.shown()["password"]), (True, self.wifi.password))
            self.assertEqual(self.answer("POST", "/api/local/wifi-off", {}, who="pc"), (200, {"ok": True}))
            self.assertFalse(self.shown()["on"])

    def test_windows_asks_about_phones_before_the_wifi_is_there(self):
        """Its question darkens the screen, and then the codes would be gone for a moment."""
        self.steps.firewall.side_effect = lambda **_: self.assertEqual(self.card.opened, []) or True
        with self.on_a_real_pc():
            self.answer("POST", "/api/local/wifi-on", {}, who="pc")
        self.assertEqual(len(self.card.opened), 1)

    def test_a_pc_that_cannot_do_it_says_why(self):
        self.card.says = "off"
        with self.on_a_real_pc():
            status, said = self.answer("POST", "/api/local/wifi-on", {}, who="pc")
            self.assertEqual((status, said["error"]["message"], said["error"]["details"]), (409, WHY["off"], {"reason": "off"}))
            self.assertEqual((self.shown()["reason"], self.shown()["why"]), ("off", WHY["off"]))

    def test_the_first_code_joins_the_wifi_and_only_this_pc_may_see_it(self):
        with self.on_a_real_pc(), patch.object(server, "qr_svg", side_effect=lambda text: text):
            self.assertEqual(self.request("GET", "/api/qr.svg?role=wifi&text=x", who="pc").status, 404)
            self.wifi.open()
            response = self.request("GET", "/api/qr.svg?role=wifi&text=x", who="pc")
            self.assertEqual((response.status, response.read().decode()), (200, self.wifi.code()))
            for path in ("/api/qr.svg?role=wifi&text=x", "/api/network", "/api/state", "/api/health"):
                self.assertNotIn(self.wifi.password, self.request("GET", path).read().decode(), path)
            for path in ("wifi-on", "wifi-off", "wifi-settings"):
                self.assertEqual(self.request("POST", "/api/local/" + path, {}).status, 403)
        self.assertTrue(self.wifi.page()["on"])

    def test_it_knows_whether_a_phone_plays_in_it(self):
        with patch.object(server, "network", monitor(hotspot("127.0.0.1"), wifi("192.168.1.20"))):
            server.network.ways()
            self.assertFalse(server.plays_in_own_wifi())
            with self.stream("/api/events"):
                self.assertTrue(until(server.plays_in_own_wifi))
                with patch.object(server, "network", monitor(hotspot(), wifi("127.0.0.1"))):
                    server.network.ways()
                    self.assertFalse(server.plays_in_own_wifi())  # That phone is in the Wi-Fi of the house.
            self.assertTrue(until(lambda: not server.plays_in_own_wifi(), 10))
            for at, plays in (("192.168.1.20", False), ("127.0.0.1", True)):  # The phone that films, in the Wi-Fi of the house and in this one.
                self.rig.camera = Mock(at=at)
                self.assertEqual(server.plays_in_own_wifi(), plays)
            with patch.object(server, "rig", None):
                self.assertFalse(server.plays_in_own_wifi())

    def test_its_password_is_never_written_down(self):
        self.wifi.open()
        self.assertIn(self.wifi.password, server.known_codes())
        self.assertNotIn(self.wifi.password, server.for_log(f"odd {self.wifi.code()}"))

    def test_whoever_forgets_the_phones_forgets_this_way_in_too(self):
        self.wifi.open()
        before = self.wifi.password
        with self.on_a_real_pc():
            self.assertEqual(self.answer("POST", "/api/local/forget", {}, who="pc"), (200, {"ok": True}))
        self.assertNotEqual(self.wifi.password, before)

    def test_it_ends_with_third_hand(self):
        self.wifi.open()
        with patch.object(server.os, "_exit") as end, patch.object(server, "jobs"), patch.object(server.ableton_setup, "live_running", return_value=True):
            end.side_effect = lambda code: self.card.opened[0].close.assert_called_once_with()
            server.quit_now()
        end.assert_called_once_with(0)


if __name__ == "__main__":
    unittest.main()
