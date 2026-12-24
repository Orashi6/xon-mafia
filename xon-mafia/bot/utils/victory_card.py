from __future__ import annotations

import struct
import unicodedata
import zlib
from typing import Dict, Tuple

# Crisp 5x7 uppercase bitmap glyphs for pure-stdlib PNG Victory Banner (zero external deps)
_FONT_5X7: Dict[str, Tuple[str, ...]] = {
    "A": ("01110", "10001", "10001", "11111", "10001", "10001", "10001"),
    "B": ("11110", "10001", "10001", "11110", "10001", "10001", "11110"),
    "C": ("01110", "10001", "10000", "10000", "10000", "10001", "01110"),
    "D": ("11100", "10010", "10001", "10001", "10001", "10010", "11100"),
    "E": ("11111", "10000", "10000", "11110", "10000", "10000", "11111"),
    "F": ("11111", "10000", "10000", "11110", "10000", "10000", "10000"),
    "G": ("01110", "10001", "10000", "10111", "10001", "10001", "01110"),
    "H": ("10001", "10001", "10001", "11111", "10001", "10001", "10001"),
    "I": ("01110", "00100", "00100", "00100", "00100", "00100", "01110"),
    "J": ("00111", "00010", "00010", "00010", "10010", "10010", "01100"),
    "K": ("10001", "10010", "10100", "11000", "10100", "10010", "10001"),
    "L": ("10000", "10000", "10000", "10000", "10000", "10000", "11111"),
    "M": ("10001", "11011", "10101", "10101", "10001", "10001", "10001"),
    "N": ("10001", "11001", "10101", "10011", "10001", "10001", "10001"),
    "O": ("01110", "10001", "10001", "10001", "10001", "10001", "01110"),
    "P": ("11110", "10001", "10001", "11110", "10000", "10000", "10000"),
    "Q": ("01110", "10001", "10001", "10001", "10101", "10010", "01101"),
    "R": ("11110", "10001", "10001", "11110", "10100", "10010", "10001"),
    "S": ("01111", "10000", "10000", "01110", "00001", "00001", "11110"),
    "T": ("11111", "00100", "00100", "00100", "00100", "00100", "00100"),
    "U": ("10001", "10001", "10001", "10001", "10001", "10001", "01110"),
    "V": ("10001", "10001", "10001", "10001", "10001", "01010", "00100"),
    "W": ("10001", "10001", "10001", "10101", "10101", "11011", "10001"),
    "X": ("10001", "10001", "01010", "00100", "01010", "10001", "10001"),
    "Y": ("10001", "10001", "01010", "00100", "00100", "00100", "00100"),
    "Z": ("11111", "00001", "00010", "00100", "01000", "10000", "11111"),
    "0": ("01110", "10011", "10101", "10101", "11001", "10001", "01110"),
    "1": ("00100", "01100", "00100", "00100", "00100", "00100", "01110"),
    "2": ("01110", "10001", "00001", "00110", "01000", "10000", "11111"),
    "3": ("11110", "00001", "00001", "01110", "00001", "00001", "11110"),
    "4": ("00010", "00110", "01010", "10010", "11111", "00010", "00010"),
    "5": ("11111", "10000", "11110", "00001", "00001", "10001", "01110"),
    "6": ("01110", "10000", "10000", "11110", "10001", "10001", "01110"),
    "7": ("11111", "00001", "00010", "00100", "01000", "01000", "01000"),
    "8": ("01110", "10001", "10001", "01110", "10001", "10001", "01110"),
    "9": ("01110", "10001", "10001", "01111", "00001", "00001", "01110"),
    ":": ("00000", "00100", "00100", "00000", "00100", "00100", "00000"),
    "-": ("00000", "00000", "00000", "11111", "00000", "00000", "00000"),
    "/": ("00001", "00010", "00010", "00100", "01000", "01000", "10000"),
    ".": ("00000", "00000", "00000", "00000", "00000", "01100", "01100"),
    "!": ("00100", "00100", "00100", "00100", "00100", "00000", "00100"),
    "+": ("00000", "00100", "00100", "11111", "00100", "00100", "00000"),
    " ": ("00000", "00000", "00000", "00000", "00000", "00000", "00000"),
}

# Crisp 13x11 pixel-art crown crest
_CROWN_13X11: Tuple[str, ...] = (
    "0000001000000",
    "0010011100100",
    "0011011101100",
    "1011111111101",
    "1111111111111",
    "1101110111011",
    "1111111111111",
    "0111111111110",
    "0111111111110",
    "0011111111100",
    "0111111111110",
)


