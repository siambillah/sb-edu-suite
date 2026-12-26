"""
Zero-Dependency Pure-Python Offline QR Code SVG Generator (ISO/IEC 18004).
Supports Byte mode (UTF-8), Error Correction Level M, Versions 1..10 (up to 213 bytes).
Generates ultra-crisp vector SVG for marksheets, ID cards, certificates, and receipts
without requiring internet access or external Python packages.
"""

import base64

# Version table for ECC Level M:
# version: (total_codewords, ec_per_block, num_blocks_g1, data_cw_g1, num_blocks_g2, data_cw_g2, alignment_centers)
_VERSION_TABLE_M = {
    1:  (26,   10, 1, 16, 0, 0,  []),
    2:  (44,   16, 1, 28, 0, 0,  [6, 18]),
    3:  (70,   26, 1, 44, 0, 0,  [6, 22]),
    4:  (100,  18, 2, 32, 0, 0,  [6, 26]),
    5:  (134,  24, 2, 43, 0, 0,  [6, 30]),
    6:  (172,  16, 4, 27, 0, 0,  [6, 34]),
    7:  (196,  18, 4, 31, 0, 0,  [6, 22, 38]),
    8:  (242,  22, 2, 38, 2, 39, [6, 24, 42]),
    9:  (292,  22, 3, 36, 2, 37, [6, 26, 46]),
    10: (346,  26, 4, 43, 1, 44, [6, 28, 50]),
}

# Precompute GF(256) exp/log tables with primitive polynomial 0x11D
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


def _rs_generator_poly(degree: int):
    poly = [1]
    for i in range(degree):
        new_poly = [0] * (len(poly) + 1)
        factor = _GF_EXP[i]
        for j, coef in enumerate(poly):
            new_poly[j] ^= coef
            new_poly[j + 1] ^= _gf_mul(coef, factor)
        poly = new_poly
    return poly


def _rs_remainder(data, ec_count: int):
    gen = _rs_generator_poly(ec_count)
    rem = list(data) + [0] * ec_count
    for i in range(len(data)):
        coef = rem[i]
        if coef != 0:
            for j in range(1, len(gen)):
                rem[i + j] ^= _gf_mul(gen[j], coef)
    return rem[len(data):]


def _select_version(byte_len: int) -> int:
    for ver in range(1, 11):
        _, _, b1, d1, b2, d2, _ = _VERSION_TABLE_M[ver]
        total_data_cw = b1 * d1 + b2 * d2
        cc_bits = 8 if ver <= 9 else 16
        # 4-bit mode indicator + char count bits + payload bits
        needed_bits = 4 + cc_bits + byte_len * 8
        if needed_bits <= total_data_cw * 8:
            return ver
    return 10


def _encode_data_codewords(payload: bytes, ver: int):
    _, _, b1, d1, b2, d2, _ = _VERSION_TABLE_M[ver]
    total_data_cw = b1 * d1 + b2 * d2
    max_bits = total_data_cw * 8
    cc_bits = 8 if ver <= 9 else 16

    # Truncate safely if payload exceeds version 10 capacity
    max_payload = (max_bits - 4 - cc_bits) // 8
    if len(payload) > max_payload:
        payload = payload[:max_payload]

    bits = []

    def append_bits(val: int, length: int):
        for shift in range(length - 1, -1, -1):
            bits.append((val >> shift) & 1)

    # Byte mode = 0100
    append_bits(0b0100, 4)
    append_bits(len(payload), cc_bits)
    for b in payload:
        append_bits(b, 8)

    # Terminator (up to 4 zero bits)
    term_len = min(4, max_bits - len(bits))
    append_bits(0, term_len)

    # Pad to byte boundary
    while len(bits) % 8 != 0:
        bits.append(0)

    # Convert to bytes
    codewords = []
    for i in range(0, len(bits), 8):
        val = 0
        for bit in bits[i:i + 8]:
            val = (val << 1) | bit
        codewords.append(val)

    # Pad codewords alternating 0xEC and 0x11
    pad_bytes = (0xEC, 0x11)
    idx = 0
    while len(codewords) < total_data_cw:
        codewords.append(pad_bytes[idx % 2])
        idx += 1

    return codewords


def _interleave_blocks(data_cw, ver: int):
    _, ec_len, b1, d1, b2, d2, _ = _VERSION_TABLE_M[ver]
    data_blocks = []
    ec_blocks = []
    offset = 0
    for _ in range(b1):
        blk = data_cw[offset:offset + d1]
        offset += d1
        data_blocks.append(blk)
        ec_blocks.append(_rs_remainder(blk, ec_len))
    for _ in range(b2):
        blk = data_cw[offset:offset + d2]
        offset += d2
        data_blocks.append(blk)
        ec_blocks.append(_rs_remainder(blk, ec_len))

    result = []
    max_d = max(d1, d2)
    for i in range(max_d):
        for blk in data_blocks:
            if i < len(blk):
                result.append(blk[i])
    for i in range(ec_len):
        for ec in ec_blocks:
            result.append(ec[i])
    return result


