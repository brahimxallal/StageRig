"""The sound of a finished video: as loud as others, the player in front, nothing moved and nothing lost."""

import importlib.util
import json
import re
import subprocess
import sys
import tempfile
import threading
import tracemalloc
import unittest
from functools import lru_cache
from pathlib import Path
from unittest.mock import patch

import studio
import studio_device
from test_studio import Net, item, packed

sys.path.append(str(Path(__file__).resolve().parent.parent / "scripts"))
try:
    import numpy as np
    import cover_maker
    import mastering
    from imageio_ffmpeg import get_ffmpeg_exe  # The same FFmpeg that Studio brings.
except ImportError:
    np = None
try:
    import pedalboard
except ImportError:
    pedalboard = None
try:
    import pyloudnorm  # A second judge of the loudness that shares nothing with FFmpeg. It needs scipy, so only tests have it.
except ImportError:
    pyloudnorm = None

RATE = 48000
PLAYS = (3, 7), (11, 14)  # Seconds of a take of 16 in which somebody plays. The last chord of each sounds until 7.9 and 13.9.
WAYS = ["Filters"] + ["Pedals"] * bool(pedalboard)


def tone(pitch, seconds, rate, bright, fades, chance):
    t = np.arange(int(seconds * rate)) / rate
    waves = [bright ** n * np.sin(2 * np.pi * 440 * 2 ** ((pitch - 69) / 12) * (n + 1) * t + chance.uniform(0, 6)) for n in range(8)]
    return sum(waves) * np.exp(-fades * t) * np.minimum(1, t / .004)


