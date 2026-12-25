"""Chords of the song worker. The networks themselves are not here, so a stand-in says what they would say.

tests/song_check.py asks the real ones, with the interpreter of the add-on.
"""

import importlib.util
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT)]
from chords import label  # noqa: E402

READY = importlib.util.find_spec("numpy") and importlib.util.find_spec("onnxruntime")
if READY:
    import numpy as np
    import onnxruntime as ort
    from cover_card import FLOAT, _int, _node, _port, _put, _values
    import song_chords
    from song_chords import HOP, KNOWN, MARGIN, PIECE, PLACE, RATE, STATES, cut, harmony, listen, spectrum, tuning_of
SILENCE = (-1, -1, "maj")


def said(*parts, chance=0.9, loud=0.2):
    """What listen() gives when the networks name (state, seconds) one after the other with this chance."""
    rows = []
    for state, seconds in parts:
        row = np.zeros(101)
        for begin, end in ((0, 73), (73, 86), (86, 90), (90, 94), (94, 97), (97, 100)):
            row[begin:end] = (1 - chance) / (end - begin - 1)
        row[PLACE[STATES.index(state)]] = chance
        row[100] = 0 if state == SILENCE else loud
        rows += [row] * round(seconds * RATE / HOP)
    return np.array(rows, "f")


def chart(beats, meter=(4, 4), start=0.0):
    """At 120 BPM, so two beats take a second."""
    return {"meter": list(meter), "start": start, "beats": float(beats), "map": [[0.0, 0.0], [float(beats), beats / 2]]}


def tone(keys, seconds=4.0, detune=0.0, overtones=6):
    """A chord of some notes at the rate of the networks. `detune` is in half tones."""
    t = np.arange(round(seconds * RATE)) / RATE
    return sum(0.6**h * np.sin(2 * np.pi * 440 * 2 ** ((key + detune - 69) / 12) * (h + 1) * t)
               for key in keys for h in range(overtones)).astype("f") * 0.05