def _to_ascii_banner(text: str) -> str:
    norm = unicodedata.normalize("NFKD", text or "")
    out = []
    for ch in norm:
        if unicodedata.combining(ch):
            continue
        up = ch.upper()
        if up in _FONT_5X7:
            out.append(up)
        elif ch in ("'", "`", "ʻ", "’"):
            continue
        elif up.isascii() and up.isspace():
            out.append(" ")
    return "".join(out).strip()


def _pick_accent(winner_label: str) -> Tuple[int, int, int]:
    low = (winner_label or "").lower()
    if any(k in low for k in ("mafi", "manyak", "qizil")):
        return (220, 68, 86)     # Imperial Crimson
    if "zombi" in low:
        return (46, 204, 138)    # Bio Emerald
    if "ko'k" in low or "kok" in low:
        return (72, 149, 239)    # Royal Cobalt
    return (218, 173, 72)        # Xon Gold


def _lerp_rgb(a: Tuple[int, int, int], b: Tuple[int, int, int], t: float) -> Tuple[int, int, int]:
    clamped = max(0.0, min(1.0, t))
    return (
        int(a[0] + (b[0] - a[0]) * clamped),
        int(a[1] + (b[1] - a[1]) * clamped),
        int(a[2] + (b[2] - a[2]) * clamped),
    )


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(tag + data) & 0xFFFFFFFF
    return struct.pack("!I", len(data)) + tag + data + struct.pack("!I", crc)


