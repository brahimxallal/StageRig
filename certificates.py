"""The certificates of the camera's page. A browser hands out a camera only to a secure page, so this PC vouches for itself.

Its root is made once and stays on this PC. The root signs the certificate that the camera's server shows. A phone that has the
root in a profile opens the page without a question, whatever address the PC gets. The root counts for private addresses and for
the name of this PC only, so whoever copies its key can't pose as any other website on that phone.

A phone without the profile asks about every certificate that it doesn't know. So an address keeps the one that it had, and a new
one is for new addresses only. server.py loads this module with the camera, because nothing else needs cryptography."""

import datetime
import hashlib
import ipaddress
import json
import os
import plistlib
import re
import shutil
import subprocess
import threading
import uuid
from pathlib import Path
from typing import NamedTuple

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, load_pem_private_key
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from camera import _write_private
from library import publish

DAYS, ROOT_DAYS = 820, 3650  # Apple refuses a certificate under a root of one's own that is valid for more than 825 days.
LEFT = datetime.timedelta(days=30)  # What ends sooner is replaced.
MOST, EARLIER = 32, 8  # Addresses in one certificate, and certificates before the present one that are kept.
# Where a phone can find a PC: in home networks and hotspots, over a cable without a router, over Tailscale, and at itself.
HOME = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "100.64.0.0/10",
                                          "127.0.0.0/8")]
LOCAL = re.compile(r"(?!-)[a-z0-9-]{1,63}(?<!-)\.local")  # Windows also allows names that no certificate can carry.
NOBODY = "invalid"  # No website can have this name, see RFC 2606.
HINT = "Tailscale can open the camera without a warning. On its website, under DNS, turn on MagicDNS and HTTPS Certificates."


class Stored(NamedTuple):
    """One file: a certificate with its key."""
    key: ec.EllipticCurvePrivateKey
    certificate: x509.Certificate
    names: x509.ExtensionType  # What the certificate says about names and addresses.
    data: bytes


