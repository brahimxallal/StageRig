"""How this PC is connected: two questions that have nothing to do with each other.

The way to the phones: which addresses does this PC have now? A stage without internet is a good stage.
The way to new songs: does YouTube answer, and if it doesn't, why?

Threads of their own look for both answers, and a request only reads what they know. Windows itself says which adapters
there are. PowerShell, asked the same, needs up to seconds and may be blocked."""

import contextlib
import ctypes
import errno
import functools
import http.client
import ipaddress
import ntpath
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request
from ctypes import POINTER, Structure, byref, c_char_p, c_int32, c_ubyte, c_uint16, c_uint32, c_uint64, c_void_p, c_wchar_p, cast
from typing import NamedTuple

WINDOWS = sys.platform == "win32"


class Adapter(NamedTuple):
    """One address of this PC, and what the system knows about the adapter that has it."""
    ip: str
    prefix: int = 24
    name: str = ""  # What the player sees in Windows, in any language. Nothing is decided by it.
    model: str = ""  # What the driver calls it, the same in every language.
    type: int = 6  # IfType: 6 is Ethernet, 71 is Wi-Fi.
    medium: int = 0  # PhysicalMediumType: 10 is Bluetooth.
    hardware: bool = True
    gateway: bool = False
    metric: int = 0


# The best way first. From SLOW on a way is too slow for video, or many phones can't take it.
LABELS = {"ethernet": "Cable", "wifi": "Wi-Fi", "hotspot": "Wi-Fi of this PC", "usb": "Phone by USB",
          "bluetooth": "Bluetooth", "virtual": "Virtual network", "mobile": "Mobile network"}
RANK = {"ethernet": 0, "wifi": 0, "hotspot": 1, "usb": 2, "bluetooth": 3, "virtual": 5, "mobile": 6, "vpn": 6}
SLOW = 3
LONELY = 4  # From here on a phone is seldom there. This is a cable without a router: a mixer or an audio interface hangs on it.


def kind_of(a):
    """What sort of way this is. It names the way and says which one is offered first. Only a network inside this PC gets
    no kind, because no phone can be in it."""
    words = a.model.lower()
    if a.medium == 10 or words.startswith("bluetooth"):
        return "bluetooth"
    if a.type in (243, 244):  # A SIM card in the PC.
        return "mobile"
    if a.type in (23, 53, 131) or "vpn" in words or words.startswith(("tap-", "zerotier", "logmein hamachi")):
        return "vpn"  # A dial-up or built-in VPN, the driver of WireGuard and Tailscale, a tunnel.
    if "wi-fi direct" in words or "hosted network" in words or a.ip == "192.168.137.1":  # Windows shares under this address.
        return "hotspot"
    if a.type == 71:
        return "wifi"
    if any(word in words for word in ("remote ndis", "rndis", "usbncm", "apple mobile device")):
        return "usb"
    if a.hardware or a.gateway:  # A switch for virtual machines that carries the real network knows the router.
        return "ethernet"
    first = ipaddress.ip_interface(f"{a.ip}/{a.prefix}").network.network_address + 1
    return "" if str(first) == a.ip else "virtual"  # Between a PC and its own virtual machines the PC has the first address.


def label(kind, a):
    if kind == "vpn":
        return f"VPN {a.name}".strip()
    return "Network" if kind == "ethernet" and not a.hardware else LABELS[kind]


def for_video(rows):
    """The ways that can carry a video. If there are only slow ones, those: slow is better than a closed door."""
    return [row for row in rows if RANK.get(row["kind"], 0) < SLOW] or rows


# What Windows writes, only as far as it is read here. The lists are followed by their pointers, so a longer end doesn't matter.
class _Address(Structure):
    _fields_ = [("at", c_void_p), ("size", c_int32)]


class _Unicast(Structure):
    pass


_Unicast._fields_ = [("length", c_uint32), ("flags", c_uint32), ("next", POINTER(_Unicast)), ("address", _Address),
                     ("origins", c_int32 * 2), ("state", c_int32), ("lifetimes", c_uint32 * 3), ("prefix", c_ubyte)]


class _Gateway(Structure):
    pass


