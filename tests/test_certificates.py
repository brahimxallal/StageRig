"""The certificates of the camera's page: what a phone is shown, and what it says to that. TLS greetings happen in memory, and the
server listens on this computer's own address."""

import contextlib
import datetime
import errno
import html
import http.client
import ipaddress
import json
import os
import plistlib
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import camera_ingest
import server
from connectivity import Adapter
from tests.test_pages import PageCase

try:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    import certificates
    from certificates import Certificates
except ImportError:
    x509 = certificates = None
TAILSCALE, RUN = getattr(certificates, "tailscale", None), subprocess.run  # The real ones.

NOW = datetime.datetime(2026, 12, 25, 12, tzinfo=datetime.timezone.utc)
HERE = "192.168.1.20"
NAME = "studio-pc.local"


def days(n):
    return datetime.timedelta(days=n)


def span(certificate):
    """(begins, ends). Older versions of the package only have the times without a zone."""
    return tuple(getattr(certificate, name + "_utc", None) or getattr(certificate, name).replace(tzinfo=datetime.timezone.utc)
                 for name in ("not_valid_before", "not_valid_after"))


def pem(certificate, key=None):
    kind = serialization.Encoding.PEM
    return (key.private_bytes(kind, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()) if key else b""
            ) + certificate.public_bytes(kind)


def part(certificate, kind):
    return certificate.extensions.get_extension_for_class(kind)


def greet(server, trusted, host):
    """A phone that trusts this root opens https://host. Raises what a browser would warn about. Returns what it was shown.
    Nothing to trust is a person who says yes to every warning."""
    phone = ssl.create_default_context(cadata=trusted and trusted.decode())
    phone.verify_flags |= ssl.VERIFY_X509_STRICT
    if not trusted:
        phone.check_hostname, phone.verify_mode = False, ssl.CERT_NONE
    there, back = ssl.MemoryBIO(), ssl.MemoryBIO()
    sides = phone.wrap_bio(back, there, server_hostname=host), server.wrap_bio(there, back, server_side=True)
    for _ in range(3):
        for side in sides:
            with contextlib.suppress(ssl.SSLWantReadError):
                side.do_handshake()
    return x509.load_der_x509_certificate(sides[0].getpeercert(True))


def fresh():
    return ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)


@unittest.skipUnless(x509, "needs cryptography")
class Folder(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name, "camera")
        self.log = Mock()
        self.made = Certificates(self.folder, self.log)

    def file(self, name):
        return (self.folder / name).read_bytes()

    def root(self):
        return x509.load_pem_x509_certificate(self.file("root.pem"))

    def leaf(self):
        return x509.load_pem_x509_certificate(self.file("certificate.pem"))

    def context(self, load=None):
        context = fresh()
        (load or self.made.apply)(context)
        return context

    def said(self, event):
        return [call.kwargs for call in self.log.call_args_list if call.args[0] == event]


class RootTests(Folder):
    def test_it_is_made_once_and_kept(self):
        self.assertTrue(self.made.update([HERE], [NAME], NOW))
        before = self.file("root.pem")
        self.assertTrue(self.made.update(["10.0.0.7"], [NAME], NOW + days(1)))
        self.assertTrue(Certificates(self.folder).update(["10.0.0.8"], ["renamed-pc.local"], NOW + days(900)))
        self.assertEqual(self.file("root.pem"), before)
        self.assertEqual(len(self.said("camera-root")), 1)

    @unittest.skipIf(os.name == "nt", "Windows has no such rights")
    def test_only_the_user_of_this_pc_can_read_the_keys(self):
        self.made.update([HERE], [NAME], NOW)
        self.made.update(["10.0.0.7"], [NAME], NOW)
        files = list(self.folder.iterdir())
        self.assertEqual({path.stat().st_mode & 0o777 for path in files}, {0o600}, files)
        self.assertEqual(len(files), 3)

    def test_a_browser_takes_it_for_a_root(self):
        self.made.update([HERE], [NAME], NOW)
        root = self.root()
        limits, usage = part(root, x509.BasicConstraints), part(root, x509.KeyUsage)
        self.assertEqual((limits.critical, limits.value.ca, limits.value.path_length), (True, True, 0))
        self.assertEqual((usage.critical, usage.value.key_cert_sign, usage.value.digital_signature), (True, True, False))
        self.assertTrue(part(root, x509.NameConstraints).critical)
        self.assertEqual(root.subject.rfc4514_string(), "CN=Third Hand on studio-pc")
        begins, ends = span(root)
        self.assertLess(begins, NOW)
        self.assertEqual((ends - NOW).days, 3650)

    def vouches(self, host, *mail):
        """Whoever copied the key of the root signs a certificate for this. Does a phone with the profile believe it?"""
        key, root = serialization.load_pem_private_key(self.file("root.pem"), None), self.root()
        kind = x509.IPAddress(ipaddress.ip_address(host)) if host[0].isdigit() else x509.DNSName(host)
        here = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "anybody")])
        now = datetime.datetime.now(datetime.timezone.utc)
        made = (x509.CertificateBuilder().subject_name(here).issuer_name(root.subject).public_key(key.public_key())
                .serial_number(7).not_valid_before(now - days(1)).not_valid_after(now + days(9))
                .add_extension(x509.SubjectAlternativeName([kind, *map(x509.RFC822Name, mail)]), False)
                .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(key.public_key()), False)
                .sign(key, hashes.SHA256()))
        path = self.folder.parent / "stolen.pem"
        path.write_bytes(pem(made, key))
        try:
            greet(self.context(lambda context: context.load_cert_chain(path)), pem(root), host)
        except ssl.SSLCertVerificationError as error:
            self.assertIn("permitted subtree violation", str(error))
            return False
        return True

    def test_a_stolen_key_opens_no_other_website(self):
        self.made.update([HERE], [NAME])
        for host in (NAME, HERE, "10.1.2.3", "172.20.10.2", "169.254.3.4", "100.101.102.103", "127.0.0.1"):
            self.assertTrue(self.vouches(host), host)
        for host in ("8.8.8.8", "172.32.0.1", "100.128.0.1", "2001:db8::1", "example.com", "local", "printer.local",
                     "studio-pc.local.example.com", "badstudio-pc.local"):
            self.assertFalse(self.vouches(host), host)
        self.assertFalse(self.vouches(NAME, "somebody@example.com"))  # And no mail.

    def test_without_a_usable_name_it_vouches_for_no_name_at_all(self):
        """A limit counts for its own kind only. With nothing but addresses in it the root could sign for every website."""
        for n, names in enumerate(([], ["büro.local"], ["my_pc.local"], ["-pc.local"], ["a" * 64 + ".local"])):
            with self.subTest(names=names):
                self.made = Certificates(self.folder / str(n))
                self.folder, before = self.made.folder, self.folder
                self.assertTrue(self.made.update([HERE], names))
                self.assertEqual(self.made.names, [])
                self.assertTrue(self.vouches(HERE))
                for host in ("example.com", "büro.local".encode("idna").decode(), "pc.local"):
                    self.assertFalse(self.vouches(host), host)
                self.folder = before

    def test_a_pc_may_have_a_long_name_in_any_script(self):
        """Windows allows 63 bytes for it, and the title of a certificate has room for 64."""
        for n, (name, title) in enumerate((("a" * 63, "Third Hand on " + "a" * 50), ("音" * 21, "Third Hand on " + "音" * 16),
                                           ("пк" * 15, "Third Hand on " + "пк" * 12 + "п"))):
            with self.subTest(name=name):
                made = Certificates(self.folder / str(n))
                self.assertTrue(made.update([HERE], [name + ".local"], NOW))
                self.assertEqual(made.title, title)

    def test_one_that_is_busy_is_not_replaced(self):
        """Every phone has to learn a new one by hand, so a program that holds the file for a moment must not cost it."""
        self.made.update([HERE], [NAME], NOW)
        before = self.file("root.pem")
        with patch.object(Path, "read_bytes", side_effect=PermissionError(13, "in use")), self.assertRaises(OSError):
            self.made.update(["10.0.0.7"], [NAME], NOW)
        self.assertEqual(self.file("root.pem"), before)

    def test_a_damaged_one_is_replaced_and_the_log_says_so(self):
        self.made.update([HERE], [NAME], NOW)
        before = self.root()
        (self.folder / "root.pem").write_bytes(self.file("root.pem")[:300])
        self.assertTrue(self.made.update([HERE], [NAME], NOW))
        self.assertNotEqual(self.root(), before)
        self.assertTrue(self.file("certificate.pem").endswith(pem(self.root())))
        self.assertEqual([one["reason"] for one in self.said("camera-root")], ["the first start of the camera", "damaged"])


