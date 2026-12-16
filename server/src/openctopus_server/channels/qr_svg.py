"""Zero-dependency pure-Python QR code to SVG data URI encoder."""

from __future__ import annotations

from urllib.parse import quote

# ISO/IEC 18004 Table 9 entries for ECC Level L (Versions 1..10):
# (version, total_data_bytes, g1_blocks, g1_data_cw, g2_blocks, g2_data_cw, ec_cw_per_block, remainder_bits)
_VERSION_SPECS: tuple[tuple[int, int, int, int, int, int, int, int], ...] = (
    (1, 19, 1, 19, 0, 0, 7, 0),
    (2, 34, 1, 34, 0, 0, 10, 7),
    (3, 55, 1, 55, 0, 0, 15, 7),
    (4, 80, 1, 80, 0, 0, 20, 7),
    (5, 108, 1, 108, 0, 0, 26, 7),
    (6, 136, 2, 68, 0, 0, 18, 7),
    (7, 156, 2, 78, 0, 0, 20, 0),
    (8, 194, 2, 97, 0, 0, 24, 0),
    (9, 232, 2, 116, 0, 0, 30, 0),
    (10, 274, 2, 68, 2, 69, 18, 0),
)

_ALIGNMENT_POSITIONS: dict[int, tuple[int, ...]] = {
    1: (),
    2: (6, 18),
    3: (6, 22),
    4: (6, 26),
    5: (6, 30),
    6: (6, 34),
    7: (6, 22, 38),
    8: (6, 24, 42),
    9: (6, 26, 46),
    10: (6, 28, 50),
}

_GF_EXP = [1] * 512
_GF_LOG = [0] * 256
for _i in range(1, 255):
    _val = _GF_EXP[_i - 1] * 2
    if _val >= 256:
        _val ^= 0x11D
    _GF_EXP[_i] = _val
    _GF_LOG[_val] = _i
for _i in range(255, 512):
    _GF_EXP[_i] = _GF_EXP[_i - 255]


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_generator(degree: int) -> list[int]:
    poly = [1]
    for i in range(degree):
        next_poly = [0] * (len(poly) + 1)
        factor = _GF_EXP[i]
        for j, coef in enumerate(poly):
            next_poly[j] ^= coef
            next_poly[j + 1] ^= _gf_mul(coef, factor)
        poly = next_poly
    return poly


def _rs_remainder(data: list[int], ec_len: int) -> list[int]:
    gen = _rs_generator(ec_len)
    buf = [*data, *([0] * ec_len)]
    for i in range(len(data)):
        coef = buf[i]
        if coef != 0:
            for j in range(1, len(gen)):
                buf[i + j] ^= _gf_mul(gen[j], coef)
    return buf[len(data) :]


def render_qr_data_uri(content: str) -> str:
    """Encode content as an SVG data URI QR code (or pass through an existing data URI)."""
    if content.startswith("data:image/"):
        return content
    payload = content.encode("utf-8")
    matrix = encode_qr_matrix(payload)
    size = len(matrix)
    quiet = 4
    total = size + quiet * 2
    rects: list[str] = []
    for r, row in enumerate(matrix):
        for c, dark in enumerate(row):
            if dark:
                rects.append(f'<rect x="{c + quiet}" y="{r + quiet}" width="1" height="1"/>')
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {total} {total}" '
        'shape-rendering="crispEdges">'
        f'<rect width="{total}" height="{total}" fill="#ffffff"/>'
        f'<g fill="#111111">{"".join(rects)}</g>'
        "</svg>"
    )
    return "data:image/svg+xml;utf8," + quote(svg, safe="")