_Gateway._fields_ = [("length", c_uint32), ("reserved", c_uint32), ("next", POINTER(_Gateway)), ("address", _Address)]


class _Adapter(Structure):  # IP_ADAPTER_ADDRESSES_LH
    pass


_Adapter._fields_ = [
    ("length", c_uint32), ("index", c_uint32), ("next", POINTER(_Adapter)), ("id", c_char_p), ("unicast", POINTER(_Unicast)),
    ("lists", c_void_p * 3), ("suffix", c_wchar_p), ("model", c_wchar_p), ("name", c_wchar_p), ("mac", c_ubyte * 8),
    ("mac_length", c_uint32), ("flags", c_uint32), ("mtu", c_uint32), ("type", c_uint32), ("status", c_int32), ("index6", c_uint32),
    ("zones", c_uint32 * 16), ("prefixes", c_void_p), ("speeds", c_uint64 * 2), ("wins", c_void_p), ("gateway", POINTER(_Gateway)),
    ("metric", c_uint32), ("metric6", c_uint32), ("luid", c_uint64)]


class _Interface(Structure):  # MIB_IF_ROW2
    _fields_ = [
        ("luid", c_uint64), ("index", c_uint32), ("guid", c_ubyte * 16), ("names", c_uint16 * 514), ("mac_length", c_uint32),
        ("macs", c_ubyte * 64), ("mtu", c_uint32), ("type", c_uint32), ("tunnel", c_int32), ("media", c_int32), ("medium", c_int32),
        ("access", c_int32), ("direction", c_int32), ("bits", c_ubyte), ("status", c_int32), ("admin", c_int32),
        ("connected", c_int32), ("network", c_ubyte * 16), ("connection", c_int32), ("counters", c_uint64 * 20)]


@functools.lru_cache(maxsize=1)
def _windows():
    return ctypes.WinDLL("iphlpapi")


def _ip(address, family=2):
    """The address behind a pointer, if it is one of IPv4."""
    if address.at and ctypes.string_at(address.at, 2)[:1] == bytes([family]):
        return socket.inet_ntoa(ctypes.string_at(address.at + 4, 4))
    return ""


def _each_adapter():
    """Everything that Windows lists as an adapter, also one without a connection."""
    api, size, code = _windows(), c_uint32(16384), 111
    for _ in range(4):
        room = ctypes.create_string_buffer(size.value)
        # IPv4 with the gateways, and without the lists for anycast, multicast and name servers.
        code = api.GetAdaptersAddresses(2, 0x80 | 0x8 | 0x4 | 0x2, None, room, byref(size))
        if code != 111:  # Too small. Windows says how much it needs, and that can change between two calls.
            break
    if code == 232:  # Not one address.
        return
    if code:
        raise OSError(code, "Windows does not tell its adapters")
    at = cast(room, POINTER(_Adapter))
    while at:
        yield at.contents
        at = at.contents.next


def has_wifi_card():
    """Whether this PC could open a Wi-Fi of its own. If Windows doesn't tell its adapters, nobody says no."""
    try:
        return WINDOWS and any(adapter.type == 71 for adapter in _each_adapter())
    except OSError:
        return True


def _from_windows():
    found = []
    for adapter in _each_adapter():
        more = _Interface()
        more.luid = adapter.luid
        known = _windows().GetIfEntry2(byref(more)) == 0
        gateway = bool(adapter.gateway) and _ip(adapter.gateway.contents.address) not in ("", "0.0.0.0")
        one = adapter.unicast if adapter.status == 1 else None  # 1: up.
        while one:
            ip = _ip(one.contents.address)
            if ip and one.contents.state == 4:  # Not one that is still tried, or that another device has too.
                found.append(Adapter(ip, one.contents.prefix, adapter.name or "", adapter.model or "", adapter.type,
                                     more.medium if known else 0, not known or bool(more.bits & 1), gateway, adapter.metric))
            one = one.contents.next
    return found


class _Interfaces(Structure):  # struct ifaddrs
    pass


_Interfaces._fields_ = [("next", POINTER(_Interfaces)), ("name", c_char_p), ("flags", c_uint32), ("address", c_void_p),
                        ("mask", c_void_p), ("other", c_void_p), ("data", c_void_p)]