def alone(*names, now=NOW, last=819):
    """A certificate that signed itself, and its key."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "Third Hand camera")])
    return (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key()).serial_number(5)
            .not_valid_before(now - days(1)).not_valid_after(now + days(last))
            .add_extension(x509.SubjectAlternativeName(names), False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), True).sign(key, hashes.SHA256())), key


def of_today(path, *addresses, now=NOW):
    """The file of a Third Hand without a root."""
    made, key = alone(*(x509.IPAddress(ipaddress.ip_address(a)) for a in addresses), now=now)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(pem(made, key))
    return made


class LeafTests(Folder):
    def opens(self, *hosts, context=None):
        return [greet(context or self.context(), pem(self.root()), host) for host in hosts]

    def test_a_phone_with_the_profile_opens_every_address_and_the_name(self):
        everywhere = HERE, "172.20.10.2", "100.101.102.103", NAME
        self.assertTrue(self.made.update(everywhere[:3], [NAME]))
        self.assertEqual(self.opens(*everywhere), [self.leaf()] * 4)
        self.assertEqual(self.made.names, [NAME])
        for host in ("192.168.1.21", "printer.local"):
            with self.assertRaises(ssl.SSLCertVerificationError):
                self.opens(host)

    def test_apple_finds_nothing_to_refuse(self):
        """support.apple.com/103769, and since iOS 18.4 the use of the key. Safari has no way around a mistake there."""
        self.made.update([HERE], [NAME], NOW)
        leaf, root = self.leaf(), self.root()
        begins, ends = span(leaf)
        self.assertEqual((ends - begins).days, 820)
        self.assertLessEqual(begins, NOW - days(1))
        self.assertIsInstance(leaf.public_key().curve, ec.SECP256R1)
        self.assertIsInstance(leaf.signature_hash_algorithm, hashes.SHA256)
        self.assertEqual([one.dotted_string for one in part(leaf, x509.ExtendedKeyUsage).value], ["1.3.6.1.5.5.7.3.1"])
        usage, basic = part(leaf, x509.KeyUsage).value, part(leaf, x509.BasicConstraints).value
        self.assertEqual((usage.digital_signature, usage.key_cert_sign, basic.ca), (True, False, False))
        names = part(leaf, x509.SubjectAlternativeName).value
        self.assertEqual([str(a) for a in names.get_values_for_type(x509.IPAddress)], [HERE])
        self.assertEqual(names.get_values_for_type(x509.DNSName), [NAME])
        self.assertEqual(part(leaf, x509.AuthorityKeyIdentifier).value.key_identifier,
                         part(root, x509.SubjectKeyIdentifier).value.digest)

    def test_it_is_new_when_something_is_missing_and_only_then(self):
        update = self.made.update
        self.assertTrue(update([HERE], [NAME], NOW))
        self.assertFalse(update([HERE], [NAME], NOW))
        self.assertFalse(update([], [], NOW))  # This PC has no network right now.
        self.assertTrue(update(["10.0.0.7"], [NAME], NOW))
        self.assertFalse(update([HERE], [NAME], NOW))  # At home again.
        self.assertFalse(update([HERE], [NAME], NOW + days(780)))
        self.assertTrue(update([HERE], [NAME], NOW + days(800)))
        self.assertTrue(update([HERE], [NAME], NOW + days(1700)))  # This PC was off for years.

    def test_half_a_file_is_replaced(self):
        self.made.update([HERE], [NAME])
        (self.folder / "certificate.pem").write_bytes(self.file("certificate.pem")[:400])
        self.assertTrue(self.made.update([HERE], [NAME]))
        self.assertEqual(self.opens(HERE), [self.leaf()])

    def test_a_name_that_comes_later_is_new_too(self):
        self.made.update([HERE], [NAME])
        with patch.object(self.made, "log"):
            (self.folder / "certificate.pem").unlink()
            self.assertTrue(self.made.update([HERE], []))
            self.assertEqual(self.made.names, [])
            self.assertTrue(self.made.update([HERE], [NAME]))
        self.assertEqual(self.opens(NAME), [self.leaf()])
        # The root counts for the name that this PC had at first. Another one would spoil the certificate for the addresses.
        self.assertFalse(self.made.update([HERE], ["renamed-pc.local"]))
        self.assertEqual(self.made.names, [])
        self.assertTrue(self.made.update(["10.0.0.7"], ["renamed-pc.local"]))
        self.assertEqual(self.opens(HERE, "10.0.0.7"), [self.leaf()] * 2)

    def test_an_address_outside_does_not_spoil_the_others(self):
        self.assertTrue(self.made.update(["130.149.7.1", HERE], [NAME]))
        self.assertEqual(self.opens(HERE), [self.leaf()])
        self.assertFalse(self.made.update(["130.149.7.2", HERE], [NAME]))

    def test_a_pc_without_a_network_has_one_too(self):
        self.assertTrue(self.made.update([], []))
        self.assertEqual(self.opens("127.0.0.1"), [self.leaf()])
        self.assertFalse(self.made.update([], []))
        self.assertTrue(self.made.update([HERE], []))
        self.assertEqual(self.opens(HERE), [self.leaf()])

    def test_the_list_of_addresses_ends(self):
        for n in range(1, 41):
            self.made.update([f"10.0.0.{n}"], [NAME], NOW)
        names = part(self.leaf(), x509.SubjectAlternativeName).value.get_values_for_type(x509.IPAddress)
        self.assertEqual([str(a) for a in names], [f"10.0.0.{n}" for n in range(40, 8, -1)])

    def test_it_never_outlives_its_root(self):
        self.made.update([HERE], [NAME], NOW)
        late = NOW + days(3300)
        self.assertTrue(self.made.update([HERE], [NAME], late))
        self.assertEqual(span(self.leaf())[1], span(self.root())[1])
        before = self.root()
        self.assertTrue(self.made.update([HERE], [NAME], NOW + days(3630)))
        self.assertNotEqual(self.root(), before)
        self.assertEqual(self.said("camera-root")[1:], [{"reason": "it ends"}])


class EarlierTests(Folder):
    """A phone without the profile asks about every certificate that it doesn't know. So an address keeps the one that it had."""

    def shown(self, *hosts, now=None):
        others = self.made.others(fresh, now)
        return [greet(others.get(host) or self.context(), None, host) for host in hosts]

    def test_an_address_keeps_the_certificate_that_a_phone_has_accepted(self):
        leaves = []
        for address in (HERE, "10.0.0.7", "10.0.0.9"):  # At home, in the rehearsal room, in the club.
            self.assertTrue(self.made.update([address], [NAME]))
            leaves.append(self.leaf())
        self.assertEqual(self.shown(HERE, "10.0.0.7", "10.0.0.9", NAME), [*leaves, leaves[0]])
        self.made = Certificates(self.folder)  # After a restart.
        self.assertFalse(self.made.update(["10.0.0.9"], [NAME]))
        self.assertEqual(self.shown(HERE, "10.0.0.7", "10.0.0.9"), leaves)

    def test_a_phone_with_the_profile_trusts_all_of_them(self):
        for address in (HERE, "10.0.0.7", "10.0.0.9"):
            self.made.update([address], [NAME])
        for host, context in self.made.others(fresh).items():
            greet(context, pem(self.root()), host)

    def test_one_that_ends_soon_is_not_shown_any_more(self):
        self.made.update([HERE], [NAME], NOW)
        self.made.update(["10.0.0.7"], [NAME], NOW + days(100))
        self.assertEqual(set(self.made.others(fresh, NOW + days(780))), {HERE, NAME})
        self.assertEqual(set(self.made.others(fresh, NOW + days(800))), set())

    def test_only_a_few_are_kept(self):
        for n in range(1, 13):
            self.made.update([f"10.0.0.{n}"], [], NOW)
        self.assertEqual(set(self.made.others(fresh, NOW)), {f"10.0.0.{n}" for n in range(1, 12)})
        self.assertEqual(len(list(self.folder.iterdir())), 10)
        self.assertEqual(sorted(path.name for path in self.folder.glob("before-*")),
                         [f"before-{n:04d}.pem" for n in range(4, 12)])  # The oldest ones go.

    def test_an_update_of_third_hand_costs_no_phone_its_camera(self):
        now = datetime.datetime.now(datetime.timezone.utc)
        old = of_today(self.folder / "certificate.pem", HERE, "192.0.2.1", now=now - days(200))
        self.assertTrue(self.made.update([HERE, "100.101.102.103"], [NAME]))
        self.assertNotEqual(self.leaf(), old)
        self.assertEqual(self.shown(HERE, NAME, "100.101.102.103"), [old, self.leaf(), self.leaf()])
        self.assertFalse(self.made.update([HERE], [NAME]))
        self.made.update(["10.0.0.7"], [NAME])
        self.assertEqual(self.shown(HERE), [old])

    def test_a_busy_or_broken_one_costs_only_itself(self):
        self.made.update([HERE], [NAME])
        self.made.update(["10.0.0.7"], [NAME])
        self.made.update(["10.0.0.9"], [NAME])
        first, second = sorted(self.folder.glob("before-*.pem"))
        whole, read = first.read_bytes(), Path.read_bytes
        first.write_bytes(whole[:400])
        self.assertEqual(set(self.made.others(fresh)), {HERE, NAME, "10.0.0.7"})  # The second one names them all.
        first.write_bytes(whole)
        with patch.object(Path, "read_bytes", lambda path: read(path) if path != second else open(self.folder)):
            self.assertEqual(set(self.made.others(fresh)), {HERE, NAME})
        self.assertEqual(self.said("camera-certificate-unusable")[0]["file"], second.name)


