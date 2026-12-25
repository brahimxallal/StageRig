"""Everything about songs that lasts: recordings, versions, charts, the player's own chords and setlists.

A saved song opens from the index, one chart file and one WAV. Nothing here needs the add-on or the internet.
The layout under the root folder:

    library.json        the index, the only file that points at the others, so it is written last
    charts/<12 hex>.json    one chart per file, named after its content, never changed
    edits/<12 hex>.json     the player's chords and key, one file per recording
    library.lock        held by the running Third Hand
"""

import bisect
import copy
import difflib
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import struct
import sys
import threading
import time
import unicodedata
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from chords import QUAL, names

FORMAT = 1
CHART_FORMAT = 1
PAGE_FORMAT = 2
RATE = 44100
STEMS = ("bass", "drums", "guitar", "keys", "vocals")
def own_folder(place, old="StageRig", new="Third Hand"):
    """Our folder in the player's Music or Videos, or on a drive. Until version 2.0 this was called StageRig. A place that
    has only that folder keeps it, because Live sets and the song list point into it."""
    return place / (old if (place / old).is_dir() and not (place / new).is_dir() else new)


WAV_NAME = re.compile(r"StageRig-[0-9a-f]{12}\.wav")
CHART_NAME = re.compile(r"[0-9a-f]{12}\.json")
SOURCE = re.compile(r"yt:[A-Za-z0-9_-]{11}|file:[0-9a-f]{12}")
RECORDING_ID = re.compile(r"s_[0-9a-f]{12}")
VERSION_ID = re.compile(r"r_[0-9a-f]{12}")
EDIT_ID = re.compile(r"e_[0-9a-f]{8}")
LIST_ID = re.compile(r"l_[0-9a-f]{8}")
ITEM_ID = re.compile(r"i_[0-9a-f]{8}")
MAX_INDEX = 20_000_000
MAX_CHART = 2_000_000
MAX_LISTS = 50
MAX_ITEMS = 200
MAX_UNDO = 20
MAX_SEARCHES = 500
MAX_WANTS = 8
CACHE_LIMIT = 4_000_000_000
MADE_KEYS = ("offset", "downbeat", "meter", "factor", "bpm", "lock", "pitch", "mute", "renderer")
DRAFT = 9999  # Stands where the number of the renderer is, for a song that nobody has listened to yet.
DRAFTED = "This song is still being analyzed. Correct it when it is ready."
CHANGED = "This song changed. Tap the chord again."
NEWER = "Your songs were saved by a newer Third Hand. Update Third Hand to change them."
IN_USE = "Third Hand is already running on this PC."
NO_FOLDER = "The PC can't open Third Hand's folders for songs. Check the drive with your Music folder, then restart Third Hand."
REBUILT = "The song list was damaged and has been rebuilt. Your lists are missing."
OUTDATED = "The list changed meanwhile. Check it before you undo."


class Bad(ValueError):
    """Data from a file or a worker that is not what it says."""


class Halt(Exception):
    """The caller no longer wants the work."""


# --- Writing files ---
def publish(part, target):
    """os.replace that waits out antivirus and backup tools, which hold a file open for a moment on Windows."""
    for attempt in range(8):
        try:
            os.replace(part, target)
            return
        except PermissionError:
            if attempt == 7:
                raise
            time.sleep(min(0.05 * (attempt + 1), 0.5))