# Other systems only have names, but the same ones on every PC.
NAMES = (("wl", dict(type=71)), ("bnep", dict(medium=10)), ("usb", dict(model="rndis")), ("ppp", dict(type=23)),
         ("tun", dict(type=53)), ("tap", dict(type=53)), ("utun", dict(type=53)), ("wg", dict(type=53)), ("tailscale", dict(type=53)),
         ("docker", dict(hardware=False)), ("br-", dict(hardware=False)), ("veth", dict(hardware=False)),
         ("virbr", dict(hardware=False)), ("vmnet", dict(hardware=False)), ("vboxnet", dict(hardware=False)))


def _from_unix():
    """Linux and macOS, where Third Hand runs for those who work on it."""
    system, first, found = ctypes.CDLL(None, use_errno=True), POINTER(_Interfaces)(), []
    if system.getifaddrs(byref(first)):
        raise OSError(ctypes.get_errno(), "getifaddrs")
    mac, at = sys.platform == "darwin", first
    try:
        while at:
            one, at = at.contents, at.contents.next
            # On macOS the length of the address comes first and its family second.
            if not one.address or not one.flags & 1 or ctypes.string_at(one.address, 2) != (b"\x10\x02" if mac else b"\x02\x00"):
                continue
            ip, name = socket.inet_ntoa(ctypes.string_at(one.address + 4, 4)), one.name.decode("utf-8", "replace")
            mask = int.from_bytes(ctypes.string_at(one.mask + 4, 4), "big") if one.mask else 0xffffff00
            facts = dict(type=71) if mac and name == "en0" else next((facts for start, facts in NAMES if name.startswith(start)), {})
            found.append(Adapter(ip, bin(mask).count("1"), name, **facts))
    finally:
        system.freeifaddrs(first)
    return found


def adapters():
    """Every IPv4 address that this PC has now and that somebody else can use."""
    found = _from_windows() if WINDOWS else _from_unix()
    # Windows gives itself an address with 169.254 when nobody in the network answers.
    return [a for a in found if not a.ip.startswith(("127.", "169.254."))]


POLICY = r"SYSTEM\CurrentControlSet\Services\SharedAccess\Parameters\FirewallPolicy"
# What a rule may say and still count for every phone in the network. Anything else makes it narrower.
WIDE = {"Action", "Active", "Dir", "Protocol", "Profile", "LPort", "LPort2_10", "App", "RA4", "RA6", "Name", "Desc", "EmbedCtxt",
        "Edge", "Defer", "SkipVer"}


def _rules_of_windows():
    """What Windows' firewall lets in and keeps out, one text for each rule. None if the firewall is off. Everybody may read that,
    and it takes no process."""
    import winreg

    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, POLICY) as policy:
        on = []
        for network in ("DomainProfile", "StandardProfile", "PublicProfile"):
            with contextlib.suppress(OSError), winreg.OpenKey(policy, network) as key:
                on.append(winreg.QueryValueEx(key, "EnableFirewall")[0])
        if on and not any(on):  # Another firewall has taken its place, or somebody wanted none.
            return None
        with winreg.OpenKey(policy, "FirewallRules") as key:
            rules = []
            with contextlib.suppress(OSError):  # There are no more, or one went away meanwhile.
                while True:
                    rules.append(str(winreg.EnumValue(key, len(rules))[1]))
            return rules


def _plain(path):
    """Whether cmd leaves the path alone between quotation marks."""
    return not set(path) & set('"%!')


class _Execute(Structure):  # SHELLEXECUTEINFOW
    _fields_ = [("length", c_uint32), ("mask", c_uint32), ("window", c_void_p), ("verb", c_wchar_p), ("file", c_wchar_p),
                ("arguments", c_wchar_p), ("folder", c_wchar_p), ("show", c_int32), ("instance", c_void_p), ("list", c_void_p),
                ("kind", c_wchar_p), ("key", c_void_p), ("hotkey", c_uint32), ("icon", c_void_p), ("process", c_void_p)]