class Certificates:
    """The files in this folder. Any thread may ask."""

    def __init__(self, folder, log=lambda event, **more: None):
        self.folder, self.log = Path(folder), log
        self.lock = threading.Lock()
        self.names = []  # What this PC is called now, as far as its certificate says so too.
        self.title = ""  # What iOS calls the root.
        self.tailnet, self.hint = ("", b""), ""  # The name that Tailscale vouches for with its certificate, or what it needs for it.

    def update(self, addresses, names, now=None):
        """Make what is missing. True if the certificate is new. names: how browsers find this PC, like studio-pc.local."""
        now = now or _now()
        with self.lock:
            root = self._root(names, now)
            [title] = root.certificate.subject
            self.title = title.value
            chain, limits = root.certificate.public_bytes(Encoding.PEM), root.names.permitted_subtrees
            nets, called = ([n.value for n in limits if isinstance(n, kind)] for kind in (x509.IPAddress, x509.DNSName))

            def at_home(found):  # Phones refuse the whole certificate for one address that the root doesn't count for.
                return [a for a in found if any(a in net for net in nets)]

            wanted, self.names = at_home(map(ipaddress.ip_address, addresses)), [n for n in names if n in called]
            present = self._read("certificate.pem", x509.SubjectAlternativeName)
            known = [n.value for n in present.names] if present else []
            if present and present.data.endswith(chain) and {*wanted, *self.names} <= {*known} and _ends(present) - now > LEFT:
                return False
            # Addresses add up, so that a PC that comes home needs no new one.
            wanted = [*dict.fromkeys(wanted + at_home(a for a in known if not isinstance(a, str)))][:MOST]
            hosts = [*map(x509.IPAddress, wanted or [ipaddress.ip_address("127.0.0.1")]), *map(x509.DNSName, self.names)]
            made = _sign("Third Hand camera", root, now, min(now + datetime.timedelta(days=DAYS - 1), _ends(root)),
                         (x509.BasicConstraints(ca=False, path_length=None), True), (_usage(digital_signature=True), True),
                         (x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False),
                         (x509.SubjectAlternativeName(hosts), False))
            if present:
                self._keep()
            _write_private(self.folder / "certificate.pem", made + chain)
            return True

    def apply(self, context):
        """Load the certificate into an ssl.SSLContext. It counts from the next connection."""
        with self.lock:
            context.load_cert_chain(self.folder / "certificate.pem")

    def others(self, fresh, now=None):
        """{address or name: ssl.SSLContext} for those that have a certificate of their own: the first one that a phone may have
        accepted there, and the one from Tailscale. fresh makes a context without a certificate."""
        now, found = now or _now(), {}
        with self.lock:
            files = [(path, LEFT) for path in self._earlier()]
            if self.trusted_name():
                files.append((self.folder / "tailnet.pem", datetime.timedelta()))
            for path, left in files:
                try:
                    stored = self._read(path.name, x509.SubjectAlternativeName)
                    if stored and _ends(stored) - now > left:
                        context = fresh()
                        context.load_cert_chain(path)
                        for name in stored.names:
                            found.setdefault(str(name.value), context)
                except OSError as error:  # Another program has it, or it doesn't fit its key. That must not cost the camera.
                    self.log("camera-certificate-unusable", level="warn", reason=str(error), file=path.name)
        return found

    def trusted_name(self):
        """The name of this PC that phones trust as it is, or nothing."""
        return self.tailnet[0]

    def ask_tailscale(self):
        """Tailscale can give this PC a name with a real certificate. It takes its time, so this belongs into a thread of its own.
        True if something is new, None if it should be asked again soon."""
        before, program, name, hint, soon = self.tailnet, tailscale(), "", "", False
        try:
            told = json.loads(_run(program, 4, "status", "--json", "--peers=false")) if program else {}
            if told.get("BackendState") == "Running":
                called, names = told["Self"]["DNSName"].rstrip(".").lower(), told.get("CertDomains") or ()
                name, hint = called if called in names else "", "" if names else HINT
            if name:  # It has one ready and renews it by itself. Only the first one is made while we wait.
                issued = _run(program, 60, "cert", "--cert-file=-", "--key-file=-", name)
                _parse(issued, x509.SubjectAlternativeName)
                _write_private(self.folder / "tailnet.pem", issued)
        except subprocess.TimeoutExpired:
            soon = True
        except (OSError, ValueError, LookupError, TypeError, AttributeError, x509.ExtensionNotFound) as error:
            self.log("tailscale-no-certificate", level="warn", reason=str(error).replace(name or NOBODY, "***"))
        stored = name and self._read("tailnet.pem", x509.SubjectAlternativeName)  # The one from before does, too, while it lasts.
        fits = stored and name in stored.names.get_values_for_type(x509.DNSName) and _ends(stored) > _now()
        self.tailnet, self.hint = (name, stored.data) if fits else ("", b""), hint
        return None if soon else self.tailnet != before

    def drop_unsigned(self):
        """A phone that gets the profile must not be asked any more. So nobody is shown a certificate again that this root did not
        sign. True if there was one."""
        with self.lock:
            root = self._read("root.pem", x509.NameConstraints)
            chain = root.certificate.public_bytes(Encoding.PEM) if root else b""
            unsigned = [path for path in self._earlier() if not path.read_bytes().endswith(chain)]
            for path in unsigned:
                path.unlink()
        return bool(unsigned)

    def profile(self):
        """What an iPhone installs to trust this PC, or nothing before the first start of the camera."""
        with self.lock:
            root = self._read("root.pem", x509.NameConstraints)
        if not root:
            return b""
        der, [name] = root.certificate.public_bytes(Encoding.DER), root.certificate.subject
        # A profile takes the place of one with the same identifier. Every root of this PC has the same, another PC has another.
        this_pc = "app.thirdhand.camera." + hashlib.sha256(name.value.encode()).hexdigest()[:12]

        def payload(kind, identifier, title, **more):
            return {"PayloadType": kind, "PayloadVersion": 1, "PayloadIdentifier": identifier, "PayloadDisplayName": title,
                    "PayloadUUID": str(uuid.uuid5(uuid.NAMESPACE_URL, identifier + der.hex())).upper(), **more}

        return plistlib.dumps(payload(
            "Configuration", this_pc, "Third Hand camera", TargetDeviceType=1,  # An iPhone or iPad. Without it iOS asks.
            PayloadDescription="Lets this phone open the camera page of your own PC without a warning. "
                               "It counts for your own network only, never for a website.",
            PayloadContent=[payload("com.apple.security.root", this_pc + ".root", name.value,
                                    PayloadCertificateFileName="third-hand.cer", PayloadContent=der)]))

    def _earlier(self):
        return sorted(self.folder.glob("before-[0-9][0-9][0-9][0-9].pem"))

    def _keep(self):
        paths = self._earlier()
        publish(self.folder / "certificate.pem", self.folder / f"before-{int(paths[-1].stem[7:]) + 1 if paths else 1:04d}.pem")
        for path in paths[:1 - EARLIER]:
            path.unlink()

    def _root(self, names, now):
        """Every phone has to learn a new one by hand, so it is made once and stays, whatever this PC is called later."""
        known = self._read("root.pem", x509.NameConstraints)
        if known and _ends(known) - now > LEFT:
            return known
        damaged = (self.folder / "root.pem").exists()
        self.log("camera-root", reason="it ends" if known else "damaged" if damaged else "the first start of the camera")
        pc = names[0].partition(".")[0] if names else "this PC"
        # What has no limit of its kind is allowed. So websites and mail have one each, even if nothing can fit it.
        limits = [x509.DNSName(next(filter(LOCAL.fullmatch, names), NOBODY)), x509.RFC822Name(NOBODY), *map(x509.IPAddress, HOME)]
        _write_private(self.folder / "root.pem", _sign(
            f"Third Hand on {pc}".encode()[:64].decode("utf-8", "ignore"), None, now, now + datetime.timedelta(days=ROOT_DAYS),
            (x509.BasicConstraints(ca=True, path_length=0), True), (_usage(key_cert_sign=True), True),
            (x509.NameConstraints(limits, None), True)))
        return self._read("root.pem", x509.NameConstraints)

    def _read(self, name, kind):
        """What stands in this file, or nothing if there is none. One that is only busy raises OSError, so nobody replaces it."""
        try:
            return _parse((self.folder / name).read_bytes(), kind)
        except FileNotFoundError:
            return None
        except (ValueError, x509.ExtensionNotFound) as error:
            self.log("camera-certificate-damaged", level="warn", reason=str(error), file=name)
            return None


