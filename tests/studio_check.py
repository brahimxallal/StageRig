"""Install the real Cover Studio add-on and prepare a generated track. Windows x64 only.

Downloads about 300 MB into a temporary folder. Nothing is fetched from YouTube.
"""
import math
import struct
import sys
import tempfile
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from studio import CoverStudio

RATE, BPM, FIRST = 44100, 120, 0.5


def write_song(path):
    """Forty seconds of kick, snare and hat with an accented downbeat, starting at FIRST."""
    out = [0.0] * (RATE * 40)

    def hit(at, length, sound):
        start = round(at * RATE)
        for i in range(min(round(length * RATE), len(out) - start)):
            out[start + i] += sound(i / RATE)

    seed = [1]

    def noise():
        seed[0] = seed[0] * 1103515245 + 12345 & 0x7FFFFFFF
        return seed[0] / 0x3FFFFFFF - 1

    for beat in range(76):
        at = FIRST + beat * 60 / BPM
        if beat % 4 in (0, 2):
            gain = 0.6 if beat % 4 == 0 else 0.4
            hit(at, 0.2, lambda t, g=gain: g * math.exp(-t * 18) * math.sin(2 * math.pi * (50 + 90 * math.exp(-t * 40)) * t))
        else:
            hit(at, 0.15, lambda t: 0.3 * math.exp(-t * 25) * noise())
        if beat % 4 == 0:
            root = (55, 65.4, 73.4, 49)[beat // 4 % 4]
            hit(at, 1.9, lambda t, f=root: 0.2 * math.exp(-t) * math.sin(2 * math.pi * f * t))
        for half in (0, 0.25):
            hit(at + half, 0.03, lambda t: 0.12 * math.exp(-t * 120) * noise())
    samples = [max(-32767, min(32767, round(v * 32767))) for v in out]
    with wave.open(str(path), "wb") as wav:
        wav.setparams((2, 2, RATE, 0, "NONE", ""))
        wav.writeframes(b"".join(struct.pack("<hh", v, v) for v in samples))


def main():
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        studio = CoverStudio(root)
        studio.output = root / "music"
        studio.base.mkdir(parents=True)
        for name in ("setup", "plain", "mute"):
            (root / name).mkdir()
        from unittest.mock import patch
        with patch.object(studio.songs, "warm"):
            studio._install(root / "setup")
        studio.songs.stop()
        print("Add-on installed and verified.")
        for name, muted, pitch in (("plain", [], 0), ("mute", ["drums"], 2)):
            write_song(root / name / "track.wav")
            result = studio._render(root / name, pitch, muted, 1, None, None, True)
            print(name, result)
            assert abs(result["bpm"] - BPM) <= 1, "Wrong tempo."
            beats = (result["downbeat"] - FIRST) * BPM / 60
            assert abs(beats - round(beats)) < 0.1, "The downbeat is not on a beat."
            with wave.open(str(studio.output / result["file"])) as wav:
                lead = wav.readframes(round(RATE * 240 / result["bpm"]) - 200)
                assert not any(lead), "Bar 1 should be silent."
                assert any(wav.readframes(RATE)), "The music is missing at bar 2."
    print("Cover Studio check passed.")


if __name__ == "__main__":
    main()