def _netsh_as_admin(commands):
    """Windows asks the user on the screen whether this may happen, and then netsh does it all at once, without a window.
    0, or the number of Windows' error. The rules say what has come of it."""
    kernel, shell = ctypes.WinDLL("kernel32"), ctypes.WinDLL("shell32", use_last_error=True)
    ole, user = ctypes.WinDLL("ole32"), ctypes.WinDLL("user32")
    kernel.WaitForSingleObject.argtypes, kernel.CloseHandle.argtypes = (c_void_p, c_uint32), (c_void_p,)
    user.GetForegroundWindow.restype = c_void_p
    folder = ctypes.create_unicode_buffer(260)
    kernel.GetSystemDirectoryW(folder, len(folder))  # Not from a variable, which any program of the user could have changed.
    # /d: nothing that starts with every cmd. /s: only the first and the last quotation mark go.
    line = " & ".join(f'"{folder.value}\\netsh.exe" {command}' for command in commands)
    asked = _Execute(length=ctypes.sizeof(_Execute), mask=0x140, verb="runas", file=folder.value + "\\cmd.exe",  # Wait, and keep the process.
                     arguments=f'/d /s /c "{line}"', folder=folder.value, window=user.GetForegroundWindow())  # So that it opens in front.
    begun = ole.CoInitializeEx(None, 6)  # Microsoft wants that before ShellExecuteEx: one thread for itself, without OLE 1.
    try:
        if not shell.ShellExecuteExW(byref(asked)):
            return ctypes.get_last_error()
        if asked.process:
            kernel.WaitForSingleObject(asked.process, 30000)
            kernel.CloseHandle(asked.process)
        return 0
    finally:
        if begun >= 0:
            ole.CoUninitialize()


