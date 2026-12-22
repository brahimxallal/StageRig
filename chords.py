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


def names(tonic, mode):
    return (
        FLAT
        if (tonic + (3 if mode == "minor" else 0)) % 12 in (1, 3, 5, 6, 8, 10)
        else SHARP
    )


def spell(root, quality, bass, key):
    notes = names(key["tonic_pc"], key["mode"])

    def name(pc):
        return NUM[(pc - key["tonic_pc"]) % 12]

    slash = "/" + notes[bass] if root != bass else ""
    suffix = QUAL[quality]
    clean = {"maj7": "", "maj9": "", "m9": "m7", "9": "7"}.get(suffix, suffix)
    return dict(
        root_pc=root,
        bass_pc=bass,
        quality=quality,
        symbol=notes[root] + suffix + slash,
        clean_symbol=notes[root] + clean + slash,
        nashville=name(root) + suffix + ("/" + name(bass) if root != bass else ""),
    )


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