class ProfileTests(Folder):
    def profile(self):
        """What an iPhone reads, and the root in it."""
        profile = plistlib.loads(self.made.profile())
        [root] = profile["PayloadContent"]
        return profile, root

    def test_it_carries_the_root_and_nothing_else(self):
        self.made.update([HERE], [NAME])
        profile, root = self.profile()
        self.assertEqual((profile["PayloadType"], profile["PayloadVersion"]), ("Configuration", 1))
        self.assertEqual(profile["TargetDeviceType"], 1)  # An iPhone or iPad.
        self.assertEqual((root["PayloadType"], root["PayloadVersion"]), ("com.apple.security.root", 1))
        self.assertEqual(profile["PayloadDisplayName"], "Third Hand camera")
        self.assertEqual(root["PayloadDisplayName"], "Third Hand on studio-pc")
        self.assertEqual(x509.load_der_x509_certificate(root["PayloadContent"]), self.root())
        self.assertNotIn(b"PRIVATE KEY", self.made.profile())
        key = serialization.load_pem_private_key(self.file("root.pem"), None).private_numbers().private_value.to_bytes(32, "big")
        self.assertNotIn(key, root["PayloadContent"])
        names = [one["PayloadIdentifier"] for one in (profile, root)] + [one["PayloadUUID"] for one in (profile, root)]
        self.assertEqual(len(set(names)), 4)
        # A phone that trusts what stands in the profile opens the page.
        greet(self.context(), pem(x509.load_der_x509_certificate(root["PayloadContent"])), HERE)

    def test_it_takes_the_place_of_the_one_before(self):
        """iOS goes by the identifier. The other number tells it that something is new inside."""
        self.made.update([HERE], [NAME], NOW)
        first = self.profile()[0]
        self.made.update(["10.0.0.7"], [NAME], NOW + days(400))
        self.assertEqual(self.profile()[0], first)
        for path in self.folder.iterdir():  # The player installed Third Hand anew.
            path.unlink()
        self.made.update([HERE], [NAME], NOW)
        second = self.profile()[0]
        self.assertEqual(second["PayloadIdentifier"], first["PayloadIdentifier"])
        self.assertNotEqual(second["PayloadUUID"], first["PayloadUUID"])
        self.assertRegex(second["PayloadIdentifier"], r"^app\.thirdhand\.camera\.[0-9a-f]{12}$")

    def test_two_pcs_have_two(self):
        ours = []
        for name in (NAME, "laptop.local"):
            self.made = Certificates(self.folder / name)
            self.made.update([HERE], [name])
            ours.append(self.profile())
        self.assertNotEqual(ours[0][0]["PayloadIdentifier"], ours[1][0]["PayloadIdentifier"])
        self.assertNotEqual(ours[0][1]["PayloadDisplayName"], ours[1][1]["PayloadDisplayName"])

    def test_before_the_first_start_of_the_camera_there_is_none(self):
        self.assertEqual(self.made.profile(), b"")
        self.assertFalse(self.folder.exists())

    def test_who_gets_it_is_shown_only_what_it_vouches_for(self):
        self.assertFalse(self.made.drop_unsigned())  # Before the first start of the camera.
        now = datetime.datetime.now(datetime.timezone.utc)
        of_today(self.folder / "certificate.pem", HERE, now=now)
        self.made.update([HERE], [NAME])
        self.made.update(["10.0.0.7"], [NAME])
        self.assertEqual(set(self.made.others(fresh)), {HERE, NAME})
        self.assertEqual([self.made.drop_unsigned(), self.made.drop_unsigned()], [True, False])
        others = self.made.others(fresh)
        self.assertEqual(set(others), {HERE, NAME})
        for host, context in others.items():
            greet(context, pem(self.root()), host)


class Tailscale:
    """Stands in for its program. "issued" is the certificate that it has, or why it has none."""
    NAME = "studio-pc.tail1234.ts.net"

    def __init__(self, test):
        self.asked, self.now = [], datetime.datetime.now(datetime.timezone.utc)
        self.status = {"BackendState": "Running", "Self": {"DNSName": self.NAME + "."}, "CertDomains": [self.NAME]}
        self.issued = self.issue()
        for target in (patch.object(certificates, "tailscale", return_value="tailscale.exe"),
                       patch.object(certificates.subprocess, "run", self.run)):
            target.start()
            test.addCleanup(target.stop)

    def issue(self, last=90):
        made, key = alone(x509.DNSName(self.NAME), now=self.now, last=last)
        self.certificate = made
        return pem(made) + pem(made, key)  # The certificate comes first, then the one above it and the key.

    def run(self, command, **how):
        if command[0] != "tailscale.exe":
            return RUN(command, **how)
        self.asked.append((command, how))
        what = json.dumps(self.status).encode() if command[1] == "status" else self.issued
        if isinstance(what, Exception):
            raise what
        return subprocess.CompletedProcess(command, 0 if what else 1, what, b"" if what else f"500: no {self.NAME}".encode())