class Firewall:
    """Whether Windows lets phones in. look() reads its rules, and state() only knows what look() has read.
    note: the file that remembers a no."""

    def __init__(self, log=lambda event, **more: None, read=_rules_of_windows if WINDOWS else lambda: None, program=sys.executable,
                 change=_netsh_as_admin, note=None):
        self._log, self._read, self.program, self._change, self._note = log, read, program, change, note
        self._on, self._rules, self._broken = None, [], False  # None: not read yet
        self._asking = threading.Lock()

    def look(self):
        try:
            texts = self._read()
        except OSError as error:  # What was read last still counts.
            if not self._broken:
                self._log("firewall-unknown", level="warn", reason=str(error))
            self._broken = True
            return
        rules = []
        for text in texts or ():  # "v2.31|Action=Allow|Active=TRUE|Dir=In|Protocol=6|LPort=8765|", [MS-GPFAS] 2.2.2.19
            rule = {}
            for part in filter(None, text.split("|")[1:]):
                name, _, value = part.partition("=")
                rule.setdefault(name, []).append(value)
            if rule.get("Dir") == ["In"] and rule.get("Active") == ["TRUE"] and rule.get("Action") in (["Allow"], ["Block"]):
                rules.append(rule)
        self._rules, self._on, self._broken = rules, texts is not None, False

    def state(self, port, protocol=6, program=""):
        """"open", "partly" (in some networks only), "closed", or "unknown" while nobody could read the rules.
        6 is TCP and 17 is UDP. program: who listens there, if it isn't Third Hand itself."""
        if not self._on:
            return "unknown" if self._on is None else "open"
        ways = {"Allow": set(), "Block": set()}
        for rule in self._rules:
            if self._fits(rule, port, protocol, program or self.program):
                ways[rule["Action"][0]].update(rule.get("Profile", ("Private", "Public")))  # Without one it counts in all.
        # What keeps something out always wins. The third kind of network, a company's domain, says nothing about a home.
        ways = (ways["Allow"] - ways["Block"]) & {"Private", "Public"}
        return ("closed", "partly", "open")[len(ways)]

    def lets_in(self, port):
        """In every network, or nobody knows. Then nobody is worried, and nobody is asked."""
        return self.state(port) in ("open", "unknown")

    def silent(self, port, protocol=6, program=""):
        """Whether no rule says anything about this port or program. As soon as somebody listens there for other devices, Windows then asks
        the user by itself, and who has no admin rights is kept out from then on, whatever he clicks."""
        return self.state(port, protocol, program) == "closed" and not any(
            rule.keys() & {"App", "LPort", "LPort2_10"} and self._about(rule, port, protocol, program or self.program) for rule in self._rules)

    def refused(self):
        """What the last question came to, if phones still stay out: "no", "still closed", or an error. Empty if nobody was asked."""
        try:
            return self._note.read_text(encoding="utf-8") if self._note else ""
        except OSError:
            return ""

    def ask(self, doors, by_hand, busy=False):
        """Windows asks the user once for everything here that is closed: [(port, protocol, program)]. True when phones get in.
        A question that comes by itself comes only once, and never while Live is busy. After that somebody has to click for it."""
        def closed():
            self.look()
            return [door for door in doors if self.state(*door) in ("closed", "partly")]

        with self._asking:  # Two clicks are one question.
            shut = closed()
            if not shut or not by_hand and (busy or self.refused()):
                return not shut
            error = self._change([command for door in shut for command in self._commands(*door)])
            for pause in (0, .2, .5, 1) if not error else ():  # netsh has ended, and the rules are read out of the registry.
                time.sleep(pause)
                shut = closed()
                if not shut:
                    break
            said = "yes" if not shut else "no" if error == 1223 else f"error {error}" if error else "still closed"
            self._log("firewall-asked", reason=said, doors=[port for port, _, _ in doors])
            with contextlib.suppress(OSError):  # Without the note the question comes once more, at the next start.
                if shut:
                    self._note.write_text(said, encoding="utf-8")
                else:
                    self._note.unlink()
            return not shut

    def _commands(self, port, protocol, program):
        """What netsh has to do for one door. The name of the rule is an old one, so that the rule of an older Third Hand goes."""
        name, words = f"StageRig-{'HTTP' if protocol == 6 else 'UDP'}-{port}", {6: "TCP", 17: "UDP"}[protocol]
        yield f'advfirewall firewall delete rule name="{name}"'
        # Who closes the question that Windows itself asks gets a rule that keeps the program out, and that one always wins.
        for path in {path for rule in self._rules if rule["Action"] == ["Block"] and self._fits(rule, port, protocol, program or self.program)
                     for path in rule.get("App", ()) if _plain(path)}:
            yield f'advfirewall firewall delete rule name=all dir=in program="{path}" protocol={words}'
        only = f' program="{program}"' if program and _plain(program) else ""
        yield (f'advfirewall firewall add rule name="{name}" dir=in action=allow protocol={words} localport={port} '
               f'remoteip=localsubnet profile=any{only}')

    def _fits(self, rule, port, protocol, program):
        """Whether a rule counts for every phone in the network that wants to go there."""
        return (not rule.keys() - WIDE and {*rule.get("RA4", ()), *rule.get("RA6", ())} <= {"LocalSubnet"}
                and self._about(rule, port, protocol, program))

    @staticmethod
    def _about(rule, port, protocol, program):
        def same(path):
            return ntpath.normcase(ntpath.expandvars(path)) == ntpath.normcase(program)

        ports = rule.get("LPort", []) + rule.get("LPort2_10", [])
        return (rule.get("Protocol", [str(protocol)]) == [str(protocol)] and all(same(path) for path in rule.get("App", ()))
                and (not ports or any(int(low) <= port <= int(high or low) for low, _, high in (one.partition("-") for one in ports)
                                      if (low + high).isdigit())))


SERVICE = "www.youtube.com/generate_204"  # Answers 204 and nothing else, with and without a certificate.
WHY = {
    "offline": "No internet on the PC. Saved songs still work.",
    "login": "This network wants a login first. Open any website on the PC and log in there.",
    "clock": "The clock of the PC is wrong, so it can't go online safely. Set the date and time on the PC.",
    "certificate": "A virus scanner or this network gets in between, so songs can't be downloaded safely. Try another network.",
    "blocked": "This network doesn't let the PC reach YouTube. Try another network.",
    "slow": "The internet is too slow right now. Saved songs still work.",
}


