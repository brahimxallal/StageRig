"""The sound of a finished video: the player comes forward, the song makes room, and all of it is as loud as other videos.

What Live played is always the base, sample for sample. The parts of a take (the song, each instrument, each effect) only
tell which share of it is the player. So nothing gets lost that no part has, and nothing moves. Runs in the process that
makes the video, with numpy and FFmpeg. With pedalboard a part of the work goes through that instead of FFmpeg.
"""

from pathlib import Path
import re
import subprocess

import numpy as np

TARGET = -14.0       # LUFS of the finished video.
CEILING = -1.0       # dBTP that it may have.
ROOM = .6            # dB that the limiter stays below that. Going back to fewer samples and AAC both give some of it back.
CLOSE = .15          # LU next to the target that need no other try, and how many tries there are.
TRIES = 5
NEARLY = .3          # LU next to the target that are fine in the finished video, where a try more writes all of its sound again.
MOST = 40.0          # dB that a quiet take gets louder. More would only show the noise of the room.
EXTRA = 6.0          # dB of that to make up for what the limiter takes, at most. Songs needed up to 1 in trials. Single hits with
#                      nothing between them would need 30, and little of them would be left.

AHEAD = 2.0          # LU that the player is louder than the rest while playing. A lead voice has been about 1 dB louder since 1975
#                      (Gerdes and Siedenburg, JASA Express Letters 3, 2023), but here the song often brings its own singer.
LIFT = 9.0           # dB that the player gets louder for that, at most. A player who is loud enough stays as loud.
NOBODY = -30.0       # LU to the rest below which it is an open microphone or a leftover, and not a player.
POCKET = 2.0, 4.0    # dB that the rest gets quieter while somebody plays.
OPENS, SHUTS = .06, .8  # Seconds that the pocket takes to open, before a note, and to close after it.
FAINT = 26, 14       # dB below its usual loudness an instrument needs no room any more, and still needs all of it.

HOPS = 50            # Parts of a second. This is the grid for the pocket, and all sound goes through here second by second.
STEP = 5             # Hops in a step of the loudness, .1 s. BS.1770 hears four of them at a time.
REACH = .3           # Seconds that a part can be off from where Live says it is.
NEAR = .05           # Seconds that an effect can be off from the instruments. An echo fits as well where its first repeat is.
SURE = 1.5           # A part is where it fits this much better than anywhere else. Wrong files reached 1.3 in trials.
SAME = .95           # Unless it fits as well where Live says it is, and really is in the mix there: a long tone fits everywhere.
PRESENT = .1
TINY = 1e-6          # Of the energy of the mix. A part with less is silent, so any place is right for it.
KNOWN = .5           # Of the energy of the mix. If the parts explain less of it, they are not what was played.
RAIL = .99996        # As high as a file with 16 or 24 bits goes. What was louder is cut off there.
SILENT = -70.0       # LUFS up to which there is no sound.

WORK = -20.0         # LUFS at which the sound goes through the chain. The numbers of the chain belong to it.
LOW = 30             # Hz below which there is only rumble.
PRESS, RATIO, GRAB, LET = -22.0, 2.0, 30.0, 200.0  # The compressor: dBFS, ratio, attack and release in ms.
QUICK, SLOW = 5, 80  # Attack and release of the limiter in ms.
FINE = 192000        # Samples a second in which peaks are looked for, as BS.1770 asks.


# --- The chain: high-pass, compressor and limiter, once with pedalboard and once with FFmpeg ---

class Pedals:
    """spotify/pedalboard, in this process. It is GPL-3.0, so nothing else may import it.

    Both sides of the sound get the same gain, or it would move to the left and right. Its limiter is a quick compressor
    that can go over its limit (up to 4 dB in trials), so the ceiling is held by FFmpeg in both ways.
    """

    filters = ()

    def __init__(self, rate):
        import pedalboard
        self.rate, self.low = rate, pedalboard.HighpassFilter(LOW)
        self.gain = pedalboard.Pedalboard([pedalboard.Compressor(PRESS, RATIO, GRAB, LET), pedalboard.Limiter(0, SLOW)])

    def __call__(self, piece):
        piece = self.low(piece, self.rate, reset=False)
        loudest = np.abs(piece).max(1) + 1e-5
        return piece * (self.gain(loudest, self.rate, reset=False) / loudest)[:, None]


