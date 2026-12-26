"""Which ways lead from a phone to this PC, and whether the PC gets to YouTube. Invented adapters, and servers on this computer only."""

import contextlib
import ctypes
import datetime
import errno
import http.client
import ipaddress
import os
import re
import socket
import ssl
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import Mock, patch

import connectivity
import server
import test_pages
from connectivity import Adapter, Firewall, ask_youtube, for_video
from test_pages import monitor

try:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
except ImportError:
    x509 = None


def cable(ip, name="Ethernet", gateway=True, metric=25):
    return Adapter(ip, 24, name, "Realtek PCIe GbE Family Controller", 6, 14, True, gateway, metric)


def wifi(ip, name="Wi-Fi", gateway=True):
    return Adapter(ip, 24, name, "Intel(R) Wi-Fi 6 AX200 160MHz", 71, 9, True, gateway, 35)


def hotspot(ip="192.168.137.1", name="Local Area Connection* 10"):
    return Adapter(ip, 24, name, "Microsoft Wi-Fi Direct Virtual Adapter #2", 71, 9, False, False, 25)


def bluetooth(ip="192.168.44.23"):
    return Adapter(ip, 24, "Bluetooth Network Connection", "Bluetooth Device (Personal Area Network)", 6, 10, True, True, 65)


def tunnel(ip, name="Tailscale", metric=5):
    return Adapter(ip, 32, name, name + " Tunnel", 53, 0, False, False, metric)


def switch(ip, name="vEthernet (External)", gateway=False, prefix=24):
    return Adapter(ip, prefix, name, "Hyper-V Virtual Ethernet Adapter", 6, 0, False, gateway, 15)


# A PC, the ways that a phone is offered, the best one first, and the addresses that go to the camera phone.
PCS = {
    "Ethernet without internet": ([cable("192.168.1.20", gateway=False)], ["ethernet"], ["192.168.1.20"]),
    "Wi-Fi with another name": ([wifi("192.168.1.20", "Drahtlosnetzwerkverbindung")], ["wifi"], ["192.168.1.20"]),
    "hotspot of this PC": ([hotspot()], ["hotspot"], ["192.168.137.1"]),
    "hotspot with another address on a German PC": ([hotspot("192.168.173.1", "LAN-Verbindung* 10")], ["hotspot"], ["192.168.173.1"]),
    "iPhone by USB": ([Adapter("172.20.10.2", 28, "Ethernet 3", "Apple Mobile Device Ethernet", gateway=True)], ["usb"], ["172.20.10.2"]),
    "hotspot of an iPhone": ([wifi("172.20.10.4")], ["wifi"], ["172.20.10.4"]),
    "Android by USB": ([Adapter("192.168.117.23", 24, "Ethernet 4", "Remote NDIS based Internet Sharing Device", gateway=True)],
                       ["usb"], ["192.168.117.23"]),
    "Bluetooth only": ([bluetooth()], ["bluetooth"], ["192.168.44.23"]),
    "Bluetooth that Windows tells little about": (
        [bluetooth()._replace(medium=0), wifi("192.168.1.20")], ["wifi", "bluetooth"], ["192.168.1.20"]),
    "Bluetooth on Linux": ([Adapter("192.168.44.23", name="bnep0", medium=10)], ["bluetooth"], ["192.168.44.23"]),
    "a SIM card in the PC": ([Adapter("10.64.3.7", 30, "Mobilfunk", "Quectel EM05-G", 243, 8, True, True, 40), wifi("192.168.1.20")],
                             ["wifi", "mobile"], ["192.168.1.20"]),
    "Bluetooth and Wi-Fi": ([bluetooth(), wifi("192.168.1.20")], ["wifi", "bluetooth"], ["192.168.1.20"]),
    "a router that gives 192.168.44": ([wifi("192.168.44.23")], ["wifi"], ["192.168.44.23"]),
    "a cable called Company LAN": ([cable("192.168.1.20", "Company LAN")], ["ethernet"], ["192.168.1.20"]),
    "a cable called Panasonic": ([cable("192.168.1.20", "Panasonic Ethernet")], ["ethernet"], ["192.168.1.20"]),
    "a router that gives 100.72": ([cable("100.72.10.3")], ["ethernet"], ["100.72.10.3"]),
    "Tailscale and Wi-Fi": ([tunnel("100.101.1.1"), wifi("192.168.1.20")], ["wifi", "vpn"], ["192.168.1.20"]),
    "Tailscale only": ([tunnel("100.101.1.1")], ["vpn"], ["100.101.1.1"]),
    "OpenVPN and Ethernet": ([Adapter("10.8.0.6", 24, "OpenVPN TAP", "TAP-Windows Adapter V9", 6, 0, False, False, 1),
                              cable("192.168.1.20")], ["ethernet", "vpn"], ["192.168.1.20"]),
    "NordLynx and Wi-Fi": ([tunnel("10.5.0.2", "NordLynx"), wifi("192.168.1.20")], ["wifi", "vpn"], ["192.168.1.20"]),
    "a company VPN with a gateway": ([Adapter("10.20.3.4", 24, "Ethernet 7", "PANGP Virtual Ethernet Adapter", 6, 0, False, True, 1),
                                      wifi("192.168.1.20")], ["wifi", "ethernet"], ["192.168.1.20", "10.20.3.4"]),
    "the real network behind a Hyper-V switch": ([switch("192.168.1.20", gateway=True)], ["ethernet"], ["192.168.1.20"]),
    "a Hyper-V switch and no router": ([switch("192.168.1.20")], ["virtual"], ["192.168.1.20"]),
    "a Hyper-V switch and Tailscale": ([switch("192.168.1.20", gateway=True), tunnel("100.101.1.1")], ["ethernet", "vpn"],
                                       ["192.168.1.20"]),
    "WSL and Wi-Fi": ([switch("172.29.80.1", "vEthernet (WSL)", prefix=20), wifi("192.168.1.20")], ["wifi"], ["192.168.1.20"]),
    "WSL and nothing else": ([switch("172.29.80.1", "vEthernet (WSL)", prefix=20)], [], []),
    "a network of an audio interface and Wi-Fi": ([cable("10.0.0.5", gateway=False, metric=5), wifi("192.168.1.20")],
                                                  ["wifi", "ethernet"], ["192.168.1.20", "10.0.0.5"]),
    "a mixer on a cable and the Wi-Fi of this PC": ([cable("10.0.0.5", gateway=False, metric=5), hotspot()],
                                                    ["hotspot", "ethernet"], ["192.168.137.1", "10.0.0.5"]),
    "no network": ([], [], []),
}


def until(done, seconds=5):
    end = time.monotonic() + seconds
    while not done():
        assert time.monotonic() < end, "It never came."
        time.sleep(.005)
    return True