def render_victory_card_png(
    winner_label: str,
    *,
    mvp_name: str = "",
    duration_text: str = "",
    alive_count: int = 0,
    total_count: int = 0,
    mode_label: str = "CLASSIC",
) -> bytes:
    """Render a high-craft Noir Velvet Victory Card (840x420 RGB PNG) using pure Python stdlib."""
    w, h = 840, 420
    accent = _pick_accent(winner_label)
    gold = (218, 173, 72)
    white = (244, 246, 250)
    muted = (150, 160, 178)
    border_col = (44, 52, 66)
    panel_top = (15, 19, 26)
    panel_bot = (11, 14, 19)
    pill_bg = (21, 26, 35)
    shadow_col = (5, 7, 10)

    # Smooth vertical obsidian gradient background
    buf = bytearray(w * h * 3)
    for y in range(h):
        c = _lerp_rgb((8, 10, 14), (15, 18, 25), y / float(h - 1))
        row_bytes = bytes(c) * w
        buf[y * w * 3:(y + 1) * w * 3] = row_bytes

    def _fill_rect(x0: int, y0: int, rw: int, rh: int, color: Tuple[int, int, int]) -> None:
        x1 = max(0, min(w, x0))
        x2 = max(0, min(w, x0 + rw))
        y1 = max(0, min(h, y0))
        y2 = max(0, min(h, y0 + rh))
        if x2 <= x1 or y2 <= y1:
            return
        span = bytes(color) * (x2 - x1)
        for yy in range(y1, y2):
            off = (yy * w + x1) * 3
            buf[off:off + len(span)] = span

    def _blend_pixel(px: int, py: int, color: Tuple[int, int, int], alpha: float) -> None:
        if not (0 <= px < w and 0 <= py < h) or alpha <= 0.0:
            return
        off = (py * w + px) * 3
        a = min(1.0, alpha)
        inv = 1.0 - a
        buf[off] = int(buf[off] * inv + color[0] * a)
        buf[off + 1] = int(buf[off + 1] * inv + color[1] * a)
        buf[off + 2] = int(buf[off + 2] * inv + color[2] * a)

    def _draw_text(
        txt: str,
        x: int,
        y: int,
        scale: int,
        color: Tuple[int, int, int],
        *,
        max_chars: int = 26,
        shadow: bool = False,
    ) -> None:
        clean = _to_ascii_banner(txt)[:max_chars]
        cx = x
        for ch in clean:
            glyph = _FONT_5X7.get(ch, _FONT_5X7[" "])
            for gy, row_bits in enumerate(glyph):
                for gx, bit in enumerate(row_bits):
                    if bit == "1":
                        if shadow:
                            _fill_rect(cx + gx * scale + 2, y + gy * scale + 2, scale, scale, shadow_col)
                        _fill_rect(cx + gx * scale, y + gy * scale, scale, scale, color)
            cx += 6 * scale

    # Inner elevated panel with vertical shade
    px0, py0, pw, ph = 28, 24, w - 56, h - 48
    _fill_rect(px0 - 2, py0 - 2, pw + 4, ph + 4, border_col)
    for dy in range(ph):
        row_c = _lerp_rgb(panel_top, panel_bot, dy / float(ph))
        _fill_rect(px0, py0 + dy, pw, 1, row_c)

    # Subtle radial spotlight glow on top-right around the crown crest
    glow_cx, glow_cy, glow_r = 710, 128, 155
    for gy in range(max(py0, glow_cy - glow_r), min(py0 + ph, glow_cy + glow_r)):
        for gx in range(max(px0, glow_cx - glow_r), min(px0 + pw, glow_cx + glow_r)):
            dist2 = (gx - glow_cx) ** 2 + (gy - glow_cy) ** 2
            if dist2 < glow_r * glow_r:
                falloff = 1.0 - (dist2 / float(glow_r * glow_r))
                _blend_pixel(gx, gy, accent, 0.13 * falloff * falloff)

    # Left vertical accent spine & gold corner brackets
    _fill_rect(px0, py0, 6, ph, accent)
    bracket = 18
    _fill_rect(px0, py0, bracket, 3, gold)
    _fill_rect(px0, py0, 3, bracket, gold)
    _fill_rect(px0 + pw - bracket, py0, bracket, 3, gold)
    _fill_rect(px0 + pw - 3, py0, 3, bracket, gold)
    _fill_rect(px0, py0 + ph - 3, bracket, 3, gold)
    _fill_rect(px0, py0 + ph - bracket, 3, bracket, gold)
    _fill_rect(px0 + pw - bracket, py0 + ph - 3, bracket, 3, gold)
    _fill_rect(px0 + pw - 3, py0 + ph - bracket, 3, bracket, gold)

    # Subtle top header bar divider
    _fill_rect(60, 94, w - 120, 1, border_col)

    # Top header: brand crest + mode badge
    _draw_text("XON MAFIA", 62, 48, 4, gold, shadow=True)
    mode_txt = _to_ascii_banner(mode_label) or "CLASSIC"
    mode_w = max(120, len(mode_txt) * 18 + 26)
    badge_x = px0 + pw - mode_w - 28
    _fill_rect(badge_x, 44, mode_w, 34, pill_bg)
    _fill_rect(badge_x, 44, mode_w, 2, accent)
    _draw_text(mode_txt, badge_x + 14, 53, 3, white, max_chars=12)

    # Pixel-art Crown Emblem (top-right inside spotlight)
    c_scale = 5
    crown_x = 678
    crown_y = 132
    for cy_i, r_bits in enumerate(_CROWN_13X11):
        for cx_i, b in enumerate(r_bits):
            if b == "1":
                _fill_rect(crown_x + cx_i * c_scale + 2, crown_y + cy_i * c_scale + 2, c_scale, c_scale, shadow_col)
                _fill_rect(crown_x + cx_i * c_scale, crown_y + cy_i * c_scale, c_scale, c_scale, accent)

    # Winner label & main headline
    _draw_text("OYIN YAKUNLANDI", 62, 114, 2, muted, max_chars=24)
    win_clean = _to_ascii_banner(winner_label) or "VICTORY"
    win_scale = 5 if len(win_clean) <= 15 else 4
    _draw_text(win_clean, 62, 146, win_scale, white, max_chars=20, shadow=True)
    _fill_rect(62, 206, 180, 3, accent)

    # Bottom 3 glass stat pills (MVP, TIRIKLAR, VAQT)
    pill_y = 264
    pill_h = 98
    pill_specs = [
        ("MVP", (mvp_name or "-"), gold, 62, 274),
        ("TIRIK", f"{alive_count}/{total_count}", white, 356, 200),
        ("VAQT", (duration_text or "-"), accent, 576, 202),
    ]
    for lbl, val, val_col, bx, bw in pill_specs:
        _fill_rect(bx - 1, pill_y - 1, bw + 2, pill_h + 2, border_col)
        _fill_rect(bx, pill_y, bw, pill_h, pill_bg)
        _fill_rect(bx, pill_y, bw, 3, val_col)
        _draw_text(lbl, bx + 16, pill_y + 18, 2, muted, max_chars=10)
        _draw_text(val, bx + 16, pill_y + 48, 3, val_col, max_chars=max(5, (bw - 28) // 18), shadow=True)

    # Encode RGB PNG (filter 0 per scanline)
    raw = bytearray()
    stride = w * 3
    for y in range(h):
        raw.append(0)
        start = y * stride
        raw.extend(buf[start:start + stride])

    ihdr = struct.pack("!IIBBBBB", w, h, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(raw), level=6)
    return b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", idat) + _png_chunk(b"IEND", b"")