class _Straight(urllib.request.HTTPRedirectHandler):
    """A login page sends every question somewhere else. That is the answer, so nobody goes there."""

    def redirect_request(self, *_):
        return None


def _reason(error):
    if isinstance(error, urllib.error.URLError) and isinstance(error.reason, Exception):
        error = error.reason
    if isinstance(error, ssl.SSLCertVerificationError):
        return "clock" if error.verify_code in (9, 10) else "certificate"  # Not valid yet, or not any more.
    if isinstance(error, (TimeoutError, socket.timeout)):  # Before Python 3.10 these are two.
        return "slow"
    if isinstance(error, socket.gaierror) or isinstance(error, OSError) and error.errno in (
            errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ENETDOWN):
        return "offline"
    return "blocked"


def ask_youtube(service=SERVICE, plain=SERVICE, seconds=2.5, context=None):
    """"ok", or the key in WHY. Windows' own opinion isn't asked: it is wrong behind some routers, and says nothing about YouTube."""
    opener = urllib.request.build_opener(_Straight, urllib.request.HTTPSHandler(context=context))
    try:
        opener.open("https://" + service, timeout=seconds).close()
        return "ok"
    except urllib.error.HTTPError as error:  # They answered, and their certificate is good.
        error.close()
        return "ok"
    except (OSError, http.client.HTTPException, ValueError) as error:
        why = _reason(error)
    if why == "offline":
        return why
    # The login page of a hotel can't answer under a safe address. Without one it answers for everybody.
    status = 0
    try:
        with opener.open("http://" + plain, timeout=seconds) as answer:
            status = answer.status
    except urllib.error.HTTPError as error:
        status = error.code
        error.close()
    except (OSError, http.client.HTTPException, ValueError):
        pass
    return "login" if status == 200 or 300 <= status < 400 or status == 511 else why


