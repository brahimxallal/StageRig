"""Invented set layouts. Positions are written as bar numbers in 4/4."""

import time
import unittest
import zlib

from set_songs import find_songs, locator_kind, song_at, take_plan


def b(bar):
    return (bar - 1) * 4.0


def clip(track, first, last, source="", flags=0):
    return [track, b(first), b(last), zlib.crc32(source.encode()) & 0x7FFFFFFF if source else 0, flags]


def stems(song, first, last):
    return [clip(track, first, last, f"{song}-{track}.wav") for track in range(4)]


def loops(first, last):
    return [clip(track, bar, min(bar + 8, last), f"{track}-loop.wav") for track in range(3)
            for bar in range(first, last, 8)]


def cues(*marks):
    return [(name, b(bar)) for name, bar in marks]


THREE = stems("A", 1, 81) + stems("B", 85, 165) + stems("C", 169, 250)
TITLES = cues(("Blue Moon", 1), ("Fly", 85), ("Autumn", 169))


class FindSongTests(unittest.TestCase):
    def assert_songs(self, locators, clips, wanted, **options):
        songs = find_songs(locators, clips, **options)
        got = [(song.start / 4 + 1, None if song.end is None else song.end / 4 + 1) for song in songs]
        self.assertEqual(got, wanted)
        return songs

    def test_one_song_with_parts_is_one_song(self):
        parts = cues(("Intro", 1), ("Verse 1", 9), ("Chorus", 25), ("Verse 2", 41), ("Bridge", 73))
        songs = self.assert_songs(parts, loops(1, 97), [(1, 97)])
        self.assertTrue(songs[0].sure)
        self.assertIsNone(songs[0].next)

    def test_named_songs_with_their_parts(self):
        marks = cues(("Blue Moon", 1), ("Verse", 9), ("Fly", 85), ("Verse 1", 93), ("Autumn", 169), ("Solo", 190))
        songs = self.assert_songs(marks, THREE, [(1, 81), (85, 165), (169, 250)])
        self.assertEqual([(s.name, s.sure) for s in songs], [("Blue Moon", True), ("Fly", True), ("Autumn", True)])
        self.assertEqual(songs[0].next, b(85))

    def test_songs_back_to_back_have_no_guessed_end(self):
        clips = stems("A", 1, 81) + stems("B", 81, 161) + stems("C", 161, 250)
        songs = self.assert_songs(cues(("Blue Moon", 1), ("Fly", 81), ("Autumn", 161)), clips,
                                  [(1, None), (81, None), (161, 250)])
        self.assertFalse(songs[0].sure)

    def test_end_locator_wins(self):
        songs = self.assert_songs(cues(("Blue Moon", 1), ("End", 78)), stems("A", 1, 81), [(1, 78)])
        self.assertTrue(songs[0].sure)

    def test_long_passage_without_backing(self):
        clips = [clip(0, 1, 41, "a.wav"), clip(0, 49, 97, "a.wav")]
        self.assert_songs([], clips, [(1, 97)])
        parked = self.assert_songs([], stems("A", 1, 97) + [clip(0, 300, 316, "old.wav")], [(1, 97)])
        self.assertFalse(parked[0].sure)

    def test_no_locators_splits_at_silence_with_other_material(self):
        songs = self.assert_songs([], THREE, [(1, 81), (85, 165), (169, 250)])
        self.assertEqual([s.sure for s in songs], [False, False, True])

    def test_takes_and_armed_tracks_are_not_backing(self):
        backing = [clip(0, 1, 97, "a.wav")]
        takes = [clip(1, 1, 101, "take.wav", 1), clip(2, 1, 120, "guide.wav", 2)]
        self.assert_songs([], backing + takes, [(1, 97)])
        self.assert_songs([], backing + [clip(3, 1, 120, "piano.wav")], [(1, 97)], armed={3})

    def test_a_stray_name_does_not_start_a_song(self):
        self.assert_songs(cues(("Intro", 1), ("Filter opens", 49)), loops(1, 97), [(1, 97)])

    def test_numbered_locators(self):
        songs = self.assert_songs(cues(("1", 1), ("2", 85), ("3", 169)), THREE, [(1, 81), (85, 165), (169, 250)])
        self.assertEqual(songs[1].name, "")

    def test_part_names_in_other_languages(self):
        for name in ("1. Strophe", "2. Refrain", "Zwischenspiel", "Einleitung", "A-Teil", "Brücke", "Couplet 2",
                     "Pré-refrain", "Pont", "Verso 1", "Estribillo", "Puente", "Interludio", "Introducción"):
            self.assertEqual(locator_kind(name)[0], "section", name)
        for name in ("Bridge Over Troubled Water", "1. Yesterday", "Final Countdown"):
            self.assertEqual(locator_kind(name)[0], "title", name)
        german = cues(("Intro", 1), ("1. Strophe", 17), ("2. Refrain", 41), ("Zwischenspiel", 73))
        self.assert_songs(german, loops(1, 97), [(1, 97)])

    def test_only_known_words_may_stand_before_a_part(self):
        for name in ("Guitar solo", "Piano intro", "Last chorus", "Drum Break", "Second Verse"):
            self.assertEqual(locator_kind(name)[0], "section", name)
        for name in ("London Bridge", "Burning Bridge", "Broken Drop", "Gimme Solo"):
            self.assertEqual(locator_kind(name)[0], "title", name)

    def test_song_under_the_playhead(self):
        songs = find_songs(TITLES, THREE)
        for bar, start in ((1, 1), (50, 1), (82, 85), (100, 85), (260, 169)):
            self.assertEqual(song_at(songs, b(bar)).start, b(start), bar)
        self.assertIsNone(song_at([], 0))

    def test_a_big_set_is_read_quickly(self):
        rows = [[t, 40.0 * k + t % 3, 40.0 * k + 38, 1000 * t + k, 0] for t in range(40) for k in range(25)]
        marks = [(f"Title {chr(65 + i % 26)}{chr(97 + i // 26)}", 16.0 * i) for i in range(60)]
        for locators in (marks, []):
            took = []
            for _ in range(5):  # The best of them is the code, the others can hold a pause of a busy test machine.
                began = time.perf_counter()
                find_songs(locators, rows)
                took.append(time.perf_counter() - began)
            self.assertLess(min(took), .05)


