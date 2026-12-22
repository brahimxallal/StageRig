# Pure-Python ISO/IEC 18004 QR Code SVG Generator (Byte Mode, ECC Level L, Versions 1-6)

_GF_EXP = [0] * 512
_GF_LOG = [0] * 256
_x = 1
for _i in range(255):
    _GF_EXP[_i] = _x
    _GF_LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _GF_EXP[_i] = _GF_EXP[_i - 255]


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_gen_poly(degree: int):
    poly = [1]
    for i in range(degree):
        nxt = [0] * (len(poly) + 1)
        factor = _GF_EXP[i]
        for j, c in enumerate(poly):
            nxt[j] ^= c
            nxt[j + 1] ^= _gf_mul(c, factor)
        poly = nxt
    return poly


def _rs_encode(data: list, ec_count: int) -> list:
    gen = _rs_gen_poly(ec_count)
    res = list(data) + [0] * ec_count
    for i in range(len(data)):
        coef = res[i]
        if coef != 0:
            for j in range(1, len(gen)):
                res[i + j] ^= _gf_mul(gen[j], coef)
    return res[len(data):]


# Version specs for ECC-L: (version, size, data_codewords, ec_codewords_per_block, blocks, align_coords)
_VER_SPECS = [
    (1, 21,  19,  7, 1, []),
    (2, 25,  34, 10, 1, [6, 18]),
    (3, 29,  55, 15, 1, [6, 22]),
    (4, 33,  80, 20, 1, [6, 26]),
    (5, 37, 108, 26, 1, [6, 30]),
    (6, 41, 136, 18, 2, [6, 34]),
]


def _bch_format(ecc_bits: int, mask: int) -> int:
    data = (ecc_bits << 3) | mask
    rem = data << 10
    gen = 0x537
    for i in range(14, 9, -1):
        if rem & (1 << i):
            rem ^= gen << (i - 10)
    return ((data << 10) | rem) ^ 0x5412


def _make_matrix(text: str):
    raw = text.encode("utf-8")
    spec = None
    for s in _VER_SPECS:
        # 4-bit mode + 8-bit length + bytes + 4-bit terminator
        if len(raw) + 2 <= s[2]:
            spec = s
            break
    if spec is None:
        raw = raw[:134]
        spec = _VER_SPECS[-1]

    ver, size, total_dc, ec_per_blk, num_blocks, aligns = spec

    bits = []
    def push(val, width):
        for b in range(width - 1, -1, -1):
            bits.append((val >> b) & 1)

    push(0b0100, 4)  # Byte mode
    push(len(raw), 8)
    for byte in raw:
        push(byte, 8)
    push(0, min(4, total_dc * 8 - len(bits)))
    while len(bits) % 8 != 0:
        bits.append(0)
    codewords = []
    for i in range(0, len(bits), 8):
        v = 0
        for j in range(8):
            v = (v << 1) | bits[i + j]
        codewords.append(v)
    pads = [0xEC, 0x11]
    pi = 0
    while len(codewords) < total_dc:
        codewords.append(pads[pi % 2])
        pi += 1

    # Split into blocks and interleave (for versions 1-6 ECC-L all blocks equal size)
    blk_dc = total_dc // num_blocks
    data_blocks = []
    ec_blocks = []
    for b in range(num_blocks):
        chunk = codewords[b * blk_dc:(b + 1) * blk_dc]
        data_blocks.append(chunk)
        ec_blocks.append(_rs_encode(chunk, ec_per_blk))

    final_bytes = []
    for i in range(blk_dc):
        for b in range(num_blocks):
            final_bytes.append(data_blocks[b][i])
    for i in range(ec_per_blk):
        for b in range(num_blocks):
            final_bytes.append(ec_blocks[b][i])

    stream = []
    for byte in final_bytes:
        for b in range(7, -1, -1):
            stream.append((byte >> b) & 1)

    grid = [[0] * size for _ in range(size)]
    func = [[False] * size for _ in range(size)]

    def set_func(r, c, val):
        if 0 <= r < size and 0 <= c < size:
            grid[r][c] = 1 if val else 0
            func[r][c] = True

    def finder(r0, c0):
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = r0 + dr, c0 + dc
                if 0 <= r < size and 0 <= c < size:
                    in_outer = 0 <= dr <= 6 and 0 <= dc <= 6
                    on_border = dr in (0, 6) or dc in (0, 6)
                    in_core = 2 <= dr <= 4 and 2 <= dc <= 4
                    set_func(r, c, in_outer and (on_border or in_core))

    finder(0, 0)
    finder(0, size - 7)
    finder(size - 7, 0)

    for i in range(8, size - 8):
        set_func(6, i, (i % 2) == 0)
        set_func(i, 6, (i % 2) == 0)

    for r in aligns:
        for c in aligns:
            if func[r][c]:
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    d = max(abs(dr), abs(dc))
                    set_func(r + dr, c + dc, d != 1)

    # Reserve format info areas + dark module
    for i in range(9):
        if i != 6:
            set_func(8, i, 0)
            set_func(i, 8, 0)
    for i in range(8):
        set_func(8, size - 1 - i, 0)
        set_func(size - 1 - i, 8, 0)
    set_func(size - 8, 8, 1)

    # Place data bits in upward/downward 2-col zigzag
    bi = 0
    col = size - 1
    upward = True
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for r in rows:
            for dc in (0, -1):
                c = col + dc
                if not func[r][c]:
                    bit = stream[bi] if bi < len(stream) else 0
                    bi += 1
                    # Mask 0: (r + c) % 2 == 0
                    if (r + c) % 2 == 0:
                        bit ^= 1
                    grid[r][c] = bit
        upward = not upward
        col -= 2

    # Write ECC-L (01) + Mask 0 (000) format bits (LSB first per ISO 18004)
    fmt = _bch_format(0b01, 0)
    for i in range(6):
        b = (fmt >> i) & 1
        grid[8][size - 1 - i] = b
        grid[i][8] = b
    grid[8][size - 7] = (fmt >> 6) & 1
    grid[7][8] = (fmt >> 6) & 1
    grid[8][size - 8] = (fmt >> 7) & 1
    grid[8][8] = (fmt >> 7) & 1
    grid[8][7] = (fmt >> 8) & 1
    grid[size - 7][8] = (fmt >> 8) & 1
    for i in range(9, 15):
        b = (fmt >> i) & 1
        grid[8][14 - i] = b
        grid[size - 15 + i][8] = b

    return grid


def qr_svg(text: str, quiet: int = 3) -> str:
    grid = _make_matrix(text)
    n = len(grid)
    total = n + quiet * 2
    rects = []
    for r, row in enumerate(grid):
        for c, val in enumerate(row):
            if val:
                rects.append(f'<rect x="{c + quiet}" y="{r + quiet}" width="1" height="1"/>')
    body = "".join(rects)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {total} {total}" '
        f'shape-rendering="crispEdges" role="img" aria-label="QR code for {text}">'
        f'<rect width="{total}" height="{total}" fill="#FFFFFF"/>'
        f'<g fill="#111214">{body}</g></svg>'
    )