class Filters:
    """The same with FFmpeg, where pedalboard isn't there or doesn't load."""

    filters = (f"highpass=f={LOW}:p=1", f"acompressor=threshold={PRESS}dB:ratio={RATIO}:attack={GRAB}:release={LET}:"
               "link=maximum:detection=peak")

    def __init__(self, rate):
        pass

    def __call__(self, piece):
        return piece


def board(rate):
    try:
        return Pedals(rate)
    except Exception:  # Not fetched yet, or it misses something of Windows.
        return Filters(rate)


# --- Through FFmpeg ---

BOTH = "pan=stereo|FL=FL+FC|FR=FR+FC"  # One channel becomes two that are as loud. By itself FFmpeg makes them 3 dB quieter.


def judge(run, source, filters=(), covered=None, out=None, peaks=True):
    """How loud a sound is after these filters, where there is a picture: (LUFS, dBTP). With out, it is written there as well."""
    ears = ",".join([*(["atrim=%.6f:%.6f" % tuple(covered)] if covered else []),
                     "ebur128=framelog=quiet" + ":peak=true" * peaks])
    chain, to = ",".join([BOTH, *filters]), ["-f", "null", "-"]
    graph = "[0:a:0]%s,%s[o]" % (chain, ears)
    if out:
        graph, to = "[0:a:0]%s,asplit[o][e];[e]%s,anullsink" % (chain, ears), ["-c:a", "pcm_s24le", "-f", "wav", out]
    _, words = run(["-nostats", *source, "-filter_complex", graph, "-map", "[o]", *to])
    return tuple(float((re.findall(line, words) or ["-inf"])[-1]) for line in (rb"I:\s+(\S+) LUFS", rb"Peak:\s+(\S+) dBFS"))