class TakePlanTests(unittest.TestCase):
    def setUp(self):
        self.songs = find_songs(TITLES, THREE)

    def plan(self, beat, origin="start", songs=None, locators=TITLES):
        return take_plan(self.songs if songs is None else songs, locators, beat, origin, 120)

    def test_record_starts_at_the_song_under_the_playhead(self):
        plan = self.plan(b(100))
        self.assertEqual((plan["name"], plan["start"], plan["end"], plan["sure"]), ("Fly", b(85), b(165), True))
        self.assertEqual((plan["limit"], plan["quiet"]), (b(169), 2.0))  # The next song comes before 8 s of tail.
        self.assertEqual(self.plan(b(200))["limit"], b(250) + 16)  # 8 s at 120 BPM.

    def test_playhead_keeps_the_place_and_takes_the_songs_end(self):
        plan = self.plan(b(100), "playhead")
        self.assertEqual((plan["start"], plan["end"]), (-1.0, b(165)))

    def test_a_locator_that_is_no_part_starts_there(self):
        marks = TITLES + cues(("Sax enters", 100), ("Chorus", 110))
        self.assertEqual(self.plan(b(100), locators=marks)["start"], b(100))
        self.assertEqual(self.plan(b(100), locators=marks)["name"], "Sax enters")
        self.assertEqual(self.plan(b(110), locators=marks)["start"], b(85))

    def test_a_guessed_end_waits_longer(self):
        songs = find_songs([], [clip(0, 1, 41, "a.wav"), clip(0, 300, 316, "old.wav")])
        plan = self.plan(0, songs=songs, locators=[])
        self.assertEqual((plan["quiet"], plan["limit"], plan["sure"]), (10.0, -1.0, False))

    def test_a_guessed_next_song_never_cuts_a_take(self):
        """It may be the same song after a long pause. The take ends when the player does."""
        songs = find_songs([], [clip(0, 1, 101, "a.wav"), clip(0, 110, 210, "b.wav")])
        self.assertEqual([s.named for s in songs], [True, False])
        plan = self.plan(0, songs=songs, locators=[])
        self.assertEqual((plan["end"], plan["limit"], plan["quiet"]), (songs[0].end, -1.0, 10.0))

    def test_no_end_and_no_songs(self):
        songs = find_songs(cues(("Blue Moon", 1), ("Fly", 85)), [])
        plan = self.plan(0, songs=songs, locators=[])
        self.assertEqual((plan["end"], plan["limit"]), (-1.0, b(85)))
        self.assertEqual(self.plan(37, songs=[], locators=[]),
                         {"name": "", "start": 0.0, "end": -1.0, "limit": -1.0, "quiet": 10.0, "sure": False})
        self.assertEqual(self.plan(b(400), "playhead")["end"], -1.0)


if __name__ == "__main__":
    unittest.main()