@lru_cache(None)
def band(seconds, rate=RATE, plays=PLAYS, seed=1):
    """A song with drums, bass and chords, and a player who plays the same chords and a tune now and then."""
    chance, song, keys = np.random.default_rng(seed), np.zeros((int(seconds * rate), 2)), np.zeros((int(seconds * rate), 2))

    def put(where, second, sound, sides=(1, 1)):
        at = int(second * rate)
        where[at:at + len(sound)] += sound[:len(where) - at, None] * np.array(sides)

    for beat in range(int(seconds * 2)):
        at, (low, *chord) = beat / 2, [(36, 60, 64, 67), (33, 57, 60, 64), (29, 53, 57, 60), (31, 55, 59, 62)][beat // 4 % 4]
        t = np.arange(int(.15 * rate)) / rate
        drum = np.sin(2 * np.pi * (50 + 60 * np.exp(-30 * t)) * t) if beat % 2 else .5 * chance.normal(0, 1, len(t))
        put(song, at, .25 * drum * np.exp(-20 * t))
        put(song, at, .2 * tone(low, .48, rate, .7, 2, chance))
        for pitch in chord if beat % 4 == 0 else ():
            put(song, at, .06 * tone(pitch, 2, rate, .5, .6, chance), (1, .6))
        if any(a <= at < b for a, b in plays):
            put(keys, at, .12 * tone(chord[chance.integers(3)] + 12, .5, rate, .5, 3, chance), (.8, 1))
            for pitch in chord if beat % 4 == 0 else ():
                put(keys, at, .05 * tone(pitch, 1.9, rate, .5, 1, chance), (.8, 1))
    song, keys = song * .5, keys * .5
    song.flags.writeable = keys.flags.writeable = False  # They are kept for other tests.
    return song, keys


def echo(sound, rate=RATE):
    late = int(.11 * rate)
    return np.concatenate([np.zeros((late, 2)), .3 * sound[:-late, ::-1]])


def db(ratio):
    return 20 * np.log10(np.maximum(ratio, 1e-9))


@unittest.skipUnless(np, "Optional Studio dependency")
class MasteringTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        program = patch.object(cover_maker, "FFMPEG", Path(get_ffmpeg_exe()))
        program.start()
        self.addCleanup(program.stop)

    def save(self, name, sound, rate=RATE, kind="pcm_s24le"):
        path = self.folder / name
        subprocess.run([get_ffmpeg_exe(), "-v", "error", "-y", "-f", "f32le", "-ar", str(rate), "-ac", str(sound.shape[1]), "-i", "-",
                        "-c:a", kind, str(path)], input=sound.astype("<f4").tobytes(), check=True)
        return str(path)

    def load(self, path):
        data = subprocess.run([get_ffmpeg_exe(), "-v", "error", "-i", str(path), "-f", "f32le", "-"], capture_output=True, check=True)
        return np.frombuffer(data.stdout, "<f4").reshape(-1, 2).astype(float)

    def master(self, mix, stems=(), way="", covered=None, **more):
        """mix is a file or a sound. stems: rows of (kind, sound, how much louder it is in the mix than in its file)."""
        rate = more.pop("rate", RATE)
        mix = mix if isinstance(mix, str) else self.save("take.wav", mix, rate)
        stems = [{"kind": kind, "file": self.save(f"part {n}.wav", sound / gain, rate), "at": 0, "gain": gain}
                 for n, (kind, sound, gain) in enumerate(stems)]
        out, scratch, self.told = str(self.folder / "out.wav"), str(self.folder / "scratch"), []
        chain = getattr(mastering, way) if way else mastering.board
        with patch.object(mastering, "board", chain):
            self.did = mastering.master(stems, mix, out, scratch, cover_maker.run, cover_maker.start, covered, self.told.append)
        self.assertFalse(Path(scratch).exists())
        json.dumps(self.did, allow_nan=False)
        self.assertEqual(self.told, sorted(self.told))
        self.assertTrue(all(0 <= percent < 100 for percent in self.told))
        return self.load(out)

    def is_right(self, sound, rate=RATE):
        """As loud as asked and never too high, for FFmpeg, for pyloudnorm and for a look at the wave itself."""
        out = str(self.folder / "out.wav")
        lufs, peak = mastering.judge(cover_maker.run, ["-i", out])
        self.assertAlmostEqual(lufs, -14, delta=.5)
        self.assertLessEqual(peak, -1)
        self.assertEqual((lufs, peak), (self.did["lufs"], self.did["dbtp"]))
        if pyloudnorm:
            self.assertAlmostEqual(pyloudnorm.Meter(rate).integrated_loudness(sound), -14, delta=.5)
        for side in sound.T:
            size = 2 ** (len(side) + 200).bit_length()
            self.assertLessEqual(db(np.abs(np.fft.irfft(np.fft.rfft(side, size), 4 * size) * 4).max()), -.9)

    def in_place(self, sound, mix):
        self.assertEqual(sound.shape, mix.shape)
        size = 2 ** (2 * len(mix)).bit_length()
        fits = np.fft.irfft(np.fft.rfft(sound[:, 0], size) * np.fft.rfft(mix[:, 0], size).conj())
        self.assertEqual(int(np.argmax(fits)), 0)

    def shares(self, sound, *parts):
        """How loud each part is in each second of a sound, in dB of what it was. NaN where it is silent."""
        rows = []
        sound, *parts = (np.diff(x, axis=0, append=0) for x in (sound, *parts))  # Without the lows, which get a filter.
        for at in range(0, len(sound) - RATE + 1, RATE):
            some = np.stack([p[at:at + RATE].ravel() for p in parts], 1)
            there = (some ** 2).mean(0) > 1e-9
            row = np.full(len(parts), np.nan)
            if there.any():
                row[there] = db(np.linalg.lstsq(some[:, there], sound[at:at + RATE].ravel(), rcond=None)[0])
            rows.append(row)
        return np.array(rows).T

    def test_the_player_comes_forward_and_the_song_makes_room_only_while_somebody_plays(self):
        song, keys = band(16)
        room, playing, pause = echo(keys), np.r_[3:7, 11:14], np.r_[1, 2, 9, 15]
        for quieter in (1, .4):
            mix, player = song + quieter * (keys + room), quieter * (keys + room)
            stems = [("backing", song, 1), ("played", quieter * keys, 1), ("return", quieter * room, 1)]
            with self.subTest("only the balance", quieter=quieter), patch.object(mastering, "TARGET", -24), \
                    patch.object(mastering.Filters, "filters", ()):  # So quiet that the limiter has nothing to do.
                now, forward = self.shares(self.master(mix, stems, "Filters"), song, player)
                self.assertEqual(self.did["parts"], 3)
                usual, down, up = np.median(now[pause]), self.did["pocket"], self.did["lift"]
                self.assertTrue(2 <= down <= 4 and up + down >= 2, self.did)
                np.testing.assert_allclose(now[pause], usual, atol=.05)
                np.testing.assert_allclose(now[playing], usual - down, atol=.3)
                np.testing.assert_allclose(forward[playing], usual + up, atol=.3)
            for way in WAYS:
                with self.subTest(way=way, quieter=quieter):
                    sound = self.master(mix, stems, way)
                    self.is_right(sound)
                    self.in_place(sound, mix)
                    self.assertEqual((self.did["pocket"], self.did["lift"], self.did["with"]), (down, up, way.lower()))
                    # The compressor and the limiter give back a bit of the pocket. The player keeps all of the distance.
                    now, forward = self.shares(sound, song, player)
                    self.assertTrue(1.8 <= np.median(now[pause]) - np.median(now[playing]) <= 4.3)
                    self.assertGreater(np.median(forward[playing] - now[playing]), up + down - .2)

    def test_the_pocket_is_2_to_4_db_deep_and_shut_in_pauses(self):
        song, keys = band(16)
        for ahead, pocket, lift in ((.1, 4, 9), (.6, 4, None), (3, 2, 0)):
            rows = [(RATE, [x[at:at + RATE].astype("f4") for x in (song + ahead * keys, song, ahead * keys)])
                    for at in range(0, len(song), RATE)]
            plan = mastering.balance(*mastering.look(rows, ["backing", "played"], RATE))
            self.assertAlmostEqual(plan["main"], 1, delta=.001)
            self.assertEqual(plan["pocket"], pocket)
            self.assertTrue(plan["lift"] == lift or lift is None and 0 < plan["lift"] < 9, plan["lift"])
            room = plan["room"]
            self.assertEqual(len(room), 16 * 50)
            for start, end in PLAYS:
                self.assertAlmostEqual(room[start * 50], -pocket, delta=.01)  # Open when the first note comes.
                np.testing.assert_allclose(room[start * 50:end * 50], -pocket, atol=.6)  # Notes fade a little.
            for start, end in ((0, 2.9), (9, 10.9), (15, 16)):
                np.testing.assert_allclose(room[round(start * 50):round(end * 50)], 0, atol=.01)
            self.assertLess(np.abs(np.diff(room)).max(), 2.2)  # Never a click.

    def test_a_song_that_is_louder_in_the_pauses_makes_no_player_quieter(self):
        song, keys = band(16)
        ahead = []
        for louder in (1, 6):
            rest = song.copy()
            for start, end in ((0, 2), (8.5, 10), (14.5, 16)):  # Nobody plays there.
                rest[int(start * RATE):int(end * RATE)] *= louder
            rows = [(RATE, [x[at:at + RATE].astype("f4") for x in (rest + keys, rest, keys)]) for at in range(0, len(song), RATE)]
            ahead.append(mastering.balance(*mastering.look(rows, ["backing", "played"], RATE))["ahead"])
        self.assertAlmostEqual(*ahead, delta=.15)

    def test_an_effect_counts_for_how_loud_the_player_is(self):
        song, keys = band(16)
        room, ahead = 3 * echo(keys), []
        for kinds, parts in ((("backing", "played"), (song, keys + room)), (("backing", "played", "return"), (song, keys, room))):
            rows = [(RATE, [x[at:at + RATE].astype("f4") for x in (song + keys + room, *parts)]) for at in range(0, len(song), RATE)]
            ahead.append(mastering.balance(*mastering.look(rows, kinds, RATE))["ahead"])
        self.assertAlmostEqual(*ahead, delta=.15)

    def test_parts_are_found_in_the_mix_where_they_are_and_not_where_their_files_begin(self):
        song, keys = band(12, plays=((2, 10),))
        room = echo(keys + .3 * song)
        mix = np.round((song + .1 * keys + .1 * room) * 32767) / 32767
        moved = [np.roll(x, late, 0) for x, late in ((song, 37), (.1 * keys, -520), (.1 * room, 2400))]
        rows = [(RATE, [x[at:at + RATE].astype("f4") for x in (mix, *moved)]) for at in range(0, len(mix), RATE)]
        self.assertEqual(mastering.places(rows, ["backing", "played", "return"], RATE), [-37, 520, -2400])
        other, _ = band(12, seed=9)  # A file of another take.
        rows = [(RATE, [x[at:at + RATE].astype("f4") for x in (mix, song, other[::-1])]) for at in range(0, len(mix), RATE)]
        self.assertEqual(mastering.places(rows, ["backing", "played"], RATE), [0, None])

    def test_a_long_tone_stays_where_live_says_it_is(self):
        song, _ = band(12)  # The tone fits as well a wave later, 66 times within the reach.
        organ = .05 * sum(np.sin(2 * np.pi * 220 * n * np.arange(len(song)) / RATE) / n for n in (1, 2, 3))[:, None] * [1, .6]
        rows = [(RATE, [x[at:at + RATE].astype("f4") for x in (song + organ, song, organ)]) for at in range(0, len(song), RATE)]
        self.assertEqual(mastering.places(rows, ["backing", "played"], RATE), [0, 0])

    def test_an_effect_far_from_its_instruments_is_something_else(self):
        song, keys = band(12, plays=((2, 10),))
        for late, place in ((1000, -1000), (9600, None)):
            room = echo(keys)
            rows = [(RATE, [x[at:at + RATE].astype("f4") for x in (song + keys + room, song, keys, np.roll(room, late, 0))])
                    for at in range(0, len(song), RATE)]
            self.assertEqual(mastering.places(rows, ["backing", "played", "return"], RATE), [0, 0, place])

    def test_a_part_that_begins_later_or_was_taken_before_the_fader_makes_no_difference(self):
        song, keys = band(12, plays=((2, 10),))
        plain = self.master(song + keys, [("backing", song, 1), ("played", keys, 1)])
        early = self.master(song + keys, [("backing", np.roll(song, 700, 0), .5), ("played", np.roll(keys, -300, 0), .25)])
        self.assertLess(np.abs(plain - early)[RATE:-RATE].max(), .02)

    def test_an_instrument_that_nobody_touched_is_in_nobodys_way(self):
        song, keys = band(12, plays=((2, 10),))
        stems = [("backing", song, 1), ("played", keys, 1)]
        plain = self.master(song + keys, stems)
        self.assertEqual(self.did["parts"], 2)
        silent = [("played", 0 * keys, 1), ("return", 0 * keys, 1)]
        np.testing.assert_allclose(self.master(song + keys, [*stems, *silent]), plain, atol=1e-3)

    @unittest.skipUnless(pedalboard, "It comes on demand")
    def test_the_chain_goes_on_from_one_second_to_the_next(self):
        waves = .3 + .4 * np.sin(2 * np.pi * 300 * np.arange(3 * RATE) / RATE)[:, None] * [1, .5]  # A new start would be a click here.
        chain, waves = mastering.Pedals(RATE), waves.astype("f4")
        seconds = [chain(waves[at:at + RATE]) for at in range(0, len(waves), RATE)]
        np.testing.assert_allclose(np.concatenate(seconds), mastering.Pedals(RATE)(waves), atol=1e-5)

    def test_what_no_part_has_is_still_there(self):
        song, keys = band(12, plays=((2, 10),))
        other, _ = band(12, seed=5)
        sound = self.master(song + keys + .5 * other, [("backing", song, 1), ("played", keys, 1)])
        self.is_right(sound)
        now, rest, player = self.shares(sound, song, .5 * other, keys)
        self.assertLess(np.nanmedian(np.abs(now - rest)), .3)
        self.assertGreater(np.nanmedian((player - rest)[3:9]), 1.5)

    def test_a_player_who_cannot_be_found_in_the_mix_changes_nothing(self):
        song, keys = band(10)
        wrong, _ = band(10, seed=9)
        mix = song + keys
        plain = self.master(mix)
        self.assertEqual(self.did["parts"], 0)
        np.testing.assert_array_equal(self.master(mix, [("backing", song, 1), ("played", wrong[::-1], 1)]), plain)
        self.assertEqual(self.did["parts"], 0)
        np.testing.assert_array_equal(self.master(mix, [("backing", song, 1)]), plain)  # Nobody played.
        np.testing.assert_array_equal(self.master(mix, [("backing", song, 1), ("played", 0 * keys, 1)]), plain)
        np.testing.assert_array_equal(self.master(mix, [("played", keys, 1)]), plain)  # Most of the mix is in no part.
        hum = np.random.default_rng(4).normal(0, 1e-3, mix.shape)  # An open microphone.
        np.testing.assert_array_equal(self.master(mix, [("backing", mix - hum, 1), ("played", hum, 1)]), plain)
        gone = [{"kind": "played", "file": str(self.folder / "gone.wav"), "at": 0, "gain": 1}]
        with patch.object(mastering, "board", mastering.Filters):
            did = mastering.master(gone, self.save("take.wav", mix), str(self.folder / "out.wav"), str(self.folder / "s"),
                                   cover_maker.run, cover_maker.start)
        self.assertEqual(did["parts"], 0)

    def test_without_parts_only_the_level_changes(self):
        song, keys = band(10)
        mix = .1 * np.tanh(40 * (song + keys))  # So dense that it can get louder without a limiter.
        sound = self.master(mix)
        self.is_right(sound)
        self.in_place(sound, mix)
        louder = (sound * mix).sum() / (mix * mix).sum()
        self.assertAlmostEqual(db(louder), self.did["gain"], delta=.05)
        self.assertLess(db(np.abs(sound - louder * mix).max() / np.abs(sound).max()), -80)

    def test_every_kind_of_take_gets_its_sound(self):
        song, keys = band(8, plays=((1, 7),))
        hits = np.zeros((8 * RATE, 2))
        for at in range(0, 8 * RATE, RATE // 2):
            hits[at:at + 900] = (np.sin(np.arange(900) * .3) * np.exp(-np.arange(900) / 200))[:, None]
        kinds = {
            "only the song": song, "only the player": keys, "very quiet": .03 * (song + keys), "only one side": keys * [1, 0],
            "higher than a file can hold": 8 * (song + keys), "a second": (song + keys)[:RATE]}
        for name, mix in kinds.items():
            with self.subTest(name):
                sound = self.master(self.save("take.wav", mix, kind="pcm_f32le"))
                self.is_right(sound)
                self.in_place(sound, mix)
        # Single hits would have to be crushed to be as loud. They stay quieter instead, but not too high.
        self.in_place(self.master(.8 * hits), hits)
        self.assertTrue(self.did["lufs"] < -15 and self.did["dbtp"] <= -1, self.did)
        # What is far below a song is the noise of the room, and that doesn't get as loud as one.
        self.master(5e-3 * (song + keys))
        self.assertEqual(self.did["gain"], mastering.MOST)

    def test_a_take_that_ends_within_a_second_stays_as_long(self):
        song, keys = (sound[:7 * RATE + 14401] for sound in band(8, plays=((1, 7),)))
        self.in_place(self.master(song + keys, [("backing", song, 1), ("played", keys, 1)]), song + keys)
        self.assertEqual(self.did["parts"], 2)

    def test_every_kind_of_file_gets_its_sound(self):
        for name, rate, kind, sides in (("take.wav", 44100, "pcm_s16le", 2), ("take.wav", 48000, "pcm_s24le", 1),
                                        ("take.aif", 44100, "pcm_s24be", 2), ("take.wav", 96000, "pcm_f32le", 2)):
            with self.subTest(name=name, rate=rate, kind=kind, sides=sides):
                song, keys = band(6, rate, plays=((1, 5),))
                mix = song + keys
                stems = [("backing", song, 1), ("played", keys, 1)] if sides == 2 else ()
                sound = self.master(self.save(name, mix[:, :sides], rate, kind), stems, rate=rate)
                self.is_right(sound, rate)
                self.in_place(sound, mix if sides == 2 else mix[:, [0, 0]])
                self.assertEqual(self.did["parts"], len(stems))
                about = subprocess.run([get_ffmpeg_exe(), "-hide_banner", "-i", str(self.folder / "out.wav")], capture_output=True).stderr
                self.assertRegex(about, rb"pcm_s24le .*, %d Hz, " % rate)

    def test_one_channel_is_as_loud_on_both_sides(self):
        song, _ = band(4)
        rows = mastering.pieces(cover_maker.start, RATE, [(self.save("take.wav", song[:, :1]), 0, 1)])
        np.testing.assert_allclose(np.concatenate([sound[:long] for long, (sound,) in rows]), song[:, [0, 0]], atol=1e-4)

    def test_both_sides_get_the_same_gain_whichever_is_louder(self):
        for way in WAYS:
            with self.subTest(way=way):
                sounds = []
                for sides in ([1, .2], [.2, 1]):
                    song, keys = (sound[:, :1] * sides for sound in band(10))
                    sounds.append(self.master(song + keys, [("backing", song, 1), ("played", keys, 1)], way))
                    self.assertEqual(self.did["parts"], 2)
                np.testing.assert_allclose(sounds[0][:, 1], .2 * sounds[0][:, 0], atol=1e-3)
                np.testing.assert_allclose(sounds[1][:, ::-1], sounds[0], atol=1e-3)

    def test_rumble_goes_and_loud_and_quiet_come_closer_in_both_ways(self):
        song, keys = (.25 * sound for sound in band(16, plays=((1, 15),)))
        louder = np.where(np.arange(16 * RATE) < 8 * RATE, 1, 4)[:, None]  # 12 dB from the middle on.
        song, keys, slow = song * louder, keys * louder, np.arange(16 * RATE) / RATE
        rumble = .1 * np.sin(2 * np.pi * 8 * slow)[:, None] * [1, 1]
        for way in WAYS:
            with self.subTest(way=way):
                sound = self.master(song + keys + rumble, [("backing", song + rumble, 1), ("played", keys, 1)], way)
                (now,) = self.shares(sound, song + keys)
                self.assertTrue(2 < np.median(now[1:7]) - np.median(now[9:15]) < 7, now)
                left = np.abs(np.exp(-2j * np.pi * 8 * slow[:7 * RATE]) @ sound[:7 * RATE, 0]) / (.05 * 7 * RATE)
                self.assertLess(db(left) - np.median(now[1:7]), -9)

    def test_silence_stays_silence(self):
        for mix in (np.zeros((RATE * 2, 2)), np.random.default_rng(0).normal(0, 1e-5, (RATE * 2, 2))):
            sound = self.master(mix, [("played", mix, 1)])
            self.assertEqual((self.did, sound.shape), ({"lufs": None, "dbtp": None, "gain": 0, "parts": 0}, mix.shape))
            self.assertLess(np.abs(sound - mix).max(), 1e-6)

    def test_what_the_mix_lost_at_the_top_comes_back_from_the_parts(self):
        song, keys = band(10, plays=((1, 9),))
        whole = 4 * (song + keys)
        cut = np.clip(whole, -1, 1)
        self.assertGreater((np.abs(whole) > 1).mean(), .002)
        stems = [("backing", 4 * song, 1), ("played", 4 * keys, 1)]
        with patch.object(mastering, "CEILING", 90), patch.object(mastering.Filters, "filters", ()):  # Nothing but the new balance.
            wanted = self.master(self.save("whole.wav", whole, kind="pcm_f32le"),
                                 [(kind, sound / 8, 8) for kind, sound, _ in stems], "Filters")
            repaired = self.master(self.save("cut.wav", cut), [(kind, sound / 8, 8) for kind, sound, _ in stems], "Filters")
        gain = (wanted * repaired).sum() / (repaired * repaired).sum()
        self.assertLess(db(np.abs(wanted - gain * repaired).max()), -30)
        self.assertGreater(db(np.abs(whole - cut).max()), -10)

    def test_only_the_part_with_a_picture_counts(self):
        song, keys = band(12)
        mix = song + keys
        mix[:6 * RATE] *= .1
        seen = self.save("seen.wav", self.master(mix, covered=(0, 6))[:6 * RATE])
        self.assertAlmostEqual(mastering.judge(cover_maker.run, ["-i", seen])[0], -14, delta=.5)

    def test_a_long_take_needs_no_more_memory_than_a_short_one(self):
        song, keys = band(40)
        most = []
        for seconds in (10, 40):
            some = slice(0, seconds * RATE)
            stems = [("backing", song[some], 1), ("played", keys[some], 1)]
            files = [{"kind": kind, "file": self.save(kind + ".wav", x), "at": 0, "gain": 1} for kind, x, _ in stems]
            mix = self.save("take.wav", (song + keys)[some])
            tracemalloc.start()
            mastering.master(files, mix, str(self.folder / "out.wav"), str(self.folder / "s"), cover_maker.run, cover_maker.start)
            most.append(tracemalloc.get_traced_memory()[1] / 1e6)
            tracemalloc.stop()
        self.assertLess(most[1], most[0] + 5)
        self.assertLess(most[1], 60)

    def test_a_file_that_breaks_off_is_no_shorter_master(self):
        song, _ = band(4)
        path = Path(self.save("take.wav", song))
        with patch.object(cover_maker, "start", lambda args, **more: subprocess.Popen(
                [sys.executable, "-c", "import sys; sys.stdout.write('x' * 800000); sys.exit(1)"], **more)):
            with self.assertRaises(OSError):
                list(mastering.pieces(cover_maker.start, RATE, [(str(path), 0, 1)]))

    def test_only_one_place_knows_pedalboard(self):
        scripts = Path(mastering.__file__).parent
        used = [path.name for path in [*scripts.glob("*.py"), *scripts.parent.glob("*.py")]
                if re.search(r"^\s*(import|from) pedalboard", path.read_text("utf-8"), re.M)]
        self.assertEqual(used, ["mastering.py"])
        lines = re.findall(r".*\b(?:import|from) pedalboard.*", Path(mastering.__file__).read_text("utf-8"))
        self.assertEqual(lines, ["        import pedalboard"])  # Inside the adapter, so without it nothing of it is loaded.
        with patch.dict(sys.modules, pedalboard=None):
            self.assertIsInstance(mastering.board(RATE), mastering.Filters)
        if pedalboard:
            self.assertIsInstance(mastering.board(RATE), mastering.Pedals)

    def test_an_encoder_that_bends_the_peaks_gets_the_sound_once_more(self):
        chance, limits, sound = np.random.default_rng(4), [], sum(band(16)).copy()
        for at in range(RATE // 4, len(sound) - RATE, RATE // 3):  # Hard and short hits are what an encoder bends most.
            sound[at:at + 2000] += (chance.normal(0, .3, 2000) * np.exp(-np.arange(2000) / 500))[:, None]
        self.master(sound)
        out = str(self.folder / "video.m4a")

        def write(filters):  # So few bits that the peaks come out more than 1 dB higher.
            limits.extend(float(one) for one in re.findall(r"limit=([\d.]+)", " ".join(filters)))
            subprocess.run([get_ffmpeg_exe(), "-v", "error", "-y", "-i", str(self.folder / "out.wav"), "-af", ",".join([*filters, "aresample=48000"]),
                            "-c:a", "aac", "-b:a", "96k", "-f", "mp4", out], check=True)

        write([])
        self.assertGreater(mastering.judge(cover_maker.run, ["-i", out])[1], -.5)
        lufs, peak = mastering.fitting(cover_maker.run, write, out, self.did["lufs"])
        self.assertLess(db(limits[-1] / limits[0]), -1)
        self.assertLessEqual(peak, -1)
        self.assertAlmostEqual(lufs, -14, delta=.5)
        self.assertEqual((lufs, peak), mastering.judge(cover_maker.run, ["-i", out]))

    def test_a_take_that_could_not_get_louder_stays_so_in_the_video(self):
        self.master(sum(band(16)))
        tried = []

        def write(filters):
            tried.append(filters)
            subprocess.run([get_ffmpeg_exe(), "-v", "error", "-y", "-i", str(self.folder / "out.wav"), "-af", ",".join(["volume=-9dB", *filters]),
                            str(self.folder / "video.wav")], check=True)

        lufs, _ = mastering.fitting(cover_maker.run, write, str(self.folder / "video.wav"), self.did["lufs"] - 9)
        self.assertEqual(tried, [[]])
        self.assertAlmostEqual(lufs, -23, delta=.5)


class PedalboardOnDemandTests(unittest.TestCase):
    """The package comes when a video needs it for the first time. Whoever has the add-on already loads nothing else."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.studio = studio.Studio(Path(folder.name) / "app", Path(folder.name) / "Music")
        self.addCleanup(self.studio.close)
        self.studio.tools.mkdir(parents=True)
        wheel = packed(pedalboard__code="x = 1", native="native", info__LICENSE="GPL")
        self.package = item("https://a.test/pedalboard-0.9-cp314.whl", wheel)
        self.net, self.stop = Net({self.package[0]: wheel}), threading.Event()
        self.stop.wait = lambda seconds: self.stop.is_set()
        for patcher in (patch.object(studio, "PEDALS", self.package), patch.object(studio_device, "free", return_value=10 ** 12),
                        patch.object(studio.urllib.request, "urlopen", self.net)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_it_gets_a_folder_of_its_own_with_everything_that_was_in_it(self):
        self.assertFalse(self.studio.has("pedalboard"))
        percents = []
        self.studio.get("pedalboard", self.stop, percents.append)
        self.assertTrue(self.studio.has("pedalboard"))
        self.assertEqual((self.net.asked, percents), ([(self.package[0], 0)], [99]))
        place = self.studio.place("pedalboard")
        self.assertEqual(([place], place.name), (list(self.studio.tools.iterdir()), "pedalboard-0.9-cp314"))
        self.assertEqual(sorted(path.relative_to(place).as_posix() for path in place.rglob("*") if path.is_file()),
                         ["info/LICENSE", "native", "pedalboard/code"])
        self.assertEqual(list(self.studio.downloads.iterdir()), [])
        self.studio.get("pedalboard", self.stop)
        self.assertEqual(len(self.net.asked), 1)

    def test_a_stop_in_the_middle_leaves_nothing_behind(self):
        with patch.object(studio, "_rename", side_effect=PermissionError), self.assertRaises(OSError):
            self.studio.get("pedalboard", self.stop)
        self.assertFalse(self.studio.has("pedalboard"))
        self.assertEqual(list(self.studio.tools.iterdir()), [])  # Nobody would delete half a package again.
        self.studio.get("pedalboard", self.stop)  # The file was loaded before, and what was half there is replaced.
        self.assertTrue(self.studio.has("pedalboard"))
        self.assertEqual((len(self.net.asked), len(list(self.studio.tools.iterdir()))), (1, 1))

    def test_without_internet_the_add_on_stays_as_it_is(self):
        self.net.gone = True
        with self.assertRaises(studio_device.Trouble) as caught:
            self.studio.get("pedalboard", self.stop)
        self.assertEqual((caught.exception.code, self.studio.has("pedalboard")), ("offline", False))
        self.assertEqual(list(self.studio.tools.iterdir()), [])

    def test_the_real_one_is_pinned_and_fits_the_python_of_the_add_on(self):
        spec = importlib.util.spec_from_file_location("pinned", studio.__file__)
        real = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(real)
        url, sha, size = real.PEDALS
        self.assertRegex(url, r"^https://files\.pythonhosted\.org/packages/[0-9a-f]{2}/[0-9a-f]{2}/[0-9a-f]{60}/pedalboard-[\d.]+-"
                              r"cp314-cp314-win_amd64\.whl$")
        self.assertRegex(sha, r"^[0-9a-f]{64}$")
        self.assertGreater(size, 1_000_000)
        self.assertTrue(any("numpy" in address and "cp314-cp314-win_amd64" in address for address, _, _ in real.PACK))
        self.assertNotIn(real.PEDALS, real.PACK)  # An installation never fails because of it, and no add-on counts as old.


if __name__ == "__main__":
    unittest.main()