@unittest.skipUnless(READY, "Optional Studio analysis dependency")
class Harmony(unittest.TestCase):
    C, F, G, AM = (0, 0, "maj"), (5, 5, "maj"), (7, 7, "maj"), (9, 9, "min")

    def hear(self, *states, seconds=1.0, **more):
        """Chords of two beats each, as (root, bass, quality, beats)."""
        found = harmony(chart(2 * seconds * len(states)), said(*[(state, seconds) for state in states], **more))
        spans = found["chords"]
        self.assertEqual((spans[0][0], spans[-1][1]), (0, 2 * seconds * len(states)))
        for one, two in zip(spans, spans[1:]):
            self.assertEqual(one[1], two[0])
        return found, [(root, low, quality, end - begin) for begin, end, root, low, quality, _ in spans]

    def test_plain_chords_and_the_key(self):
        found, spans = self.hear(self.C, self.AM, self.F, self.G, self.C, self.C)
        self.assertEqual(spans, [(*self.C, 2), (*self.AM, 2), (*self.F, 2), (*self.G, 2), (*self.C, 4)])
        self.assertEqual((found["tonic"], found["mode"], found["tier"]), (0, "major", "pro"))
        e, dm = (4, 4, "maj"), (2, 2, "min")
        found, _ = self.hear(self.AM, dm, self.AM, e, self.AM, self.F, e, self.AM)
        self.assertEqual((found["tonic"], found["mode"]), (9, "minor"))

    def test_a_band_without_a_bass_player_gets_no_question_marks(self):
        """The recogniser before this one wrote "?" when less than half of the low notes belonged to a chord. Without a bass
        there is nothing low that could belong to it, so whole songs of singers with a guitar were full of them."""
        for chance in (0.9, 0.5, 0.35):  # At 0.35 the networks hardly prefer it to the other answers.
            with self.subTest(chance=chance):
                _, spans = self.hear(self.C, self.G, self.AM, self.F, seconds=2.0, chance=chance)
                self.assertEqual([span[:3] for span in spans], [self.C, self.G, self.AM, self.F])
        rng = np.random.default_rng(1)
        for _ in range(20):  # Whatever the networks say, the player gets a chord or a rest that has a name.
            rows = rng.dirichlet(np.full(101, 0.05), 900).astype("f")
            found = harmony(chart(40), rows)
            for begin, end, root, bass, quality, sure in found["chords"]:
                self.assertLess(begin, end)
                self.assertTrue(-1 <= root < 12 and 0 <= sure <= 1)
                self.assertNotIn("?", label(root, bass, quality, found["tonic"], found["mode"]))

    def test_silence_is_a_rest_even_where_the_networks_guess(self):
        _, spans = self.hear(self.C, self.G, SILENCE, SILENCE, self.C, self.G)
        self.assertEqual(spans[2], (*SILENCE, 4))
        rows = said((self.C, 2.0), (self.F, 2.0), (self.G, 2.0))
        rows[len(rows) // 3 : 2 * len(rows) // 3, 100] = 0  # They say F, but nothing sounds.
        spans = harmony(chart(12), rows)["chords"]
        self.assertEqual([tuple(span[2:5]) for span in spans], [self.C, SILENCE, self.G])
        self.assertEqual(label(*spans[1][2:5], 0, "major"), "—")

    def test_a_note_between_two_chords_is_no_chord(self):
        """A chord that is named for a quarter of a second in the middle of a bar is a note on the way to the next one."""
        rows = said((self.C, 1.75), (self.AM, 0.25), (self.C, 2.0), chance=0.6)
        self.assertEqual([tuple(span[2:5]) for span in harmony(chart(8), rows)["chords"]], [self.C])

    def test_where_a_chord_may_begin(self):
        """What speaks for a new chord has to outweigh its price: little on the first beat of a bar, much between two beats."""

        def begins(meter, much):
            """The places in a bar, in quarter notes, at which a C7 follows a C if this much speaks for it."""
            bar = 4 * meter[0] / meter[1]
            for place in np.arange(0, bar, 0.5):
                grid = np.arange(0, 3 * bar + 0.1, 0.5)
                frames = np.round(grid / 2 * RATE / HOP).astype(int)
                rows = np.full((frames[-1], 101), 1e-9)
                rows[:, [1, 74, 86, 90, 94, 97]] = 0.1  # C, and nothing above its three notes.
                rows[:, 88] = 1e-9  # The minor seventh. Before the new chord it is very unlikely, later it is open.
                for at, a, b in zip(grid, frames, frames[1:]):
                    if at >= bar + place:
                        rows[a:b, 88] = 0.1 * np.exp((much if at == bar + place else 0) / (b - a))
                rows[:, 100] = 0.2
                later = dict(chart(3 * bar + 1, meter), start=1.0, map=[[1.0, 0.0], [3 * bar + 1, 1.5 * bar]])
                chords = harmony(later, rows)["chords"]
                if len(chords) > 1:
                    self.assertEqual([row[4] for row in chords], ["maj", "7"])
                    self.assertEqual(chords[1][0], 1 + bar + place)
                    yield float(place)

        for meter, much, places in (
                ((4, 4), 10, []), ((4, 4), 20, [0]), ((4, 4), 35, [0, 2]), ((4, 4), 60, [0, 1, 2, 3]),
                ((4, 4), 100, [0, 0.5, 1, 1.5, 2, 2.5, 3, 3.5]), ((3, 4), 20, [0]), ((3, 4), 35, [0, 2]), ((6, 8), 35, [0, 1.5])):
            with self.subTest(meter=meter, much=much):
                self.assertEqual(list(begins(meter, much)), places)

    def test_a_breath_of_the_band_is_no_rest(self):
        for silent, expected in ((1, [self.C]), (2, [self.C, SILENCE, self.C])):
            rows = said((self.C, 6.0))
            rows[round(2.5 * RATE / HOP) : round((2.5 + silent / 2) * RATE / HOP), 100] = 0  # From the second beat of a bar.
            with self.subTest(silent_beats=silent):
                self.assertEqual([tuple(span[2:5]) for span in harmony(chart(12), rows)["chords"]], expected)

    def test_soft_music_is_no_silence(self):
        rows = said((self.C, 2.0), (self.F, 2.0), (self.G, 2.0))
        rows[len(rows) // 3 : 2 * len(rows) // 3, 100] = 0.02  # A tenth as loud as the rest.
        for loud in (1, 0.001):  # And the same in a recording that is hardly loud anywhere.
            rows[:, 100] *= loud
            self.assertEqual([tuple(span[2:5]) for span in harmony(chart(12), rows)["chords"]], [self.C, self.F, self.G])

    def test_a_chord_whose_upper_notes_are_unclear_is_still_a_chord(self):
        """The networks hear C, but not which seventh or ninth. A rest has no such notes, so it has less to be unsure about."""
        rows = np.full((200, 101), 0.001, "f")
        rows[:, [1, 0, 74, 73]] = 0.6, 0.2, 0.5, 0.3
        rows[:, 86:90], rows[:, 90:94], rows[:, 94:97], rows[:, 97:100] = 0.25, 0.25, 0.33, 0.33
        rows[:, 100] = 0.2
        self.assertEqual([row[2] for row in harmony(chart(8), rows)["chords"]], [0])
        rows[:, [1, 0, 74, 73]] = 0.5, 0.4, 0.1, 0.8  # Where they hear no bass either, nobody plays a chord.
        self.assertEqual([row[2] for row in harmony(chart(8), rows)["chords"]], [-1])

    def test_an_answer_that_no_chord_has_costs_only_its_moment(self):
        """The networks can be entirely sure of a chord that has no name, here a sus2 with a major seventh."""
        rows = said((self.C, 2.0), (self.G, 2.0), chance=1.0)
        rows[10] = 0
        rows[10, [1 + 36, 74, 87, 90, 94, 97, 100]] = 1
        with np.errstate(all="raise"):
            found = harmony(chart(8), rows)["chords"]
        self.assertEqual([tuple(span[2:5]) for span in found], [self.C, self.G])

    def test_the_key_is_not_changed_by_a_long_rest(self):
        found, _ = self.hear(self.C, self.F, *[SILENCE] * 8, self.G, self.C)
        self.assertEqual((found["tonic"], found["mode"]), (0, "major"))

    def test_the_first_and_the_last_chord_say_most_about_the_key(self):
        """G sounds longer, but the song comes from C and goes back to it. Without the first or the last C it is in G."""
        whole = said((self.C, 2.0), (self.G, 6.5), (self.C, 2.0))
        found = harmony(chart(21), whole)
        self.assertEqual(([row[2] for row in found["chords"]], found["tonic"], found["mode"]), ([0, 7, 0], 0, "major"))

    def test_the_last_row_ends_with_the_song(self):
        """A song hardly ever ends on a half beat. What is left after the last one is no row of its own: it can be
        shorter than an answer of the networks, and would be a rest."""
        rows = said((self.C, 4.1))
        for end in (8.005, 8.2):
            found = harmony(chart(end), rows)["chords"]
            self.assertEqual([[*row[:2], *row[2:5]] for row in found], [[0.0, end, *self.C]])

    def test_a_first_bar_that_begins_before_the_recording(self):
        """The file starts in the middle of a bar. The missing beat is a rest, and nothing is taken from the end of the song."""
        rows = said((self.C, 1.5), (self.G, 2.0))
        begun = dict(chart(12), start=4.0, map=[[5.0, 0.0], [12.0, 3.5]])
        self.assertEqual([[*row[:2], *row[2:5]] for row in harmony(begun, rows)["chords"]], [
            [4.0, 5.0, *SILENCE], [5.0, 8.0, *self.C], [8.0, 12.0, *self.G]])

    def test_a_chart_that_is_longer_than_the_recording_ends_with_a_rest(self):
        rows = said((self.C, 4.0))
        self.assertEqual([[*row[:2], *row[2:5]] for row in harmony(chart(16), rows)["chords"]], [
            [0.0, 8.0, *self.C], [8.0, 16.0, *SILENCE]])

    def test_how_sure_a_chord_is(self):
        """The chance that the networks give to its three notes. A rest is sure."""
        rows = said((self.C, 2.0), (SILENCE, 2.0), chance=0.6)
        self.assertEqual([row[5] for row in harmony(chart(8), rows)["chords"]], [0.6, 1.0])

    def test_two_answers_with_one_name_are_one_row(self):
        """Gsus4 with and without its seventh has one name here."""
        rows = said(((7, 7, "sus4"), 4.0))
        rows[len(rows) // 2 :, [86, 88]] = 0.03, 0.9
        self.assertEqual([[*row[:2], *row[2:5]] for row in harmony(chart(8), rows)["chords"]], [[0.0, 8.0, 7, 7, "sus4"]])

    def test_the_answers_are_read_as_their_makers_wrote_them(self):
        """From the list of chords that was published with the networks: which answer of each of the six parts a chord is. The
        bass has one answer more, "none", which comes first."""
        for name, three, bass, seventh, ninth, eleventh, thirteenth in (
                ("—", 0, -1, 0, 0, 0, 0), ("C", 1, 0, 0, 0, 0, 0), ("C/E", 1, 4, 0, 0, 0, 0), ("C/G", 1, 7, 0, 0, 0, 0),
                ("C/Bb", 1, 10, 0, 0, 0, 0), ("C/D", 1, 2, 0, 0, 0, 0), ("Dm", 15, 2, 0, 0, 0, 0), ("Dm/F", 15, 5, 0, 0, 0, 0),
                ("Dm/A", 15, 9, 0, 0, 0, 0), ("Am/G", 22, 7, 0, 0, 0, 0), ("Esus4", 29, 4, 0, 0, 0, 0),
                ("Fsus2", 42, 5, 0, 0, 0, 0), ("Bdim", 60, 11, 0, 0, 0, 0), ("Gaug", 68, 7, 0, 0, 0, 0),
                ("Cmaj7", 1, 0, 1, 0, 0, 0), ("G7", 8, 7, 2, 0, 0, 0), ("Dm7", 15, 2, 2, 0, 0, 0), ("Bm7b5", 60, 11, 2, 0, 0, 0),
                ("C#dim7", 50, 1, 3, 0, 0, 0), ("Fmaj9", 6, 5, 1, 1, 0, 0), ("G9", 8, 7, 2, 1, 0, 0), ("Am9", 22, 9, 2, 1, 0, 0),
                ("Gsus4", 32, 7, 2, 0, 0, 0), ("D9", 3, 2, 2, 1, 1, 0), ("D9", 3, 2, 2, 1, 1, 1)):
            rows = np.full((200, 101), 0.001, "f")
            rows[:, [three, 74 + bass, 86 + seventh, 90 + ninth, 94 + eleventh, 97 + thirteenth]] = 0.9
            rows[:, 100] = 0.2
            with self.subTest(name=name):
                self.assertEqual([label(*row[2:5], 0, "major") for row in harmony(chart(8), rows)["chords"]], [name])

    def test_every_answer_of_the_networks_has_a_name(self):
        self.assertEqual((len(STATES), len(set(map(tuple, PLACE)))), (301, 301))
        for name, basses, *_ in KNOWN:
            for up in basses:
                for root in range(12):
                    text = label(root, (root + up) % 12, name, 0, "major")
                    self.assertRegex(text, r"^[A-G](b|#)?[^?]*$")

    def test_the_grid_of_another_meter_and_a_later_start(self):
        rows = said((SILENCE, 1.0), (self.C, 1.5), (self.G, 1.5), (self.C, 1.5))
        found = harmony(dict(chart(11, (3, 4)), start=2.0), rows)["chords"]
        self.assertEqual([[*span[:2], *span[2:5]] for span in found], [
            [2.0, 5.0, *self.C], [5.0, 8.0, *self.G], [8.0, 11.0, *self.C]])
        # A song that was cut at its beginning. The networks have heard the whole recording.
        found = harmony(chart(9, (3, 4)), rows, offset=1.0)["chords"]
        self.assertEqual([[*span[:2], *span[2:5]] for span in found], [
            [0, 3.0, *self.C], [3.0, 6.0, *self.G], [6.0, 9.0, *self.C]])


@unittest.skipUnless(READY, "Optional Studio analysis dependency")
class Hearing(unittest.TestCase):
    def test_a_note_stands_in_its_place(self):
        for key in (33, 45, 57, 69, 81):  # A1 to A5. A4 is the 153rd of the 288 places, three per half tone.
            picture = spectrum(tone([key], overtones=1), 0.0)
            self.assertEqual(set(picture[40:60].argmax(1)), {153 + 3 * (key - 69)})
        self.assertEqual(picture.shape, (1 + 4 * RATE // HOP, 288))

    def test_the_picture_is_the_one_that_the_networks_learned_from(self):
        """A low, a middle and a high note that begin one after the other. The numbers are those of librosa 1.0.1, hybrid_cqt()."""
        t = np.arange(4 * RATE) / RATE
        sound = sum(strength * np.sin(2 * np.pi * pitch * t) * ((t >= begin) & (t < end)) for pitch, strength, begin, end in (
            (55.0, 0.2, 1.0, 3.5), (440.0, 0.1, 0.5, 2.0), (2637.02, 0.05, 2.0, 2.5)))
        picture = spectrum(sound.astype("f"), 0.0)
        for frame, place, value in (
                (33, 45, 1.365), (46, 45, 9.307), (72, 45, 14.435), (150, 45, 7.692), (72, 46, 7.249), (20, 153, 0.124),
                (59, 153, 2.552), (85, 153, 2.241), (59, 155, 0.017), (86, 246, 0.214), (96, 246, 0.328), (107, 246, 0.336),
                (96, 247, 0.178)):
            with self.subTest(frame=frame, place=place):
                self.assertAlmostEqual(float(picture[frame, place]), value, delta=0.003)

    def test_a_recording_between_two_keys_is_heard_where_it_is(self):
        """Old tapes and slowed down videos are up to half a half tone off. Without this the networks name hardly a chord right."""
        for detune in (-0.45, -0.3, -0.1, 0.0, 0.17, 0.3, 0.4):
            sound = np.concatenate([tone(chord, 2.0, detune) for chord in ([48, 60, 64, 67], [43, 59, 62, 67], [45, 60, 64, 69])])
            tuning = tuning_of(sound)
            self.assertAlmostEqual(tuning, 3 * detune, delta=0.15)
            self.assertEqual(spectrum(tone([69], detune=detune, overtones=1), tuning)[50].argmax(), 153)
        self.assertEqual(tuning_of(np.zeros(RATE, "f")), 0.0)

    def test_what_is_out_of_tune_beside_the_band_does_not_count(self):
        """A hum below 150 Hz, a whistle above 4000 Hz and soft tones between them, all a third of a half tone off."""
        band = tone([57, 60, 64, 69], detune=0.05, overtones=1)
        t = np.arange(len(band)) / RATE

        def off(keys, strength):
            return sum(strength * np.sin(2 * np.pi * 440 * 2 ** ((key + 0.4 - 69) / 12) * t) for key in keys).astype("f")

        for name, more in (("hum", off((36, 41, 43, 45, 47), 0.2)), ("whistle", off((109, 111, 113, 115, 117), 0.2)),
                           ("very soft", off(range(70, 94), 0.002)), ("softer than half", off((61, 66, 71, 73, 78, 83, 88, 93), 0.012))):
            with self.subTest(name):
                self.assertAlmostEqual(tuning_of(band + more), 0.15, delta=0.07)

    def test_a_recording_out_of_tune_on_the_right_side_only(self):
        """The three networks do not agree, so their mean counts."""

        class Network:
            def run(self, _, feed):
                place = feed["cqt"].argmax(1)
                return [np.repeat(place[:, None], size, 1).astype("f") + more for size in (73, 13, 4, 4, 3, 3) for more in (-3, 0, 6)]

        t = np.arange(4 * 2 * RATE) / (2 * RATE)
        right = np.rint(9000 * np.sin(2 * np.pi * 440 * 2 ** (0.4 / 12) * t)).astype("<i2")  # A4, nearly half a half tone sharp.
        heard = listen(np.stack([0 * right, right], 1), Network())
        self.assertEqual(set(heard[20:-20, 0]), {153 + 1})

    def test_a_long_song_in_pieces_loses_no_frame(self):
        class Network:
            """Answers with the loudest place of each frame, and remembers how much it was given."""

            def run(self, _, feed):
                sizes.append(len(feed["cqt"]))
                place = feed["cqt"].argmax(1)
                return [np.repeat(place[:, None], size, 1).astype("f") for size in (73, 13, 4, 4, 3, 3) for _ in range(3)]

        sizes, steps = [], []
        seconds = 60
        t = np.arange(seconds * 2 * RATE) / (2 * RATE)
        rising = np.sin(2 * np.pi * 220 * np.cumsum(2 ** (t / seconds)) / (2 * RATE))  # An octave in a minute.
        heard = listen(np.repeat(np.rint(rising * 9000).astype("<i2")[:, None], 2, 1), Network(), steps.append)
        self.assertEqual(heard.shape, (1 + seconds * RATE // HOP, 101))
        self.assertEqual(sizes, [PIECE + MARGIN, PIECE + 2 * MARGIN, len(heard) - 2 * PIECE + MARGIN])
        inner = heard[20:-20, 0]
        self.assertTrue((np.diff(inner) >= 0).all() and inner[-1] - inner[0] > 33)
        self.assertEqual(steps, sorted(steps))
        self.assertTrue(steps[0] == 0 and 80 < steps[-1] < 100)
        self.assertAlmostEqual(float(heard[500, 100]), 9000 / 32768 / 2**0.5, delta=0.01)

    def test_the_file_with_fewer_networks_says_the_same(self):
        """A small file with the names of the published one: five networks with six answers each, and what comes after them."""
        names = [f"/Softmax{'_%d' % n if n else ''}_output_0" for n in range(30)]
        graph = [_port(11, "cqt", FLOAT, (2, 3)), *(_port(12, f"mean{k}", FLOAT, (2, 3)) for k in range(6))]
        for k, name in enumerate(names):
            graph += [_values(f"table{k}", np.float32([[k + 1, 1, 0]]), FLOAT), _node("Mul", f"cqt table{k}", f"warm{k}"),
                      _node("Softmax", f"warm{k}", name)]
        for k in range(6):
            graph.append(_node("Mean", " ".join(names[5 * k : 5 * k + 5]), f"mean{k}"))
        file = b"".join([_int(1, 8), _put(7, *graph, _put(2, "g")), _put(8, _int(2, 13))])
        picture = np.float32([[0.1, 0.5, 0.2], [0.9, 0.3, 0.4]])
        whole = ort.InferenceSession(file, providers=["CPUExecutionProvider"]).run(None, {"cqt": picture})
        for many in (1, 3, 5):
            small = cut(file, many)
            answers = ort.InferenceSession(small, providers=["CPUExecutionProvider"]).run(None, {"cqt": picture})
            self.assertEqual(len(answers), 6 * many)
            self.assertEqual(small.count(b"table"), 2 * 6 * many)  # Once as a table, once in the node that uses it.
            for k in range(0, 30, 5):  # The standard wants a node behind those that it needs: first the one with the table.
                self.assertLess(small.rindex(f"table{k}".encode()), small.index(names[k].encode()))
            if many == 5:
                for k in range(6):
                    np.testing.assert_allclose(np.mean(answers[5 * k : 5 * k + 5], 0), whole[k], atol=1e-6)

    def test_the_networks_calculate_with_32_bits(self):
        """The norms in the published file do it with 64. That takes a third of the time and changes no answer."""
        norm = "/nets.0/norm/%s_output_0"
        graph = [_port(11, "cqt", FLOAT, (2, 3)), _values("least", np.float64(1e-5), 11),
                 _node("Cast", "cqt", norm % "Cast", to=11), _node("Mul", f"{norm % 'Cast'} {norm % 'Cast'}", norm % "Mul"),
                 _node("Cast", norm % "Mul", norm % "Cast_1", to=FLOAT), _node("Cast", norm % "Cast_1", norm % "Cast_2", to=11),
                 _node("Add", f"{norm % 'Cast_2'} least", norm % "Add"), _node("Cast", norm % "Add", norm % "Cast_3", to=FLOAT)]
        for n in range(30):
            graph.append(_node("Softmax", norm % "Cast_3", f"/Softmax{'_%d' % n if n else ''}_output_0"))
        graph += [_put(2, "g"), _port(12, "/Softmax_output_0", FLOAT, (2, 3))]
        file = b"".join([_int(1, 8), _put(7, *graph), _put(8, _int(2, 13))])
        picture = np.float32([[0.1, 0.5, 0.2], [0.9, 0.3, 0.4]])
        small = cut(file, 1)
        to_64 = b"to" + _int(3, 11)
        self.assertEqual((file.count(to_64), small.count(to_64)), (2, 1))  # A small sum with a number of 64 bits stays.
        before, after = (ort.InferenceSession(one, providers=["CPUExecutionProvider"]).run(None, {"cqt": picture})[0]
                         for one in (file, small))
        np.testing.assert_allclose(after, before, atol=1e-6)

    def test_the_numbers_in_a_file_are_read_at_any_size(self):
        self.assertEqual(song_chords._number(b"\x7f", 0), (127, 1))
        self.assertEqual(song_chords._number(b"x\xac\x02", 1), (300, 3))
        self.assertEqual([(n, c) for n, c, _ in song_chords._parts(b"\x08\x05\x12\x02hi")], [(1, 5), (2, b"hi")])


if __name__ == "__main__":
    unittest.main()