class TailscaleTests(Folder):
    def setUp(self):
        super().setUp()
        self.made.update([HERE], [NAME])
        self.tailscale = Tailscale(self)

    def shown(self):
        return greet(self.made.others(fresh)[Tailscale.NAME], pem(self.tailscale.certificate), Tailscale.NAME)

    def test_its_name_and_its_certificate_are_used(self):
        self.assertEqual((self.made.trusted_name(), self.made.others(fresh)), ("", {}))
        self.assertTrue(self.made.ask_tailscale())
        self.assertEqual((self.made.trusted_name(), self.made.hint), (Tailscale.NAME, ""))
        self.assertEqual(self.shown(), self.tailscale.certificate)
        self.assertFalse(self.made.ask_tailscale())
        self.tailscale.issued = self.tailscale.issue()  # Tailscale has renewed it.
        self.assertTrue(self.made.ask_tailscale())
        self.assertEqual(self.shown(), self.tailscale.certificate)

    def test_it_is_asked_without_a_window_and_never_for_long(self):
        self.made.ask_tailscale()
        self.assertEqual([command for command, _ in self.tailscale.asked],
                         [["tailscale.exe", "status", "--json", "--peers=false"],
                          ["tailscale.exe", "cert", "--cert-file=-", "--key-file=-", Tailscale.NAME]])
        for _, how in self.tailscale.asked:
            self.assertLessEqual(how["timeout"], 60)
            self.assertEqual((how["creationflags"], how["stdin"]), (getattr(subprocess, "CREATE_NO_WINDOW", 0), subprocess.DEVNULL))

    def test_without_it_nothing_is_done_and_nothing_is_said(self):
        with patch.object(certificates, "tailscale", return_value=None):
            self.assertFalse(self.made.ask_tailscale())
        self.assertEqual((self.tailscale.asked, self.made.trusted_name(), self.made.hint, self.log.call_count), ([], "", "", 1))

    def test_a_hint_says_what_to_switch_on(self):
        self.tailscale.status["CertDomains"] = None
        self.made.ask_tailscale()
        self.assertEqual(self.made.trusted_name(), "")
        self.assertIn("HTTPS Certificates", self.made.hint)
        self.assertNotRegex(self.made.hint, r"(?i)tailscale (cert|serve|up)|command|terminal")
        self.assertEqual(len(self.tailscale.asked), 1)
        self.tailscale.status["CertDomains"] = [Tailscale.NAME]
        self.made.ask_tailscale()
        self.assertEqual((self.made.trusted_name(), self.made.hint), (Tailscale.NAME, ""))

    def test_while_it_is_switched_off_its_name_is_not_used(self):
        self.made.ask_tailscale()
        for state in ("Stopped", "NeedsLogin", "Starting"):
            self.tailscale.status.update(BackendState=state, CertDomains=None)
            self.made.ask_tailscale()
            self.assertEqual((self.made.trusted_name(), self.made.hint, self.made.others(fresh)), ("", "", {}), state)

    def test_the_certificate_from_before_does_while_there_is_no_new_one(self):
        self.tailscale.issued = self.tailscale.issue(last=3)
        self.made.ask_tailscale()
        self.tailscale.issued = b""  # No internet at the concert.
        self.assertFalse(self.made.ask_tailscale())
        self.assertEqual(self.shown(), self.tailscale.certificate)
        with patch("certificates._now", return_value=self.tailscale.now + days(4)):
            self.assertTrue(self.made.ask_tailscale())
            self.assertEqual(self.made.trusted_name(), "")

    def test_the_certificate_of_a_former_name_does_not_count_for_the_new_one(self):
        self.made.ask_tailscale()
        self.tailscale.status.update(Self={"DNSName": "new-pc.tail1234.ts.net."}, CertDomains=["new-pc.tail1234.ts.net"])
        self.tailscale.issued = b""  # And there is no internet now.
        self.made.ask_tailscale()
        self.assertEqual((self.made.trusted_name(), self.made.others(fresh)), ("", {}))

    def test_the_first_certificate_can_take_longer_than_anybody_waits(self):
        self.tailscale.issued = subprocess.TimeoutExpired("tailscale.exe", 60)
        self.assertIsNone(self.made.ask_tailscale())  # Tailscale goes on by itself. Ask again soon.
        self.assertEqual(self.made.trusted_name(), "")
        self.tailscale.issued = self.tailscale.issue()
        self.assertTrue(self.made.ask_tailscale())

    def test_whatever_else_it_says_does_no_harm(self):
        for status in ([], None, "x", {}, {"BackendState": "Running"},
                       {"BackendState": "Running", "Self": None, "CertDomains": "ts.net"},
                       {"BackendState": "Running", "Self": {"DNSName": None}, "CertDomains": [None, 5]}):
            self.tailscale.status = status
            self.made.ask_tailscale()
            self.assertEqual(self.made.trusted_name(), "", status)
        self.tailscale.status = {"BackendState": "Running", "Self": {"DNSName": Tailscale.NAME}, "CertDomains": [Tailscale.NAME]}
        for issued in (b"a warning", pem(self.tailscale.certificate), OSError(2, "It is being updated")):
            self.tailscale.issued = issued
            self.made.ask_tailscale()
            self.assertEqual(self.made.trusted_name(), "", issued)

    def test_a_certificate_that_does_not_fit_its_key_costs_only_its_own_name(self):
        self.made.update(["10.0.0.7"], [NAME])
        self.tailscale.issued = pem(self.tailscale.certificate) + pem(self.leaf(), alone(x509.DNSName(Tailscale.NAME))[1])
        self.made.ask_tailscale()
        self.assertEqual(set(self.made.others(fresh)), {HERE, NAME})
        self.assertEqual(self.said("camera-certificate-unusable")[0]["file"], "tailnet.pem")

    def test_its_key_is_private_and_in_no_log(self):
        self.made.ask_tailscale()
        self.tailscale.issued = b""
        self.made.ask_tailscale()
        self.assertEqual(self.said("tailscale-no-certificate"), [{"level": "warn", "reason": "500: no ***"}])
        self.assertNotIn("PRIVATE", str(self.log.mock_calls))
        if os.name != "nt":
            self.assertEqual({path.stat().st_mode & 0o777 for path in self.folder.iterdir()}, {0o600})

    def test_only_the_program_of_its_setup_is_started_on_windows(self):
        """A search by name begins in the folder where Third Hand was opened, which can be the one for downloads."""
        windows = SimpleNamespace(name="nt", environ={"ProgramW6432": str(self.folder)})
        with patch.object(certificates, "os", windows), patch.object(certificates.shutil, "which", return_value="tailscale.exe"):
            self.assertIsNone(TAILSCALE())
            program = self.folder / "Tailscale" / "tailscale.exe"
            program.parent.mkdir()
            program.write_bytes(b"")
            self.assertEqual(TAILSCALE(), program)


