"""Offline DSP regression. Run with the installed studio-2 interpreter."""

import sys
from pathlib import Path

# Embedded Python isolates the import path.
# ruff: noqa: E402
sys.path[:0] = [
    str(Path(__file__).resolve().parents[1] / "scripts"),
    str(Path(__file__).resolve().parents[1]),
]
import numpy as np
from song_audio import analyze, estimate_full, render_grid_locked, RATE
from studio_audio import model

progression = [
    [60, 64, 67],
    [60, 64, 67],
    [65, 69, 72, 76],
    [67, 71, 74],
    [69, 72, 76, 79],
    [62, 65, 69, 72],
    [55, 59, 62, 65],
    [60, 64, 67],
]
roots = [36, 40, 41, 35, 33, 38, 43, 36]
expected = "C C/E Fmaj7 G/B Am7 Dm7 G7 C".split()


def sine(note, t):
    return np.sin(2 * np.pi * 440 * 2 ** ((note - 69) / 12) * t)


def fixture():
    bars = [0.417]
    data = np.zeros(round(RATE * 62))
    bass = np.zeros_like(data)
    rng = np.random.default_rng(3)
    at = bars[0]
    for i, bpm in enumerate(np.linspace(118, 124, 120)):
        if i and i % 4 == 0:
            bars.append(at)
        t = np.arange(round(RATE * 60 / bpm)) / RATE
        a = round(at * RATE)
        part = slice(a, a + len(t))
        n = i // 4 % 8
        bass[part] = 0.16 * sine(roots[n], t)
        data[part] = 0.07 * sum(sine(k, t) for k in progression[n]) * np.exp(-t * 1.8)
        data[part] += 0.035 * sine(81 + i % 5, t)
        if i % 2 == 0:
            data[part] += (
                (0.6 if i % 4 == 0 else 0.25)
                * np.exp(-t * 23)
                * np.sin(2 * np.pi * t * (55 + 90 * np.exp(-t * 40)))
            )
        else:
            data[part] += 0.16 * rng.normal(size=len(t)) * np.exp(-t * 30)
        data[part] += 0.1 * rng.normal(size=len(t)) * np.exp(-t * 100)
        at += 60 / bpm

    def stereo(x):
        return np.repeat(
            np.clip(x * 30000, -32768, 32767).astype("<i2")[:, None], 2, axis=1
        )

    return stereo(data + bass), stereo(bass), np.array(bars)


if __name__ == "__main__":
    data, bass, bars = fixture()
    if "--seed" in sys.argv:
        import json

        folder = Path(sys.executable).parents[2] / "cache" / "abcdefghijk"
        folder.mkdir(parents=True)
        np.save(folder / "source.npy", data)
        (folder / "source.json").write_text(
            json.dumps(dict(title="Bühne 音楽 Café", artist="Band")), encoding="utf8"
        )
        assert model("logmel.onnx").get_providers() == ["CPUExecutionProvider"]
    grid = estimate_full(data)
    print({k: v for k, v in grid.items() if k != "beats"}, len(grid["beats"]))
    out = render_grid_locked(data, grid)
    second = estimate_full(out)
    expected_grid = np.arange(1, len(bars) + 1) * 240 / grid["bpm"]
    actual = np.asarray(second["beats"][::4])
    print(
        "Rendered grid",
        second["bpm"],
        len(actual),
        "bars",
        max(abs(actual[: len(bars)] - expected_grid[: len(actual)])) * 1000,
    )
    if "--stems" in sys.argv:
        from studio_daemon import split, mix
        import tempfile

        with tempfile.TemporaryDirectory() as temp:
            stems = split(data, Path(temp))
            data = mix(stems, ["drums", "vocals"])
            bass = stems[1].copy()
            del stems
        out = render_grid_locked(data, grid)
    key, spans = analyze(
        out, render_grid_locked(bass, grid), grid["bpm"], grid["meter"]
    )
    got = [
        next((c["symbol"] for c in spans if c["beat_start"] <= b < c["beat_end"]), "-")
        for b in range(4, 36)
    ]
    print(key, got)
    assert all(
        c["beat_end"] - c["beat_start"] >= 1 for c in spans if c["beat_start"] < 36
    )
    assert grid["meter"] == 4 and abs(grid["downbeat"] - 0.417) < 0.01
    assert (
        len(grid["beats"][::4]) == len(bars)
        and np.max(abs(grid["beats"][::4] - bars)) < 0.015
    )
    assert sum(x == expected[i // 4] for i, x in enumerate(got)) / 32 >= 0.95
    assert not out[: round(240 * RATE / grid["bpm"])].any()

    assert abs(second["bpm"] - grid["bpm"]) <= 0.1
    assert len(actual) == len(bars) and max(abs(actual - expected_grid)) <= 0.015