def certificate(folder, begins=-1, ends=1):
    """Days from now. Gives the server's side and the side of somebody who trusts it."""
    key, now = ec.generate_private_key(ec.SECP256R1()), datetime.datetime.now(datetime.timezone.utc)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "test")])
    made = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now + datetime.timedelta(days=begins))
            .not_valid_after(now + datetime.timedelta(days=ends))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True).sign(key, hashes.SHA256()))
    file = Path(folder, "test.pem")
    file.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                       serialization.NoEncryption()) + made.public_bytes(serialization.Encoding.PEM))
    here = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    here.load_cert_chain(file)
    there = ssl.create_default_context()
    there.load_verify_locations(file)
    return here, there


class WaysTests(unittest.TestCase):
    def test_no_pc_with_a_network_is_told_that_it_has_none(self):
        for name, (adapters, kinds, camera) in PCS.items():
            with self.subTest(name), patch.object(server, "network", monitor(*adapters)), \
                    patch.object(server.subprocess, "check_output", side_effect=AssertionError("a process")):
                rows = server.cached_endpoints(8765)
                self.assertEqual([row["kind"] for row in rows], kinds)
                self.assertEqual(server.camera_addresses(), camera)
                self.assertTrue(set(row["ip"] for row in rows) >= set(camera))

    def test_a_row_says_what_the_pairing_window_shows(self):
        row = monitor(wifi("192.168.1.20", "WLAN")).endpoints(8765)
        self.assertEqual(row, [{"kind": "wifi", "label": "Wi-Fi", "interface": "WLAN", "ip": "192.168.1.20",
                                "url": "http://192.168.1.20:8765", "priority": 0}])
        self.assertEqual(monitor(tunnel("100.101.1.1")).endpoints(1)[0]["label"], "VPN Tailscale")

    def test_the_way_that_a_phone_took_comes_first(self):
        net = monitor(cable("10.0.0.5"), wifi("192.168.1.20"), hotspot(), bluetooth(), tunnel("100.101.1.1"))
        first = [row["ip"] for row in net.endpoints(1)][0]
        self.assertEqual(first, "10.0.0.5")
        net.used("10.0.0.5", "10.0.0.5")  # The PC itself.
        net.used("192.168.137.1", "192.168.137.40")
        self.assertEqual([row["kind"] for row in net.endpoints(1)], ["hotspot", "ethernet", "wifi", "bluetooth", "vpn"])
        # Somebody who left the house used Tailscale. The next phone in the room still gets the Wi-Fi.
        net.used("100.101.1.1", "100.101.1.2")
        self.assertEqual([row["kind"] for row in net.endpoints(1)], ["hotspot", "ethernet", "wifi", "vpn", "bluetooth"])

    def test_a_network_in_which_phones_can_be(self):
        """Otherwise the PC opens its own Wi-Fi again."""
        mixer = cable("10.0.0.5", gateway=False)
        for adapters, kinds in (([wifi("192.168.1.20", gateway=False)], ["wifi"]), ([cable("192.168.1.20")], ["ethernet"]), ([hotspot()], ["hotspot"]),
                                ([mixer, bluetooth()], ["bluetooth"]), ([mixer, tunnel("100.101.1.1"), switch("192.168.1.20")], [])):
            net = monitor(*adapters)
            net.ways()
            self.assertEqual(net.likely(), kinds)
        net.used("10.0.0.5", "10.0.0.9")
        self.assertEqual(net.likely(), ["ethernet"])  # A phone came in on this way.

    def test_a_phone_that_came_in_proves_every_rule_wrong(self):
        net = monitor(switch("172.29.80.1", prefix=20))
        self.assertEqual(net.endpoints(1), [])
        net.used("172.29.80.1", "172.29.80.9")
        self.assertEqual([row["ip"] for row in net.endpoints(1)], ["172.29.80.1"])

    def test_bluetooth_carries_a_video_only_if_there_is_nothing_better(self):
        slow = [{"kind": "bluetooth", "ip": "a"}]
        self.assertEqual(for_video(slow), slow)
        self.assertEqual(for_video(slow + [{"kind": "wifi", "ip": "b"}]), [{"kind": "wifi", "ip": "b"}])

    def test_an_address_that_windows_gives_itself_is_no_network(self):
        with patch.object(connectivity, "_from_windows", return_value=[cable("169.254.7.9"), cable("127.0.0.1")]), \
                patch.object(connectivity, "WINDOWS", True):
            self.assertEqual(connectivity.adapters(), [])

    def test_this_computer_can_be_asked(self):
        for adapter in connectivity.adapters():
            ipaddress.ip_interface(f"{adapter.ip}/{adapter.prefix}")


@unittest.skipUnless(ctypes.sizeof(ctypes.c_void_p) == 8, "sizes of 64 bit")
class WindowsTests(unittest.TestCase):
    """What Windows writes into the memory, played by a stand-in. The sizes were checked with the real functions."""

    def windows(self, rows, codes=(0,), sort=6):
        """rows: (ip, state of the address, adapter up, gateway, medium, hardware). sort: what sort of adapter the last one is."""
        keep, codes = [], iter(codes)

        def address(ip):
            keep.append(ctypes.create_string_buffer(b"\2\0\0\0" + socket.inet_aton(ip) + bytes(8)))
            return connectivity._Address(ctypes.addressof(keep[-1]), 16)

        def list_them(family, flags, _, room, size):
            code = next(codes)
            if code == 111:
                size._obj.value = 50000
            if code:
                return code
            self.assertGreaterEqual(len(room), 16384)
            self.assertEqual((family, flags), (2, 0x8e))
            adapters = [connectivity._Adapter() for _ in rows]
            for n, (ip, state, up, gateway, _, _) in enumerate(rows):
                one, gate = connectivity._Unicast(state=state, prefix=24, address=address(ip)), connectivity._Gateway()
                gate.address = address(gateway or "0.0.0.0")
                adapters[n].unicast, adapters[n].gateway = ctypes.pointer(one), ctypes.pointer(gate)
                adapters[n].name, adapters[n].model, adapters[n].type, adapters[n].status = (
                    "WLAN %d" % n, "Card", sort if n == len(rows) - 1 else 6, up)
                adapters[n].metric, adapters[n].luid = 20 + n, n + 1
                if n:
                    adapters[n - 1].next = ctypes.pointer(adapters[n])
            keep.extend(adapters)
            if adapters:
                ctypes.memmove(room, ctypes.byref(adapters[0]), ctypes.sizeof(adapters[0]))
            return 0

        def more(row):
            row = row._obj
            row.medium, row.bits = rows[row.luid - 1][4:]
            return 0

        return patch.object(connectivity, "_windows", lambda: Mock(GetAdaptersAddresses=list_them, GetIfEntry2=more))

    def test_the_structures_are_as_long_as_in_windows(self):
        self.assertEqual([ctypes.sizeof(one) for one in (connectivity._Adapter, connectivity._Interface, connectivity._Unicast, connectivity._Execute)],
                         [232, 1352, 64, 112])

    def test_addresses_that_count_are_read_with_their_facts(self):
        with self.windows([("192.168.1.20", 4, 1, "192.168.1.1", 9, 1), ("192.168.1.21", 1, 1, "", 0, 1),
                           ("192.168.44.23", 4, 1, "", 10, 0), ("10.0.0.7", 4, 2, "", 0, 1)]):
            found = connectivity._from_windows()
        self.assertEqual(found, [Adapter("192.168.1.20", 24, "WLAN 0", "Card", 6, 9, True, True, 20),
                                 Adapter("192.168.44.23", 24, "WLAN 2", "Card", 6, 10, False, False, 22)])

    def test_a_wifi_card_is_there_without_a_connection_too(self):
        rows = [("192.168.1.20", 4, 1, "192.168.1.1", 0, 1), ("0.0.0.0", 4, 2, "", 9, 1)]
        for sort, there in ((6, False), (71, True)):
            with self.windows(rows, sort=sort), patch.object(connectivity, "WINDOWS", True):
                self.assertIs(connectivity.has_wifi_card(), there)
        with self.windows(rows, (8,)), patch.object(connectivity, "WINDOWS", True):
            self.assertTrue(connectivity.has_wifi_card())  # Nobody knows, so nobody says that there is none.
        with patch.object(connectivity, "WINDOWS", False):
            self.assertFalse(connectivity.has_wifi_card())

    def test_windows_may_ask_for_more_room_and_may_have_nothing(self):
        row = ("192.168.1.20", 4, 1, "", 0, 1)
        with self.windows([row], (111, 111, 0)):
            self.assertEqual(len(connectivity._from_windows()), 1)
        with self.windows([], (232,)):
            self.assertEqual(connectivity._from_windows(), [])
        for codes in ((8,), (111,) * 4):
            with self.windows([row], codes), self.assertRaises(OSError):
                connectivity._from_windows()