def encode_qr_matrix(payload: bytes) -> list[list[bool]]:
    spec = None
    for candidate in _VERSION_SPECS:
        count_bits = 8 if candidate[0] <= 9 else 16
        capacity_bits = candidate[1] * 8
        if 4 + count_bits + len(payload) * 8 <= capacity_bits:
            spec = candidate
            break
    if spec is None:
        raise ValueError("QR payload exceeds Version 10 ECC-L capacity")

    version, total_data, g1_blocks, g1_cw, g2_blocks, g2_cw, ec_cw, rem_bits = spec
    count_bits = 8 if version <= 9 else 16

    bits: list[int] = [0, 1, 0, 0]  # Byte mode
    for shift in range(count_bits - 1, -1, -1):
        bits.append((len(payload) >> shift) & 1)
    for byte in payload:
        for shift in range(7, -1, -1):
            bits.append((byte >> shift) & 1)

    max_bits = total_data * 8
    terminator = min(4, max_bits - len(bits))
    bits.extend([0] * terminator)
    while len(bits) % 8 != 0:
        bits.append(0)

    data_cw: list[int] = []
    for i in range(0, len(bits), 8):
        val = 0
        for b in bits[i : i + 8]:
            val = (val << 1) | b
        data_cw.append(val)

    pad_bytes = (0xEC, 0x11)
    pad_idx = 0
    while len(data_cw) < total_data:
        data_cw.append(pad_bytes[pad_idx % 2])
        pad_idx += 1

    blocks: list[list[int]] = []
    ec_blocks: list[list[int]] = []
    offset = 0
    for count, width in ((g1_blocks, g1_cw), (g2_blocks, g2_cw)):
        for _ in range(count):
            blk = data_cw[offset : offset + width]
            offset += width
            blocks.append(blk)
            ec_blocks.append(_rs_remainder(blk, ec_cw))

    final_cw: list[int] = []
    max_data_len = max(len(block) for block in blocks)
    for i in range(max_data_len):
        for block in blocks:
            if i < len(block):
                final_cw.append(block[i])
    for i in range(ec_cw):
        for ec in ec_blocks:
            final_cw.append(ec[i])

    stream_bits: list[int] = []
    for cw in final_cw:
        for shift in range(7, -1, -1):
            stream_bits.append((cw >> shift) & 1)
    stream_bits.extend([0] * rem_bits)

    dim = version * 4 + 17
    base_matrix: list[list[bool]] = [[False] * dim for _ in range(dim)]
    reserved: list[list[bool]] = [[False] * dim for _ in range(dim)]

    def set_fn(r: int, c: int, val: bool) -> None:
        base_matrix[r][c] = val
        reserved[r][c] = True

    for r0, c0 in ((0, 0), (0, dim - 7), (dim - 7, 0)):
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                rr, cc = r0 + dr, c0 + dc
                if not (0 <= rr < dim and 0 <= cc < dim):
                    continue
                if dr in (-1, 7) or dc in (-1, 7):
                    set_fn(rr, cc, False)
                else:
                    dark = (
                        dr in (0, 6)
                        or dc in (0, 6)
                        or (2 <= dr <= 4 and 2 <= dc <= 4)
                    )
                    set_fn(rr, cc, dark)

    for i in range(8, dim - 8):
        val = i % 2 == 0
        if not reserved[6][i]:
            set_fn(6, i, val)
        if not reserved[i][6]:
            set_fn(i, 6, val)

    align_coords = _ALIGNMENT_POSITIONS[version]
    for align_r in align_coords:
        for align_c in align_coords:
            if reserved[align_r][align_c]:
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    dark = max(abs(dr), abs(dc)) != 1
                    set_fn(align_r + dr, align_c + dc, dark)

    set_fn(4 * version + 9, 8, True)

    for i in range(9):
        if not reserved[8][i]:
            reserved[8][i] = True
        if not reserved[i][8]:
            reserved[i][8] = True
    for i in range(8):
        reserved[8][dim - 1 - i] = True
    for i in range(7):
        reserved[dim - 1 - i][8] = True

    if version >= 7:
        rem = version << 12
        for shift in range(5, -1, -1):
            if rem & (1 << (shift + 12)):
                rem ^= 0x1F25 << shift
        ver_bits = (version << 12) | rem
        for i in range(18):
            bit = bool((ver_bits >> i) & 1)
            set_fn(i // 3, dim - 11 + (i % 3), bit)
            set_fn(dim - 11 + (i % 3), i // 3, bit)

    bit_idx = 0
    col = dim - 1
    upward = True
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(dim - 1, -1, -1) if upward else range(dim)
        for row in rows:
            for dc in (0, -1):
                c = col + dc
                if not reserved[row][c]:
                    if bit_idx < len(stream_bits):
                        base_matrix[row][c] = bool(stream_bits[bit_idx])
                        bit_idx += 1
        upward = not upward
        col -= 2

    best_matrix: list[list[bool]] = []
    best_penalty = 10**9
    for mask_id in range(8):
        masked_matrix = [row_data[:] for row_data in base_matrix]
        for r in range(dim):
            for c in range(dim):
                if not reserved[r][c] and _mask_bit(mask_id, r, c):
                    masked_matrix[r][c] = not masked_matrix[r][c]
        _apply_format_bits(masked_matrix, mask_id)
        penalty = _penalty_score(masked_matrix)
        if penalty < best_penalty:
            best_penalty = penalty
            best_matrix = masked_matrix
    return best_matrix


def _mask_bit(mask_id: int, r: int, c: int) -> bool:
    if mask_id == 0:
        return (r + c) % 2 == 0
    if mask_id == 1:
        return r % 2 == 0
    if mask_id == 2:
        return c % 3 == 0
    if mask_id == 3:
        return (r + c) % 3 == 0
    if mask_id == 4:
        return (r // 2 + c // 3) % 2 == 0
    if mask_id == 5:
        return (r * c) % 2 + (r * c) % 3 == 0
    if mask_id == 6:
        return ((r * c) % 2 + (r * c) % 3) % 2 == 0
    return ((r + c) % 2 + (r * c) % 3) % 2 == 0


def _apply_format_bits(matrix: list[list[bool]], mask_id: int) -> None:
    # ECC Level L = 01
    data = (0b01 << 3) | mask_id
    rem = data << 10
    for shift in range(4, -1, -1):
        if rem & (1 << (shift + 10)):
            rem ^= 0b10100110111 << shift
    fmt = ((data << 10) | rem) ^ 0b101010000010010
    dim = len(matrix)
    bits = [(fmt >> i) & 1 for i in range(15)]

    coords_primary = (
        (8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8),
        (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8),
    )
    coords_secondary = (
        (dim - 1, 8), (dim - 2, 8), (dim - 3, 8), (dim - 4, 8),
        (dim - 5, 8), (dim - 6, 8), (dim - 7, 8),
        (8, dim - 8), (8, dim - 7), (8, dim - 6), (8, dim - 5),
        (8, dim - 4), (8, dim - 3), (8, dim - 2), (8, dim - 1),
    )
    for idx, bit in enumerate(bits):
        val = bool(bit)
        r1, c1 = coords_primary[14 - idx]
        r2, c2 = coords_secondary[14 - idx]
        matrix[r1][c1] = val
        matrix[r2][c2] = val


def _penalty_score(matrix: list[list[bool]]) -> int:
    dim = len(matrix)
    score = 0
    for r in range(dim):
        run_val = matrix[r][0]
        run_len = 1
        for c in range(1, dim):
            if matrix[r][c] == run_val:
                run_len += 1
            else:
                if run_len >= 5:
                    score += 3 + (run_len - 5)
                run_val = matrix[r][c]
                run_len = 1
        if run_len >= 5:
            score += 3 + (run_len - 5)
    for c in range(dim):
        run_val = matrix[0][c]
        run_len = 1
        for r in range(1, dim):
            if matrix[r][c] == run_val:
                run_len += 1
            else:
                if run_len >= 5:
                    score += 3 + (run_len - 5)
                run_val = matrix[r][c]
                run_len = 1
        if run_len >= 5:
            score += 3 + (run_len - 5)
    for r in range(dim - 1):
        for c in range(dim - 1):
            v = matrix[r][c]
            if v == matrix[r][c + 1] == matrix[r + 1][c] == matrix[r + 1][c + 1]:
                score += 3
    dark = sum(1 for row in matrix for cell in row if cell)
    pct = (dark * 100) // (dim * dim)
    score += (abs(pct - 50) // 5) * 10
    return score
