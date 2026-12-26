"""Chord names. tests/chord_names.json holds the same names for the browser check of song.js.

After a wanted change of the rules: python tests/test_chords.py --write
"""

import json
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from chords import FLAT, QUAL, SHARP, STYLES, key_name, label, names  # noqa: E402

TABLE = Path(__file__).with_name("chord_names.json")
PITCH = {name: pitch for notes in (FLAT, SHARP) for pitch, name in enumerate(notes)}
SUFFIX = {text: quality for quality, text in QUAL.items()}


def rows():
    """Every root in every key: plain, over its third, diminished, and once more with changing bass and kind."""
    kinds = list(QUAL)
    for mode in ("major", "minor"):
        for tonic in range(12):
            for root in range(12):
                odd = kinds[(5 * tonic + root + (mode == "minor")) % len(kinds)]
                for bass, quality in (
                    (root, "maj"),
                    ((root + 4) % 12, "7"),
                    (root, "dim7"),
                    ((7 * tonic + 3 * root) % 12, odd),
                ):
                    styles = [label(root, bass, quality, tonic, mode, s) for s in STYLES]
                    yield [tonic, mode, root, bass, quality] + styles
    for root in (-1, -2):  # Bars without a chord.
        yield [0, "major", root, root, "maj"] + [label(root, root, "maj", 0, "major", s) for s in STYLES]


def table():
    """One line per key, and one for bars without a chord."""
    lines, last = [], None
    for row in rows():
        if row[:2] != last:
            last = row[:2]
            lines.append([])
        lines[-1].append(json.dumps(row, separators=(",", ":"), ensure_ascii=False))
    return "[\n" + ",\n".join(",".join(line) for line in lines) + "\n]\n"


def read(text):
    root, suffix, bass = re.fullmatch(r"([A-G][b#]?)([^/]*)(?:/(.+))?", text).groups()
    return PITCH[root], PITCH[bass or root], SUFFIX[suffix]


class ChordNames(unittest.TestCase):
    def test_a_player_reads_the_names_he_expects(self):
        for key, chords in {
            "C": "Bb Eb Ab Db7 F#m7b5 A7/C# E7/G# C7/Bb Dm7 C#dim7 Fm/Ab G#dim7 Bm7b5 D7/F# Eb/G",
            "G": "F Bb Eb C/E D/F# B7/D# Cm F#m7b5",
            "D": "Bb C F F#m A/C# G#m7b5 E7/G# Gm/Bb",
            "A": "G F D/F# E/G# C# Bm A/C#",
            "E": "A B C#m D G C G#m F#m E/G# B/D#",
            "F": "Bb Eb Ab C/E D7/F# Gm C#dim7 A7/C#",
            "Bb": "Eb/G F/A Gm7 Ab D7/F# Gb Db Edim7",
            "Eb": "Ab Bb Cm Db Gb G7/B B Am7b5",
            "Ab": "Db Eb Fm Gb B C7/E E",
            "Db": "Gb Ab Bbm B Ebm Fm Db/F",
            "Gb": "Gb B Db Ebm Gb/Bb Abm E B/D#",
            "B": "E F# G#m C#m D#m A B/D# F#/A#",
            "Am": "E7/G# Dm G Bb F C D7/F# F#dim7 G#dim7 Bm7b5 Eb Ab",
            "Em": "B7/D# C D A C#m7b5 F Eb Bb",
            "Bm": "F#7/A# G A Em C F Bb A#dim7",
            "C#m": "A B E F#m G#7 D",
            "F#m": "D E C#7 Bm A/C# G",
            "G#m": "E F# B D#7 A",
            "Dm": "Bb C F Gm A7/C# Eb C#dim7",
            "Fm": "Db Eb Ab Bbm C7/E Gb Gm7b5",
            "Bbm": "Gb Ab Db Ebm F7/A B",
            "Ebm": "B Db Gb Abm Bb7/D",
        }.items():
            mode = "minor" if key.endswith("m") else "major"
            tonic = PITCH[key.rstrip("m")]
            self.assertEqual(key_name(tonic, mode), key)
            for text in chords.split():
                self.assertEqual(label(*read(text), tonic, mode), text, "in " + key)

    def test_every_name_is_common_and_has_the_right_pitch(self):
        for tonic in range(12):
            for mode in ("major", "minor"):
                self.assertEqual([PITCH[n] for n in names(tonic, mode)], list(range(12)))
                for root in range(12):
                    for bass in range(12):
                        for quality in QUAL:
                            self.assertEqual(read(label(root, bass, quality, tonic, mode)), (root, bass, quality))

    def test_numbers_follow_the_key_and_not_the_transpose(self):
        for tonic, shown in ((10, "Bb Eb Gm7 F/A"), (0, "C F Am7 G/B")):
            chords = [read(text) for text in shown.split()]
            self.assertEqual([label(*c, tonic, "major") for c in chords], shown.split())
            self.assertEqual([label(*c, tonic, "major", "Nashville") for c in chords], "1 4 6m7 5/7".split())
        # In a minor key the tonic is 1 as well, and the number has the sign of the name: F#m7b5 is #4, Bb is b7.
        for key, shown, numbers in (
            ((9, "minor"), "Am C Dm E7/G# F G Bm7b5 G#dim7", "1m b3 4m 57/7 b6 b7 2m7b5 7dim7"),
            ((0, "major"), "F#m7b5 Bb D7/F# G#dim7 Ab", "#4m7b5 b7 27/#4 #5dim7 b6"),
        ):
            got = [label(*read(text), *key, "Nashville") for text in shown.split()]
            self.assertEqual(got, numbers.split())

    def test_clean_names(self):
        shown = [label(0, 0, q, 0, "major", "Clean") for q in ("maj7", "maj9", "min9", "9", "min7", "sus4")]
        self.assertEqual(shown, ["C", "C", "Cm7", "C7", "Cm7", "Csus4"])

    def test_a_bar_without_a_chord_is_a_long_dash(self):
        for root in (-1, -2):  # A rest, and what an older analysis could not make out.
            for quality in QUAL:
                for style in STYLES:
                    self.assertEqual(label(root, root, quality, 0, "major", style), "—")

    def test_the_table_for_the_browser_is_up_to_date(self):
        self.assertEqual(TABLE.read_text(encoding="utf-8"), table())


if __name__ == "__main__":
    if "--write" in sys.argv:
        with open(TABLE, "w", encoding="utf-8", newline="\n") as file:
            file.write(table())
    else:
        unittest.main()
