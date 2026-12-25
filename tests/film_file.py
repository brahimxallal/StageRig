"""Films for the tests: the boxes of an MP4 file are real, only the pictures in it are made up."""

VIDEO, SOUND, SCALE, RATE = 2, 1, 90000, 48000


def box(kind, *content):
    data = b"".join(content)
    return (len(data) + 8).to_bytes(4, "big") + kind + data


def number(value, size=4):
    return value.to_bytes(size, "big")


def _track(track, scale, handler, entry):
    table = box(b"stbl", box(b"stsd", bytes(4), number(1), entry), *(box(kind, bytes(8)) for kind in (b"stts", b"stsc", b"stco")))
    return box(b"trak", box(b"tkhd", number(3), bytes(8), number(track), bytes(68)),
               box(b"mdia", box(b"mdhd", bytes(12), number(scale), bytes(8)), box(b"hdlr", bytes(8), handler, bytes(13)), box(b"minf", table)))


def head(width, height, sound=False, ntp=None, length=0, codec=b"avc1"):
    """The beginning of a file. ntp: the wall clock at its second 0, which MediaMTX writes down. length: its milliseconds, once it is whole."""
    picture = box(codec, bytes(7), b"\1", bytes(16), number(width, 2), number(height, 2), bytes(50))
    tracks = [_track(VIDEO, SCALE, b"vide", picture)]
    if sound:  # MediaMTX puts it first.
        tracks.insert(0, _track(SOUND, RATE, b"soun", box(b"Opus", bytes(7), b"\1", bytes(8), number(2, 2), number(16, 2), bytes(4), number(RATE << 16))))
    clock = [box(b"udta", box(b"mtxi", bytes(20), number(0, 8), number(0, 8), number(round(ntp * 1e9), 8)))] if ntp is not None else []
    return box(b"ftyp", b"iso5", bytes(4)) + box(b"moov", box(b"mvhd", bytes(12), number(1000), number(length), bytes(80)), *tracks, *clock)


def part(times, lasts=1 / 30, sound=False):
    """One stretch of the film with a picture at each of these seconds. The last one stands for so long."""
    units = [round(t * SCALE) for t in (*times, times[-1] + lasts)]
    trafs = [box(b"traf", box(b"tfhd", number(0x20000), number(VIDEO)), box(b"tfdt", number(1 << 24), number(units[0], 8)),
                 box(b"trun", number(0x301), number(len(times)), bytes(4), *(number(b - a) + number(9) for a, b in zip(units, units[1:]))))]
    if sound:
        blocks = round((units[-1] - units[0]) / SCALE / .02)
        trafs.append(box(b"traf", box(b"tfhd", number(0x20000), number(SOUND)), box(b"tfdt", number(1 << 24), number(round(times[0] * RATE), 8)),
                         box(b"trun", number(0x301), number(blocks), bytes(4), *([number(960) + number(9)] * blocks))))
    return box(b"moof", box(b"mfhd", bytes(8)), *trafs) + box(b"mdat", b"trun" * 9)


def pictures(seconds, fps=30, without=()):
    """When each picture of a film comes, but for those with these numbers."""
    return [n / fps for n in range(round(seconds * fps)) if n not in without]


def film(width, height, times, sound=False, ntp=None, codec=b"avc1", whole=True):
    parts = [times[n:n + 30] for n in range(0, len(times), 30)]
    ends = [part[0] for part in parts[1:]] + [times[-1] + 1 / 30]
    return head(width, height, sound, ntp, round(times[-1] * 1000) if whole else 0, codec) + b"".join(
        part(these, end - these[-1], sound) for these, end in zip(parts, ends))