def tailscale():
    """Its program, if this PC has it. On Windows a search by name would begin in the folder where Third Hand was opened."""
    if os.name != "nt":
        return shutil.which("tailscale")
    folder = os.environ.get("ProgramW6432") or os.environ.get("ProgramFiles") or "C:/Program Files"
    program = Path(folder, "Tailscale", "tailscale.exe")
    return program if program.is_file() else None


def _run(program, seconds, *what):
    done = subprocess.run([str(program), *what], capture_output=True, stdin=subprocess.DEVNULL, timeout=seconds,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if done.returncode:
        raise ValueError(done.stderr.decode("utf-8", "replace").strip()[-200:] or f"It ended with {done.returncode}.")
    return done.stdout


def _parse(data, kind):
    certificate = x509.load_pem_x509_certificate(data)
    names = certificate.extensions.get_extension_for_class(kind).value
    return Stored(load_pem_private_key(data, None), certificate, names, data)


def _sign(name, root, now, ends, *extensions):
    """A new key and its certificate, as they stand in a file. Without a root it is one, and signs itself."""
    key, subject = ec.generate_private_key(ec.SECP256R1()), x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    signer = root.key if root else key
    made = (x509.CertificateBuilder().subject_name(subject).issuer_name(root.certificate.subject if root else subject)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(ends)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(signer.public_key()), False))
    for extension, critical in extensions:
        made = made.add_extension(extension, critical)
    return (key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
            + made.sign(signer, hashes.SHA256()).public_bytes(Encoding.PEM))


def _usage(**on):
    return x509.KeyUsage(**{**dict.fromkeys((
        "digital_signature", "content_commitment", "key_encipherment", "data_encipherment", "key_agreement", "key_cert_sign",
        "crl_sign", "encipher_only", "decipher_only"), False), **on})


def _now():
    return datetime.datetime.now(datetime.timezone.utc)


def _ends(stored):
    """Older versions of the package only have the time without a zone."""
    ends = getattr(stored.certificate, "not_valid_after_utc", None)
    return ends or stored.certificate.not_valid_after.replace(tzinfo=datetime.timezone.utc)