@unittest.skipUnless(x509, "needs cryptography")
class CameraCase(PageCase):
    """Both servers on this computer's own address. The tests say which addresses this PC has."""

    def setUp(self):
        super().setUp()
        self.files = Path(self.folder, "camera")
        with socket.create_server(("127.0.0.1", 0)) as free:
            self.port = free.getsockname()[1]
        self.ways = ["127.0.0.1", HERE]
        for target in (patch.object(server, "RUNTIME_DIR", self.folder), patch.object(server, "HOST", "127.0.0.1"),
                       patch.object(server, "camera_port", lambda: self.port),
                       patch.object(server, "cached_endpoints", lambda _: [{"kind": "wifi", "ip": ip} for ip in self.ways]),
                       patch.object(socket, "gethostname", return_value="Studio-PC"),
                       patch.object(certificates, "tailscale", return_value=None),
                       patch.object(Path, "home", return_value=Path(self.folder, "home"))):
            target.start()
            self.addCleanup(target.stop)

    def turn_on(self):
        self.addCleanup(server.camera_off)
        self.assertEqual(server.camera_on(), {"ok": True})
        return server.camera_srv

    def phone(self, trust=True):
        phone = ssl.create_default_context(cadata=pem(x509.load_pem_x509_certificate(Path(self.files, "root.pem").read_bytes())
                                                      ).decode() if trust else None)
        if not trust:
            phone.check_hostname, phone.verify_mode = False, ssl.CERT_NONE
        return phone

    def shown(self, host="127.0.0.1", trust=True):
        """The certificate that a phone sees at this address or name of the PC. Without trust it takes everything."""
        with socket.create_connection(("127.0.0.1", self.port), 5) as line, \
                self.phone(trust).wrap_socket(line, server_hostname=host) as secure:
            return x509.load_der_x509_certificate(secure.getpeercert(True))

    def until(self, true, seconds=30):
        end = time.monotonic() + seconds
        while not true():
            self.assertLess(time.monotonic(), end, "It did not happen")
            time.sleep(.005)

    def opens(self, host="127.0.0.1"):
        try:
            return bool(self.shown(host))
        except ssl.SSLCertVerificationError:
            return False


class ServerTests(CameraCase):
    """What a phone is shown while the network around the PC changes."""

    def test_a_phone_with_the_profile_opens_the_page_at_the_address_and_at_the_name(self):
        self.turn_on()
        self.assertEqual(self.shown(), self.shown("studio-pc.local"))
        names = part(self.shown(), x509.SubjectAlternativeName).value
        self.assertEqual([str(name.value) for name in names], ["127.0.0.1", HERE, "studio-pc.local"])

    def test_a_new_address_is_in_the_certificate_without_anybody_looking(self):
        self.ways = [HERE]
        self.turn_on()
        self.assertFalse(self.opens())
        self.ways = [HERE, "127.0.0.1"]
        server.network_changed()  # This is what the monitor of the network calls.
        self.until(self.opens)

    def test_it_looks_by_itself_before_the_certificate_ends(self):
        with patch.object(server.CameraServer, "LOOK", .02):
            self.turn_on()
            before = self.shown(trust=False)
            later = datetime.datetime.now(datetime.timezone.utc) + days(800)
            with patch("certificates._now", return_value=later):
                self.until(lambda: self.shown(trust=False) != before)
                self.assertGreater(span(self.shown(trust=False))[1], later + days(800))

    def test_a_look_that_fails_is_told_and_comes_again(self):
        self.ways = [HERE]
        with patch.object(server.CameraServer, "AGAIN", .02):
            self.turn_on()
            self.ways = [HERE, "127.0.0.1"]
            with patch.object(Certificates, "update", side_effect=PermissionError(13, "in use")) as update:
                server.network_changed()
                self.until(lambda: update.call_count > 2)
            self.until(self.opens)
        phase, error = server.obs.record_error.call_args.args
        self.assertEqual((phase, type(error)), ("camera-certificate", PermissionError))

    def test_a_phone_that_is_connected_notices_nothing(self):
        web = self.turn_on()
        connection = http.client.HTTPSConnection("127.0.0.1", self.port, timeout=5, context=self.phone())
        self.addCleanup(connection.close)
        for ways in (self.ways, [*self.ways, "10.0.0.7"]):
            self.ways, before = ways, web.secure
            server.network_changed()
            if "10.0.0.7" in ways:
                self.until(lambda: web.secure is not before)
            connection.request("GET", "/awake.js")
            self.assertEqual(connection.getresponse().read(), Path(server.ASSET_DIR, "awake.js").read_bytes())
            line = connection.sock
        self.assertIs(connection.sock, line)

    def test_an_update_costs_no_phone_its_camera(self):
        now = datetime.datetime.now(datetime.timezone.utc)
        old = of_today(self.files / "certificate.pem", "127.0.0.1", now=now - days(9))
        self.turn_on()
        self.assertEqual(self.shown(trust=False), old)  # A phone that said yes to it isn't asked again.
        self.assertNotEqual(self.shown("studio-pc.local"), old)

    def test_a_window_never_waits_for_the_disk(self):
        web = self.turn_on()
        self.ways = [HERE, "127.0.0.1", "10.0.0.7"]
        with web.certificates.lock:
            begun = time.monotonic()
            self.assertEqual(server.camera_window()["addresses"], self.ways)
            self.assertLess(time.monotonic() - begun, 1)

    def test_a_device_from_outside_is_refused(self):
        web = self.turn_on()
        campus = [("wifi", Adapter("130.149.7.1", 24)), *(("virtual", Adapter("203.0.113.5", n)) for n in (255, 0))]  # No prefix.
        with patch.object(server.network, "known", return_value=campus):
            for ip, comes_in in (("192.168.1.9", True), ("10.9.8.7", True), ("100.101.102.103", True), ("127.0.0.1", True),
                                 ("130.149.7.99", True), ("130.149.8.1", False), ("8.8.8.8", False)):
                self.assertIs(web.verify_request(None, (ip, 4711)), comes_in, ip)
        with patch.object(server, "from_home", return_value=False), \
                socket.create_connection(("127.0.0.1", self.port), 5) as line:
            with contextlib.suppress(ConnectionError):
                self.assertEqual(line.recv(100), b"")
        self.shown()
        self.assertEqual([call.args[0] for call in server.obs.log.call_args_list].count("camera-stranger"), 1)

    def test_phones_that_say_nothing_hold_up_nobody(self):
        self.turn_on()
        silent = [socket.create_connection(("127.0.0.1", self.port), 5) for _ in range(5)]
        for line in silent:
            self.addCleanup(line.close)
        begun = time.monotonic()
        self.shown()
        self.assertLess(time.monotonic() - begun, 2)

    def test_there_is_an_end_to_the_connections(self):
        with patch.object(server.CameraServer, "MOST", 2):
            self.turn_on()
            silent = [socket.create_connection(("127.0.0.1", self.port), 5) for _ in range(3)]
            with contextlib.suppress(ConnectionError):
                self.assertEqual(silent[2].recv(100), b"")  # Hung up at once.
            for line in silent:
                line.close()
            self.until(lambda: server.camera_srv.free._value == 2)
            self.shown()

    @unittest.skipIf(sys.platform == "darwin", "It has only one address of its own")
    def test_one_device_that_holds_many_connections_keeps_no_phone_out(self):
        with patch.multiple(server.CameraServer, MOST=6, EACH=3):
            self.turn_on()
            for _ in range(8):
                greedy = socket.create_connection(("127.0.0.1", self.port), 5, ("127.0.0.2", 0))
                self.addCleanup(greedy.close)
            self.shown()

    def test_turned_off_it_leaves_nothing_behind(self):
        threads = threading.active_count()
        self.turn_on()
        self.assertGreater(threading.active_count(), threads)
        server.camera_off()
        self.until(lambda: threading.active_count() == threads)
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", self.port), 1).close()
        server.network_changed()

    def test_why_it_could_not_start(self):
        self.addCleanup(server.camera_off)
        patcher = patch.object(camera_ingest, "WINDOWS", True)  # There it looks after the program for the live picture.
        patcher.start()
        self.addCleanup(patcher.stop)
        with patch.dict(sys.modules, certificates=None):
            self.assertEqual(server.camera_on(), {"ok": False, "error": "This copy of Third Hand can't film, because a part of it is "
                                                                         "missing. Install Third Hand again."})
        with socket.create_server(("127.0.0.1", self.port)):
            answer = server.camera_on()
        self.assertTrue(json.loads(Path(self.files, "camera.json").read_text("ascii"))["on"])  # The next start tries again.
        self.assertEqual(answer, {"ok": False, "error": "Another program is using the connection that the camera needs. Close other "
                                                        "programs or restart the PC, then turn on the camera again."})
        for error in (OSError(errno.ENOSPC, "No space left on device"), PermissionError(errno.EACCES, "Access denied", "root.pem")):
            with patch.object(Certificates, "update", side_effect=error):
                self.assertEqual(server.camera_on(), {"ok": False, "error": "This PC did not let Third Hand save what the camera needs. "
                                                                             "Make room on its disk, then turn on the camera again."})
        self.assertEqual([call.args[0] for call in server.obs.record_error.call_args_list], ["camera-on"] * 4)
        self.assertEqual([thread.name for thread in threading.enumerate() if thread.name.startswith("camera")], [])
        self.assertEqual(server.camera_on(), {"ok": True})