OURS = r"C:\Users\Someone\AppData\Local\Programs\StageRig\ThirdHand.exe"


def rule(action="Allow", **parts):
    """One rule as Windows keeps it. Without a profile it counts in every network."""
    parts = {"Active": "TRUE", "Dir": "In", "Protocol": "6", **parts}
    return f"v2.31|Action={action}|" + "".join(
        f"{name}={value}|" for name, values in parts.items() for value in ([values] if isinstance(values, str) else values))


# What the rules of a PC mean for a phone that comes to TCP 8765.
RULES = {
    "none": ([], "closed"),
    "the one that Third Hand makes": ([rule(LPort="8765", RA4="LocalSubnet", RA6="LocalSubnet", Name="StageRig-HTTP-8765")], "open"),
    "named one by one": ([rule(LPort="8765", Profile=["Domain", "Private", "Public"])], "open"),
    "Allow in the question of Windows itself": (
        [rule(App=OURS, Profile="Private", Name="ThirdHand.exe", Desc="ThirdHand.exe", Defer="User")], "partly"),
    "for every program": ([rule(LPort=["80", "443", "8765"], App=OURS.lower())], "open"),
    "a range": ([rule(LPort2_10="8000-9000")], "open"),
    "every protocol": ([rule(App=OURS).replace("Protocol=6|", "")], "open"),
    "Cancel in the question of Windows itself": (
        [rule(LPort="8765"), rule("Block", App=OURS, Profile=["Private", "Public"])], "closed"),
    "kept out in cafes only": ([rule(LPort="8765"), rule("Block", App=OURS, Profile="Public")], "partly"),
    "switched off": ([rule(LPort="8765", Active="FALSE")], "closed"),
    "for what goes out": ([rule(LPort="8765", Dir="Out")], "closed"),
    "for UDP": ([rule(LPort="8765", Protocol="17")], "closed"),
    "for another port": ([rule(LPort="8766")], "closed"),
    "for a port with a name": ([rule(LPort="RPC-EPMap")], "closed"),
    "for another program": ([rule(LPort="8765", App=r"%SystemRoot%\System32\svchost.exe")], "closed"),
    "for one device": ([rule(LPort="8765", RA4="192.168.1.5")], "closed"),
    "for one adapter": ([rule(LPort="8765", IFType="Lan")], "closed"),
    "another program is kept out": ([rule(LPort="8765"), rule("Block", App=r"C:\Other.exe")], "open"),
    "the firewall is off": (None, "open"),
}


