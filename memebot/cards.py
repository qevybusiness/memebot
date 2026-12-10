"""Picture cards for Telegram: a chart plus the key numbers, drawn with Pillow.

Everything here is optional. If Pillow is missing or anything goes wrong, `safe()` returns None and
the bot sends a text-only message instead. Only real recorded numbers are drawn: when there is no
price history the card says so rather than inventing a line.
"""
from __future__ import annotations

import io
from typing import Any, Callable, Sequence

BG, PANEL, LINE, GRID = (10, 10, 13), (18, 18, 23), (38, 38, 50), (30, 30, 40)
TEXT, DIM, INK = (243, 243, 246), (155, 155, 170), (13, 16, 2)
LIME, GOOD, BAD, VIOLET = (197, 242, 75), (52, 211, 153), (255, 107, 107), (167, 139, 250)
S = 2            # draw at double size, then shrink: smooth lines without extra libraries
W, H = 1000, 580


def available() -> bool:
    try:
        import PIL  # noqa: F401
        return True
    except Exception:
        return False


def safe(fn: Callable[..., bytes], *a: Any, **kw: Any) -> bytes | None:
    """Run a card builder; a picture problem must never interrupt trading or block the text alert."""
    try:
        return fn(*a, **kw)
    except Exception:
        return None


def _font(size: int) -> Any:
    from PIL import ImageFont
    try:
        return ImageFont.load_default(size=size * S)
    except TypeError:          # very old Pillow: fixed-size bitmap font
        return ImageFont.load_default()