def pieces(start, rate, files):
    """All files side by side, second by second, for as long as the first one goes on: (its frames, [stereo, ...]).

    files: rows of (path, how many frames after the first one it begins, its gain).
    """
    size, streams = rate // HOPS * HOPS, []
    try:
        for path, late, gain in files:
            place = "adelay=%dS:all=1" % late if late > 0 else "atrim=start_sample=%d" % -late
            streams.append(start(["-v", "error", "-i", path, "-map", "0:a:0", "-af", ",".join(
                [BOTH, "aresample=%d" % rate, "volume=%.6f" % gain, place]), "-f", "f32le", "pipe:1"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL))
        while True:
            row = [np.frombuffer(data[:len(data) // 8 * 8], "<f4").reshape(-1, 2)
                   for data in (one.stdout.read(size * 8) for one in streams)]
            long = len(row[0])
            if not long:
                break
            yield long, [x if len(x) == size else np.concatenate([x, np.zeros((size - len(x), 2), "f4")]) for x in row]
        if streams[0].wait():
            raise OSError("The sound can't be read to its end")
    finally:
        for one in streams:
            one.kill()
            one.stdout.close()
            one.wait()


# --- What the parts say about the mix ---

def places(rows, kinds, rate):
    """How many frames each part has to move to lie where it is in the mix. None if it can't be found there.

    Alone, a quiet part would be found where it sounds like a louder one. So this works out for each frequency how the mix
    comes from all of them together, and that says when each one arrives. An effect is only an echo of the others, which
    hides it from this. So the effects are looked for in what is left of the mix without the instruments and the song.
    """
    half, reach, count = rate // HOPS * HOPS // 2, int(REACH * rate), len(kinds)
    window, heard = np.hanning(2 * half).astype("f4"), min(half + 1, 40000 * half // rate)  # Up to 20 kHz.
    each, shared, whole, before = 0, 0, 0, None
    for _, row in rows:
        now = np.stack(row) @ np.float32([1, .5])  # A sound that is only at the sides counts too.
        for some in ([np.concatenate([before, now[:, :half]], 1)] if before is not None else []) + [now]:
            seen = np.fft.rfft(some * window)[:, :heard].astype("c8")
            mix, parts = seen[0], seen[1:]
            each = each + np.einsum("if,jf->ijf", parts.conj(), parts)
            shared, whole = shared + parts.conj() * mix, whole + np.abs(mix) ** 2
        before = now[:, half:]
    own = np.einsum("iif->if", each).real + 1e-20

    def arrival(n, way, left):
        """way: what each frequency of the mix (or of what is left of it) has from this part."""
        arrives = np.fft.irfft(way * np.sqrt(own[n] / (left + 1e-9 * left.max() + 1e-20)), 2 * half)
        arrives = np.abs(np.concatenate([arrives[-reach:], arrives[:reach + 1]]))
        at = int(arrives.argmax())
        if arrives[reach] > SAME * arrives[at] and (way.real * own[n]).sum() > PRESENT * own[n].sum():
            return 0
        best, arrives[max(0, at - rate // 1000):at + rate // 1000 + 1] = arrives[at], 0
        return at - reach if best > SURE * arrives.max() else None

    def silent(n):
        return own[n].sum() < TINY * whole.sum()

    calm = np.einsum("if,ij->fij", 1e-3 * own + 1e-7 * own.max(1, keepdims=True), np.eye(count))
    ways = np.linalg.solve(each.transpose(2, 0, 1) + calm, shared.T[:, :, None])[:, :, 0].T
    found = [0 if silent(n) else None if kind == "return" else arrival(n, ways[n], whole) for n, kind in enumerate(kinds)]
    dry = [n for n, at in enumerate(found) if at is not None and kinds[n] != "return"]
    if dry and "return" in kinds:
        turn = np.exp(-2j * np.pi * np.arange(heard) * np.array([found[n] for n in dry])[:, None] / (2 * half))
        sums = (each[:, dry] * turn).sum(1)  # What each part shares with the song and the instruments, all in their places.
        mine = (sums[dry] * turn.conj()).sum(0).real
        main = (shared[dry] * turn.conj()).sum(0).real.sum() / mine.sum()
        left = whole - 2 * main * (shared[dry] * turn.conj()).sum(0).real + main ** 2 * mine
        for n, kind in enumerate(kinds):
            if kind == "return" and not silent(n):
                at = arrival(n, (shared[n] - main * sums[n]) / (own[n] + 1e-7 * own[n].max()), np.maximum(left, 0))
                found[n] = at if at is not None and min(abs(at - found[m]) for m in dry) <= NEAR * rate else None
    return found


def ear(size, rate):
    """How an ear weighs each frequency, after BS.1770."""
    z = np.exp(-2j * np.pi * np.minimum(np.fft.rfftfreq(size, 1 / rate), 24000) / 48000)
    shelf = (1.53512485958697 - 2.69169618940638 * z + 1.19839281085285 * z * z) / (
        1 - 1.69065929318241 * z + .73248077421585 * z * z)
    return np.abs(shelf * (1 - 2 * z + z * z) / (1 - 1.99004745483398 * z + .99007225036621 * z * z)).astype("f4")


def loud(rows):
    """LUFS of rows of energy. Those that are silent or much quieter than the rest don't count."""
    rows = rows[rows > 10 ** ((SILENT + .691) / 10)]
    return 10 * np.log10(rows[rows > rows.mean() / 10].mean()) - .691 if len(rows) else -np.inf


def smooth(steps):
    """The loudness as BS.1770 looks at it: each row is the mean of four steps."""
    return np.convolve(steps, np.ones(4) / 4, "valid")


def at_the_rail(sound):
    """Where a file could not hold what was played. One with a floating point can, and goes higher."""
    return (np.abs(sound) >= RAIL) & (np.abs(sound) <= 1)


def look(rows, kinds, rate):
    """What the mix is made of. Returns the energy of each step, that of the played parts in each hop, and which steps were cut off.

    The first has a row for the mix, for what it shares with the player, for the player, for what it shares with all
    parts, and for all parts. From these every balance can be worked out without hearing the sound once more.
    """
    hop, step = rate // HOPS, rate // HOPS * STEP
    weight, steps, played, cut = ear(step, rate)[:, None] * 2 ** .5 / step, [], [], []
    for _, (mix, *parts) in rows:
        player = sum(x for x, kind in zip(parts, kinds) if kind != "backing")
        ears = [np.fft.rfft(x.reshape(-1, step, 2), axis=1) * weight for x in (mix, player, sum(parts))]
        steps.append([(ears[a] * ears[b].conj()).real.sum((1, 2)) for a, b in ((0, 0), (0, 1), (1, 1), (0, 2), (2, 2))])
        plays = sum(x for x, kind in zip(parts, kinds) if kind == "played")
        played.append((plays.reshape(-1, hop, 2) ** 2).mean(1).sum(1))
        cut.append(at_the_rail(mix).reshape(-1, 2 * step).any(1))
    return np.concatenate(steps, 1).astype(float), np.concatenate(played).astype(float), np.concatenate(cut)


def balance(steps, played, cut):
    """What the player needs to be heard. None if nobody plays, or if there is nothing to come forward from."""
    mix, with_player, player, with_all, whole = steps
    fine = ~cut if cut.mean() < .9 else cut
    if not whole[fine].sum():
        return None
    main = with_all[fine].sum() / whole[fine].sum()  # The fader of Live's Main track. Only the mix went through it.
    left = (mix - 2 * main * with_all + main ** 2 * whole)[fine].sum()
    if left > (1 - KNOWN) * mix[fine].sum():
        return None
    player, shared = main ** 2 * player, main * with_player - main ** 2 * player
    rest = mix - player - 2 * shared
    rows = smooth(played.reshape(-1, STEP).mean(1))
    heard = rows > 10 ** (SILENT / 10)
    if not heard.any():
        return None
    busy = rows > rows[heard].mean() / 10
    ahead = loud(smooth(player)[busy]) - loud(smooth(rest)[busy])
    if not NOBODY < ahead < np.inf:
        return None
    pocket = float(np.clip(AHEAD - ahead, *POCKET))
    lift = float(np.clip(AHEAD - ahead - pocket, 0, LIFT))
    room = -pocket * opened(played, rows[busy].mean())
    quieter, louder = 10 ** (room.reshape(-1, STEP).mean(1) / 20), 10 ** (lift / 20)
    now = loud(smooth(quieter ** 2 * rest + 2 * quieter * louder * shared + louder ** 2 * player))
    return {"main": main, "room": room, "louder": louder, "drive": 10 ** ((WORK - now) / 20),
            "pocket": round(pocket, 1), "lift": round(lift, 1), "ahead": round(float(ahead), 1)}


def opened(played, usual):
    """How far the pocket is open in each hop, from 0 to 1. It opens before a note, follows the instrument and closes slowly."""
    level, (none, full) = 10 * np.log10(played / usual + 1e-12), FAINT
    wide, at = np.clip((level + none) / (none - full), 0, 1), np.arange(len(played)) / HOPS
    wide = np.maximum.accumulate(wide + at / SHUTS) - at / SHUTS
    wide = np.maximum.accumulate((wide - at / OPENS)[::-1])[::-1] + at / OPENS
    return wide * wide * (3 - 2 * wide)


# --- Making it ---

def mixed(rows, kinds, rate, plan, chain, out):
    """Write the sound with its new balance, after the part of the chain that works in this process."""
    middles, size = (np.arange(len(plan["room"])) + .5) / HOPS, rate // HOPS * HOPS
    for second, (long, (mix, *parts)) in enumerate(rows):
        player = plan["main"] * sum(x for x, kind in zip(parts, kinds) if kind != "backing")
        gone = at_the_rail(mix)
        if gone.any():  # The parts still have what is missing at the top.
            whole = plan["main"] * sum(parts)
            rest = mix - whole
            for side, holes in zip(rest.T, gone.T):
                side[holes] = 0 if holes.all() else np.interp(np.flatnonzero(holes), np.flatnonzero(~holes), side[~holes])
            mix = whole + rest
        room = 10 ** (np.interp((second * size + np.arange(size)) / rate, middles, plan["room"]) / 20)[:, None]
        sound = (room * (mix - player) + plan["louder"] * player) * plan["drive"]
        out.write(chain(sound.astype("f4"))[:long].tobytes())


def held(gain, limit, rate):
    """Filters that make a sound louder and hold it below a limit in dB. rate: how many places in a second they look at."""
    return ["volume=%.2fdB" % gain, "aresample=%d" % rate,
            "alimiter=level=disabled:latency=1:limit=%.5f:attack=%d:release=%d" % (10 ** (limit / 20), QUICK, SLOW)]


def finish(run, source, filters, rate, covered, heard, out, tell):
    """Write the sound at its loudness and below its ceiling. heard: what it is now, from judge().

    Returns what it is in the end, and how much louder it got.
    """
    (lufs, peak), limit = heard, CEILING - ROOM
    gain, most = min(MOST, TARGET - lufs), min(MOST, TARGET - lufs + EXTRA)

    def steps(finer):
        if peak + gain <= limit:
            return [*filters, "volume=%.2fdB" % gain]
        return [*filters, *held(gain, limit, rate * finer), "aresample=%d" % rate]

    for n in range(TRIES):  # The limiter takes some of the loudness away again.
        if peak + gain <= limit:
            break
        off = TARGET - judge(run, source, steps(1), covered, peaks=False)[0]
        if abs(off) < CLOSE or gain == most:
            break
        gain = min(most, gain + off)
        tell(70 + 4 * n)
    for _ in range(TRIES):  # The sound can be higher between two samples than at both, so now the limiter looks closer.
        now = judge(run, source, steps(max(1, round(FINE / rate))), covered, out)
        off, high = TARGET - now[0], now[1] - CEILING + ROOM / 2
        if high <= 0 and (abs(off) <= 2 * CLOSE or gain == most):
            break
        gain, limit = min(most, gain + off), limit - max(0, high)
        tell(95)
    return now, gain


def fitting(run, write, out, loud):
    """Write a finished sound into a video until it is right there too, because an encoder changes the peaks a little.

    write: writes out, with these filters in front. loud: how loud the sound is by now. Returns the LUFS and dBTP of out.
    """
    aim, gain, limit, filters = TARGET if loud > TARGET - 2 * NEARLY else loud, 0, CEILING - ROOM, []
    for _ in range(TRIES):
        write(filters)
        lufs, peak = judge(run, ["-i", out])
        off, high = aim - lufs, max(0, peak - CEILING)
        if not high and abs(off) <= NEARLY or lufs <= SILENT:
            break
        gain, limit = gain + off, limit - high
        filters = held(gain, limit, FINE)
    return lufs, peak


def master(stems, mix, out, scratch, run, start, covered=None, tell=lambda percent: None):
    """Write the sound of the finished video to out, as long as the mix and in the same place. Returns what was done.

    stems: the parts, {"kind": "backing", "played" or "return", "file", "at", "gain"}. at is the second of the mix where the file begins.
    covered: from which second to which there is a picture. run and start: how to use FFmpeg, see cover_maker.
    """
    source = ["-i", mix]
    _, words = run([*source, "-t", 0, "-f", "null", "-"])
    rate = int(re.search(rb"Audio: .*? (\d+) Hz", words)[1])
    long = re.search(rb"Duration: (\d+):(\d+):([\d.]+)", words)
    long = max(1, int(long[1]) * 3600 + int(long[2]) * 60 + float(long[3])) if long else 60
    heard = judge(run, source, covered=covered)
    tell(10)
    if not heard[0] > SILENT:
        judge(run, source, out=out)
        return {"lufs": None, "dbtp": None, "gain": 0, "parts": 0}

    def rows(files, begin, end):
        for second, row in enumerate(pieces(start, rate, files)):
            yield row
            tell(begin + int((end - begin) * min(1, second / long)))

    plan, kinds = None, [one["kind"] for one in stems]
    if "played" in kinds:
        files = [(one["file"], round(one["at"] * rate), one.get("gain", 1)) for one in stems]
        off = places(rows([(mix, 0, 1), *files], 10, 30), kinds, rate)
        # What an effect does can stay as it was. But a player who isn't found would get quieter with the song.
        if not any(o is None and kind == "played" for o, kind in zip(off, kinds)):
            kept = [n for n, o in enumerate(off) if o is not None]
            kinds = [kinds[n] for n in kept]
            files = [(mix, 0, 1), *((files[n][0], files[n][1] + off[n], files[n][2]) for n in kept)]
            plan = balance(*look(rows(files, 30, 45), kinds, rate))
    if not plan:
        now, gain = finish(run, source, (), rate, covered, heard, out, tell)
        return {"lufs": now[0], "dbtp": now[1], "gain": round(gain, 1), "parts": 0}
    chain = board(rate)
    try:
        with open(scratch, "wb") as sound:
            mixed(rows(files, 45, 65), kinds, rate, plan, chain, sound)
        source = ["-f", "f32le", "-ar", rate, "-ac", 2, "-i", scratch]
        now, gain = finish(run, source, chain.filters, rate, covered, judge(run, source, chain.filters, covered), out, tell)
    finally:
        Path(scratch).unlink(missing_ok=True)
    return {"lufs": now[0], "dbtp": now[1], "gain": round(gain, 1), "parts": len(kinds), "with": type(chain).__name__.lower(),
            **{k: plan[k] for k in ("ahead", "pocket", "lift")}}