class FirewallTests(unittest.TestCase):
    def test_the_rules_of_windows_say_whether_a_phone_gets_in(self):
        for name, (rules, state) in RULES.items():
            with self.subTest(name):
                wall = Firewall(read=lambda rules=rules: rules, program=OURS)
                self.assertEqual(wall.state(8765), "unknown")
                wall.look()
                self.assertEqual((wall.state(8765), wall.lets_in(8765)), (state, state == "open"))

    def test_a_program_that_listens_for_us_has_rules_of_its_own(self):
        media = r"C:\Tools\mediamtx.exe"
        wall = Firewall(read=lambda: [rule(LPort="8767", Protocol="17", App=media), rule(LPort="8765")], program=OURS)
        wall.look()
        self.assertEqual((wall.state(8767, 17, media), wall.state(8767, 17), wall.state(8767, 6, media)), ("open", "closed", "closed"))

    def test_windows_asks_by_itself_only_where_no_rule_says_anything(self):
        """Any rule about the program or the port keeps Windows' own question away, also one that lets nobody in here."""
        stranger, shop = rule(App=r"C:\Games\game.exe"), rule(AppPkgId="S-1-15-2-1", Name="A program from the Store")
        for silent, rules in ((True, []), (True, [stranger, shop, rule(LPort="3389"), rule(LPort="8765", Protocol="17")]),
                              (False, [rule(LPort="8765")]), (False, [rule(LPort="8765", Profile="Private")]), (False, [rule("Block", App=OURS)]),
                              (False, [rule(LPort="8765", RA4="10.0.0.1")]), (False, [rule()]), (False, None)):
            wall = Firewall(read=lambda rules=rules: rules, program=OURS)
            with self.subTest(rules):
                self.assertFalse(wall.silent(8765))  # Not read yet.
                wall.look()
                self.assertEqual(wall.silent(8765), silent)

    def test_a_rule_may_name_the_program_with_a_variable(self):
        with patch.dict(os.environ, LOCALAPPDATA=r"C:\Users\Someone\AppData\Local"):
            wall = Firewall(read=lambda: [rule(App=r"%LOCALAPPDATA%\Programs\StageRig\ThirdHand.exe")], program=OURS)
            wall.look()
            self.assertEqual(wall.state(8765), "open")

    def test_rules_that_nobody_can_read_are_no_alarm_and_the_last_ones_count(self):
        read, log = Mock(side_effect=PermissionError("Access is denied")), Mock()
        wall = Firewall(log, read, OURS)
        wall.look()
        wall.look()
        self.assertEqual((wall.state(8765), wall.lets_in(8765)), ("unknown", True))
        log.assert_called_once_with("firewall-unknown", level="warn", reason="Access is denied")
        read.side_effect = None
        read.return_value = []
        wall.look()
        read.side_effect = PermissionError
        wall.look()
        self.assertEqual(wall.state(8765), "closed")

    def test_windows_is_asked_without_a_process(self):
        tree = {connectivity.POLICY: {},
                "DomainProfile": {"EnableFirewall": 0}, "StandardProfile": {"EnableFirewall": 1}, "PublicProfile": {"EnableFirewall": 0},
                "FirewallRules": {"{1}": rule(LPort="8765"), "RemoteDesktop": rule(LPort="3389")}}

        class Registry:
            HKEY_LOCAL_MACHINE = "machine"

            @staticmethod
            @contextlib.contextmanager
            def OpenKey(above, name):
                if name not in tree:
                    raise FileNotFoundError(name)
                yield tree[name]

            @staticmethod
            def QueryValueEx(key, name):
                return key[name], 4

            @staticmethod
            def EnumValue(key, n):
                if n >= len(key):
                    raise OSError(259, "No more data is available")
                return (*list(key.items())[n], 1)

        with patch.dict("sys.modules", winreg=Registry):
            self.assertEqual(connectivity._rules_of_windows(), list(tree["FirewallRules"].values()))
            del tree["DomainProfile"]  # A PC that never was in a company.
            tree["StandardProfile"]["EnableFirewall"] = 0
            self.assertIsNone(connectivity._rules_of_windows())
            del tree["FirewallRules"], tree["StandardProfile"], tree["PublicProfile"]
            with self.assertRaises(OSError):
                connectivity._rules_of_windows()

    def test_the_way_to_the_phones_has_an_answer_of_its_own(self):
        rules = []
        net = monitor(wifi("192.168.1.20"))
        net.firewall = Firewall(read=lambda: rules, program=OURS)
        self.assertEqual((net.link(8765, bound=False), net.link(8765)), ("no_network", "no_network"))
        net.ways()
        self.assertEqual((net.link(8765, bound=False), net.link(8765)), ("blocked", "blocked"))  # The user can change that.
        net.used("192.168.1.20", "192.168.1.31")  # Somebody came in, whatever the rules say.
        self.assertEqual(net.link(8765), "ready")
        self.assertEqual(monitor().link(8765), "no_network")
        self.assertFalse(net.lets_in(8765))
        rules.append(rule(LPort="8765"))
        self.assertTrue(net.lets_in(8765))


MEDIA = r"C:\Users\Someone\AppData\Local\StageRig\tools\mediamtx.exe"
DOORS = (8765, 6, ""), (8767, 6, ""), (8767, 17, MEDIA)  # The Stage, the camera's page, and its video.
SAID_NO = 1223


class Wall:
    """Windows with its rules and the netsh that changes them. says: 0 for a click on Yes, else the number of the error."""
    WORDS = {"name", "dir", "program", "protocol", "localport", "remoteip", "profile", "action"}  # Of those that netsh knows.

    def __init__(self, *rules, says=0):
        self.rules, self.says, self.asked, self.answered = list(rules), says, [], threading.Event()
        self.answered.set()

    def read(self):
        return None if self.rules == [None] else list(self.rules)

    def run(self, commands):
        self.asked.append(commands)
        assert self.answered.wait(5), "Somebody waits for the answer who may not."
        for command in () if self.says else commands:
            verb, words = re.fullmatch(r"advfirewall firewall (add|delete) rule (.+)", command).groups()
            said = {name: value.strip('"') for name, value in re.findall(r'(\w+)=("[^"]*"|[^ "]+)', words)}
            assert re.sub(r'\w+=("[^"]*"|[^ "]+)', "", words).strip() == "" and set(said) <= self.WORDS, command
            getattr(self, verb)(**said)
        return self.says

    def add(self, name, dir, action, protocol, localport, remoteip, profile, program=""):
        assert (dir, action, remoteip, profile) == ("in", "allow", "localsubnet", "any"), "Every network of this place, and nobody beyond."
        self.rules.append(rule(LPort=localport, Protocol={"TCP": "6", "UDP": "17"}[protocol], RA4="LocalSubnet", RA6="LocalSubnet",
                               Name=name, **({"App": program} if program else {})))

    def delete(self, name, dir="in", program="", protocol=""):
        def meant(text):
            said = dict(part.partition("=")[::2] for part in text.split("|")[1:-1])
            return (name in ("all", said.get("Name")) and (not program or program == said.get("App"))
                    and (not protocol or {"TCP": "6", "UDP": "17"}[protocol] == said.get("Protocol")))

        self.rules = [text for text in self.rules if not meant(text)]