def _text(d: Any, xy: tuple[float, float], s: str, size: int, fill: tuple, anchor: str = "la", bold: bool = False) -> None:
    d.text((xy[0] * S, xy[1] * S), s, font=_font(size), fill=fill, anchor=anchor,
           stroke_width=S // 2 if bold else 0, stroke_fill=fill)


def _width(d: Any, s: str, size: int) -> float:
    return d.textlength(s, font=_font(size)) / S


def _fit(d: Any, s: str, size: int, max_w: float) -> str:
    if _width(d, s, size) <= max_w:
        return s
    while len(s) > 1 and _width(d, s + "...", size) > max_w:
        s = s[:-1]
    return s + "..."


def render(*, title: str, subtitle: str = "", tag: str = "", big: str = "", big_color: tuple = TEXT, big_sub: str = "",
           series: Sequence[float] | None = None, color: tuple = LIME, ylabel: Callable[[float], str] | None = None,
           hline: tuple[float, str] | None = None, stats: Sequence[tuple[str, str, tuple | None]] = (),
           avatar: str = "", empty_note: str = "Not enough price history for a chart yet") -> bytes:
    from PIL import Image, ImageChops, ImageDraw

    img = Image.new("RGB", (W * S, H * S), BG)
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([14 * S, 14 * S, (W - 14) * S, (H - 14) * S], radius=30 * S, fill=PANEL, outline=LINE, width=S)

    # ---- header
    x = 48
    if avatar:
        d.ellipse([48 * S, 42 * S, 116 * S, 110 * S], fill=color)
        _text(d, (82, 77), avatar[:2].upper(), 26, INK, "mm", bold=True)
        x = 134
    right_w = max(_width(d, big, 54), _width(d, big_sub, 20)) if (big or big_sub) else 0
    room = W - 48 - x - right_w - 30
    title = _fit(d, title, 38, room)
    _text(d, (x, 44), title, 38, TEXT, bold=True)
    if subtitle:
        _text(d, (x, 92), _fit(d, subtitle, 20, room), 20, DIM)
    if tag:
        tx = x + _width(d, title, 38) + 16
        tw = _width(d, tag, 15) + 22
        if tx + tw < W - 48 - right_w - 10:
            d.rounded_rectangle([tx * S, 52 * S, (tx + tw) * S, 80 * S], radius=14 * S, outline=LIME, width=S)
            _text(d, (tx + tw / 2, 66), tag, 15, LIME, "mm")
    if big:
        _text(d, (W - 48, 36), big, 54, big_color, "ra", bold=True)
    if big_sub:
        _text(d, (W - 48, 100), big_sub, 20, DIM, "ra")

    # ---- chart
    x0, x1, y0, y1 = 48, W - 48, 150, H - 158
    pts = [float(v) for v in (series or []) if v is not None and v == v and v > 0]
    if len(pts) >= 2:
        lo, hi = min(pts + ([hline[0]] if hline else [])), max(pts + ([hline[0]] if hline else []))
        if hi - lo < 1e-18:
            hi, lo = hi * 1.01 + 1e-12, lo * 0.99
        pad = (hi - lo) * 0.12
        lo, hi = lo - pad, hi + pad
        left = x0 + (70 if ylabel else 0)
        X = lambda i: left + i / (len(pts) - 1) * (x1 - left)             # noqa: E731
        Y = lambda v: y0 + (hi - v) / (hi - lo) * (y1 - y0)               # noqa: E731
        for k in range(4):
            v = lo + (hi - lo) * k / 3
            d.line([left * S, Y(v) * S, x1 * S, Y(v) * S], fill=GRID, width=S)
            if ylabel:
                _text(d, (left - 10, Y(v)), ylabel(v), 15, DIM, "rm")
        line = [(X(i) * S, Y(v) * S) for i, v in enumerate(pts)]
        # soft colour wash under the line, fading to nothing at the bottom
        mask = Image.new("L", img.size, 0)
        ImageDraw.Draw(mask).polygon(line + [(x1 * S, y1 * S), (left * S, y1 * S)], fill=255)
        hpx = max(1, int((y1 - y0) * S))
        grad = Image.new("L", (1, hpx))
        grad.putdata([int(95 * (1 - i / hpx)) for i in range(hpx)])
        fade = Image.new("L", img.size, 0)
        fade.paste(grad.resize((img.size[0], hpx)), (0, int(y0 * S)))
        img.paste(Image.new("RGB", img.size, color), (0, 0), ImageChops.multiply(mask, fade))
        d = ImageDraw.Draw(img)
        if hline:
            yy, xx = Y(hline[0]) * S, left * S
            while xx < x1 * S:
                d.line([xx, yy, min(xx + 12 * S, x1 * S), yy], fill=DIM, width=S)
                xx += 22 * S
            _text(d, (x1 - 6, Y(hline[0]) - 6), hline[1], 15, DIM, "rd")
        d.line(line, fill=color, width=4 * S, joint="curve")
        ex, ey = line[-1]
        d.ellipse([ex - 9 * S, ey - 9 * S, ex + 9 * S, ey + 9 * S], fill=color, outline=PANEL, width=3 * S)
    else:
        d.rounded_rectangle([x0 * S, y0 * S, x1 * S, y1 * S], radius=18 * S, outline=GRID, width=S)
        _text(d, ((x0 + x1) / 2, (y0 + y1) / 2), empty_note, 20, DIM, "mm")

    # ---- numbers along the bottom
    if stats:
        col = (x1 - x0) / len(stats)
        for i, (label, value, vcol) in enumerate(stats):
            cx = x0 + col * i
            _text(d, (cx, H - 128), _fit(d, label, 17, col - 14), 17, DIM)
            _text(d, (cx, H - 100), _fit(d, value, 27, col - 14), 27, vcol or TEXT, bold=True)
    _text(d, (W - 48, H - 30), "MEMEBOT", 13, (99, 99, 111), "rd")

    out = io.BytesIO()
    img.resize((W, H), Image.LANCZOS).save(out, "PNG", optimize=True)
    return out.getvalue()


# ----------------------------------------------------------------------------- helpers
def pct(v: float | None, d: int = 1) -> str:
    return "n/a" if v is None else f"{v:+.{d}f}%"


def sol(v: float, d: int = 3, sign: bool = False) -> str:
    return f"{v:+.{d}f} SOL" if sign else f"{v:.{d}f} SOL"


def usd(v: float | None, sign: bool = False) -> str:
    if v is None:
        return ""
    s = f"${abs(v):,.2f}"
    return ("+" if v > 0 else "-" if v < 0 else "") + s if sign else ("-" + s if v < 0 else s)


def mc(v: float | None) -> str:
    """A coin's market cap in short form: $950, $45.3K, $1.25M, $2.10B. '' when unknown."""
    if not v or v <= 0:
        return ""
    for size, unit, d in ((1e9, "B", 2), (1e6, "M", 2), (1e3, "K", 1)):
        if v >= size:
            return f"${v / size:.{d}f}{unit}"
    return f"${v:.0f}"


def mc_move(start: float | None, end: float | None) -> str:
    a, b = mc(start), mc(end)
    return f"{a} → {b}" if a and b else a or b


def hold(seconds: float | None) -> str:
    if seconds is None:
        return "n/a"
    m = int(max(0, seconds) // 60)
    return f"{m // 1440}d {m % 1440 // 60}h" if m >= 1440 else f"{m // 60}h {m % 60}m" if m >= 60 else f"{m}m" if m else f"{int(seconds)}s"


def _move_label(first: float) -> Callable[[float], str]:
    return lambda v: f"{(v / first - 1) * 100:+.0f}%"


def _tone(v: float) -> tuple:
    return GOOD if v > 0 else BAD if v < 0 else DIM


# ----------------------------------------------------------------------------- the cards
def buy_card(*, symbol: str, prices: Sequence[float], spent_sol: float, spent_usd: float | None, score: float,
             stop_pct: float, targets: Sequence[float], practice: bool, mc_usd: float | None = None) -> bytes:
    p = [v for v in prices if v]
    return render(
        title=f"Bought ${symbol}", subtitle="Price before the bot bought", tag="PRACTICE" if practice else "",
        big=sol(spent_sol), big_sub=usd(spent_usd), series=p, color=LIME, avatar=symbol,
        ylabel=_move_label(p[0]) if len(p) >= 2 else None, hline=(p[-1], "bought here") if len(p) >= 2 else None,
        stats=[("Score", f"{score:.0f} / 100", None), ("Loss limit", f"-{stop_pct:.0f}%", BAD),
               ("First profit target", f"+{targets[0]:.0f}%" if targets else "n/a", GOOD),
               ("MC", mc(mc_usd), None) if mc(mc_usd) else ("Spent", usd(spent_usd) or sol(spent_sol), None)])


def sell_card(*, symbol: str, prices: Sequence[float], entry_price: float, pnl_sol: float, pnl_pct: float,
              pnl_usd: float | None, cost_sol: float, back_sol: float, held_s: float | None, practice: bool,
              partial: bool = False, mc_buy: float | None = None, mc_sell: float | None = None) -> bytes:
    p = [v for v in prices if v]
    tone = _tone(pnl_sol)
    return render(
        title=("Took profit on $" if partial and pnl_sol > 0 else "Sold part of $" if partial else "Sold $") + symbol,
        subtitle="Price while the bot held it", tag="PRACTICE" if practice else "",
        big=pct(pnl_pct), big_color=tone, big_sub=sol(pnl_sol, 4, True) + (f"  ·  {usd(pnl_usd, True)}" if pnl_usd is not None else ""),
        series=p, color=tone if tone != DIM else LIME, avatar=symbol,
        ylabel=(lambda v: f"{(v / entry_price - 1) * 100:+.0f}%") if entry_price and len(p) >= 2 else None,
        hline=(entry_price, "bought here") if entry_price and len(p) >= 2 else None,
        stats=[("MC when sold", mc(mc_sell), None) if mc(mc_sell)
               else ("Result", "Profit" if pnl_sol > 0 else "Loss" if pnl_sol < 0 else "Even", tone), ("Put in", sol(cost_sol), None),
               ("Got back", sol(back_sol), None), ("Held for", hold(held_s), None)])


def equity_card(*, title: str, subtitle: str, equity: Sequence[float], total_sol: float, total_usd: float | None,
                change_pct: float | None, stats: Sequence[tuple[str, str, tuple | None]], practice: bool) -> bytes:
    tone = _tone(change_pct or 0)
    return render(
        title=title, subtitle=subtitle, tag="PRACTICE" if practice else "",
        big=usd(total_usd) if total_usd is not None else sol(total_sol), big_sub=f"{sol(total_sol)}  ·  {pct(change_pct, 2)}",
        big_color=TEXT, series=equity, color=LIME if tone == DIM else tone, ylabel=lambda v: f"{v:.2f}", stats=stats,
        empty_note="The chart appears once the bot has been running for a while")
