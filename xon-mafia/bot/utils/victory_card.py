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
    """Render a clean Noir Unslop Victory Card (800x400 RGB PNG) using pure Python stdlib."""
    w, h = 800, 400
    bg = (11, 13, 17)         # #0B0D11 Obsidian
    card = (18, 22, 29)       # #12161D Elevated panel
    border = (42, 49, 62)     # #2A313E Hairline frame
    gold = (212, 168, 67)     # #D4A843 Xon Gold
    white = (242, 244, 248)   # Crisp white
    muted = (142, 152, 170)   # Secondary slate

    # Initialize row-major RGB bytearray
    row_bg = bytes(bg) * w
    buf = bytearray(row_bg * h)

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

    def _draw_text(txt: str, x: int, y: int, scale: int, color: Tuple[int, int, int]) -> None:
        clean = _to_ascii_banner(txt)[:28]
        cx = x
        for ch in clean:
            glyph = _FONT_5X7.get(ch, _FONT_5X7[" "])
            for gy, row_bits in enumerate(glyph):
                for gx, bit in enumerate(row_bits):
                    if bit == "1":
                        _fill_rect(cx + gx * scale, y + gy * scale, scale, scale, color)
            cx += 6 * scale

    # Card frame & subtle gold accent bar
    _fill_rect(28, 24, w - 56, h - 48, border)
    _fill_rect(30, 26, w - 60, h - 52, card)
    _fill_rect(30, 26, 6, h - 52, gold)
    _fill_rect(60, 92, w - 120, 1, border)
    _fill_rect(60, 290, w - 120, 1, border)

    # Header: brand + mode pill
    _draw_text("XON MAFIA", 62, 48, 4, gold)
    _draw_text(mode_label.upper(), 560, 54, 3, muted)

    # Main winner headline
    win_clean = _to_ascii_banner(winner_label) or "VICTORY"
    win_scale = 5 if len(win_clean) <= 18 else 4
    _draw_text(win_clean, 62, 130, win_scale, white)

    # Sub-stat line (MVP + duration)
    if mvp_name:
        _draw_text(f"MVP: {mvp_name}", 62, 212, 3, gold)
    stats_line = f"TIRIK: {alive_count}/{total_count}"
    if duration_text:
        stats_line += f"   VAQT: {duration_text}"
    _draw_text(stats_line, 62, 318, 3, muted)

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