class QuestionTests(unittest.TestCase):
    """Windows' question whether phones may come in. The user sees it once, and never again without wanting it."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.note, self.log = Path(folder.name, "firewall-asked"), Mock()

    def firewall(self, wall):
        return Firewall(self.log, wall.read, OURS, wall.run, self.note)

    def test_one_question_opens_every_way_that_a_phone_takes(self):
        wall = Wall()
        firewall = self.firewall(wall)
        self.assertTrue(firewall.ask(DOORS, by_hand=False))
        self.assertEqual([firewall.state(*door) for door in DOORS], ["open"] * 3)
        self.assertTrue(firewall.ask(DOORS, by_hand=True))
        self.assertEqual(len(wall.asked), 1)
        self.log.assert_called_once_with("firewall-asked", reason="yes", doors=[8765, 8767, 8767])

    def test_nobody_is_asked_when_phones_get_in_or_nobody_knows(self):
        ours = [rule(LPort=str(port), Protocol=str(protocol)) for port, protocol, _ in DOORS]
        for wall in (Wall(*ours), Wall(None), Mock(read=Mock(side_effect=PermissionError("Access is denied")), asked=[])):
            self.assertTrue(self.firewall(wall).ask(DOORS, by_hand=True))
            self.assertEqual(wall.asked, [])

    def test_a_no_is_remembered_and_only_a_click_asks_again(self):
        wall = Wall(says=SAID_NO)
        self.assertEqual(self.firewall(wall).refused(), "")
        self.assertFalse(self.firewall(wall).ask(DOORS, by_hand=False))
        self.log.assert_called_once_with("firewall-asked", reason="no", doors=[8765, 8767, 8767])
        later = self.firewall(wall)  # Third Hand was closed and opened again.
        self.assertEqual(later.refused(), "no")
        self.assertFalse(later.ask(DOORS, by_hand=False))
        self.assertEqual(len(wall.asked), 1)
        self.assertFalse(later.ask(DOORS, by_hand=True))
        self.assertEqual((len(wall.asked), later.refused()), (2, "no"))
        wall.says = 0
        self.assertTrue(later.ask(DOORS, by_hand=True))
        self.assertEqual((len(wall.asked), later.refused()), (3, ""))

    def test_two_clicks_at_once_are_one_question(self):
        wall, answers = Wall(), []
        wall.answered.clear()
        firewall = self.firewall(wall)
        clicks = [threading.Thread(target=lambda: answers.append(firewall.ask(DOORS, by_hand=True))) for _ in range(2)]
        for click in clicks:
            click.start()
        until(lambda: wall.asked)
        time.sleep(.05)
        wall.answered.set()
        for click in clicks:
            click.join(5)
        self.assertEqual((len(wall.asked), answers), (1, [True, True]))

    def test_an_earlier_no_to_windows_itself_goes_and_strangers_keep_their_rules(self):
        """Windows writes two such rules when somebody closes its own question, and they win over every rule that lets something in."""
        dialog = [rule("Block", App=OURS, Protocol=protocol, Name="ThirdHand.exe") for protocol in ("6", "17")]
        others = [rule("Block", App=r"C:\Games\game.exe", Protocol="6"), rule(LPort="3389", Protocol="6", Name="Remote Desktop")]
        wall = Wall(*dialog, *others, rule(LPort="8765", Name="StageRig-HTTP-8765", RA4="10.0.0.1"))
        firewall = self.firewall(wall)
        self.assertTrue(firewall.ask(DOORS, by_hand=True))
        self.assertEqual(wall.rules[:3], [dialog[1], *others])  # Nothing of Third Hand itself comes in over UDP.
        self.assertEqual(sum("8765" in text for text in wall.rules), 1)

    def test_a_rule_for_some_networks_only_is_widened(self):
        wall = Wall(rule(LPort="8765", Name="StageRig-HTTP-8765", Profile="Private"))
        self.assertTrue(self.firewall(wall).ask(DOORS[:1], by_hand=True))
        self.assertEqual((len(wall.rules), "Profile=" in wall.rules[0]), (1, False))

    def test_only_what_is_closed_is_changed(self):
        ours = rule(LPort="8765", Protocol="6", Name="StageRig-HTTP-8765")
        wall = Wall(ours)
        self.assertTrue(self.firewall(wall).ask(DOORS, by_hand=True))
        self.assertEqual((wall.rules[0], len(wall.rules)), (ours, 3))
        self.assertNotIn("8765", str(wall.asked))

    def test_the_rule_for_the_video_names_its_program_unless_the_path_would_change_the_command(self):
        for path, named in ((r"C:\Tools & more\media (1).exe", True), (r"C:\100%\mediamtx.exe", False), ('C:\\a" & calc & "\\m.exe', False),
                            (r"C:\Wow!\mediamtx.exe", False), ("", False)):
            with self.subTest(path):
                wall = Wall()
                firewall = self.firewall(wall)
                self.assertTrue(firewall.ask([(8767, 17, path)], by_hand=True))
                self.assertEqual("App=" in wall.rules[0], named)
                self.assertEqual(firewall.state(8767, 17, path), "open")

    def test_a_yes_that_changes_nothing_is_no_success(self):
        """A rule for this port that somebody else made, or one of a company, stays and wins."""
        wall = Wall(rule("Block", LPort="8765"))
        firewall = self.firewall(wall)
        self.assertFalse(firewall.ask(DOORS[:1], by_hand=False))
        self.assertEqual(firewall.refused(), "still closed")

    def test_an_error_of_windows_is_no_success_either(self):
        firewall = self.firewall(Wall(says=5))
        self.assertFalse(firewall.ask(DOORS, by_hand=False))
        self.assertEqual(firewall.refused(), "error 5")

    def test_the_rules_may_come_a_moment_after_the_answer(self):
        wall = Wall()
        wall.run = lambda commands: threading.Timer(.15, Wall.run, (wall, commands)).start() or 0
        self.assertTrue(self.firewall(wall).ask(DOORS, by_hand=True))

    def test_windows_itself_does_it_without_a_window_and_third_hand_waits_for_the_end(self):
        seen, errors = [], [1, 0]

        def folder(room, size):
            room.value = r"D:\Windows\system32"

        def execute(asked):
            asked = asked._obj
            seen.append((asked.verb, asked.file, asked.arguments, asked.show, asked.mask))
            asked.process = 77
            return errors.pop(0)

        kernel, shell, ole = Mock(GetSystemDirectoryW=folder), Mock(ShellExecuteExW=execute), Mock()
        ole.CoInitializeEx.return_value = 0
        parts = {"kernel32": kernel, "shell32": shell, "ole32": ole, "user32": Mock(GetForegroundWindow=Mock(return_value=5))}
        with patch.object(ctypes, "WinDLL", lambda name, **_: parts[name], create=True), \
                patch.object(ctypes, "get_last_error", lambda: SAID_NO, create=True):
            self.assertEqual(connectivity._netsh_as_admin(["first", "second"]), 0)
            kernel.WaitForSingleObject.assert_called_once_with(77, 30000)
            kernel.CloseHandle.assert_called_once_with(77)
            self.assertEqual(connectivity._netsh_as_admin(["first"]), SAID_NO)
        netsh = r'"D:\Windows\system32\netsh.exe"'
        self.assertEqual(seen[0], ("runas", r"D:\Windows\system32\cmd.exe", f'/d /s /c "{netsh} first & {netsh} second"', 0, 0x140))
        self.assertEqual((ole.CoUninitialize.call_count, kernel.WaitForSingleObject.call_count), (2, 1))

    def test_a_folder_that_takes_no_note_spoils_nothing(self):
        firewall = Firewall(self.log, Wall().read, OURS, Wall(says=SAID_NO).run, self.note / "missing" / "note")
        self.assertFalse(firewall.ask(DOORS, by_hand=False))


class WatchTests(unittest.TestCase):
    def test_a_new_address_is_noticed_without_a_request(self):
        found, changed = [wifi("192.168.1.20")], Mock()
        net = monitor(look=lambda: list(found), changed=changed)
        net.QUIET = 30
        net.start(internet=False)
        self.addCleanup(net.close)
        self.assertTrue(until(lambda: net._ways))
        found.append(hotspot())
        net._moved.set()  # What _listen does when Windows says so.
        self.assertTrue(until(lambda: changed.called))
        self.assertEqual([row["ip"] for row in net.endpoints(1)], ["192.168.1.20", "192.168.137.1"])
        net._log.assert_called_with("network-changed", reason="the PC got or lost an address", ways=["wifi", "hotspot"])

    def test_a_rule_that_somebody_made_in_windows_is_noticed(self):
        rules, changed = [], Mock()
        net = monitor(wifi("192.168.1.20"), changed=changed)
        net.firewall, net.QUIET = Firewall(read=lambda: list(rules), program=OURS), .01
        net.start(internet=False)
        self.addCleanup(net.close)
        until(lambda: net._ways)
        time.sleep(.05)
        changed.assert_not_called()
        rules.append(rule(LPort="8765"))
        until(lambda: changed.called)
        net._log.assert_called_once_with("network-changed", reason="Windows has other rules", ways=["wifi"])

    def test_the_router_of_a_new_network_is_seen_a_moment_later(self):
        changed, looks = threading.Event(), []

        def look():
            looks.extend([1] if changed.is_set() else [])
            return [wifi("192.168.1.20", gateway=len(looks) > 1), cable("10.0.0.5", gateway=False)]  # The first look is too early.
        net = monitor(look=look)
        net.QUIET, net.SETTLE = 30, (.01, .01)
        net.start(internet=False)
        self.addCleanup(net.close)
        self.assertTrue(until(lambda: net._ways))
        changed.set()
        net._moved.set()
        self.assertTrue(until(lambda: net.endpoints(1)[0]["kind"] == "wifi"))

    def test_a_failure_leaves_the_last_list_and_the_thread(self):
        answers = [[wifi("192.168.1.20")], OSError("no"), OSError("no"), [wifi("192.168.1.21")]]
        net = monitor(look=Mock(side_effect=answers), changed=Mock(side_effect=ValueError("the certificate")))
        self.assertFalse(net._look() or net._look())
        self.assertEqual([a.ip for _, a in net.known()], ["192.168.1.20"])
        net._look()
        net._log.assert_called_once_with("network-list-failed", level="warn", reason="no")
        self.assertTrue(net._look())
        later = monitor(look=Mock(side_effect=[[], [wifi("192.168.1.20")]] + [[]] * 1000), changed=Mock(side_effect=ValueError("disk")))
        later.QUIET = .01
        later.start(internet=False)
        self.addCleanup(later.close)
        self.assertTrue(until(lambda: later._adapters.call_count > 4))
        self.assertIn("ValueError: disk", [call.kwargs.get("reason") for call in later._log.call_args_list])

    def test_an_answer_that_comes_at_once_keeps_no_processor_busy(self):
        for code in (0, 5):
            with self.subTest(code):
                notify = Mock(return_value=code)
                net = monitor()
                with patch.object(connectivity, "_windows", lambda: Mock(NotifyAddrChange=notify)):
                    thread, begun = threading.Thread(target=net._listen, daemon=True), time.monotonic()
                    thread.start()
                    time.sleep(.3)
                    net.close()
                    thread.join(2)
                self.assertFalse(thread.is_alive())
                self.assertLessEqual(notify.call_count, (time.monotonic() - begun) / .25 + 1)
                notify.assert_called_with(None, None)


class Answers(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.asked.append(self.path)
        status, where = self.server.says
        self.send_response(status)
        if where:
            self.send_header("Location", where)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *_):
        pass


class InternetTests(unittest.TestCase):
    def setUp(self):
        straight = patch.dict(os.environ, {"no_proxy": "*"})
        straight.start()
        self.addCleanup(straight.stop)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def web(self, says=(204, ""), secure=None):
        """A server on this computer, and where it is."""
        class Quiet(HTTPServer):
            def handle_error(self, *_):
                pass

        web = Quiet(("127.0.0.1", 0), Answers)
        web.says, web.asked = says, []
        if secure:
            web.socket = secure.wrap_socket(web.socket, server_side=True)
        threading.Thread(target=web.serve_forever, args=(.02,), daemon=True).start()
        self.addCleanup(web.server_close)
        self.addCleanup(web.shutdown)
        self.last = web
        return "127.0.0.1:%d/generate_204" % web.server_port

    @staticmethod
    def closed():
        with socket.create_server(("127.0.0.1", 0)) as free:
            return "127.0.0.1:%d/generate_204" % free.getsockname()[1]

    @unittest.skipUnless(x509, "needs cryptography")
    def test_any_answer_with_a_good_certificate_is_the_internet(self):
        here, there = certificate(self.folder)
        for says in ((204, ""), (429, ""), (302, "https://127.0.0.1:9/")):
            with self.subTest(says):
                self.assertEqual(ask_youtube(self.web(says, here), self.closed(), 2, there), "ok")

    @unittest.skipUnless(x509, "needs cryptography")
    def test_a_wrong_certificate_is_not_called_offline(self):
        works = self.web()
        for days, why in (((-1, 1), "certificate"), ((-9, -2), "clock"), ((2, 9), "clock")):
            here, there = certificate(self.folder, *days)
            if why == "certificate":
                there = ssl.create_default_context()  # Nobody told this one to trust the virus scanner.
            with self.subTest(why, days=days):
                self.assertEqual(ask_youtube(self.web(secure=here), works, 2, there), why)

    def test_a_login_page_is_recognised(self):
        for says in ((200, ""), (302, "http://127.0.0.1:9/login"), (511, "")):
            with self.subTest(says):
                page = self.web(says)
                self.assertEqual(ask_youtube(self.closed(), page, 2), "login")
                self.assertEqual(self.last.asked, ["/generate_204"])  # It didn't follow.

    def test_a_network_that_keeps_youtube_out_is_not_called_offline(self):
        """With the real limit, because Windows takes two seconds before it believes that nobody listens."""
        self.assertEqual(ask_youtube(self.closed(), self.web()), "blocked")
        self.assertEqual(ask_youtube(self.closed(), self.web((503, ""))), "blocked")  # A dead proxy is no login page.

    def test_silence_is_slow(self):
        with socket.create_server(("127.0.0.1", 0)) as mute:
            begun = time.monotonic()
            self.assertEqual(ask_youtube("127.0.0.1:%d/" % mute.getsockname()[1], self.closed(), .2), "slow")
            self.assertLess(time.monotonic() - begun, 2)

    def test_no_name_and_no_way_out_are_offline(self):
        for error in (socket.gaierror(11001, "getaddrinfo failed"), OSError(errno.ENETUNREACH, "unreachable"),
                      OSError(errno.EHOSTUNREACH, "no route")):
            with self.subTest(error), patch.object(socket, "create_connection", side_effect=error) as connect:
                self.assertEqual(ask_youtube(), "offline")
                self.assertEqual(connect.call_count, 1)

    def test_every_reason_has_a_sentence(self):
        for reason, text in connectivity.WHY.items():
            self.assertRegex(text, r"^[A-Z].*\.$", reason)
            self.assertNotRegex(text, r"(?i)error|port|firewall|powershell|dns|http")

    def start(self, **more):
        net = monitor(**more)
        net.WAIT = .01
        net.start()
        self.addCleanup(net.close)
        return net

    def test_nobody_is_asked_while_online_search_is_off(self):
        allowed, ask = [None], Mock(return_value="ok")
        net = self.start(online=lambda: allowed[0], ask=ask)
        time.sleep(.05)
        self.assertEqual((net.status, ask.called), ("unknown", False))
        allowed[0] = False
        self.assertTrue(until(lambda: net.status == "off"))
        ask.assert_not_called()
        allowed[0] = True
        self.assertTrue(until(lambda: net.status == "ok"))
        self.assertEqual(ask.call_count, 1)

    def test_a_failure_of_our_own_never_ends_the_questions(self):
        """The last answer would stand for good, and the phones would read about an internet that is long back."""
        net = monitor(ask=Mock(side_effect=["offline", RuntimeError("odd"), "ok"]))
        net.BAD = (.01,)
        net.start()
        self.addCleanup(net.close)
        self.assertTrue(until(lambda: net.status == "ok"))
        self.assertEqual([call.kwargs["reason"] for call in net._log.call_args_list], ["offline", "RuntimeError: odd", "unknown", "ok"])

    def test_the_demo_never_asks(self):
        ask = Mock(return_value="ok")
        net = monitor(ask=ask)
        net.start(internet=False)
        self.addCleanup(net.close)
        net.ask_again()
        time.sleep(.05)
        ask.assert_not_called()
        self.assertEqual(net.status, "off")

    def test_a_failed_download_asks_again_and_nobody_waits_for_it(self):
        go_on, answers = threading.Event(), iter(["ok", "offline", "ok"])
        self.addCleanup(go_on.set)
        ask = Mock(side_effect=lambda: next(answers))
        net = self.start(ask=ask)
        self.assertTrue(until(lambda: net.status == "ok"))
        net._closed = Mock(wait=Mock(), is_set=net._closed.is_set, set=net._closed.set)  # Without the pause for a new network.
        ask.side_effect = lambda: go_on.wait(5) and next(answers)
        begun = time.monotonic()
        net.ask_again()
        self.assertEqual(net.status, "ok")  # The last answer counts until there is a new one.
        self.assertLess(time.monotonic() - begun, 2)  # The answer would come after five.
        net.BAD = (.01,)
        go_on.set()
        self.assertTrue(until(lambda: ask.call_count == 3))  # It comes back by itself.
        self.assertTrue(until(lambda: net.status == "ok"))
        self.assertEqual([call.kwargs["reason"] for call in net._log.call_args_list], ["ok", "offline", "ok"])


class ServerTests(test_pages.PageCase):
    def test_the_pairing_window_and_the_code_use_the_same_list(self):
        with patch.object(server, "network", monitor(tunnel("100.101.1.1"), wifi("192.168.1.20"))):
            net = self.answer("GET", "/api/network", who="pc")[1]
        self.assertEqual([row["url"] for row in net["endpoints"]],
                         [f"http://{ip}:{server.HTTP_PORT}" for ip in ("192.168.1.20", "100.101.1.1")])

    def test_a_phone_that_comes_in_proves_its_way(self):
        net = monitor()
        with patch.object(server, "network", net), patch.object(net, "used") as used:
            self.answer("GET", "/api/network", who="pc")
        used.assert_called_with("127.0.0.1", "127.0.0.1")

    def test_a_new_address_goes_into_the_certificate_at_once(self):
        with patch.object(server, "camera_window") as window:
            server.network_changed()
            window.assert_not_called()  # No camera, no certificate.
            with patch.object(server, "camera_srv", Mock()):
                server.network_changed()
            window.assert_called_once_with()

    @contextlib.contextmanager
    def pc(self, wall):
        """A PC with this firewall, where Third Hand is no demo."""
        net = monitor(wifi("192.168.1.20"))
        net.firewall = Firewall(Mock(), wall.read, OURS, wall.run, Path(self.folder, "firewall-asked"))
        net.ways()
        with patch.object(server, "network", net), patch.object(server, "DEMO", False), patch.object(server, "http_srv", self.http):
            yield net

    def test_the_window_lets_windows_ask_and_says_what_came_of_it(self):
        def window():
            return self.answer("GET", "/api/network", who="pc")[1]["ask"], net.link(server.HTTP_PORT)

        wall = Wall(says=SAID_NO)
        with self.pc(wall) as net:
            self.assertEqual(window(), (True, "blocked"))
            for _ in range(2):  # Another window, or the same one loaded again.
                self.assertEqual(self.answer("POST", "/api/local/firewall", {"once": True}, who="pc"), (200, {"ok": True, "firewall_ok": False}))
            self.assertEqual((len(wall.asked), window()), (1, (False, "blocked")))
            wall.says = 0
            self.assertEqual(self.answer("POST", "/api/local/firewall", {}, who="pc"), (200, {"ok": True, "firewall_ok": True}))
            self.assertEqual((len(wall.asked), window()), (2, (False, "ready")))

    def test_windows_does_not_darken_the_screen_by_itself_while_live_plays(self):
        with self.pc(Wall()):
            for plays in (True, False):
                self.rig.is_playing = plays
                net = self.answer("GET", "/api/network", who="pc")[1]
                self.assertEqual((net["ask"], net["link"]), (not plays, "blocked"))

    def test_the_window_lets_windows_ask_for_the_camera_too(self):
        """Who comes from an older Third Hand has the rule for the phones, but none for the camera's video."""
        wall = Wall(rule(LPort="8765"))
        with self.pc(wall):
            for on in (False, True):
                with patch.object(server, "camera_window", return_value={"on": on, "firewall_ok": False}):
                    self.assertIs(self.answer("GET", "/api/network", who="pc")[1]["ask"], on)

    def test_a_pc_that_does_not_allow_it_is_a_refusal_with_a_way_out(self):
        for wall, reason in ((Wall(says=1260), "error 1260"), (Wall(rule("Block", LPort="8765")), "still closed")):
            with self.subTest(reason), self.pc(wall):
                status, said = self.answer("POST", "/api/local/firewall", {}, who="pc")
                self.assertEqual((status, said["error"]["code"], said["error"]["details"]), (409, "refused", {"reason": reason}))
                self.assertIn("Ask the person who looks after it.", said["error"]["message"])

    def test_one_question_is_for_the_stage_the_camera_and_its_video(self):
        wall = Wall()
        with self.pc(wall) as net:
            self.assertTrue(server.ensure_firewall(MEDIA))
            self.assertEqual([net.firewall.state(*door) for door in DOORS], ["open"] * 3)
        with self.pc(wall := Wall()), patch.object(server, "DEMO", True):
            self.assertTrue(server.ensure_firewall())
        self.assertEqual(wall.asked, [])

    def test_windows_never_asks_by_itself_in_the_middle_of_a_song(self):
        """Its question darkens the screen of the PC and takes the keyboard away from Live."""
        for busy in ({"is_playing": True}, {"is_recording": lambda: True}):
            with self.subTest(list(busy)), self.pc(wall := Wall()):
                with patch.multiple(server.rig, **busy):
                    self.assertFalse(server.ensure_firewall(MEDIA))
                    self.assertEqual(wall.asked, [])
                    self.assertTrue(server.ensure_firewall(MEDIA, by_hand=True))  # He sits there and wants it.
                self.assertEqual(len(wall.asked), 1)

    def test_the_camera_waits_for_the_answer_in_the_window_and_comes_on_after_a_no_too(self):
        for says in (0, SAID_NO):
            wall, on = Wall(says=says), Mock(return_value={"ok": True})
            with self.subTest(says), self.pc(wall), patch.object(server, "camera_on", lambda: on(len(wall.asked))):
                self.assertEqual(self.answer("POST", "/api/local/camera-on", {}, who="pc"), (200, {"ok": True}))
                on.assert_called_once_with(1)

    def test_a_phone_that_turns_the_camera_on_does_not_wait_for_the_question(self):
        wall, on = Wall(), Mock(return_value={"ok": True})
        wall.answered.clear()
        self.addCleanup(wall.answered.set)
        with self.pc(wall) as net, patch.object(server, "camera_on", on):
            self.assertEqual(self.answer("POST", "/api/camera", {"do": "on"}), (200, {"ok": True}))
            until(lambda: wall.asked)
            wall.answered.set()
            until(lambda: net.firewall.state(8767) == "open")

    def test_songs_are_asked_whether_the_internet_may_be_used(self):
        library = Mock(opened=False)
        library.setting.return_value = True
        self.songs.library = library
        self.assertIsNone(server.may_go_online())  # Before the player's choice is read, nobody goes online.
        library.setting.assert_not_called()
        library.opened = True
        self.assertIs(server.may_go_online(), True)
        library.setting.assert_called_with("online")
        with contextlib.suppress(AttributeError), patch.object(server, "rig", None):
            self.assertIsNone(server.may_go_online())