def _compute_format_bits(mask: int) -> int:
    # ECC Level M = 00
    data = (0b00 << 3) | mask
    rem = data
    for _ in range(10):
        rem = (rem << 1) ^ ((rem >> 9) * 0x537)
    bits = ((data << 10) | rem) ^ 0x5412
    return bits


def _compute_version_bits(ver: int) -> int:
    rem = ver
    for _ in range(12):
        rem = (rem << 1) ^ ((rem >> 11) * 0x1F25)
    return (ver << 12) | rem


def _build_matrix(text: str):
    payload = text.encode('utf-8')
    ver = _select_version(len(payload))
    size = ver * 4 + 17
    data_cw = _encode_data_codewords(payload, ver)
    all_cw = _interleave_blocks(data_cw, ver)

    # None = unassigned data module, True/False = function module
    modules = [[False] * size for _ in range(size)]
    is_func = [[False] * size for _ in range(size)]

    def set_func(r: int, c: int, val: bool):
        if 0 <= r < size and 0 <= c < size:
            modules[r][c] = val
            is_func[r][c] = True

    # Finder patterns + separators
    def draw_finder(top: int, left: int):
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = top + dr, left + dc
                if 0 <= r < size and 0 <= c < size:
                    in_outer = 0 <= dr <= 6 and 0 <= dc <= 6
                    on_border = dr in (0, 6) or dc in (0, 6)
                    in_center = 2 <= dr <= 4 and 2 <= dc <= 4
                    set_func(r, c, in_outer and (on_border or in_center))

    draw_finder(0, 0)
    draw_finder(0, size - 7)
    draw_finder(size - 7, 0)

    # Alignment patterns
    align_pos = _VERSION_TABLE_M[ver][6]
    for r_center in align_pos:
        for c_center in align_pos:
            if (r_center == 6 and c_center == 6) or \
               (r_center == 6 and c_center == size - 7) or \
               (r_center == size - 7 and c_center == 6):
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    val = max(abs(dr), abs(dc)) != 1
                    set_func(r_center + dr, c_center + dc, val)

    # Timing patterns
    for i in range(size):
        if not is_func[6][i]:
            set_func(6, i, i % 2 == 0)
        if not is_func[i][6]:
            set_func(i, 6, i % 2 == 0)

    # Dark module
    set_func(size - 8, 8, True)

    # Reserve format information cells
    for i in range(9):
        if i != 6:
            set_func(8, i, False)
            set_func(i, 8, False)
    for i in range(8):
        set_func(8, size - 1 - i, False)
        set_func(size - 1 - i, 8, False)

    # Reserve & write version info for version >= 7
    if ver >= 7:
        vbits = _compute_version_bits(ver)
        for i in range(18):
            bit = bool((vbits >> i) & 1)
            a = size - 11 + (i % 3)
            b = i // 3
            set_func(a, b, bit)
            set_func(b, a, bit)

    # Place data bits in zig-zag columns
    all_bits = []
    for cw in all_cw:
        for shift in range(7, -1, -1):
            all_bits.append(bool((cw >> shift) & 1))

    bit_idx = 0
    upward = True
    col = size - 1
    while col >= 1:
        if col == 6:
            col -= 1
        row_range = range(size - 1, -1, -1) if upward else range(size)
        for row in row_range:
            for dc in (0, -1):
                c = col + dc
                if not is_func[row][c]:
                    if bit_idx < len(all_bits):
                        modules[row][c] = all_bits[bit_idx]
                        bit_idx += 1
                    else:
                        modules[row][c] = False
        upward = not upward
        col -= 2

    def mask_cond(mask_id: int, r: int, c: int) -> bool:
        if mask_id == 0:
            return (r + c) % 2 == 0
        if mask_id == 1:
            return r % 2 == 0
        if mask_id == 2:
            return c % 3 == 0
        if mask_id == 3:
            return (r + c) % 3 == 0
        if mask_id == 4:
            return ((r // 2) + (c // 3)) % 2 == 0
        if mask_id == 5:
            return (r * c) % 2 + (r * c) % 3 == 0
        if mask_id == 6:
            return ((r * c) % 2 + (r * c) % 3) % 2 == 0
        return ((r + c) % 2 + (r * c) % 3) % 2 == 0

    def apply_format(mat, mask_id: int):
        fbits = _compute_format_bits(mask_id)
        for i in range(6):
            mat[8][i] = bool((fbits >> (14 - i)) & 1)
        mat[8][7] = bool((fbits >> 8) & 1)
        mat[8][8] = bool((fbits >> 7) & 1)
        mat[7][8] = bool((fbits >> 6) & 1)
        for i in range(6):
            mat[5 - i][8] = bool((fbits >> (5 - i)) & 1)
        for i in range(8):
            mat[8][size - 1 - i] = bool((fbits >> i) & 1)
        for i in range(7):
            mat[size - 1 - i][8] = bool((fbits >> (14 - i)) & 1)

    def penalty_score(mat) -> int:
        score = 0
        # Rule 1: adjacent runs >= 5
        for r in range(size):
            run_color = mat[r][0]
            run_len = 1
            for c in range(1, size):
                if mat[r][c] == run_color:
                    run_len += 1
                else:
                    if run_len >= 5:
                        score += 3 + (run_len - 5)
                    run_color = mat[r][c]
                    run_len = 1
            if run_len >= 5:
                score += 3 + (run_len - 5)
        for c in range(size):
            run_color = mat[0][c]
            run_len = 1
            for r in range(1, size):
                if mat[r][c] == run_color:
                    run_len += 1
                else:
                    if run_len >= 5:
                        score += 3 + (run_len - 5)
                    run_color = mat[r][c]
                    run_len = 1
            if run_len >= 5:
                score += 3 + (run_len - 5)
        # Rule 2: 2x2 blocks
        for r in range(size - 1):
            for c in range(size - 1):
                v = mat[r][c]
                if mat[r][c + 1] == v and mat[r + 1][c] == v and mat[r + 1][c + 1] == v:
                    score += 3
        # Rule 4: dark ratio balance
        dark = sum(1 for r in range(size) for c in range(size) if mat[r][c])
        total = size * size
        k = abs(dark * 20 - total * 10) // total
        score += k * 10
        return score

    best_mat = None
    best_score = 10 ** 9
    for mask_id in range(8):
        cand = [row[:] for row in modules]
        for r in range(size):
            for c in range(size):
                if not is_func[r][c] and mask_cond(mask_id, r, c):
                    cand[r][c] = not cand[r][c]
        apply_format(cand, mask_id)
        sc = penalty_score(cand)
        if sc < best_score:
            best_score = sc
            best_mat = cand

    return best_mat


def generate_qr_svg(data: str, border: int = 2, fg: str = "#111827", bg: str = "#ffffff") -> str:
    """Generates a compact, crisp SVG QR Code string for `data`."""
    text = str(data or "").strip() or "SB-RESULT-APP"
    matrix = _build_matrix(text)
    size = len(matrix)
    dim = size + border * 2

    parts = []
    for r, row in enumerate(matrix):
        c = 0
        while c < size:
            if row[c]:
                start = c
                while c < size and row[c]:
                    c += 1
                run = c - start
                parts.append(f"M{start + border},{r + border}h{run}v1h-{run}z")
            else:
                c += 1

    path_d = "".join(parts)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {dim} {dim}" '
        f'shape-rendering="crispEdges" role="img" aria-label="QR Code">'
        f'<rect width="{dim}" height="{dim}" fill="{bg}"/>'
        f'<path d="{path_d}" fill="{fg}"/>'
        f'</svg>'
    )


def generate_qr_data_uri(data: str, border: int = 2) -> str:
    """Returns a base64 data URI of the generated offline SVG QR code."""
    svg = generate_qr_svg(data, border=border)
    b64 = base64.b64encode(svg.encode("utf-8")).decode("ascii")
    return f"data:image/svg+xml;base64,{b64}"


def generate_qr_png(data: str, pixel_size: int = 220, border: int = 2) -> bytes:
    """Generates a crisp offline PNG QR Code (works 100% reliably in html2pdf/html2canvas and all browsers)."""
    import io
    from PIL import Image, ImageDraw

    text = str(data or "").strip() or "SB-RESULT-APP"
    matrix = _build_matrix(text)
    n = len(matrix)
    total = n + border * 2
    scale = max(3, pixel_size // total)
    dim = total * scale
    img = Image.new("RGB", (dim, dim), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    for r, row in enumerate(matrix):
        for c, val in enumerate(row):
            if val:
                x0 = (c + border) * scale
                y0 = (r + border) * scale
                draw.rectangle([x0, y0, x0 + scale - 1, y0 + scale - 1], fill=(15, 23, 42))
    out = img.resize((pixel_size, pixel_size), Image.NEAREST)
    buf = io.BytesIO()
    out.save(buf, format="PNG")
    return buf.getvalue()