class ConnectivityMonitor:
    """Keeps both answers ready. used() is told by the server when a device came in, and that is the best proof of a way."""

    QUIET = 30 if WINDOWS else 5  # Seconds between two looks at the adapters when nobody says that something changed.
    SETTLE = 0.3, 1, 2, 4  # And after a change: a new address counts only after a moment, and its router comes later.
    GOOD, BAD, WAIT = 900, (15, 30, 60, 300), 5  # Seconds until YouTube is asked again, and until online() is.

    def __init__(self, log, changed=lambda: None, online=lambda: True, look=adapters, ask=ask_youtube, clock=time.monotonic,
                 note=None):
        """online: whether songs may come from the internet. None: nobody knows yet, so nobody asks YouTube.
        note: the file where the firewall remembers a no."""
        self._log, self._changed, self._online, self._adapters, self._ask, self.clock = log, changed, online, look, ask, clock
        self.firewall = Firewall(log, note=note)
        self._ways, self._looked, self._used, self._broken, self._watching = None, 0.0, set(), False, False
        self._moved, self._again, self._closed = threading.Event(), threading.Event(), threading.Event()
        self.status, self.asked = "unknown", 0.0  # "off": the player turned online search off.

    def start(self, internet=True):
        for event in (self._closed, self._moved, self._again):
            event.clear()
        self._watching = True
        for work, name in ((self._watch, "network"), (self._listen, "network-changes"), (self._ask_on, "internet")):
            if (work != self._listen or WINDOWS) and (work != self._ask_on or internet):
                threading.Thread(target=work, name=name, daemon=True).start()
        if not internet:
            self.status = "off"

    def close(self):
        self._watching = False
        for event in (self._closed, self._moved, self._again):
            event.set()

    # --- The way to the phones ---
    def used(self, here, there):
        """A device came in under this address of the PC. The PC itself proves nothing."""
        if here != there:
            self._used.add(here)

    def ways(self):
        """[(kind, Adapter)], the best one first. Without its thread the monitor looks now, which takes a few milliseconds."""
        if self._ways is None or not self._watching and self.clock() - self._looked > 1:
            self._look()
        return self.known()

    def known(self):
        """The same without looking, for somebody who may not wait."""
        def order(way):
            rank, a = self._rank(*way), way[1]
            # A way that a phone took goes before one that only looks good, but not Tailscale before the Wi-Fi of the house.
            return rank >= SLOW, a.ip not in self._used, rank, not a.gateway, not a.hardware, a.metric

        found = [(kind_of(a) or ("virtual" if a.ip in self._used else ""), a) for a in self._ways or ()]
        return sorted((way for way in found if way[0]), key=order)

    def _rank(self, kind, a):
        return LONELY if kind == "ethernet" and not a.gateway and a.ip not in self._used else RANK[kind]

    def likely(self):
        """The kinds of networks in which phones can be."""
        return [kind for kind, a in self.known() if self._rank(kind, a) < LONELY]

    def endpoints(self, port):
        """The ways as rows for the pairing window."""
        return [{"kind": kind, "label": label(kind, a), "interface": a.name, "ip": a.ip, "url": f"http://{a.ip}:{port}",
                 "priority": self._rank(kind, a)} for kind, a in self.ways()]

    def link(self, port, bound=True):
        """How a phone gets to this port: "ready", "no_network", "blocked" by Windows, or "down" if nobody listens there for phones."""
        if not self.known():
            return "no_network"
        # A phone that came in is a better proof than any list of rules.
        if not self._used and not self.firewall.lets_in(port):
            return "blocked"
        return "ready" if bound else "down"

    def lets_in(self, port):
        """Whether Windows lets phones in here. Without its thread the monitor looks now, which takes about 10 ms."""
        if not self._watching:
            self.firewall.look()
        return self.firewall.lets_in(port)

    def _look(self):
        """What is different since the last look, or nothing."""
        before, rules = self._ways, self.firewall._rules
        try:
            self._ways = self._adapters()
        except (OSError, AttributeError) as error:  # The last list is still the best one.
            if not self._broken:
                self._log("network-list-failed", level="warn", reason=str(error))
            self._broken, self._ways = True, before or []
        else:
            self._broken = False
        self.firewall.look()
        self._looked = self.clock()
        if before is None:
            return ""
        if {a.ip for a in before} != {a.ip for a in self._ways}:
            return "the PC got or lost an address"
        return "Windows has other rules" if rules != self.firewall._rules else ""

    def _watch(self):
        steps = []
        while not self._closed.is_set():
            # Nothing may end the thread that notices a new address.
            try:
                why = self._look()
                if why:
                    self._log("network-changed", reason=why, ways=[kind for kind, _ in self.known()])
                    self._changed()
                    self.ask_again()
            except Exception as error:
                self._log("network-watch-failed", level="error", reason=f"{type(error).__name__}: {error}")
            if self._moved.wait(steps.pop(0) if steps else self.QUIET):
                self._moved.clear()
                steps = list(self.SETTLE)

    def _listen(self):
        """Windows answers this question when an address came or went, and until then the thread sleeps."""
        while not self._closed.is_set():
            begun = self.clock()
            failed = _windows().NotifyAddrChange(None, None)
            self._moved.set()
            if failed or self.clock() - begun < .05:
                self._closed.wait(.25)  # Whatever Windows does, this must not keep the processor busy.

    # --- The way to new songs ---
    def why(self):
        """What stands between this PC and new songs, as a sentence for the player. Empty if nothing does, or nobody knows."""
        return WHY.get(self.status, "")

    def ask_again(self):
        """The network changed, or a download failed. Returns at once."""
        self._again.set()

    def _ask_on(self):
        failed = 0
        while not self._closed.is_set():
            self._again.clear()
            # Nothing may end this thread, or its last answer would stand for good.
            try:
                wanted = self._online()
                status = self._ask() if wanted else "unknown" if wanted is None else "off"
                failed = failed + 1 if status in WHY else 0
            except Exception as error:
                self._log("internet-watch-failed", level="error", reason=f"{type(error).__name__}: {error}")
                wanted, status, failed = None, "unknown", failed + 1
            if status != self.status:
                self._log("internet", reason=status)
            self.status, self.asked = status, time.time() if wanted else 0.0
            if self._again.wait(self.BAD[min(failed, len(self.BAD)) - 1] if failed else self.GOOD if wanted else self.WAIT):
                self._closed.wait(2)  # A new network needs a moment before names are found in it.