class StartTests(test_pages.PageCase):
    """The first seconds. The window comes before every question, and phones get in as soon as Windows lets them."""

    @contextlib.contextmanager
    def started(self, wall, demo=False):
        """127.0.0.1 is this PC, and 127.0.0.2 stands for the addresses that other devices use."""
        with socket.socket() as probe:
            try:
                probe.bind(("127.0.0.2", 0))
            except OSError:
                self.skipTest("macOS has only 127.0.0.1")
        net = monitor(wifi("192.168.1.20"), changed=server.network_changed)
        net.firewall = Firewall(Mock(), wall.read, OURS, wall.run, Path(self.folder, "firewall-asked"))
        doors, door = [], server.PhoneDoor

        def opened(*args):
            doors.append(door(*args))
            return doors[-1]

        with patch.object(server, "network", net), patch.object(net, "start"), patch.object(server, "DEMO", demo), \
                patch.object(server, "PhoneDoor", opened), \
                patch.object(server, "HOST", "127.0.0.2"), patch.object(server, "HTTP_PORT", 0), patch.object(server, "http_srv", None), \
                patch.object(server, "RigController", return_value=self.rig), patch.object(server, "jobs"), \
                patch.object(server, "hardware"), patch.object(server.Camera, "was_on", return_value=False), \
                patch.object(threading, "excepthook"), patch.object(server, "RUNTIME_DIR", self.folder):
            run = threading.Thread(target=server.run_server, args=(0,), daemon=True)
            run.start()
            until(lambda: server.http_srv)
            net.ways()
            try:
                yield net
            finally:
                for one in (server.http_srv, *doors):
                    one.shutdown()
                    one.server_close()
                run.join(5)
                self.assertFalse(run.is_alive())

    @staticmethod
    def hears(address):
        """Whether Third Hand answers there. The code proves that it is the same server: only its own opens the Stage."""
        web = http.client.HTTPConnection(address, server.http_srv.server_port, timeout=5)
        try:
            web.request("GET", "/api/state", headers={"Host": "stage.test", "Cookie": "stagerig=" + server.http_srv.pairing["control"]})
            return web.getresponse().status == 200
        except ConnectionRefusedError:
            return False
        finally:
            web.close()

    def test_phones_get_in_right_after_the_yes_and_windows_asks_nothing_by_itself(self):
        """Windows asks by itself as soon as somebody listens for other devices without a rule. So nobody does before the answer."""
        wall = Wall(says=SAID_NO)
        with self.started(wall):
            self.assertEqual((self.hears("127.0.0.1"), self.hears("127.0.0.2"), server.phone_way()), (True, False, "blocked"))
            server.ensure_firewall()
            self.assertEqual((len(wall.asked), self.hears("127.0.0.2"), server.phone_way()), (1, False, "blocked"))
            wall.says = 0
            server.ensure_firewall(by_hand=True)
            self.assertEqual((self.hears("127.0.0.1"), self.hears("127.0.0.2"), server.phone_way()), (True, True, "ready"))
            server.network_changed()  # Opens nothing twice.
            server.obs.record_error.assert_not_called()

    def test_a_rule_that_somebody_made_in_windows_lets_phones_in_too(self):
        wall = Wall()
        with self.started(wall) as net:
            wall.rules.append(rule(LPort=str(server.HTTP_PORT)))
            net.firewall.look()
            server.network_changed()
            self.assertTrue(self.hears("127.0.0.2"))

    def test_with_a_rule_or_without_any_knowledge_phones_get_in_at_once(self):
        for wall, demo in ((Wall(rule(LPort="0")), False), (Wall(rule("Block", App=OURS)), False), (Wall(None), False), (Wall(), True)):
            with self.subTest(rules=wall.rules, demo=demo), self.started(wall, demo):
                self.assertTrue(self.hears("127.0.0.2"))
                self.assertFalse(self.hears("127.0.0.1"))  # One listener for all, which is what 0.0.0.0 is outside of this test.

    def test_a_port_that_cannot_be_opened_for_phones_is_said_and_tried_again(self):
        with self.started(Wall()):
            with patch.object(server, "PhoneDoor", side_effect=OSError(10048, "in use")):
                self.assertTrue(server.ensure_firewall(by_hand=True))
                self.assertEqual(server.phone_way(), "down")
            server.obs.record_error.assert_called_once()
            server.network_changed()
            self.assertEqual((self.hears("127.0.0.2"), server.phone_way()), (True, "ready"))

    def test_nobody_looks_up_the_name_of_the_pc_and_nobody_else_gets_the_port(self):
        with patch("socket.getfqdn", side_effect=AssertionError("Without a network this takes seconds.")), \
                server.PlainServer(("127.0.0.1", 0), None) as first:
            self.assertEqual((first.server_name, first.server_port), ("127.0.0.1", first.socket.getsockname()[1]))
            with self.assertRaises(OSError):  # On Windows SO_REUSEADDR would let a second one take over.
                server.PlainServer(("127.0.0.1", first.server_port), None)


if __name__ == "__main__":
    unittest.main()
