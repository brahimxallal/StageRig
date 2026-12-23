"""Chord names, spelling and repeats. Shared by the PC and the audio worker."""

import re
from collections import Counter, defaultdict

FLAT = "C Db D Eb E F Gb G Ab A Bb B".split()
SHARP = "C C# D D# E F F# G G# A A# B".split()
NUM = "1 b2 2 b3 3 4 b5 5 b6 6 b7 7".split()
QUAL = {
    "maj": "",
    "min": "m",
    "dim": "dim",
    "aug": "aug",
    "sus2": "sus2",
    "sus4": "sus4",
    "maj6": "6",
    "min6": "m6",
    "maj7": "maj7",
    "min7": "m7",
    "7": "7",
    "minmaj7": "mMaj7",
    "dim7": "dim7",
    "hdim7": "m7b5",
    "maj9": "maj9",
    "min9": "m9",
    "9": "9",
}
STYLES = ("Pro", "Clean", "Nashville")
# Clean leaves out what a player adds on his own.
CLEAN = {"maj7": "", "maj9": "", "min9": "m7", "9": "7"}

LETTERS = "CDEFGAB"
MAJOR = (0, 2, 4, 5, 7, 9, 11)
SIMPLE = "C C# D Eb E F F# G Ab A Bb B".split()
# The step of the major scale for every half tone above its first note. A diminished chord leads upwards.
STEPS = (0, 1, 1, 2, 2, 3, 3, 4, 5, 5, 6, 6)
RAISED = (0, 0, 1, 1, 2, 3, 3, 4, 4, 5, 5, 6)


def _sign(step, height):
    """The sign that turns this step of a major scale into the height, or None where it would look strange."""
    off = (height - MAJOR[step] + 6) % 12 - 6
    if abs(off) > 1 or (step, off) in ((0, -1), (3, -1), (2, 1), (6, 1)):
        return None
    return ("", "#", "b")[off]


def _note(letter, pitch):
    sign = _sign(letter, pitch)
    return SIMPLE[pitch % 12] if sign is None else LETTERS[letter] + sign


def _number(step, height):
    sign = _sign(step, height)
    return NUM[height % 12] if sign is None else sign + str(step + 1)


def _home(tonic, mode):
    """The major key with the same signature: its first note and the letter of that note."""
    first = (tonic + (3 if mode == "minor" else 0)) % 12
    return first, LETTERS.index(FLAT[first][0])


def names(tonic, mode):
    """The names of the twelve notes in a key by scale degree: Bb, Eb and Ab in C, F# and C# in E minor."""
    first, letter = _home(tonic, mode)
    return [_note((letter + STEPS[(pitch - first) % 12]) % 7, pitch) for pitch in range(12)]


def key_name(tonic, mode):
    return names(tonic, mode)[tonic % 12] + ("m" if mode == "minor" else "")


def label(root, bass, quality, tonic, mode, style="Pro"):
    """A chord as the player reads it. Root -1 is a rest and -2 a chord nobody could make out."""
    if root < 0:
        return "–" if root == -1 else "?"
    first, letter = _home(tonic, mode)
    dim = "dim" in quality
    step = (RAISED if dim else STEPS)[(root - first) % 12]
    # The bass note is counted from its own chord, so E has a G# in every key.
    up = (bass - root) % 12
    third = 4 if up == 6 and dim or up == 8 and quality == "aug" else STEPS[up]
    if style == "Nashville":
        step = (step + (2 if mode == "minor" else 0)) % 7
        text, low = _number(step, root - tonic), _number((step + third) % 7, bass - tonic)
    else:
        text = _note((letter + step) % 7, root)
        low = _note((LETTERS.index(text[0]) + third) % 7, bass)
    text += CLEAN.get(quality, QUAL[quality]) if style == "Clean" else QUAL[quality]
    return text if bass == root else text + "/" + low


def spell(root, quality, bass, key):
    pro, clean, number = (label(root, bass, quality, key["tonic_pc"], key["mode"], style) for style in STYLES)
    return dict(root_pc=root, bass_pc=bass, quality=quality, symbol=pro, clean_symbol=clean, nashville=number)


def chord(symbol, key):
    m = re.fullmatch(r"([A-G][b#]?)([^/]*)(?:/([A-G][b#]?))?", str(symbol))
    if not m or m[2] not in QUAL.values():
        raise ValueError("Choose a chord from the picker.")
    pcs = {n: i for notes in (FLAT, SHARP) for i, n in enumerate(notes)}
    if m[1] not in pcs or (m[3] and m[3] not in pcs):
        raise ValueError("Unknown pitch")
    return spell(
        pcs[m[1]], next(k for k, v in QUAL.items() if v == m[2]), pcs[m[3] or m[1]], key
    )


def reconcile(chart):
    """Vote only on metrically corresponding spans, preserving transposed repeats."""
    groups = defaultdict(list)
    chords = chart["chords"]
    for sec in chart["sections"]:
        tag = re.sub(r"\s+\d+$", "", sec["name"])
        slots = {
            c["beat_start"] - sec["beat_start"]: c
            for c in chords
            if sec["beat_start"] <= c["beat_start"] < sec["beat_end"]
        }
        groups[tag, sec["bars"]].append((sec, slots))
    for members in groups.values():
        reference = members[0][1]
        same = []
        for sec, slots in members:
            pairs = reference.keys() & slots.keys()
            shifts = Counter(
                (slots[p]["root_pc"] - reference[p]["root_pc"]) % 12 for p in pairs
            )
            if pairs and len(pairs) >= 0.75 * len(reference):
                shift, count = shifts.most_common(1)[0]
                if shift and count >= 0.75 * len(pairs):
                    sec["name"] += f" ({shift if shift <= 6 else shift - 12:+} Key)"
                    continue
            same.append(slots)
        for slots in same:
            for p, c in slots.items():
                if c["confidence"] >= 0.65 or c.get("edited"):
                    continue
                peers = [s[p] for s in same if p in s and s[p]["confidence"] > 0.8]
                if not peers:
                    continue
                symbol, count = Counter(x["symbol"] for x in peers).most_common(1)[0]
                if count >= 2 and count > len(peers) / 2:
                    source = next(x for x in peers if x["symbol"] == symbol)
                    c.update(
                        {
                            k: source[k]
                            for k in (
                                "symbol",
                                "root_pc",
                                "quality",
                                "bass_pc",
                                "nashville",
                                "clean_symbol",
                            )
                        }
                    )
                    c["healed"] = True
    return chart