class TailnetTests(CameraCase):
    """The camera's server when Tailscale runs on this PC."""

    def setUp(self):
        super().setUp()
        self.tailscale = Tailscale(self)

    def test_each_name_gets_its_own_certificate(self):
        web = self.turn_on()
        self.until(web.certificates.trusted_name)
        self.until(lambda: Tailscale.NAME in web.others)
        self.assertEqual(web.names(), ["studio-pc.local", Tailscale.NAME])
        ours = self.shown()
        for host, right in ((Tailscale.NAME, self.tailscale.certificate), (Tailscale.NAME.upper(), self.tailscale.certificate),
                            ("studio-pc.local", ours), ("somebody.else", ours)):
            self.assertEqual(self.shown(host, trust=False), right, host)

    def test_nobody_waits_for_it(self):
        hangs = threading.Event()
        self.addCleanup(hangs.set)
        with patch.object(certificates.subprocess, "run", side_effect=lambda *_, **__: hangs.wait(9) and self.fail()):
            begun = time.monotonic()
            self.turn_on()
            self.shown()
            server.camera_window()
            self.assertLess(time.monotonic() - begun, 2)

    def test_the_hint_is_for_a_phone_that_comes_over_tailscale(self):
        self.tailscale.status["CertDomains"] = []
        web = self.turn_on()
        self.until(lambda: web.certificates.hint)
        self.assertIn("HTTPS Certificates", web.hint("100.101.102.103"))
        self.assertEqual(web.hint("192.168.1.9"), "")

    def test_whoever_follows_the_hint_soon_sees_that_it_worked(self):
        self.tailscale.status["CertDomains"] = []
        with patch.object(server.CameraServer, "AGAIN", 0):
            web = self.turn_on()
            self.until(lambda: web.certificates.hint)
            self.tailscale.status["CertDomains"] = [Tailscale.NAME]
            self.until(lambda: not web.hint("100.101.102.103"))
        self.assertEqual(web.certificates.trusted_name(), Tailscale.NAME)

    def test_a_slow_first_certificate_is_asked_for_again_soon(self):
        issued, self.tailscale.issued = self.tailscale.issued, subprocess.TimeoutExpired("tailscale.exe", 60)
        with patch.object(server.CameraServer, "AGAIN", .02):
            web = self.turn_on()
            self.until(lambda: len(self.tailscale.asked) > 4)
            self.tailscale.issued = issued
            self.until(lambda: Tailscale.NAME in web.others)
        server.obs.record_error.assert_not_called()


class ProfileRouteTests(CameraCase):
    PROFILE = "/third-hand.mobileconfig"

    def test_a_phone_that_nobody_paired_gets_it(self):
        self.turn_on()
        response = self.request("GET", self.PROFILE, who="stranger")
        self.assertEqual((response.status, response.headers["Content-Type"]), (200, "application/x-apple-aspen-config"))
        profile = response.read()
        [root] = plistlib.loads(profile)["PayloadContent"]
        greet(server.camera_srv.secure, pem(x509.load_der_x509_certificate(root["PayloadContent"])), "studio-pc.local")
        self.assertNotIn(b"PRIVATE", profile)

    def test_from_then_on_phones_see_only_what_it_vouches_for(self):
        of_today(self.files / "certificate.pem", "127.0.0.1", now=datetime.datetime.now(datetime.timezone.utc))
        self.turn_on()
        self.assertFalse(self.opens())
        web = server.camera_srv
        with patch.object(web.wake, "set", side_effect=web.wake.set) as wake:
            for _ in range(3):  # Everybody in the network can fetch it, so that must not keep this PC busy.
                self.assertEqual(self.request("GET", self.PROFILE, who="stranger").status, 200)
        self.assertEqual(wake.call_count, 1)
        self.until(self.opens)

    def test_nobody_makes_a_root_but_the_player(self):
        self.assertEqual(self.refusal("GET", self.PROFILE, who="stranger"), (404, "The camera is off. Turn it on first."))
        self.assertFalse(self.files.exists())

    def test_nobody_outside_gets_it(self):
        self.turn_on()
        with patch.object(server, "from_home", return_value=False):
            self.assertEqual(self.refusal("GET", self.PROFILE, who="stranger"),
                             (403, "This works only in the same network as the PC."))


