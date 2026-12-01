"""Small PNG charts for the Teams morning card (user, 2026-12-01: "a bit of wow").

The home page's cumulative month chart (this month as a filled area, last month and the
same month last year dashed, the target as a straight dashed line), drawn with the
standard library only: shapes are stamped into 3x-supersampled coverage masks, averaged
down for anti-aliasing and written as an RGBA PNG (zlib). Transparent background, so it
reads on Teams' light and dark themes. No text in the image: the card carries the
legend and the figures.
"""
import base64
import struct
import zlib

ACCENT = (79, 140, 255)     # this month (site accent)
MUTED = (140, 150, 165)     # last month
AMBER = (232, 163, 45)      # same month last year
GREEN = (52, 178, 106)      # target
GRID = (128, 128, 128)

_SS = 3                     # supersampling factor


class _Canvas:
    def __init__(self, w: int, h: int):
        self.w, self.h = w, h
        self.W, self.H = w * _SS, h * _SS
        self.layers: list[tuple[tuple, float, bytearray]] = []   # (rgb, opacity, hi-res mask)

    def layer(self, rgb, opacity: float = 1.0) -> bytearray:
        m = bytearray(self.W * self.H)
        self.layers.append((rgb, opacity, m))
        return m

    def _disc(self, m: bytearray, cx: float, cy: float, r: float):
        W, H = self.W, self.H
        r2 = r * r
        for y in range(max(0, int(cy - r)), min(H, int(cy + r) + 1)):
            dy2 = (y - cy) ** 2
            if dy2 > r2:
                continue
            half = (r2 - dy2) ** 0.5
            x0, x1 = max(0, int(cx - half)), min(W - 1, int(cx + half))
            row = y * W
            m[row + x0:row + x1 + 1] = b"\x01" * (x1 - x0 + 1)

    def polyline(self, m: bytearray, pts, width: float, dash: tuple | None = None):
        """pts in 1x pixels; width in 1x pixels; dash = (on, off) in 1x pixels."""
        r = width * _SS / 2
        step = max(1.0, r / 2)
        travelled = 0.0
        P = [(x * _SS, y * _SS) for x, y in pts]
        for (x0, y0), (x1, y1) in zip(P, P[1:]):
            seg = ((x1 - x0) ** 2 + (y1 - y0) ** 2) ** 0.5
            n = max(1, int(seg / step))
            for i in range(n + 1):
                d = travelled + seg * i / n
                if dash and (d / _SS) % (dash[0] + dash[1]) > dash[0]:
                    continue
                self._disc(m, x0 + (x1 - x0) * i / n, y0 + (y1 - y0) * i / n, r)
            travelled += seg

    def area(self, m: bytearray, pts, base_y: float):
        """Fill between the polyline and base_y (1x pixels), column by column."""
        P = [(x * _SS, y * _SS) for x, y in pts]
        b = int(base_y * _SS)
        for (x0, y0), (x1, y1) in zip(P, P[1:]):
            for x in range(int(x0), min(self.W, int(x1) + 1)):
                t = 0 if x1 == x0 else (x - x0) / (x1 - x0)
                top = max(0, int(y0 + (y1 - y0) * t))
                for y in range(top, min(self.H, b)):
                    m[y * self.W + x] = 1

    def hline(self, m: bytearray, y: float, width: float = 1.0):
        y0 = int((y - width / 2) * _SS)
        for yy in range(max(0, y0), min(self.H, y0 + int(width * _SS))):
            m[yy * self.W:(yy + 1) * self.W] = b"\x01" * self.W

    def png(self) -> bytes:
        w, h, W, S2 = self.w, self.h, self.W, _SS * _SS
        out = bytearray(w * h * 4)                      # premultiplied-free RGBA, "over"
        for rgb, opacity, m in self.layers:
            for y in range(h):
                rows = [(y * _SS + k) * W for k in range(_SS)]
                for x in range(w):
                    xs = x * _SS
                    cov = sum(sum(m[r + xs:r + xs + _SS]) for r in rows)
                    if not cov:
                        continue
                    a = cov / S2 * opacity
                    i = (y * w + x) * 4
                    da = out[i + 3] / 255
                    oa = a + da * (1 - a)
                    for c in range(3):
                        out[i + c] = round((rgb[c] * a + out[i + c] * da * (1 - a)) / oa)
                    out[i + 3] = round(oa * 255)
        raw = b"".join(b"\x00" + bytes(out[y * w * 4:(y + 1) * w * 4]) for y in range(h))

        def chunk(t, d):
            return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
        return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def month_chart(cum: dict, upto: int, w: int = 400, h: int = 140) -> bytes:
    """The cumulative month chart as PNG bytes. `cum` = sales.summary()'s region["cum"]
    (this / last_month / last_year running totals, month_days, month_target); `upto` =
    days of this month to draw (the as-at day)."""
    n = cum["month_days"]
    this = (cum.get("this") or [])[:upto]
    last_m = (cum.get("last_month") or [])[:n]
    last_y = (cum.get("last_year") or [])[:n]
    tgt = cum.get("month_target")
    target = [tgt * (i + 1) / n for i in range(n)] if tgt else []
    top = max([1] + [v for s in (this, last_m, last_y, target) for v in s if v is not None]) * 1.06
    pad_t, pad_b, pad_x = 6, 6, 4

    def pts(vals):
        return [(pad_x + (w - 2 * pad_x) * i / max(1, n - 1),
                 pad_t + (h - pad_t - pad_b) * (1 - max(0, v) / top)) for i, v in enumerate(vals)]

    c = _Canvas(w, h)
    grid = c.layer(GRID, 0.22)
    for k in range(5):
        c.hline(grid, pad_t + (h - pad_t - pad_b) * k / 4, 0.8)
    if len(this) > 1:
        c.area(c.layer(ACCENT, 0.22), pts(this), h - pad_b)
    if last_y:
        c.polyline(c.layer(AMBER, 0.9), pts(last_y), 1.6, dash=(5, 4))
    if last_m:
        c.polyline(c.layer(MUTED, 0.9), pts(last_m), 1.6, dash=(5, 4))
    if target:
        c.polyline(c.layer(GREEN, 1.0), pts(target), 2.0, dash=(7, 4))
    if len(this) > 1:
        c.polyline(c.layer(ACCENT, 1.0), pts(this), 3.0)
    return c.png()


def data_uri(png: bytes) -> str:
    return "data:image/png;base64," + base64.b64encode(png).decode()