def write_file(path, data):
    """Write beside the final place, flush to disk, then rename."""
    path = Path(path)
    part = path.parent / ("." + secrets.token_hex(6) + ".part")
    try:
        with open(part, "xb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        publish(part, path)
    finally:
        if os.path.exists(part):
            os.remove(part)


def atomic_write_json(path, obj):
    """A JSON file a person may read. Either the old or the new content is there, never half."""
    write_file(path, json.dumps(obj, indent=2, ensure_ascii=False).encode("utf-8"))


def read_json(path, limit):
    with open(path, "rb") as f:
        data = f.read(limit + 1)
    if len(data) > limit:
        raise Bad("too large")
    return parse_json(data)


def parse_json(data):
    def refuse(_):
        raise Bad("not a number")

    try:
        return json.loads(data.decode("utf-8"), parse_constant=refuse)
    except RecursionError:
        raise Bad("too deep") from None


def file_hash(path, go=lambda: True):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            if not go():
                raise Halt
            data = f.read(1 << 20)
            if not data:
                return digest.hexdigest()
            digest.update(data)


def wav_frames(path):
    """Frames of the only kind of WAV Third Hand writes. ValueError for anything else."""
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        head = f.read(44)
    if len(head) != 44:
        raise ValueError("Not a Third Hand WAV.")
    riff, total, wave, fmt, n, tag, channels, rate, _, align, bits, data, length = struct.unpack(
        "<4sI4s4sIHHIIHH4sI", head
    )
    if (riff, wave, fmt, n, tag, channels, rate, align, bits, data) != (
        b"RIFF", b"WAVE", b"fmt ", 16, 1, 2, RATE, 4, 16, b"data"
    ) or (total != size - 8 or length != size - 44 or length % 4 or not RATE <= length // 4 <= RATE * 900):
        raise ValueError("Not a Third Hand WAV.")
    return length // 4


# --- Identities ---
def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def mark(prefix, value, size=12):
    return prefix + hashlib.sha256(canonical(value)).hexdigest()[:size]


def recording_id(source, frames, print_):
    return mark("s_", {"source": source, "frames": frames, "print": print_})


def same_recording(a, b):
    """Is this fetch of a source still the content we know? An unheard print counts as the same."""
    if a["source"] != b["source"]:
        return False
    if not a.get("print") or not b.get("print"):
        return True
    far = sum(abs(x - y) for x, y in zip(a["print"], b["print"])) / len(a["print"])
    return abs(a["frames"] - b["frames"]) <= 4410 and far <= 3


def want(raw):
    """The player's wish in one form. None means: let the analysis decide. ValueError with a sentence."""

    def number(value, low, high, digits, sentence):
        if type(value) not in (int, float) or not low <= value <= high:
            raise ValueError(sentence)
        return round(float(value), digits)

    raw = {} if raw is None else raw
    if not isinstance(raw, dict):
        raise ValueError("Choose again.")
    mute = raw.get("mute", [])
    if not isinstance(mute, list) or any(m not in STEMS for m in mute):
        raise ValueError("Choose instruments from the list.")
    pitch, factor = raw.get("pitch", 0), raw.get("factor", 1)
    if type(pitch) is not int or not -12 <= pitch <= 12:
        raise ValueError("Choose a pitch between -12 and +12.")
    if type(factor) not in (int, float) or factor not in (0.5, 1, 2):
        raise ValueError("Choose half, normal or double tempo.")
    lock = raw.get("lock", True)
    if type(lock) is not bool:
        raise ValueError("Choose again.")
    bpm, beat, meter = raw.get("bpm"), raw.get("downbeat"), raw.get("meter")
    if meter is not None:
        if (
            not isinstance(meter, list)
            or len(meter) != 2
            or any(type(n) is not int for n in meter)
            or not 1 <= meter[0] <= 12
            or meter[1] not in (2, 4, 8)
        ):
            raise ValueError("Choose a time signature from the list.")
        meter = list(meter)
    return {
        "offset": number(raw.get("offset", 0), 0, 899, 3, "Choose a start time under 15 minutes."),
        "downbeat": None if beat is None else number(beat, 0, 899, 3, "Choose a first beat under 15 minutes."),
        "bpm": None if bpm is None else number(bpm, 20, 300, 2, "Set the tempo between 20 and 300 BPM."),
        "factor": float(factor),
        "lock": lock,
        "meter": meter,
        "pitch": pitch,
        "mute": sorted(set(mute)),
    }


def clean_made(raw):
    """What the worker really did: a wish with nothing left open, plus the renderer number."""
    if not isinstance(raw, dict):
        raise Bad("made")
    out = want({k: raw.get(k) for k in MADE_KEYS[:-1]})
    if None in (out["downbeat"], out["bpm"], out["meter"]):
        raise Bad("made")
    out["renderer"] = whole(raw.get("renderer"), 1, 9999)
    return out


def version_id(recording, made):
    return mark("r_", dict({k: made[k] for k in MADE_KEYS}, recording=recording))


# --- A draft: the recording as it came, to play before its beats and chords are known ---
def draft(offset, seconds):
    """(made, chart) of a recording that plays from offset on. At 120 BPM every second has two beats, so what is known about
    a second is known about a beat."""
    made = {"offset": offset, "downbeat": 0.0, "meter": [4, 4], "factor": 1.0, "bpm": 120.0, "lock": False, "pitch": 0,
            "mute": [], "renderer": DRAFT}
    return made, {"tier": "fast", "bpm": 120.0, "meter": [4, 4], "beats": round(seconds * 2, 4), "start": 0.0, "lock": False,
                  "tonic": 0, "mode": "major", "map": [[0.0, 0.0]], "sections": [], "chords": []}


def is_draft(version):
    return version["made"]["renderer"] == DRAFT


def laid(chart, beats):
    """The chart of the finished song in the beats of its draft, which has so many of them."""
    def at(beat):
        return min(beats, max(0.0, round(2 * to_seconds(chart, beat), 4)))

    def rows(old):
        return [[at(r[0]), at(r[1]), *r[2:]] for r in old if at(r[0]) < at(r[1])]

    return dict(chart, bpm=120.0, beats=beats, start=at(chart["start"]), lock=False, chords=rows(chart["chords"]),
                sections=rows(chart["sections"]), map=[[round(2 * s, 4), s] for _, s in chart["map"] if 2 * s <= beats])


# --- Checking what comes from files and the worker ---
def need(ok):
    if not ok:
        raise Bad("This data is damaged.")


def words(value, size, empty=True):
    need(isinstance(value, str) and len(value) <= size and value.isprintable() and (empty or value.strip()))
    return " ".join(value.split())


def whole(value, low, high):
    need(type(value) is int and low <= value <= high)
    return value


def real(value, low, high):
    need(type(value) in (int, float) and low <= value <= high)
    return float(value)


def check_chart(raw):
    """Check every value of a chart and return a clean copy."""
    need(isinstance(raw, dict) and raw.get("tier") in ("fast", "pro"))
    meter = raw.get("meter")
    need(isinstance(meter, list) and len(meter) == 2 and all(type(n) is int for n in meter))
    need(1 <= meter[0] <= 12 and meter[1] in (2, 4, 8))
    beats, bpm = real(raw.get("beats"), 4, 12000), real(raw.get("bpm"), 20, 300)
    start = real(raw.get("start"), 0, beats)
    need(raw.get("mode") in ("major", "minor") and type(raw.get("lock")) is bool and start < beats)
    chords, at = [], start
    need(isinstance(raw.get("chords"), list) and len(raw["chords"]) <= 4000)
    for row in raw["chords"]:
        need(isinstance(row, list) and len(row) == 6 and isinstance(row[4], str) and row[4] in QUAL)
        a, b = real(row[0], 0, beats + 1), real(row[1], 0, beats + 1)
        need(abs(a - at) < 0.02 and b > a)
        chords.append([a, b, whole(row[2], -2, 11), whole(row[3], -2, 11), row[4], round(real(row[5], 0, 1), 2)])
        at = b
    sections, at = [], -1.0
    need(isinstance(raw.get("sections"), list) and len(raw["sections"]) <= 64)
    for row in raw["sections"]:
        need(isinstance(row, list) and len(row) == 3)
        a, b = real(row[0], 0, beats + 1), real(row[1], 0, beats + 1)
        need(a >= at and b > a)
        sections.append([a, b, words(row[2], 40)])
        at = b - 0.02
    grid, last = [], (-1.0, -1.0)
    need(isinstance(raw.get("map"), list) and 1 <= len(raw["map"]) <= 4000)
    for row in raw["map"]:
        need(isinstance(row, list) and len(row) == 2)
        a, b = real(row[0], 0, beats + 64), real(row[1], 0, 1800)
        need(a > last[0] and b > last[1])
        last = (a, b)
        grid.append([a, b])
    return {
        "tier": raw["tier"],
        "analysis": whole(raw.get("analysis", 1), 1, 9999),
        "bpm": round(bpm, 2),
        "meter": list(meter),
        "beats": beats,
        "start": start,
        "lock": raw["lock"],
        "drift_ms": real(raw.get("drift_ms", 0), 0, 1e7),
        "tonic": whole(raw.get("tonic"), 0, 11),
        "mode": raw["mode"],
        "map": grid,
        "sections": sections,
        "chords": chords,
    }


def check_edit(raw):
    need(isinstance(raw, dict) and EDIT_ID.fullmatch(str(raw.get("id"))) and str(raw.get("quality")) in QUAL)
    at, until = real(raw.get("at"), 0, 1800), real(raw.get("until"), 0, 1800)
    need(until > at)
    return {
        "id": raw["id"],
        "at": at,
        "until": until,
        "beats": real(raw.get("beats"), 0.25, 12000),
        "root": whole(raw.get("root"), -1, 11),
        "bass": whole(raw.get("bass"), -1, 11),
        "quality": raw["quality"],
        "made": whole(raw.get("made"), 0, 4_000_000_000),
    }


def check_doc(raw):
    """What one edits file holds for its recording: {"edits": [...], "key": [tonic, mode] or None}."""
    need(isinstance(raw, dict) and isinstance(raw.get("edits"), list) and len(raw["edits"]) <= 2000)
    key = raw.get("key")
    if key is not None:
        need(isinstance(key, list) and len(key) == 2 and key[1] in ("major", "minor"))
        key = [whole(key[0], 0, 11), key[1]]
    return {"edits": [check_edit(e) for e in raw["edits"]], "key": key}


def check_recording(raw):
    need(isinstance(raw, dict) and SOURCE.fullmatch(str(raw.get("source"))))
    print_ = raw.get("print") or []
    need(isinstance(print_, list) and len(print_) in (0, 64))
    return {
        "source": raw["source"],
        "title": words(raw.get("title"), 120, False),
        "artist": words(raw.get("artist"), 120),
        "upload": words(raw.get("upload", ""), 200),
        "seconds": real(raw.get("seconds", 0), 0, 1800),
        "frames": whole(raw.get("frames", 0), 0, RATE * 1800),
        "print": [whole(n, 0, 100) for n in print_],
        "added": whole(raw.get("added", 0), 0, 4_000_000_000),
    }


def clean_text(value, size):
    """A name from outside as one printable line."""
    return " ".join("".join(c if c.isprintable() else " " for c in str(value or "")).split())[:size].strip()


# --- Time and chords ---
def _between(rows, bpm, value, side):
    """Read the time map from beats to seconds (side 0) or back (side 1)."""
    other = 1 - side
    step = 60 / bpm if side == 0 else bpm / 60
    i = bisect.bisect_right([r[side] for r in rows], value) - 1
    if i < 0 or i >= len(rows) - 1:
        row = rows[0] if i < 0 else rows[-1]
        return row[other] + (value - row[side]) * step
    low, high = rows[i], rows[i + 1]
    return low[other] + (value - low[side]) * (high[other] - low[other]) / (high[side] - low[side])


def to_seconds(chart, beat):
    return _between(chart["map"], chart["bpm"], beat, 0)


def to_beat(chart, second):
    return _between(chart["map"], chart["bpm"], second, 1)


def place(chart, edit):
    """The beats a correction covers on this chart, or None when it does not fit its grid."""
    a, b = to_beat(chart, edit["at"]), to_beat(chart, edit["until"])
    x, y = round(a * 2) / 2, round(b * 2) / 2
    if abs(a - x) > 0.15 or abs(b - y) > 0.15 or y <= x:
        return None
    # Half and double tempo are the same music counted differently.
    if min(abs((y - x) - edit["beats"] * k) for k in (0.5, 1, 2)) > 0.26:
        return None
    return x, y


def merge(chart, edits):
    """The analysis with the player's chords over it.

    Returns (rows, left): rows are [start, end, root, bass, quality, flags], pitches of the recording;
    left are the corrections that do not fit this chart. Flags: 1 uncertain, 2 the player's own, 4 one did not fit.
    """
    rows, left = [[*r[:5], 1 if r[5] < 0.5 else 0] for r in chart["chords"]], []
    for edit in sorted(edits, key=lambda e: e["made"]):  # The newest wins where two overlap.
        spot = place(chart, edit)
        if spot is None:
            left.append(edit)
            continue
        a, b = max(spot[0], chart["start"]), min(spot[1], chart["beats"])
        if a >= b:
            continue
        out = []
        for r in rows:
            if r[1] <= a or r[0] >= b:
                out.append(r)
                continue
            if r[0] < a:
                out.append([r[0], a, *r[2:]])
            if r[1] > b:
                out.append([b, r[1], *r[2:]])
        out.append([a, b, edit["root"], edit["bass"], edit["quality"], 2])
        rows = sorted(out, key=lambda r: r[0])
    for edit in left:
        beat = min(max(to_beat(chart, edit["at"]), chart["start"]), chart["beats"] - 0.01)
        for r in rows:
            if r[0] <= beat < r[1]:
                r[5] |= 4
                break
    return rows, left


def shown_key(version, chart, doc):
    """(tonic, mode) as it sounds: the player's own key wins, the version's pitch change applies once."""
    tonic, mode = doc.get("key") or (chart["tonic"], chart["mode"])
    return (tonic + version["made"]["pitch"]) % 12, mode


def key_name(tonic, mode):
    return names(tonic, mode)[tonic] + ("m" if mode == "minor" else "")


def chart_key(chart, made):
    """The key as it sounds, "" while no chord is known."""
    return key_name((chart["tonic"] + made["pitch"]) % 12, chart["mode"]) if chart["chords"] else ""


def revision(version, record, doc):
    """One state of the chart a player sees, known without reading the chart file."""
    charts = version["charts"]
    return mark("", [charts.get("pro") or charts["fast"], doc, record["title"], record["artist"], PAGE_FORMAT], 10)


def page_chart(version, record, chart, edits):
    """The chart as a page shows it. version is the index record with its "id", edits the recording's corrections."""
    pitch, waits = version["made"]["pitch"], is_draft(version)
    rows, left = merge(chart, [] if waits else edits.get("edits", []))
    tonic, mode = shown_key(version, chart, edits)

    def up(pc):
        return pc if pc < 0 else (pc + pitch) % 12

    n, d = chart["meter"]
    bars = sorted(b[0] - a[0] for a, b in zip(chart["map"], chart["map"][1:])) if waits else []
    page = {
        "format": PAGE_FORMAT,
        "rendition": version["id"],
        "rev": revision(version, record, {"edits": edits.get("edits", []), "key": edits.get("key")}),
        **short(record["title"]),
        "full": record["title"],
        "artist": record["artist"],
        "tier": chart["tier"],
        "bpm": chart["bpm"],
        "meter": chart["meter"],
        "bar": round(bars[len(bars) // 2], 4) if bars else n * 4 / d,
        "pulse": n,
        "start": chart["start"],
        "end": chart["beats"],
        "lock": chart["lock"],
        "tonic": tonic,
        "mode": mode,
        "shift": pitch,
        "sections": chart["sections"],
        "chords": [[r[0], r[1], up(r[2]), up(r[3]), r[4], r[5]] for r in rows],
        "check": len(left),
        "draft": waits,
    }
    if not chart["lock"]:
        page["map"] = chart["map"]
    return page


# --- Sheets to print or to import in another app ---
def _bars(page):
    """Per section: name and a list of bars, each a list of one cell per pulse ("" = the chord goes on)."""
    bar, pulse = page["bar"], page["pulse"]
    notes = names(page["tonic"], page["mode"])

    def name(row):
        root, bass, quality = row[2], row[3], row[4]
        if root < 0:
            return "N.C."
        slash = "/" + notes[bass] if bass >= 0 and bass != root else ""
        return notes[root] + QUAL[quality] + slash

    sections = page["sections"] or [[page["start"], page["end"], "Song"]]
    out = []
    for start, end, title in sections:
        bars = []
        for k in range(max(1, int(round((end - start) / bar)))):
            low = start + k * bar
            cells = [""] * pulse
            for row in page["chords"]:
                if row[1] <= low + 1e-6 or row[0] >= low + bar - 1e-6:
                    continue
                cell = max(0, int((row[0] - low) / (bar / pulse) + 1e-6))
                cells[min(cell, pulse - 1)] = name(row)
            bars.append(cells)
        out.append((title, bars))
    return out


def sheet(page, kind):
    """"text" or "chordpro", four bars to a line."""
    head_key = key_name(page["tonic"], page["mode"])
    meter = "%d/%d" % tuple(page["meter"])
    tempo = "%g" % round(page["bpm"], 1)
    lines = []
    if kind == "chordpro":
        lines += ["{title: %s}" % page["full"].replace("}", ")")]
        if page["artist"]:
            lines += ["{artist: %s}" % page["artist"].replace("}", ")")]
        lines += ["{key: %s}" % head_key, "{tempo: %s}" % tempo, "{time: %s}" % meter]
    else:
        lines += [page["full"]] + ([page["artist"]] if page["artist"] else [])
        lines += ["Key %s, %s BPM, %s" % (head_key, tempo, meter)]
    for title, bars in _bars(page):
        lines.append("")
        if kind == "chordpro":
            label = title.replace('"', "'").replace("}", ")")
            lines.append('{start_of_grid shape="4x%d" label="%s"}' % (page["pulse"], label))
        else:
            lines.append(title)
        for i in range(0, len(bars), 4):
            row = bars[i : i + 4]
            if kind == "chordpro":
                text = "| " + " | ".join(" ".join(c or "." for c in cells) for cells in row) + " |"
            else:
                text = "| " + " | ".join("  ".join(c for c in cells if c).ljust(8) for cells in row) + " |"
            lines.append(text)
        if kind == "chordpro":
            lines.append("{end_of_grid}")
    return "\n".join(lines) + "\n"


# --- Finding songs ---
def fold(text):
    """The letters and digits of a title for comparing. Accents go, vowel signs of other scripts stay."""
    text = unicodedata.normalize("NFKD", str(text)).casefold().replace("&", " and ")
    out, accents = [], True
    for c in unicodedata.normalize("NFKD", text):
        kind = unicodedata.category(c)[0]
        if kind == "M":
            if accents:
                continue  # Latin, Greek, Cyrillic, Hebrew, Arabic: people type titles without these.
        elif c in "'\u2019\u2018\u02bc`\u00b4":
            continue
        else:
            accents = ord(c) < 0x700
        out.append(c if kind in "LNM" else " ")
    # A title made only of signs keeps them.
    return " ".join("".join(out).split()) or "".join(str(text).split())


NOISE = re.compile(
    r"\s*[(\[][^()\[\]]*\b(?:official|lyrics?|audio|video|visuali[sz]er|hd|hq|4k|mv|explicit|remaster(?:ed)?|topic"
    r"|clip officiel|videoclip)\b[^()\[\]]*[)\]]",
    re.I,
)
TAIL = re.compile(
    r"\s+[-–|]\s+(?:\d{4}\s+)?(?:digital\s+)?remaster(?:ed)?(?:\s+\d{4})?(?:\s+version)?$"
    r"|(?:\s+(?:[-–|]\s+)?(?:official (?:music |lyrics? )?(?:audio|video)|(?:with )?lyrics|hd|hq|4k))+$",
    re.I,
)
KEEP = ("live", "acoustic", "remix", "instrumental", "karaoke", "cover", "unplugged")
# Words that say which recording of a song it is.
KIND = r"\b(?:live|acoustic|acoustique|ac[uú]stic[oa]|remix|cover|instrumental|karaoke|unplugged|(?:en|ao|dal) vivo|en direct|en concert)\b"
# Behind a dash such a word comes first, and what follows is no name: "Live at the Fair", but not "Live Forever".
NOTE = re.compile(KIND + r"(?=\s*(?:$|[,;:/(\[–-])|\s+(?:at|by|from|in|on|of|à|au|aux|version|sessions?|video|audio|performance|\d|" + KIND + "))",
                  re.I)
# In a bracket it is about the recording, unless it belongs to a sentence: "We Live for Love", "Cover Me".
SAID = re.compile(r"\b(?:i|we|you|to) live\b|\blive (?:and|for|forever|it|like|my|your)\b|\bcover (?:me|you|up)\b", re.I)
GUEST = re.compile(r"(?<!\d)\s+(?:feat(?:uring)?|ft)\b\.?\s.*$", re.I)


def tidy(title, channel):
    """A song name for a stage list: (title, artist) from an upload title and its channel name."""
    title, channel = clean_text(title, 200), clean_text(channel, 200)
    artist = re.sub(r"\s*(?:-\s*Topic|VEVO|\bOfficial(?: Channel)?)$", "", channel, flags=re.I).strip()
    name = title
    for found in NOISE.findall(title):
        if not set(fold(found).split()) & set(KEEP):
            name = name.replace(found, "")
    name = TAIL.sub("", name).strip()
    parts = re.split(r"\s+[-–—|]\s+", name, maxsplit=1)
    if len(parts) == 2 and all(parts):
        left, right = parts
        a, b, c = fold(left), fold(right), fold(artist).replace(" ", "")
        if c and b.replace(" ", "") == c:
            name, artist = left, right
        elif not channel.endswith(" - Topic") and not NOTE.match(right):
            name, artist = right, left
        elif c and a.replace(" ", "") == c:
            name, artist = right, left
    name = " ".join(name.split()).strip(" -–|\"'“”") or title
    return name[:120].strip(), " ".join(artist.split())[:120].strip()


def short(title):
    """What is shown of a title: the name in one line, and in a word or two which recording of the song it is, such as "Live".
    The library keeps the whole title."""
    kinds = []

    def bracket(found):
        words = found.group(1)
        kind = [] if SAID.search(words) else re.findall(KIND, words, re.I)
        kinds.extend(kind)
        return "" if kind or GUEST.match(" " + words) else found.group()

    name = GUEST.sub("", re.sub(r"\s*[(\[]([^()\[\]]*)(?:[)\]]|$)", bracket, title))
    for dash in re.finditer(r"\s+[-–—|]\s+", name):
        if NOTE.match(name, dash.end()):
            kinds += re.findall(KIND, name[dash.end():], re.I)
            name = name[:dash.start()]
            break
    name = " ".join(name.split()).strip(" -–|")
    kind = " ".join(dict.fromkeys(k.lower() for k in kinds))
    return {"title": name, "kind": kind[:1].upper() + kind[1:]} if name else {"title": title, "kind": ""}


# Versions nobody wants unless they ask for them. The words of one line mean the same.
OTHER = (
    ("live", "concert", "en vivo", "ao vivo", "dal vivo", "en directo", "en direct"),
    ("cover", "tribute"),
    ("karaoke", "backing track", "instrumental", "playback", "minus one"),
    ("lesson", "tutorial", "how to play"),
    ("acoustic", "acustico", "acustica", "acoustique", "unplugged", "piano version"),
    ("remix", "sped up", "slowed", "reverb", "nightcore", "8d", "mashup"),
    ("1 hour", "10 hours", "loop", "full album"),
    ("reaction", "shorts", "teaser"),
)


# Words in a title that say nothing about which recording it is.
PLAIN = set("the a an of and official audio video lyric lyrics hd hq 4k remaster remastered version album single mono stereo "
            "original explicit topic".split())


def alike(asked, words):
    """How many of the asked words are there, from 0 to 1. A typing slip still counts."""
    near = [w in words or len(w) > 3 and bool(difflib.get_close_matches(w, words, 1, 0.84)) for w in asked]
    return sum(near) / len(near) if near else 0.0


def same_name(query, title, artist):
    """A whole title with its artist and a few typing slips. Short words, numbers and first letters must be right, because
    "Bad" is not "Ben" and "Part 2" is not "Part 3". When in doubt it is another song, and the internet knows which."""
    asked, title, artist = query.split(), title.split(), artist.split()

    def slip(a, b):
        return min(len(a), len(b)) > 4 and a[0] == b[0] and difflib.SequenceMatcher(None, a, b).ratio() >= 0.84

    def meant(word, words):  # "Closer" is not a slip of "Close".
        return any(word == w or slip(word, w) and not (word.startswith(w) or w.startswith(word)) for w in words)

    def by(word):
        return any(word == w or slip(word, w) for w in artist)

    return (len(query) >= 8 and all(meant(w, asked) for w in title) and all(meant(w, title) or by(w) for w in asked)
            and any(by(w) for w in asked) and 2 * sum(any(w == a or slip(w, a) for a in asked) for w in artist) >= len(artist))


def _count(text, group):
    return sum((" " + text + " ").count(" " + w + " ") for w in group)


def rank(text, entries):
    """The four recordings of a search result that fit a typed title best, as choices.

    The site has corrected the typing already, so its order counts. "song" marks the first hit of its music search.
    Many views and a verified channel tell the original from somebody's version of it.
    """
    query, best = fold(text), {}

    def near(e):
        return alike(query.split(), fold("%s %s" % (e.get("title"), e.get("channel") or e.get("uploader") or "")).split())

    # So many slips that no word fits anywhere: then only the site knows what was meant.
    fits = 0.7 * max(map(near, entries[:9]), default=0)
    for place, e in enumerate(entries[:9]):
        vid, length, title = e.get("id"), e.get("duration"), e.get("title")
        if (
            not isinstance(vid, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{11}", vid)
            or not isinstance(title, str)
            or not title
            or type(length) not in (int, float)
            or not 45 <= length <= 720
            or e.get("live_status") in ("is_live", "is_upcoming")
        ):
            continue
        artist = str(e.get("channel") or e.get("uploader") or "")
        label, like = fold(title + " " + artist), near(e)
        clean = artist.lower().endswith(" - topic") or "auto-generated by youtube" in str(e.get("description") or "").lower()
        name = re.split(r" (?:feat|ft) ", fold(title))[0].split()
        extra = [w for w in name if w not in PLAIN and not w.isdigit() and not alike([w], query.split())]
        views = e.get("view_count")
        views = math.log10(1 + views) if type(views) is int and views > 0 else 0
        score = 45 * like + (max(0, 40 - 15 * len(extra)) * clean + 35 * (e.get("song") is True)) * (like >= fits) - place
        score += 4 * min(9, views) + 20 * (e.get("channel_is_verified") is True and like >= fits)
        score += 25 * ("audio" in label.split() and "music video" not in label) + 10 * (120 <= length <= 420)
        score -= 20 * bool(re.search("official (music )?video", label))
        for group in OTHER:
            wanted, there = _count(query, group), _count(label, group)
            # A song called "Live Something" has the word twice in its live version.
            if wanted and there and not (there > wanted and any(query.startswith(w + " ") for w in group)):
                score += 85
            elif there:
                score -= 60
        best[vid] = (
            score,
            {"source": "yt:" + vid, "title": clean_text(title, 180), "artist": clean_text(artist, 120), "seconds": int(length)},
        )
    return [item for _, item in sorted(best.values(), key=lambda x: -x[0])[:4]]


def youtube_link(value):
    """(address, start in seconds) rebuilt from the ID. Never pass other addresses or options to the downloader."""
    error = "Paste a YouTube video or Shorts link."
    if not isinstance(value, str) or len(value) > 2048:
        raise ValueError(error)
    url = urlsplit(value.strip())
    query = parse_qs(url.query)
    host = url.netloc.lower()
    if url.scheme not in ("http", "https"):
        raise ValueError(error)
    if host == "youtu.be":
        vid = url.path.lstrip("/")
    elif host in ("youtube.com", "www.youtube.com", "music.youtube.com", "m.youtube.com") and url.path == "/watch":
        vid = query.get("v", [""])[0]
    elif host in ("youtube.com", "www.youtube.com", "music.youtube.com", "m.youtube.com") and url.path.startswith("/shorts/"):
        vid = url.path[8:]
    else:
        raise ValueError(error)
    if not re.fullmatch(r"[a-zA-Z0-9_-]{11}", vid):
        raise ValueError(error)
    stamp = (query.get("t") or query.get("start") or parse_qs(url.fragment).get("t") or ["0"])[0]
    parts = re.fullmatch(r"(?:(\d{1,3})h)?(?:(\d{1,3})m)?(?:(\d{1,4})s?)?", stamp)
    if not parts:
        raise ValueError("Check the video start time.")
    offset = sum(int(n or 0) * m for n, m in zip(parts.groups(), (3600, 60, 1)))
    if offset >= 900:
        raise ValueError("Choose a video under 15 minutes.")
    return "https://www.youtube.com/watch?v=" + vid, offset


# --- Space on the PC ---
def space_needed(kind, frames=None):
    """Free bytes a piece of work needs where it writes. frames = length of the recording, 5 minutes if unknown."""
    frames = frames or RATE * 300
    if kind == "studio":
        return 1_000_000_000
    if kind in ("song", "separate"):  # in the cache
        return max(250_000_000, frames * (48 if kind == "separate" else 12) + 200_000_000)
    if kind == "output":
        return frames * 4 + 200_000_000
    raise ValueError("unknown work")


def free_space(path):
    path = Path(path)
    while not path.exists() and path != path.parent:
        path = path.parent
    return shutil.disk_usage(str(path)).free


def require_space(path, size, free=free_space):
    if free(path) < size:
        megabytes = -(-size // 50_000_000) * 50
        raise ValueError("Free at least %d MB on the PC, then tap Try again." % megabytes)


def folder_size(path):
    total = 0
    for folder, _, files in os.walk(str(path)):
        for name in files:
            try:
                total += os.lstat(os.path.join(folder, name)).st_size
            except OSError:
                pass
    return total


def tidy_cache(cache, scratch, output, pinned=(), protected=(), enough=None, now=None):
    """Delete what can be made again, oldest use first. Returns the bytes freed.

    cache holds one folder per recording ID. pinned (rows of the open setlist) go last and only when enough()
    is still false; protected (Active, Next, the job, songs in the Live Set) are never touched. Without
    enough, everything that can be made again for songs that are not pinned goes (the "Clear temporary files" button).
    """
    freed = 0
    now = time.time() if now is None else now

    def drop(path):
        nonlocal freed
        try:
            size = os.lstat(path).st_size
            os.remove(path)
            freed += size
        except OSError:
            pass

    def old(path):
        try:
            return now - os.lstat(path).st_mtime > 86400
        except OSError:
            return False

    cache, scratch, output = Path(cache), Path(scratch), Path(output)
    for path in list(scratch.glob("*")) if scratch.is_dir() else []:
        if path.is_dir():
            shutil.rmtree(str(path), ignore_errors=True)
        else:
            drop(path)
    for path in cache.glob("*/*") if cache.is_dir() else []:
        if path.name in ("data.npy", "stems.tmp") or (path.name.endswith((".part", ".done")) and old(path)):
            drop(path)  # Also a separation that nobody went on with.
    for path in output.glob(".*.part") if output.is_dir() else []:
        if re.fullmatch(r"\.[0-9a-f]{12}\.part", path.name) and old(path):
            drop(path)

    def used(folder):
        try:
            return max(os.lstat(p).st_mtime for p in folder.iterdir())
        except (OSError, ValueError):
            return 0

    folders = [p for p in cache.glob("s_*") if p.is_dir() and p.name not in protected] if cache.is_dir() else []
    folders.sort(key=used)
    rounds = [(False, "stems.npy"), (False, "source.npy")]
    if enough is not None:
        rounds += [(True, "stems.npy"), (True, "source.npy")]
    for keep, name in rounds:
        for folder in folders:
            if (folder.name in pinned) != keep:
                continue
            if enough is not None and enough():
                return freed
            drop(folder / name)
    return freed


# --- The songs of the old Song tab ---
def from_schema_2(chart, grid, options):
    """A chart of the old cache as a format 1 chart. Its chords sound at the old pitch change."""
    try:
        meter = int(chart["time_signature"][0])
        bpm = float(chart["bpm"])
        pitch = int(options.get("pitch", 0))
        beats = float(chart["total_beats"])
        lock = bool(chart.get("grid_locked", options.get("grid_lock", True)))
        drift = float(chart.get("original_drift_ms", 0) or 0)

        def back(pc):
            return pc if pc < 0 else (pc - pitch) % 12

        first = float(grid.get("downbeat", 0))
        if not lock or drift <= 15:  # The audio was not stretched: one straight line from the first beat.
            bars = int(beats // meter)
            rows = [[meter * (i + 1), round(first + i * meter * 60 / bpm, 4)] for i in range(max(2, bars))]
        else:
            marks = grid["beats"][::meter]
            rows = [[meter * (i + 1), round(float(t), 4)] for i, t in enumerate(marks)]
        chords, at = [], float(chart["count_in_beats"])
        for c in chart["chords"]:
            end = float(c["beat_end"])
            if end <= at:
                continue
            quality = c["quality"] if c.get("quality") in QUAL else "maj"
            chords.append(
                [at, end, back(int(c["root_pc"])), back(int(c["bass_pc"])), quality,
                 min(1.0, max(0.0, float(c.get("confidence", 0))))]
            )
            at = end
        return check_chart(
            {
                "tier": "pro" if chart.get("tier") == "pro" else "fast",
                "bpm": bpm,
                "meter": [meter, 4],
                "beats": beats,
                "start": float(chart["count_in_beats"]),
                "lock": lock,
                "drift_ms": drift,
                "tonic": back(int(chart["key"]["tonic_pc"])),
                "mode": "minor" if chart["key"]["mode"] == "minor" else "major",
                "map": rows,
                "sections": [
                    [float(s["beat_start"]), min(float(s["beat_end"]), beats), clean_text(s.get("name"), 40)]
                    for s in chart.get("sections", [])
                ],
                "chords": chords,
            }
        )
    except (KeyError, TypeError, IndexError, AttributeError, ZeroDivisionError, OverflowError) as e:
        raise Bad("old chart: %s" % type(e).__name__) from None


# --- The library itself ---
def _lock_file(path):
    """An open file that only one Third Hand can hold, or None."""
    f = open(path, "a+b")
    try:
        if sys.platform == "win32":
            import msvcrt

            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f


def _empty():
    return {
        "stagerig_library": FORMAT, "saved": 0, "alone": False, "advance": False, "current": "", "lists": [],
        "recordings": {}, "versions": {}, "searches": {}, "setlists": {}, "old": [],
    }


def _first_list(data):
    """There is always a setlist to put songs in. Returns its ID."""
    lid = "l_" + secrets.token_hex(4)
    data["setlists"][lid] = {"name": "My songs", "items": []}
    data["lists"].append(lid)
    data["current"] = lid
    return lid


class Library:
    """One writer at a time holds self.files; self.lock guards the dictionaries for microseconds only.

    So version(), by_file() and the other memory methods are safe while rig.lock is held.
    """

    def __init__(self, root, output, clock=time.time):
        self.root, self.output, self.clock = Path(root), Path(output), clock
        self.files = threading.RLock()
        self.lock = threading.Lock()
        self.data = _empty()
        self.corrections = {}  # recording ID -> {"edits": [...], "key": ...}
        self.looks = {}  # version ID -> "missing", "changed" or "damaged", from the last look at the disk
        self.pages = {}  # (version ID, rev) -> page chart, the last 8
        self.opened = False
        self.read_only = False
        self.new = False  # This is the first start: nobody has a setlist yet.
        self.trouble = ""
        self.changes = 0  # counts changes since the start, for the pages
        self.undos = []  # (number, setlist, sentence, step back), the newest last. Gone when Third Hand closes
        self._undone = 0
        self._held = None
        self._dirty = 0.0
        self._index = None

    # --- Opening and saving ---
    def open(self):
        if self.opened:  # Without waiting for a writer.
            return True
        with self.files:
            if self.opened:
                return True
            why = IN_USE
            try:
                for folder in (self.root / "charts", self.root / "edits", self.output):
                    folder.mkdir(parents=True, exist_ok=True)
                self._held = _lock_file(self.root / "library.lock")
            except OSError:
                self._held, why = None, NO_FOLDER
            if self._held is None:
                self.read_only, self.trouble = True, why
            data, rebuilt, damaged = self._load()
            docs = self._load_edits()
            if not data["lists"]:
                _first_list(data)
            with self.lock:
                self.data, self.corrections = data, docs
                self.opened = True
                self._index = None
            if rebuilt:
                self.trouble = REBUILT
            if (rebuilt or damaged or self.new) and not self.read_only:
                self._write()
            return True

    def _load(self):
        """(index, rebuilt, damaged)."""
        found = False
        for name in ("library.json", "library.json.bak"):
            path = self.root / name
            try:
                raw = read_json(path, MAX_INDEX)
                number = raw["stagerig_library"]
                if type(number) is not int or number < 1:
                    raise Bad("format")
                data = self._clean(raw)
            except FileNotFoundError:
                continue
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                found = True
                continue
            if number > FORMAT:
                self.read_only, self.trouble = True, NEWER
            elif name == "library.json" and not self.read_only:
                self._backup()
            return data, False, name != "library.json"
        if found or any((self.root / "charts").glob("*.json")):
            return self._rebuild(), True, True
        self.new = True
        return _empty(), False, False

    def _backup(self):
        path, copy_ = self.root / "library.json", self.root / "library.json.bak"
        try:
            data = path.read_bytes()
            if not copy_.exists() or copy_.read_bytes() != data:
                write_file(copy_, data)
        except OSError:
            pass

    def _clean(self, raw):
        """The index with every entry checked. One bad entry never blocks another song."""
        data = _empty()
        for key in ("recordings", "versions", "searches", "setlists"):
            if not isinstance(raw.get(key), dict):
                raise Bad(key)
        for rid, record in raw["recordings"].items():
            try:
                need(RECORDING_ID.fullmatch(rid))
                data["recordings"][rid] = check_recording(record)
            except (ValueError, TypeError, AttributeError):
                pass
        for vid, v in raw["versions"].items():
            try:
                wav = v["wav"]
                need(VERSION_ID.fullmatch(vid) and v["recording"] in data["recordings"] and WAV_NAME.fullmatch(wav["name"]))
                charts = {t: v["charts"].get(t, "") for t in ("fast", "pro")}
                need(all(not n or CHART_NAME.fullmatch(n) for n in charts.values()) and any(charts.values()))
                data["versions"][vid] = {
                    "recording": v["recording"],
                    "made": clean_made(v["made"]),
                    "wants": [w for w in v.get("wants", []) if isinstance(w, str)][-MAX_WANTS:],
                    "wav": {
                        "name": wav["name"],
                        "size": whole(wav["size"], 0, 1 << 40),
                        "frames": whole(wav["frames"], 0, RATE * 1800),
                        "sha256": words(wav["sha256"], 64),
                        "mtime_ns": whole(wav.get("mtime_ns", 0), 0, 1 << 70),
                        "checked": whole(wav.get("checked", 0), 0, 4_000_000_000),
                    },
                    "charts": charts,
                    "key": words(v.get("key", ""), 8),
                    "used": whole(v.get("used", 0), 0, 4_000_000_000),
                    "damaged": v.get("damaged") is True,
                    "review": whole(v.get("review", 0), 0, 2000),
                }
            except (ValueError, KeyError, TypeError, AttributeError):
                pass
        for text, s in raw["searches"].items():
            if isinstance(s, dict) and s.get("recording") in data["recordings"] and isinstance(s.get("choices"), list):
                data["searches"][text] = {
                    "recording": s["recording"], "version": str(s.get("version", "")),
                    "explicit": s.get("explicit") is True, "at": int(s.get("at", 0) or 0), "choices": s["choices"][:4],
                }
        for lid, entry in raw["setlists"].items():
            try:
                need(LIST_ID.fullmatch(lid))
                items = [self._item(i, i["id"]) for i in entry["items"][:MAX_ITEMS]]
                data["setlists"][lid] = {"name": words(entry["name"], 60, False), "items": items}
                if isinstance(entry.get("from"), dict):
                    data["setlists"][lid]["from"] = entry["from"]
            except (ValueError, KeyError, TypeError, AttributeError):
                pass
        data["lists"] = [i for i in raw.get("lists", []) if i in data["setlists"]]
        data["lists"] += [i for i in data["setlists"] if i not in data["lists"]]
        current = raw.get("current")
        data["current"] = current if current in data["setlists"] else (data["lists"] + [""])[0]
        data["alone"], data["advance"] = raw.get("alone") is True, raw.get("advance") is True
        data["old"] = [n for n in raw.get("old", []) if isinstance(n, str)]
        data["saved"] = int(raw.get("saved", 0) or 0)
        return data

    def _item(self, raw, item_id=""):
        wish = raw.get("want")
        recording, version = raw.get("recording") or "", raw.get("version") or ""
        need(not recording or RECORDING_ID.fullmatch(recording))
        need(not version or VERSION_ID.fullmatch(version))
        need(not item_id or ITEM_ID.fullmatch(item_id))
        source = raw.get("source") or ""
        need(not source or SOURCE.fullmatch(source))
        return {
            "id": item_id or "i_" + secrets.token_hex(4),
            "title": clean_text(raw.get("title"), 120),
            "artist": clean_text(raw.get("artist"), 120),
            "recording": recording,
            "version": version,
            "want": None if wish is None else want(wish),
            "text": clean_text(raw.get("text"), 200),  # What the player typed for it.
            "source": source,                          # The recording that was found or chosen.
            "get": whole(raw.get("get") or 0, 0, 1 << 53),  # When its download was asked for, in ms. 0: not wanted.
        }

    def _load_edits(self):
        docs = {}
        for path in (self.root / "edits").glob("*.json"):
            try:
                raw = read_json(path, MAX_CHART)
                rid = raw["recording"]
                need(RECORDING_ID.fullmatch(rid) and raw["stagerig_edits"] == 1)
                docs[rid] = check_doc(raw)
            except (OSError, ValueError, KeyError, TypeError):
                pass  # The file stays: a newer Third Hand may read it.
        return docs

    def _rebuild(self):
        """Every chart file holds enough to find its song again. Setlists cannot be rebuilt."""
        data = _empty()
        for path in sorted((self.root / "charts").glob("*.json")):
            try:
                raw = read_json(path, MAX_CHART)
                chart, made = check_chart(raw), clean_made(raw.get("made"))
                rid, name = raw.get("recording"), raw.get("audio")
                need(raw.get("stagerig_chart") == CHART_FORMAT and RECORDING_ID.fullmatch(str(rid)))
                need(WAV_NAME.fullmatch(str(name)))
                vid = version_id(rid, made)
                need(vid == raw.get("version"))
                record = data["recordings"].get(rid) or check_recording(
                    {
                        "source": raw.get("source"), "title": raw.get("title"), "artist": raw.get("artist"),
                        "frames": raw.get("frames"), "print": raw.get("print"),
                        "seconds": raw.get("frames", 0) / RATE,
                    }
                )
                data["recordings"][rid] = record
                version = data["versions"].get(vid)
                if version is None:
                    wav = {"name": name, "size": 0, "frames": 0, "sha256": "", "mtime_ns": 0, "checked": 0}
                    try:
                        target = self.output / name
                        wav["frames"] = wav_frames(target)
                        info = os.stat(target)
                        wav.update(size=info.st_size, mtime_ns=info.st_mtime_ns,
                                   sha256=file_hash(target), checked=int(self.clock()))
                    except (OSError, ValueError):
                        wav["frames"] = round(chart["beats"] * 60 / chart["bpm"] * RATE)
                        wav["size"] = wav["frames"] * 4 + 44
                    version = data["versions"][vid] = {
                        "recording": rid, "made": made, "wants": [], "wav": wav, "charts": {"fast": "", "pro": ""},
                        "key": chart_key(chart, made), "used": 0, "damaged": False, "review": 0,
                    }
                version["charts"][chart["tier"]] = path.name
            except (OSError, ValueError, TypeError, AttributeError):
                pass
        return data

    def _write(self):
        """Only with self.files held."""
        if self.read_only:
            return
        self.data["saved"] = int(self.clock())
        text = json.dumps(self.data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        write_file(self.root / "library.json", text.encode("utf-8"))
        self._dirty = 0.0

    def save(self, soon=False):
        """soon: times of use and guesses may wait up to 5 s for the next change."""
        with self.files:
            if not self.opened or self.read_only:
                return
            now = self.clock()
            if soon:
                self._dirty = self._dirty or now
                if now - self._dirty < 5:
                    return
            self._write()

    def close(self):
        with self.files:
            if self._dirty:
                try:
                    self._write()
                except OSError:
                    pass
            if self._held:
                self._held.close()
                self._held = None
            with self.lock:
                self.opened = False

    def _writable(self):
        self.open()
        if self.read_only:
            raise ValueError(self.trouble)

    def _changed(self, save=True):
        self.changes += 1
        self._index = None
        if save:
            self._write()

    # --- Memory only, safe with rig.lock held ---
    def _state(self, vid):
        v = self.data["versions"].get(vid)
        if v is None or not v["wav"]["sha256"]:  # Never heard here: charts only, or a rebuilt list.
            return "missing"
        if v["damaged"]:
            return "damaged"
        look = self.looks.get(vid)
        return "damaged" if look == "changed" else look or "offline"

    def state(self, version):
        with self.lock:
            return self._state(version)

    def _doc(self, rid):
        return self.corrections.get(rid) or {"edits": [], "key": None}

    def version(self, version):
        """What Live needs, or None unless the song is here and in order."""
        with self.lock:
            if self._state(version) != "offline":
                return None
            v = self.data["versions"][version]
            record = self.data["recordings"][v["recording"]]
            doc = self._doc(v["recording"])
            key = v["key"]
            if doc["key"]:
                key = key_name((doc["key"][0] + v["made"]["pitch"]) % 12, doc["key"][1])
            frames, made = v["wav"]["frames"], v["made"]
            return {
                "id": version,
                "file": v["wav"]["name"],
                "bytes": v["wav"]["size"],
                "seconds": round(frames / RATE, 3),
                "bpm": made["bpm"],
                "beats": round(frames / RATE * made["bpm"] / 60, 3),
                "meter": list(made["meter"]),
                "title": record["title"],
                "artist": record["artist"],
                "key": key,
                "revision": revision(v, record, doc),
            }

    def about(self, version):
        with self.lock:
            v = self.data["versions"].get(version)
            if v is None:
                return None
            record = self.data["recordings"][v["recording"]]
            doc = self._doc(v["recording"])
            key = v["key"]
            if doc["key"]:
                key = key_name((doc["key"][0] + v["made"]["pitch"]) % 12, doc["key"][1])
            return {
                "title": record["title"], "artist": record["artist"], "key": key,
                "bpm": None if is_draft(v) else v["made"]["bpm"],
                "meter": list(v["made"]["meter"]), "seconds": round(v["wav"]["frames"] / RATE),
                "recording": v["recording"], "mute": list(v["made"]["mute"]), "pitch": v["made"]["pitch"],
                "review": v["review"], "source": record["source"], "draft": is_draft(v),
            }

    def by_file(self, name):
        with self.lock:
            for vid, v in self.data["versions"].items():
                if v["wav"]["name"] == name:
                    return vid
            return None

    def _find_index(self):
        """[(title, artist, words, last used, version)] with self.lock held."""
        if self._index is None:
            rows = []
            for vid, v in self.data["versions"].items():
                record = self.data["recordings"][v["recording"]]
                title, artist = fold(record["title"]), fold(record["artist"])
                rows.append((title, artist, (title + " " + artist).split(), v["used"], vid))
            self._index = rows
        return self._index

    @staticmethod
    def _score(query, title, artist, tokens):
        if title == query:
            return 5
        if (title + " " + artist).strip() == query or (artist + " " + title).strip() == query:
            return 4
        if title.startswith(query):
            return 3
        if all(any(t.startswith(w) for t in tokens) for w in query.split()):
            return 2
        return 1 if query in title or tokens and alike(query.split(), tokens) == 1 else 0

    def _search(self, text, rows, limit):
        query = fold(text)
        if not query:
            return []
        asked = [w for w in query.split() if w in KEEP]  # A typed version word must be in the title.
        hits = []
        for title, artist, tokens, used, item in rows:
            if any(w not in title.split() for w in asked):
                continue
            score = self._score(query, title, artist, tokens)
            if score:
                hits.append((-score, -used, title, item))
        hits.sort(key=lambda h: h[:3])
        return [h[3] for h in hits[:limit]]

    def find(self, text, limit=8):
        """Saved versions while the player types."""
        with self.lock:
            return self._search(text, [r for r in self._find_index() if not self._finished(r[4])], limit) if self.opened else []

    def waiting(self, text, limit=8):
        """Setlist rows without a version that fit what the player types."""
        with self.lock:
            rows = []
            for entry in self.data["setlists"].values():
                for i in entry["items"]:
                    if not i["version"]:
                        title, artist = fold(i["title"]), fold(i["artist"])
                        rows.append((title, artist, (title + " " + artist).split(), 0, i))
            return [dict(i) for i in self._search(text, rows, limit)]

    def recent(self, limit=10, skip=()):
        with self.lock:
            used = [(v["used"], vid) for vid, v in self.data["versions"].items()
                    if v["used"] and vid not in skip and not self._finished(vid)]
            return [vid for _, vid in sorted(used, reverse=True)[:limit]]

    def _pick(self, rid, wish, drafts=True):
        """The version of a recording for a wish: the one that was made for it, else the one used last. A finished song goes
        before a draft."""
        mine = [(not is_draft(v), v["used"], vid, v) for vid, v in self.data["versions"].items()
                if v["recording"] == rid and (drafts or not is_draft(v))]
        if wish is not None:
            text = canonical(wish).decode("utf-8")
            mine = [
                m for m in mine
                if text in m[3]["wants"] or {k: m[3]["made"][k] for k in MADE_KEYS[:-1]} == wish
            ]
        return max(mine, key=lambda m: m[:3])[2] if mine else ""

    def wish(self, version):
        """What the player wanted when this version was made. A rebuilt list only knows what came out."""
        v = self.data["versions"][version]
        if v["wants"]:
            return json.loads(v["wants"][-1])
        return want({"offset": v["made"]["offset"]} if is_draft(v) else dict({k: v["made"][k] for k in MADE_KEYS[:-1]}, bpm=None))

    def _finished(self, vid):
        v = self.data["versions"].get(vid)
        done = self._pick(v["recording"], self.wish(vid), False) if v and is_draft(v) else ""
        return done if self._state(done) == "offline" else ""

    def finished(self, version):
        """The finished song that takes the place of this draft, "" while there is none."""
        with self.lock:
            return self._finished(version)

    def drafts_of(self, version):
        """The drafts whose place this song takes. Live may still have one of them."""
        with self.lock:
            return [vid for vid, v in self.data["versions"].items() if is_draft(v) and self._finished(vid) == version]

    def drafts(self):
        """The songs that wait for their chords, the one used last first. A finished one still counts while a list means the
        draft: the PC went off before that was noted."""
        with self.lock:
            meant = {row["version"] for entry in self.data["setlists"].values() for row in entry["items"]}
            mine = [(v["used"], vid) for vid, v in self.data["versions"].items()
                    if is_draft(v) and self._state(vid) == "offline" and (vid in meant or not self._finished(vid))]
        return [vid for _, vid in sorted(mine, reverse=True)]

    def match(self, text, wish=None):
        """What a Load of this text means: a saved version, a recording, a link, or nothing yet."""
        # near: found only because a few typing slips count for nothing.
        out = {"version": "", "recording": "", "source": "", "offset": 0.0, "choices": [], "sure": False, "near": False}
        if "://" in str(text):
            address, offset = youtube_link(text)
            out.update(source="yt:" + address[-11:], offset=float(offset), sure=True)
            if offset:
                wish = dict(wish or want({}), offset=float(offset))
            with self.lock:
                mine = [r for r, x in self.data["recordings"].items() if x["source"] == out["source"]]
                for rid in sorted(mine, key=lambda r: self.data["recordings"][r]["added"], reverse=True):
                    out["recording"], out["version"] = rid, self._pick(rid, wish)
                    break
            return out
        query = fold(text)
        with self.lock:
            searched = self.data["searches"].get(query)
            recordings = self.data["recordings"]

            def take(rid, sure, choices=()):
                out.update(recording=rid, source=recordings[rid]["source"], sure=sure, version=self._pick(rid, wish))
                out["choices"] = list(choices)
                return out

            if searched and searched["explicit"]:
                return take(searched["recording"], True, searched["choices"])
            asked = [w for w in query.split() if w in KEEP]
            equal, right = {}, False
            for title, artist, _, used, vid in self._find_index():
                exact = self._score(query, title, artist, ()) >= 4
                if query and all(w in title.split() for w in asked) and (exact or same_name(query, title, artist)):
                    rid = self.data["versions"][vid]["recording"]
                    equal[rid] = max(used, equal.get(rid, 0))
                    right = right or exact
            if equal:
                out["near"] = not right
                order = sorted(equal, key=lambda r: (equal[r], r), reverse=True)
                choices = [
                    {"source": recordings[r]["source"], "title": recordings[r]["title"],
                     "artist": recordings[r]["artist"], "seconds": int(recordings[r]["seconds"])}
                    for r in order[1:4]
                ]
                there = {c["source"] for c in choices}
                choices += [c for c in (searched or {"choices": []})["choices"] if c["source"] not in there]
                return take(order[0], True, choices)
            if searched and all(w in fold(recordings[searched["recording"]]["title"]).split() for w in asked):
                return take(searched["recording"], False, searched["choices"])
        return out

    def recording_of(self, source):
        """The recording last added from this source, for the worker's "known"."""
        with self.lock:
            mine = [(r["added"], rid, r) for rid, r in self.data["recordings"].items() if r["source"] == source]
            if not mine:
                return None
            _, rid, record = max(mine, key=lambda m: m[:2])
            return dict(record, id=rid)

    # --- The disk. Never call these with rig.lock or songs.lock held ---
    def fresh(self, version):
        """Look at size and time of the WAV and whether the chart is there."""
        self.open()
        with self.lock:
            v = self.data["versions"].get(version)
            if v is None:
                return "missing"
            wav = dict(v["wav"])
            charts = [n for n in v["charts"].values() if n]
        if not wav["sha256"]:
            return "missing"
        look = None
        try:
            info = os.stat(self.output / wav["name"])
            if info.st_size != wav["size"]:
                look = "damaged"
            elif info.st_mtime_ns != wav["mtime_ns"]:
                look = "changed"
        except OSError:
            look = "missing"
        if look is None and not all((self.root / "charts" / n).is_file() for n in charts):
            look = "damaged"
        with self.lock:
            if look:
                if self.looks.get(version) != look:
                    self.changes += 1
                self.looks[version] = look
            elif self.looks.pop(version, None):
                self.changes += 1
        if look:
            return look
        return "damaged" if v["damaged"] else "offline"

    def verify(self, version, go=lambda: True):
        """Compare the whole WAV and the charts with what was saved."""
        self.open()
        with self.lock:
            v = self.data["versions"].get(version)
            if v is None:
                return False
            wav = dict(v["wav"])
            charts = [n for n in v["charts"].values() if n]
        try:
            info = os.stat(self.output / wav["name"])
            ok = info.st_size == wav["size"] and file_hash(self.output / wav["name"], go) == wav["sha256"]
            ok = ok and all(file_hash(self.root / "charts" / n)[:12] == n[:12] for n in charts)
        except FileNotFoundError:
            self.fresh(version)
            return False
        except OSError:
            ok, info = False, None
        with self.files:
            with self.lock:
                v = self.data["versions"].get(version)
                if v is None:
                    return False
                v["damaged"] = not ok
                if ok:
                    v["wav"].update(mtime_ns=info.st_mtime_ns, checked=int(self.clock()))
                    self.looks.pop(version, None)
            self._changed(save=not self.read_only)
        return ok

    def _chart_file(self, name):
        data = (self.root / "charts" / name).read_bytes()
        if len(data) > MAX_CHART or hashlib.sha256(data).hexdigest()[:12] != name[:12]:
            raise Bad("chart")
        return check_chart(parse_json(data))

    def chart(self, version, rev=None):
        """The page chart, or None. An unknown rev gets the current one with its own rev."""
        self.open()
        with self.lock:
            v = self.data["versions"].get(version)
            if v is None:
                return None
            record = self.data["recordings"][v["recording"]]
            doc = self._doc(v["recording"])
            current = revision(v, record, doc)
            page = self.pages.get((version, current))
            if page:
                return page
            entry = dict(v, id=version, charts=dict(v["charts"]))
        try:
            chart = self._chart_file(entry["charts"]["pro"] or entry["charts"]["fast"])
        except (OSError, ValueError):
            with self.lock:
                self.looks[version] = "damaged"
                self.changes += 1
            return None
        page = page_chart(entry, record, chart, doc)
        with self.lock:
            self.pages[(version, current)] = page
            while len(self.pages) > 8:
                del self.pages[next(iter(self.pages))]
            if version in self.data["versions"]:
                self.data["versions"][version]["review"] = page["check"]
        return page

    def _write_chart(self, chart, vid, rid, made, record, wav_name):
        body = dict(
            chart, stagerig_chart=CHART_FORMAT, recording=rid, version=vid, made=made, audio=wav_name,
            title=record["title"], artist=record["artist"], source=record["source"], frames=record["frames"],
            print=record["print"],
        )
        data = canonical(body)
        name = hashlib.sha256(data).hexdigest()[:12] + ".json"
        if not (self.root / "charts" / name).exists():
            write_file(self.root / "charts" / name, data)
        return name

    def _free_name(self, name):
        while not WAV_NAME.fullmatch(name) or (self.output / name).exists():
            name = "StageRig-" + secrets.token_hex(6) + ".wav"
        return name

    def temp(self):
        """A fresh .part name for the worker's WAV."""
        self.open()
        return self.output / ("." + secrets.token_hex(6) + ".part")

    def add(self, answer, part, wish, query, name=None):
        """Save the worker's answer and its .part file. Returns the version ID.

        answer["recording"] also needs "source", which the host knows. name = (title, artist) wins over the
        upload title, for a setlist row the player named. A failure leaves the library as it was.
        """
        part = Path(part)
        placed = None
        try:
            self._writable()
            chart, made = check_chart(answer["chart"]), clean_made(answer["made"])
            heard = answer["recording"]
            source, frames = heard["source"], whole(heard["frames"], 0, RATE * 1800)
            title, artist = tidy(heard.get("title") or source, heard.get("channel", ""))
            if name and clean_text(name[0], 120):
                title, artist = clean_text(name[0], 120), clean_text(name[1], 120) or artist
            new = check_recording(
                {
                    "source": source, "title": title or source, "artist": artist,
                    "upload": clean_text(heard.get("title"), 200), "seconds": round(frames / RATE, 1),
                    "frames": frames, "print": heard.get("print") or [], "added": int(self.clock()),
                }
            )
            length = wav_frames(part)
            need(length == answer["wav"]["frames"])
            need(chart["beats"] * 60 / chart["bpm"] <= length / RATE + 0.05)
            with self.files:
                with self.lock:
                    same = [r for r, x in self.data["recordings"].items() if same_recording(x, new)]
                rid = same[-1] if same else recording_id(source, new["frames"], new["print"])
                record = dict(self.data["recordings"].get(rid) or new)
                if not record["print"]:
                    record["print"], record["frames"] = new["print"], new["frames"]
                if name and clean_text(name[0], 120):
                    record["title"], record["artist"] = new["title"], new["artist"]
                vid = version_id(rid, made)
                old = self.data["versions"].get(vid)
                if old and self.fresh(vid) == "offline":
                    version = copy.deepcopy(old)  # Renders of one version are equal in time: keep the old WAV.
                    part.unlink()
                else:
                    sha = file_hash(part)
                    wav_name = self._free_name("StageRig-" + vid[2:] + ".wav")
                    publish(part, self.output / wav_name)
                    placed = self.output / wav_name
                    info = os.stat(placed)
                    version = {
                        "recording": rid, "made": made, "wants": list(old["wants"]) if old else [],
                        "wav": {"name": wav_name, "size": info.st_size, "frames": length, "sha256": sha,
                                "mtime_ns": info.st_mtime_ns, "checked": int(self.clock())},
                        "charts": {"fast": "", "pro": ""}, "key": chart_key(chart, made), "used": 0, "damaged": False, "review": 0,
                    }
                    version["charts"][chart["tier"]] = self._write_chart(chart, vid, rid, made, record, wav_name)
                if wish is not None:
                    text = canonical(wish).decode("utf-8")
                    version["wants"] = ([w for w in version["wants"] if w != text] + [text])[-MAX_WANTS:]
                version["used"] = int(self.clock())
                with self.lock:
                    before = (self.data["recordings"].get(rid), self.data["versions"].get(vid))
                    self.data["recordings"][rid] = record
                    self.data["versions"][vid] = version
                    self.looks.pop(vid, None)
                    if query and "://" not in query:
                        self._remember(query, rid, vid, False, None)
                try:
                    self._changed()
                except OSError:
                    with self.lock:
                        for key, value, was in zip(("recordings", "versions"), (rid, vid), before):
                            if was is None:
                                self.data[key].pop(value, None)
                            else:
                                self.data[key][value] = was
                        self.data["searches"] = {
                            t: s for t, s in self.data["searches"].items() if s["recording"] in self.data["recordings"]
                        }
                        self._index = None
                    raise
            placed = None
            return vid
        except (KeyError, TypeError, AttributeError) as e:
            raise Bad("worker answer: %s" % type(e).__name__) from None
        finally:
            for path in (part, placed):
                if path is not None:
                    try:
                        os.remove(path)
                    except OSError:
                        pass

    def better(self, version, chart):
        """Add the Pro chart. It must be of the same WAV, so tempo, bars and time map are the same. A draft takes the chart of
        its finished song."""
        self._writable()
        chart = check_chart(chart)
        with self.files:
            v = self.data["versions"].get(version)
            if v is None or chart["tier"] != "pro":
                return False
            try:
                old = self._chart_file(v["charts"]["fast"] or v["charts"]["pro"])
            except (OSError, ValueError):
                return False
            if is_draft(v):
                chart = check_chart(laid(chart, old["beats"]))
            elif any(chart[k] != old[k] for k in ("bpm", "meter", "beats", "start", "lock", "map")):
                return False
            record = self.data["recordings"][v["recording"]]
            name = self._write_chart(chart, version, v["recording"], v["made"], record, v["wav"]["name"])
            with self.lock:
                v["charts"]["pro"], v["key"] = name, chart_key(chart, v["made"])
            self._changed()
            return True

    def _remember(self, text, rid, vid, explicit, choices):
        """With self.lock held."""
        searches, key = self.data["searches"], fold(text)
        if not key or len(key) > 200:
            return
        old = searches.get(key)
        if old and old["explicit"] and not explicit:
            return
        searches[key] = {
            "recording": rid, "version": vid, "explicit": explicit, "at": int(self.clock()),
            "choices": list(choices)[:4] if choices is not None else (old or {}).get("choices", []),
        }
        while len(searches) > MAX_SEARCHES:
            del searches[min(searches, key=lambda t: (searches[t]["explicit"], searches[t]["at"]))]

    def learn(self, text, recording, version, explicit, choices):
        """What this text led to. explicit: the player chose it under "Wrong version?"."""
        self.open()
        if self.read_only:
            return
        with self.files:
            with self.lock:
                if recording not in self.data["recordings"]:
                    return
                self._remember(text, recording, version or "", explicit, choices)
            if explicit:
                self._changed()
            else:
                self.save(soon=True)

    def used(self, version):
        """Note the time of use. Loading a saved song never fails because of it."""
        self.open()
        with self.files:
            with self.lock:
                v = self.data["versions"].get(version)
                if v is None:
                    return
                v["used"] = int(self.clock())
                self._index = None
                self.changes += 1
            try:
                self.save(soon=True)
            except OSError:
                pass

    # --- The player's own chords and key ---
    def _seen(self, version, rev):
        """The chart the player saw, or ValueError: two phones may type at once."""
        page = self.chart(version)
        if page and page["draft"]:
            raise ValueError(DRAFTED)
        if page is None or (rev is not None and page["rev"] != rev):
            raise ValueError(CHANGED)
        v = self.data["versions"][version]
        chart = self._chart_file(v["charts"]["pro"] or v["charts"]["fast"])
        return page, v, chart, copy.deepcopy(self._doc(v["recording"]))

    def _write_doc(self, rid, doc):
        body = dict(doc, stagerig_edits=1, recording=rid)
        write_file(self.root / "edits" / (rid[2:] + ".json"), canonical(body))
        with self.lock:
            self.corrections[rid] = doc

    def _corrected(self, version, rid, doc):
        self._write_doc(rid, doc)
        page = self.chart(version)
        self._changed()
        return page

    def edit(self, version, rev, beat, root, bass, quality):
        """A chord typed over the chart, from beat to the end of the chord there. Pitches as they sound."""
        self._writable()
        with self.files:
            page, v, chart, doc = self._seen(version, rev)
            if type(beat) not in (int, float) or not -1 <= beat <= page["end"] + 1:
                raise ValueError("Choose a chord.")
            beat = round(beat * 2) / 2
            found = next((c for c in page["chords"] if c[0] <= beat < c[1]), None)
            if found is None:
                raise ValueError("Choose a chord.")
            pitch = v["made"]["pitch"]
            bass = root if bass is None or root == -1 else bass
            if (
                type(root) is not int or type(bass) is not int or not -1 <= root <= 11 or not -1 <= bass <= 11
                or quality not in QUAL
            ):
                raise ValueError("Choose a chord from the picker.")
            doc["edits"].append(
                {
                    "id": "e_" + secrets.token_hex(4),
                    "at": round(to_seconds(chart, beat), 4),
                    "until": round(to_seconds(chart, found[1]), 4),
                    "beats": found[1] - beat,
                    "root": root if root < 0 else (root - pitch) % 12,
                    "bass": bass if bass < 0 else (bass - pitch) % 12,
                    "quality": quality,
                    "made": int(self.clock()),
                }
            )
            return self._corrected(version, v["recording"], doc)

    def undo(self, version, rev, beat):
        """Remove the newest correction that covers this beat."""
        self._writable()
        with self.files:
            _, v, chart, doc = self._seen(version, rev)
            second = to_seconds(chart, beat)
            for edit in sorted(reversed(doc["edits"]), key=lambda e: e["made"], reverse=True):
                spot = place(chart, edit)
                if (spot[0] <= beat < spot[1]) if spot else (edit["at"] <= second < edit["until"]):
                    doc["edits"].remove(edit)
                    return self._corrected(version, v["recording"], doc)
            raise ValueError("There is nothing of yours here.")

    def unfit(self, version):
        """The corrections that do not fit this chart, for the page to type again or remove."""
        with self.files:
            page, v, chart, doc = self._seen(version, None)
            pitch = v["made"]["pitch"]
            return [
                {
                    "edit": e["id"], "beat": round(to_beat(chart, e["at"]) * 2) / 2,
                    "root": e["root"] if e["root"] < 0 else (e["root"] + pitch) % 12,
                    "bass": e["bass"] if e["bass"] < 0 else (e["bass"] + pitch) % 12, "quality": e["quality"],
                }
                for e in merge(chart, doc["edits"])[1]
            ]

    def settle(self, version, edit, keep):
        """A correction that does not fit: remove it, or move it to the nearest half beats of this chart."""
        self._writable()
        with self.files:
            _, v, chart, doc = self._seen(version, None)
            found = next((e for e in doc["edits"] if e["id"] == edit), None)
            if found is None:
                raise ValueError(CHANGED)
            if keep:
                a = round(to_beat(chart, found["at"]) * 2) / 2
                b = max(a + 0.5, round(to_beat(chart, found["until"]) * 2) / 2)
                found.update(at=round(to_seconds(chart, a), 4), until=round(to_seconds(chart, b), 4), beats=b - a)
            else:
                doc["edits"].remove(found)
            return self._corrected(version, v["recording"], doc)

    def set_key(self, version, rev, tonic, mode=None):
        """The player's own key, as it sounds. tonic None brings the detected key back."""
        self._writable()
        with self.files:
            _, v, _, doc = self._seen(version, rev)
            if tonic is None:
                doc["key"] = None
            else:
                if type(tonic) is not int or not 0 <= tonic <= 11 or mode not in ("major", "minor"):
                    raise ValueError("Choose a key from the list.")
                doc["key"] = [(tonic - v["made"]["pitch"]) % 12, mode]
            return self._corrected(version, v["recording"], doc)

    def remove(self, version, wav):
        """Forget a version, and delete its WAV if asked. The player's chords stay."""
        self._writable()
        with self.files:
            with self.lock:
                v = self.data["versions"].pop(version, None)
                if v is None:
                    return
                self.looks.pop(version, None)
                rid = v["recording"]
                left = self.data["versions"].values()
                if not any(x["recording"] == rid for x in left):
                    del self.data["recordings"][rid]
                    self.data["searches"] = {t: s for t, s in self.data["searches"].items() if s["recording"] != rid}
                for entry in self.data["setlists"].values():
                    for item in entry["items"]:
                        if item["version"] == version:
                            item["version"] = ""
                charts = {n for n in v["charts"].values() if n} - {n for x in left for n in x["charts"].values()}
            self._changed()
            doomed = [self.root / "charts" / n for n in charts]
            if wav and self.by_file(v["wav"]["name"]) is None:
                doomed.append(self.output / v["wav"]["name"])
            for path in doomed:
                try:
                    os.remove(path)
                except FileNotFoundError:
                    pass

    # --- Setlists ---
    def lists(self):
        with self.lock:
            return [
                {"id": i, "name": self.data["setlists"][i]["name"], "total": len(self.data["setlists"][i]["items"])}
                for i in self.data["lists"]
            ]

    def current(self):
        with self.lock:
            return self.data["current"]

    def items(self, setlist):
        with self.lock:
            entry = self.data["setlists"].get(setlist)
            return [dict(i) for i in entry["items"]] if entry else []

    def name_of(self, setlist):
        with self.lock:
            return self.data["setlists"].get(setlist, {}).get("name", "")

    def _list(self, setlist):
        entry = self.data["setlists"].get(setlist)
        if entry is None:
            raise ValueError("That list is gone.")
        return entry

    def _new_item(self, raw):
        try:
            item = self._item(raw)
        except (Bad, TypeError, AttributeError):
            item = None
        if not item or not item["title"]:
            raise ValueError("Type a song title.")
        return item

    def _edit_lists(self, change):
        self._writable()
        with self.files:
            with self.lock:
                out = change()
            self._changed()
            return out

    def _undoable(self, setlist, text, back):
        """Inside a change: how the player takes it back. A step back changes only what this change did,
        so a song that was prepared in the meantime stays prepared."""
        self._undone += 1
        self.undos = self.undos[1 - MAX_UNDO:] + [(self._undone, setlist, text, back)]

    def _title(self, row):
        version = self.data["versions"].get(row["version"])
        return short(self.data["recordings"][version["recording"]]["title"] if version else row["title"])["title"]

    def undo_line(self):
        """What Undo would take back. Nothing while the newest change belongs to a setlist that isn't open."""
        with self.lock:
            if not self.undos:
                return None
            number, setlist, text, _ = self.undos[-1]
            gone = setlist not in self.data["setlists"]
            return {"no": number, "text": text, "deleted": gone} if gone or setlist == self.data["current"] else None

    def list_undo(self, number):
        def change():
            if not self.undos or self.undos[-1][0] != number:
                raise ValueError(OUTDATED)  # Another phone was faster.
            self.undos.pop()[3]()

        self._edit_lists(change)

    def list_do(self, op, setlist, body):
        """A tap on the setlist pages. The demo uses it too."""
        name, item = body.get("name"), body.get("item")
        if op == "open":
            self.list_open(setlist)
        elif op == "new":
            self.list_new(name)
        elif op == "name":
            self.list_name(setlist, name)
        elif op == "delete":
            self.list_delete(setlist)
        elif op == "add":
            row = {"title": body.get("text") or name or "", "artist": body.get("artist") or ""}
            # A title that is saved already means the saved song, so its row is ready at once.
            version = item if isinstance(item, str) and self.about(item) else \
                self.match(("%(title)s %(artist)s" % row).strip())["version"]
            about = self.about(version)
            if about:
                row = {"title": about["title"], "artist": about["artist"], "recording": about["recording"], "version": version}
            self.list_add(setlist, row)
        elif op == "move":
            if type(body.get("to")) is not int:
                raise ValueError("Move the song again.")
            self.list_move(setlist, item, body["to"])
        elif op == "remove":
            self.list_remove(setlist, item)
        elif op == "undo":
            self.list_undo(body.get("no"))
        else:
            raise ValueError("Unknown action.")

    def list_new(self, name, items=()):
        def change():
            title = clean_text(name, 60)
            if not title:
                raise ValueError("Give the list a name.")
            if len(self.data["setlists"]) >= MAX_LISTS:
                raise ValueError("Delete a list first.")
            if len(items) > MAX_ITEMS:
                raise ValueError("A list holds %d songs." % MAX_ITEMS)
            entry = {"name": title, "items": [self._new_item(i) for i in items]}
            lid = "l_" + secrets.token_hex(4)
            self.data["setlists"][lid] = entry
            self.data["lists"].append(lid)
            self.data["current"] = lid
            return lid

        return self._edit_lists(change)

    def list_name(self, setlist, name):
        def change():
            entry, new = self._list(setlist), clean_text(name, 60)
            old = entry["name"]
            if not new:
                raise ValueError("Give the list a name.")
            if new != old:
                entry["name"] = new
                self._undoable(setlist, "Renamed %s to %s." % (old, new), lambda: entry.update(name=old))

        self._edit_lists(change)

    def list_add(self, setlist, item, at=None):
        def change():
            rows = self._list(setlist)["items"]
            if len(rows) >= MAX_ITEMS:
                raise ValueError("A list holds %d songs." % MAX_ITEMS)
            new = self._new_item(item)
            rows.insert(len(rows) if at is None else max(0, int(at)), new)
            self._undoable(setlist, "Added %s." % self._title(new), lambda: self._take_row(setlist, new["id"]))
            return new["id"]

        return self._edit_lists(change)

    def _row(self, rows, item):
        for n, row in enumerate(rows):
            if row["id"] == item:
                return n
        raise ValueError("That song is not in this list.")

    def _take_row(self, setlist, item):
        """Takes a row out. Returns the rows that are left, the row and its place."""
        rows = self._list(setlist)["items"]
        n = self._row(rows, item)
        return rows, rows.pop(n), n

    def list_top(self, setlist, item):
        """A song that was typed goes to the top. If it is in the list already, that row moves up instead."""
        def change():
            rows, new = self._list(setlist)["items"], self._new_item(item)
            names = {fold(new["text"]), fold(new["title"] + " " + new["artist"])} - {""}

            def same(row):
                if new["version"] and row["version"]:
                    return new["version"] == row["version"]
                if "://" in new["text"] + row["text"]:  # All of them have the same title until they are here.
                    return new["text"] == row["text"]
                return bool(names & {fold(row["text"]), fold(row["title"] + " " + row["artist"])})

            old = next((row for row in rows if same(row)), None)
            if old:
                rows.remove(old)
                if new["version"] and not old["version"]:
                    new["id"] = old["id"]
                elif old["version"] or old["get"]:
                    new = dict(old, get=new["get"])
                else:                               # It didn't work before, so it is looked for again.
                    new = dict(old, get=new["get"], source=new["source"], recording=new["recording"])
            else:
                del rows[MAX_ITEMS - 1:]  # The oldest one goes. It stays among the saved songs.
                self._undoable(setlist, "Added %s." % self._title(new), lambda: self._take_row(setlist, new["id"]))
            rows.insert(0, new)
            return new["id"]

        return self._edit_lists(change)

    def wanted(self):
        """[(setlist, row)] of the songs to download. The newest tap comes first, and what one tap asked for keeps its order."""
        with self.lock:
            rows = [(-row["get"], n, lid, dict(row)) for lid, entry in self.data["setlists"].items()
                    for n, row in enumerate(entry["items"]) if row["get"]]
        return [(lid, row) for _, _, lid, row in sorted(rows, key=lambda r: r[:2])]

    def set_rows(self, items, **fields):
        """Change what a row stands for, without a step for Undo. Rows that are gone don't matter."""
        def change():
            for entry in self.data["setlists"].values():
                for row in entry["items"]:
                    if row["id"] in items:
                        row.update(fields)

        if not self.read_only:
            self._edit_lists(change)

    def rows_of(self, version):
        """The rows of all lists that mean this version."""
        return [row["id"] for lid in self.lists() for row in self.items(lid["id"]) if row["version"] == version]

    def drop(self, rows):
        """The rows of a deleted song leave their lists. Undo can't bring it back, because its file is gone."""
        def change():
            for entry in self.data["setlists"].values():
                entry["items"] = [row for row in entry["items"] if row["id"] not in rows]
        self._edit_lists(change)

    def finish(self, draft):
        """The rows of a draft now mean its finished song. Returns that, "" while there is none."""
        done, rows = self.finished(draft), self.rows_of(draft)
        if done and rows:
            self.set_rows(rows, version=done)
        return done

    def list_move(self, setlist, item, to):
        def put(place):
            rows, row, before = self._take_row(setlist, item)
            place = max(0, min(int(place), len(rows)))
            rows.insert(place, row)
            return row, before, place

        def change():
            row, before, place = put(to)
            if place != before:
                self._undoable(setlist, "Moved to %02d: %s." % (place + 1, self._title(row)), lambda: put(before))

        self._edit_lists(change)

    def list_remove(self, setlist, item):
        def change():
            _, row, n = self._take_row(setlist, item)
            self._undoable(setlist, "Took out %s." % self._title(row),
                           lambda: self._list(setlist)["items"].insert(n, row))

        self._edit_lists(change)

    def set_row(self, setlist, item, recording, version):
        """A prepared song: the row now means exactly this mix."""

        def change():
            rows = self._list(setlist)["items"]
            rows[self._row(rows, item)].update(recording=recording, version=version, get=0)

        self._edit_lists(change)

    def list_delete(self, setlist):
        def change():
            entry, data = self._list(setlist), self.data
            n, was_open = data["lists"].index(setlist), data["current"] == setlist
            del data["setlists"][setlist]
            data["lists"].remove(setlist)
            spare = "" if data["lists"] else _first_list(data)
            if was_open:
                data["current"] = data["lists"][0]
            def back():
                if spare in data["setlists"] and not data["setlists"][spare]["items"]:
                    del data["setlists"][spare]
                    data["lists"].remove(spare)
                data["setlists"][setlist] = entry
                data["lists"].insert(n, setlist)
                if was_open or data["current"] not in data["setlists"]:
                    data["current"] = setlist

            self._undoable(setlist, "Deleted %s." % entry["name"], back)

        self._edit_lists(change)

    def list_open(self, setlist):
        def change():
            self._list(setlist)
            self.data["current"] = setlist

        self._edit_lists(change)

    def setting(self, name, value=None):
        """"online" or "advance". Without a value: read it.

        Online search is on until the player turns it off. An older Third Hand kept it off by itself under another name."""
        key, turned = ("alone", True) if name == "online" else (name, False)
        if value is None:
            with self.lock:
                return self.data[key] != turned
        self._edit_lists(lambda: self.data.__setitem__(key, bool(value) != turned))

    # --- A setlist that travels ---
    def bundle(self, version):
        """What a setlist folder holds about one version, and where the files are now. None if it has no chart."""
        with self.lock:
            v = self.data["versions"].get(version)
            if v is None:
                return None
            v = copy.deepcopy(v)
            record = dict(self.data["recordings"][v["recording"]], id=v["recording"])
            doc = copy.deepcopy(self._doc(v["recording"]))
        charts, sources = [], {}
        for tier in ("fast", "pro"):
            name = v["charts"][tier]
            if name:
                path = self.root / "charts" / name
                try:
                    data = path.read_bytes()
                except OSError:
                    return None
                sha = hashlib.sha256(data).hexdigest()
                if sha[:12] != name[:12]:
                    return None
                charts.append({"file": name, "size": len(data), "sha256": sha, "tier": tier})
                sources[name] = path
        wav = v["wav"]
        audio = {"file": wav["name"], "size": wav["size"], "frames": wav["frames"], "sha256": wav["sha256"]}
        sources[wav["name"]] = self.output / wav["name"]
        record.pop("added")
        song = {
            "recording": record,
            "version": {"id": version, "made": v["made"], "key": v["key"]},
            "audio": audio,
            "charts": charts,
            "edits": doc["edits"],
            "key": doc["key"],
        }
        return {"song": song, "sources": sources}

    def adopt(self, song, wav_name):
        """Take over one checked song of a setlist folder. Its chart files are already in charts/.

        wav_name is the WAV in the output folder, or None for a list without audio. Corrections are added
        to the local ones; both stay and the newest shows.
        """
        self._writable()
        version, record = song["version"], song["recording"]
        vid, rid = version["id"], record["id"]
        with self.files:
            old = self.data["versions"].get(vid)
            if old and self.fresh(vid) == "offline":
                entry = copy.deepcopy(old)
            else:
                audio = song["audio"] or {}
                wav = {"name": wav_name or "StageRig-" + vid[2:] + ".wav", "size": audio.get("size", 0),
                       "frames": audio.get("frames", 0), "sha256": audio.get("sha256", ""), "mtime_ns": 0, "checked": 0}
                if wav_name:
                    wav.update(mtime_ns=os.stat(self.output / wav_name).st_mtime_ns, checked=int(self.clock()))
                else:
                    made = version["made"]
                    chart = self._chart_file(song["charts"][0]["file"])
                    wav["frames"] = wav["frames"] or round(chart["beats"] * 60 / made["bpm"] * RATE)
                    wav["size"] = wav["size"] or wav["frames"] * 4 + 44
                entry = {
                    "recording": rid, "made": version["made"], "wants": old["wants"] if old else [], "wav": wav,
                    "charts": {"fast": "", "pro": ""}, "key": version["key"], "used": old["used"] if old else 0,
                    "damaged": False, "review": 0,
                }
            for c in song["charts"]:
                entry["charts"][c["tier"]] = c["file"]
            doc = copy.deepcopy(self._doc(rid))
            known = {e["id"] for e in doc["edits"]}
            added = [e for e in song["edits"] if e["id"] not in known]
            if added or (song["key"] and not doc["key"]):
                doc = {"edits": doc["edits"] + added, "key": doc["key"] or song["key"]}
                self._write_doc(rid, doc)
            with self.lock:
                if rid not in self.data["recordings"]:
                    self.data["recordings"][rid] = check_recording(dict(record, added=int(self.clock())))
                self.data["versions"][vid] = entry
                self.looks.pop(vid, None)
            self._changed()

    def list_from(self, origin, made, name, rows):
        """Make or update the setlist of a folder. A list the player changed since stays; a second one is made."""

        def seal(items):
            return mark("", [[i["title"], i["artist"], i["version"]] for i in items], 16)

        def change():
            items = [self._new_item(r) for r in rows[:MAX_ITEMS]]
            mine = [i for i in self.data["lists"] if self.data["setlists"][i].get("from", {}).get("id") == origin]
            for lid in reversed(mine):
                entry = self.data["setlists"][lid]
                if seal(entry["items"]) == entry["from"].get("items"):
                    ids = {(i["version"], i["title"]): i["id"] for i in entry["items"]}
                    for item in items:
                        item["id"] = ids.pop((item["version"], item["title"]), item["id"])
                    break
            else:
                if len(self.data["setlists"]) >= MAX_LISTS:
                    raise ValueError("Delete a list first.")
                names_ = {e["name"] for e in self.data["setlists"].values()}
                title, n = clean_text(name, 60) or "Songs", 2
                while title in names_:
                    title, n = "%s %d" % (clean_text(name, 57), n), n + 1
                lid = "l_" + secrets.token_hex(4)
                entry = self.data["setlists"][lid] = {"name": title}
                self.data["lists"].append(lid)
            entry["items"] = items
            entry["from"] = {"id": origin, "made": made, "items": seal(items)}
            self.data["current"] = lid
            return lid

        return self._edit_lists(change)

    # --- The old cache of the Song tab ---
    def old_folders(self, cache):
        self.open()
        if self.read_only:
            return []
        done = set(self.data["old"])
        return sorted(
            p for p in Path(cache).glob("*")
            if re.fullmatch(r"[A-Za-z0-9_-]{11}", p.name) and p.name not in done and (p / "meta.json").is_file()
        )

    def bring_old(self, folder):
        """Read one folder of the old cache. Nothing is deleted. False: it stays as it is."""
        self._writable()
        folder = Path(folder)

        def read(name):
            try:
                value = read_json(folder / name, MAX_CHART)
            except (OSError, ValueError):
                return {}
            return value if isinstance(value, dict) else {}

        try:
            meta, grid = read("meta.json"), read("grid.json")
            options = meta.get("options") if isinstance(meta.get("options"), dict) else {}
            fast, pro = read("chart_fast.json"), read("chart_pro.json")
            source = "yt:" + folder.name
            chart = from_schema_2(fast, grid, options)
            names_ = read("source.json")
            title, artist = tidy(
                meta.get("title") or names_.get("title") or folder.name, meta.get("artist") or names_.get("artist") or ""
            )
            frames, print_ = _heard(folder / "source.npy")
            record = check_recording(
                {"source": source, "title": title or folder.name, "artist": artist, "frames": frames,
                 "seconds": frames / RATE, "print": print_, "added": int(self.clock())}
            )
            made = clean_made(
                {
                    "offset": options.get("offset", 0), "downbeat": float(grid.get("downbeat", 0)),
                    "meter": chart["meter"], "factor": options.get("factor", 1), "bpm": chart["bpm"],
                    "lock": chart["lock"], "pitch": options.get("pitch", 0), "mute": options.get("mute", []),
                    "renderer": 1,
                }
            )
            rid = recording_id(source, frames, print_)
            vid = version_id(rid, made)
            name = str(fast.get("audio_file", ""))
            need(WAV_NAME.fullmatch(name))
            wav = {"name": name, "size": 0, "frames": round(chart["beats"] * 60 / chart["bpm"] * RATE),
                   "sha256": "", "mtime_ns": 0, "checked": 0}
            wav["size"] = wav["frames"] * 4 + 44
            try:
                wav["frames"] = wav_frames(self.output / name)
                info = os.stat(self.output / name)
                wav.update(size=info.st_size, mtime_ns=info.st_mtime_ns,
                           sha256=file_hash(self.output / name), checked=int(self.clock()))
            except (OSError, ValueError):
                pass
        except (ValueError, TypeError, AttributeError, OverflowError):
            return False
        with self.files:
            version = {
                "recording": rid, "made": made, "wants": [], "wav": wav, "charts": {"fast": "", "pro": ""},
                "key": chart_key(chart, made), "used": 0, "damaged": False, "review": 0,
            }
            version["charts"][chart["tier"]] = self._write_chart(chart, vid, rid, made, record, name)
            try:
                rich = from_schema_2(pro, grid, options) if pro.get("audio_file") == name else None
            except ValueError:
                rich = None
            if rich and all(rich[k] == chart[k] for k in ("bpm", "meter", "beats", "start", "lock", "map")):
                version["charts"]["pro"] = self._write_chart(rich, vid, rid, made, record, name)
            doc = self._old_edits(read("overrides.json"), chart, made["pitch"])
            if doc["edits"] and rid not in self.corrections:
                self._write_doc(rid, doc)
            with self.lock:
                self.data["recordings"].setdefault(rid, record)
                self.data["versions"].setdefault(vid, version)
                index = _read_dict(folder.parent / "index.json")
                for text, video in index.items():
                    if video == folder.name:
                        self._remember(text, rid, vid, meta.get("pinned") is True, [])
                self.data["old"].append(folder.name)
            self._changed()
            for part in ("source.npy", "stems.npy"):  # Made again if this fails.
                if (folder / part).is_file():
                    target = folder.parent / rid
                    try:
                        target.mkdir(exist_ok=True)
                        if not (target / part).exists():
                            os.replace(folder / part, target / part)
                    except OSError:
                        pass
        return True

    def _old_edits(self, overrides, chart, pitch):
        edits = []
        for beat, change in overrides.items():
            try:
                beat = float(beat)
                row = next(r for r in chart["chords"] if r[0] <= beat < r[1])
                edits.append(
                    check_edit(
                        {
                            "id": "e_" + secrets.token_hex(4),
                            "at": round(to_seconds(chart, beat), 4),
                            "until": round(to_seconds(chart, row[1]), 4),
                            "beats": row[1] - beat,
                            "root": (change["root_pc"] - pitch) % 12,
                            "bass": (change["bass_pc"] - pitch) % 12,
                            "quality": change["quality"],
                            "made": int(self.clock()),
                        }
                    )
                )
            except (ValueError, KeyError, TypeError, StopIteration):
                pass
        return {"edits": edits, "key": None}


def _read_dict(path):
    try:
        value = read_json(path, MAX_CHART)
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _heard(path):
    """(frames, print) of a cached source.npy, or (0, []) when it cannot be read."""
    import array
    import math

    try:
        with open(path, "rb") as f:
            head = f.read(10)
            if head[:6] != b"\x93NUMPY" or head[6] != 1:
                return 0, []
            text = f.read(struct.unpack("<H", head[8:])[0]).decode("latin-1")
            shape = re.search(r"'shape': \((\d+), 2\)", text)
            if "'<i2'" not in text or "False" not in text or not shape:
                return 0, []
            frames, start = int(shape[1]), f.tell()
            if not 64 <= frames <= RATE * 1800:
                return 0, []
            print_ = []
            for k in range(64):
                low, high = k * frames // 64, (k + 1) * frames // 64
                f.seek(start + low * 4)
                data = array.array("h", f.read((high - low) * 4))
                if sys.byteorder == "big":
                    data.byteswap()
                if len(data) != (high - low) * 2:
                    return 0, []
                left, right = data[0::64], data[1::64]  # every 32nd frame, both channels
                mean = (sum(map(abs, left)) + sum(map(abs, right))) / (len(left) + len(right))
                print_.append(max(0, min(100, round(100 + 20 * math.log10(mean / 32768 + 1e-5)))))
            return frames, print_
    except (OSError, struct.error, UnicodeError):
        return 0, []