class SetupPageTests(CameraCase):
    """What the phone that films shows as long as it doesn't trust this PC."""
    SCRIPT = """
        var page = JSON.parse(require('fs').readFileSync(0, 'utf8')), nodes = {}, listeners = {}, timers = [], asked = [];
        var reloads = 0, moved = '';
        function node(id) {
          return nodes[id] = nodes[id] || {id: id, hidden: page.hidden.indexOf(id) >= 0, textContent: '', open: true,
            parentNode: {insertBefore: function(one, other) { moved = one.id + ' before ' + other.id; }}};
        }
        var document = {hidden: false, body: {className: page.state, dataset: page.data}, getElementById: node,
          addEventListener: function(what, does) { listeners[what] = does; }};
        var location = {hash: page.hash, pathname: '/camera-setup', port: '8765', reload: function() { reloads++; }};
        function setInterval(does) { timers.push(does); }
        setTimeout = (function(real) {
          return function(does, ms) { return ms > 100 ? real(does, page.patience).unref() : real(does, ms); };
        })(setTimeout);
        function fetch(url, options) {
          asked.push([url, options && options.mode || '']);
          var answer = page.answers.shift();
          if (answer === 'never') return new Promise(function() {});
          if (answer === 'later') return new Promise(function(done) { setTimeout(done, 10); });
          return answer ? Promise.resolve({ok: answer === 'ok'}) : Promise.reject(new TypeError());
        }
        %s
        (async function() {
          for (var i = 0; i < page.looks; i++) {
            await new Promise(function(done) { setTimeout(done, 20); });
            document.hidden = page.away.indexOf(i) >= 0;
            if (i %% 2) timers.forEach(function(does) { does(); });
            else if (listeners.visibilitychange) listeners.visibilitychange();
          }
          await new Promise(function(done) { setTimeout(done, 20); });
          console.log(JSON.stringify({state: document.body.className, title: node('title').textContent,
            lead: node('lead').textContent, go: node('go').href || '', open: node('steps').open, moved: moved,
            lost: !node('lost').hidden, asked: asked, reloads: reloads}));
        })();
    """

    def page(self, who="stranger", status=200, **how):
        response = self.request("GET", "/camera-setup", who=who, **how)
        self.assertEqual((response.status, response.headers["Content-Type"]), (status, "text/html; charset=utf-8"))
        page = response.read().decode("utf-8")
        self.assertNotRegex(page, "{{|}}")
        return page

    @staticmethod
    def words(page):
        return html.unescape(" ".join(re.sub(r"<(style|script)>.*?</\1>|<[^>]+>", " ", page, flags=re.S).split()))

    def run_page(self, page, answers=(), looks=0, away=(), code="", patience=5):
        """What the page shows after so many looks. answers: what the camera's server says, one after the other. patience: ms that
        the page waits for one."""
        if not shutil.which("node"):
            self.skipTest("needs Node.js")
        state, ways = re.search(r'<body class="(\w*)" data-ways="([^"]*)">', page).groups()
        told = {"state": state, "data": {"ways": ways}, "hidden": re.findall(r'<[^>]* id="(\w+)"[^>]* hidden[ >]', page),
                "hash": code, "answers": list(answers), "looks": looks, "away": list(away), "patience": patience}
        script = self.SCRIPT % re.search("<script>(.*?)</script>", page, re.S)[1]
        done = subprocess.run(["node", "-e", script], input=json.dumps(told), capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(done.stderr, "")
        return json.loads(done.stdout)

    def test_a_phone_that_nobody_paired_gets_the_steps_in_the_words_of_ios(self):
        self.turn_on()
        page = self.page()
        words, at = self.words(page), 0
        self.assertIn("iOS asks once", words)
        for name in ("Allow", "Settings", "Profile Downloaded", "Install", "Settings", "General", "About", "Certificate Trust Settings",
                     "Third Hand on studio-pc", "Show Details", "visit this website"):
            self.assertIn(name, words[at:], name)  # One after the other, as the person needs them.
            at = words.index(name, at) + len(name)
        self.assertIn('href="/third-hand.mobileconfig"', page)
        self.assertIn(f'href="https://127.0.0.1:{self.port}/"', page)

    def test_it_holds_nothing_that_lets_a_phone_in(self):
        web = self.turn_on()
        page = self.page(who="control")
        for secret in (web.camera.code, *self.http.pairing.values(), *self.http.pins.values()):
            self.assertNotIn(secret, page)

    def test_it_leads_to_the_address_by_which_the_phone_came(self):
        self.turn_on()
        for host, there in ((HERE, HERE), ("Studio-PC.local", "studio-pc.local"), ("example.com", "127.0.0.1")):
            page = self.page(who="pc", headers={"Host": host + ":8765"})
            self.assertEqual(self.run_page(page)["asked"], [[f"https://{there}:{self.port}/awake.js", "no-cors"]])
        self.ways = []  # A PC without a network can still open the page itself.
        self.page(who="pc", headers={"Host": "127.0.0.1:8765"})

    def test_a_phone_that_trusts_this_pc_is_told_so_and_sees_the_steps_no_more(self):
        self.turn_on()
        seen = self.run_page(self.page(), ["yes"])
        self.assertEqual((seen["state"], seen["title"], seen["lead"]),
                         ("ready", "This phone is ready", "It opens the camera without a warning."))
        self.assertEqual((seen["open"], seen["moved"], seen["go"]), (False, "go before steps", f"https://127.0.0.1:{self.port}/"))

    def test_without_an_answer_it_claims_nothing_and_asks_again(self):
        """The certificate can be the reason, or the network. The page can't tell."""
        self.turn_on()
        page = self.page()
        seen = self.run_page(page, ["", "never", ""], looks=2)
        self.assertEqual((seen["state"], seen["title"], seen["open"], len(seen["asked"])), ("", "", True, 3))
        self.assertEqual(self.run_page(page, ["", "yes"], looks=1)["state"], "ready")  # Back from the settings.
        self.assertEqual(len(self.run_page(page, [""], looks=2, away=[0, 1])["asked"]), 1)  # Nobody looks at it.
        self.assertEqual(len(self.run_page(page, ["never"], looks=4, patience=60000)["asked"]), 1)  # One question at a time.

    def test_the_code_of_the_player_comes_along(self):
        self.turn_on()
        seen = self.run_page(self.page(), ["yes"], code="#Ab_-9")
        self.assertEqual(seen["go"], f"https://127.0.0.1:{self.port}/pair/Ab_-9")
        self.assertEqual(seen["asked"], [[f"https://127.0.0.1:{self.port}/awake.js", "no-cors"]])
        self.assertEqual(self.run_page(self.page(), [""], code="#Ab_-9")["go"], f"https://127.0.0.1:{self.port}/pair/Ab_-9")

    def test_one_code_leads_a_new_phone_over_the_steps_to_the_camera(self):
        code = self.turn_on().camera.code
        with patch.object(server, "qr_svg", side_effect=lambda text: text):
            for path, there in (("code", f"https://127.0.0.1:{self.port}/pair/{code}"),
                                ("setup", f"http://127.0.0.1:8765/camera-setup#{code}")):
                response = self.request("GET", f"/api/camera/{path}.svg")
                self.assertEqual((response.status, response.read().decode()), (200, there))
        self.assertEqual(self.request("GET", "/api/camera/setup.svg", who="band").status, 403)
        server.camera_off()
        self.assertEqual(self.refusal("GET", "/api/camera/setup.svg"), (404, "The camera is off."))

    def test_over_tailscale_the_name_that_needs_no_profile_comes_first(self):
        tailscale = Tailscale(self)
        web = self.turn_on()
        self.until(lambda: Tailscale.NAME in web.others)
        name, address = (f"https://{host}:{self.port}" for host in (Tailscale.NAME, "127.0.0.1"))
        self.assertNotIn(Tailscale.NAME, self.page())  # A phone in the house may not have Tailscale.
        with patch.object(server, "TAILNET", ipaddress.ip_network("127.0.0.0/8")):  # Now this phone comes from there.
            page = self.page()
            seen = self.run_page(page, ["yes"])
            self.assertEqual((seen["state"], seen["go"], seen["lost"]), ("ready", name + "/", False))
            for by_address, state in (("yes", "ready"), ("", "")):  # Another DNS on the phone doesn't know the name.
                seen = self.run_page(page, ["", by_address, ""])
                self.assertEqual((seen["state"], seen["go"], seen["lost"]), (state, address + "/", True))
                self.assertEqual(seen["asked"][2][0], f"http://{Tailscale.NAME}:8765/awake.js")
            self.assertFalse(self.run_page(page, ["", "", "yes"])["lost"])  # It knows the name, so something else is wrong.
            self.assertIn("Limit IP Address Tracking", self.words(page))
            seen = self.run_page(page, ["never", "yes"], patience=60000)  # A name that takes long holds up nobody.
            self.assertEqual((seen["state"], seen["go"], seen["lost"]), ("ready", address + "/", False))
            for answers in (["later", "yes"], ["yes", "later"]):
                self.assertEqual(self.run_page(page, answers, patience=60000)["go"], name + "/")
            page = self.page(who="pc", headers={"Host": Tailscale.NAME + ":8765"})  # It came by that name, so it knows it.
            self.assertEqual(self.run_page(page)["asked"], [[name + "/awake.js", "no-cors"]])
            tailscale.status["CertDomains"] = []
            web.certificates.ask_tailscale()
            page = self.page()
            self.assertIn("HTTPS Certificates", self.words(page))
            self.assertNotIn(Tailscale.NAME, page)
            self.assertIn("HTTPS Certificates", self.answer("GET", "/api/camera")[1]["hint"])
        self.assertNotIn("HTTPS Certificates", self.words(self.page()))
        self.assertEqual(self.answer("GET", "/api/camera")[1]["hint"], "")

    def test_while_the_camera_is_off_it_says_so_and_goes_on_by_itself(self):
        page = self.page(status=503)
        self.assertIn("The camera is off", self.words(page))
        seen = self.run_page(page, ["", "no", "ok"], looks=6)
        self.assertEqual((seen["reloads"], seen["asked"]), (1, [["/camera-setup", ""]] * 3))
        self.assertEqual(len(self.run_page(page, ["never", "ok"], looks=6, patience=60000)["asked"]), 1)  # One question at a time.
        self.assertEqual(self.run_page(page, ["never", "ok"], looks=6)["reloads"], 1)
        self.assertFalse(self.files.exists())

    def test_a_proxy_on_this_pc_gets_nothing_for_whoever_asked_it(self):
        self.turn_on()
        for path in ("/camera-setup", "/third-hand.mobileconfig"):
            for name in ("Via", "X-Forwarded-For"):
                self.assertEqual(self.refusal("GET", path, who="stranger", headers={name: "somewhere"}),
                                 (403, "This works only in the same network as the PC."))

    def test_the_name_of_the_pc_is_only_text(self):
        with patch.object(socket, "gethostname", return_value='b&"{{ways}}"<b>'):
            self.turn_on()
            page = self.request("GET", "/camera-setup", who="stranger").read().decode("utf-8")
        self.assertIn("Third Hand on b&amp;&quot;{{ways}}&quot;&lt;b&gt;</b>", page)

    def test_nobody_outside_gets_it(self):
        self.turn_on()
        with patch.object(server, "from_home", return_value=False):
            self.assertEqual(self.refusal("GET", "/camera-setup", who="stranger"),
                             (403, "This works only in the same network as the PC."))


class PinTests(CameraCase):
    """The way of a camera phone that can't scan the code."""

    def setUp(self):
        super().setUp()
        demo = patch.object(server, "DEMO", False)
        demo.start()
        self.addCleanup(demo.stop)

    def seen(self, **how):
        """What the player's phone shows about the camera."""
        status, seen = self.answer("GET", "/api/camera", **how)
        self.assertEqual(status, 200)
        return seen

    def enter(self, pin):
        """A phone that nobody paired sends a PIN."""
        response = self.request("POST", "/api/pair", {"pin": pin}, who="pc", headers={"Host": "stage.test"})
        return response, json.loads(response.read())

    def said(self, pin):
        response, body = self.enter(pin)
        self.assertEqual(response.status, 403)
        return body["error"]["message"]

    def test_the_players_phone_shows_every_way_to_the_camera(self):
        self.assertEqual(self.seen(), {"on": False})
        self.turn_on()
        self.ways = [HERE, "10.0.0.7"]
        self.until(lambda: server.camera_window() and server.camera_srv.addresses == self.ways)
        seen = self.seen()
        self.assertEqual((seen["url"], seen["setup"], seen["names"]),
                         (f"https://{HERE}:{self.port}", f"http://{HERE}:8765/camera-setup", ["studio-pc.local"]))
        self.assertRegex(seen["pin"], r"^[0-9]{6}$")
        self.assertNotIn("folder", seen)  # It has the name of the person at the PC in it.
        self.assertEqual((seen["here"], seen["ready"]), (False, False))
        # The address where this phone found the PC is the one that surely works in its network.
        cookie = {"Host": "10.0.0.7:8765", "Cookie": "stagerig=" + self.http.pairing["control"]}
        self.assertEqual(self.seen(who="pc", headers=cookie)["url"], f"https://10.0.0.7:{self.port}")
        self.ways = []  # The PC lost its network.
        self.assertEqual({name: self.seen()[name] for name in ("url", "setup")}, {"url": "", "setup": ""})

    def test_the_pin_leads_over_the_steps_to_the_camera_and_never_to_the_controls(self):
        self.turn_on()
        response, body = self.enter(self.seen()["pin"])
        self.assertEqual(body, {"ok": True, "next": "/camera-setup#" + self.rig.camera.code})
        self.assertIsNone(response.headers["Set-Cookie"])
        connection = http.client.HTTPSConnection("127.0.0.1", self.port, timeout=5, context=self.phone())
        self.addCleanup(connection.close)
        connection.request("GET", "/pair/" + body["next"].split("#")[1])  # The button on that page.
        response = connection.getresponse()
        response.read()
        cookie = response.headers["Set-Cookie"].split(";")[0]
        connection.request("GET", "/api/clock", headers={"Cookie": cookie})
        self.assertEqual(connection.getresponse().status, 200)
        for value in (cookie, cookie.replace("stagerig_camera", "stagerig")):
            response = self.request("GET", "/api/state", who="pc", headers={"Host": "stage.test", "Cookie": value})
            self.assertEqual(response.status, 401)

    def test_each_pin_counts_only_while_somebody_can_read_it(self):
        self.turn_on()
        pins = self.http.pins
        self.assertEqual(len(set(pins.values())), 3)
        shut = "Open the Third Hand window on the PC, or the camera on the player's phone, then enter the PIN it shows."
        self.assertEqual(self.said(pins["camera"]), shut)
        shown = self.answer("GET", "/api/network", who="pc")[1]["pins"]
        self.assertEqual(shown, {"control": pins["control"], "band": pins["band"]})
        self.assertEqual(self.said(pins["camera"]), "Wrong PIN. Compare it with the one on the PC or on the player's phone.")
        self.http.new_pins()
        pins = self.http.pins
        self.assertEqual(self.seen()["pin"], pins["camera"])
        self.assertIn("Wrong PIN", self.said(pins["control"]))
        self.assertTrue(self.enter(pins["camera"])[1]["ok"])
        with patch.object(server.time, "monotonic", return_value=time.monotonic() + 301):
            self.assertEqual(self.said(pins["camera"]), shut)

    def test_whoever_knows_it_cannot_guess_on_and_on_for_the_players(self):
        self.turn_on()
        pin = self.seen()["pin"]
        for _ in range(9):
            self.assertIn("Wrong PIN", self.said("nope"))
        self.assertTrue(self.enter(pin)[1]["ok"])
        self.assertIn("Wrong PIN", self.said("nope"))
        self.assertIn("Too many wrong PINs", self.said(pin))

    def test_while_the_camera_is_off_it_leads_nowhere(self):
        self.turn_on()
        pin = self.seen()["pin"]
        server.camera_off()
        self.assertEqual(self.said(pin), "The camera is off. Turn it on where you found the PIN, then enter it again.")

    def test_nobody_else_sees_it_and_no_log_has_it(self):
        self.turn_on()
        pin = self.seen()["pin"]
        for who, status in (("band", 403), ("stranger", 401)):
            self.assertEqual(self.request("GET", "/api/camera", who=who).status, status)
        self.enter(pin)
        self.said("000000" if pin != "000000" else "000001")
        self.assertIn("phone-paired", str(server.obs.mock_calls))
        for secret in (pin, self.rig.camera.code):
            self.assertNotIn(secret, str(server.obs.mock_calls))


if __name__ == "__main__":
    unittest.main()
