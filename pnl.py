import glob
import io
import os
import random
import time

from PIL import Image, ImageDraw, ImageFont

_FONTS_DIR = os.path.join(os.path.dirname(__file__), 'fonts')

def _font_path(name: str) -> str:
    return os.path.join(_FONTS_DIR, name)

def _f_bold_italic(size: int) -> ImageFont.FreeTypeFont:
    for path in [
        _font_path('Matcha Cih.ttf'),
        _font_path('InterDisplay-BoldItalic.otf'),
        _font_path('Inter-BoldItalic.otf'),
        'C:/Windows/Fonts/arialbi.ttf',
        '/usr/share/fonts/truetype/dejavu/DejaVuSans-BoldOblique.ttf',
    ]:
        try:
            return ImageFont.truetype(path, size)
        except (IOError, OSError):
            continue
    return ImageFont.load_default()

def _f_bold(size: int) -> ImageFont.FreeTypeFont:
    for path in [
        _font_path('Matcha Cih.ttf'),
        _font_path('Inter-Bold.otf'),
        'C:/Windows/Fonts/arialbd.ttf',
        '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf',
    ]:
        try:
            return ImageFont.truetype(path, size)
        except (IOError, OSError):
            continue
    return ImageFont.load_default()


def _mc(n) -> str:
    if n is None:
        return 'N/A'
    n = float(n)
    if n >= 1_000_000_000:
        return f'${n / 1_000_000_000:.2f}B'
    if n >= 1_000_000:
        return f'${n / 1_000_000:.2f}M'
    if n >= 1_000:
        return f'${n / 1_000:.1f}K'
    return f'${n:.4g}'


def _age(called_at: int) -> str:
    secs = int(time.time()) - called_at
    if secs < 3600:
        return f'{secs // 60}m ago'
    if secs < 86400:
        return f'{secs // 3600}h {(secs % 3600) // 60}m'
    return f'{secs // 86400}d {(secs % 86400) // 3600}h'


def _random_bg() -> Image.Image | None:
    cards_dir = os.path.join(os.path.dirname(__file__), 'pnl_cards')
    files = (glob.glob(os.path.join(cards_dir, '*.png')) +
             glob.glob(os.path.join(cards_dir, '*.jpg')) +
             glob.glob(os.path.join(cards_dir, '*.jpeg')))
    if not files:
        return None
    return Image.open(random.choice(files)).convert('RGB')


def _draw_text(draw, x, y, text, font, fill, stroke_fill, stroke_width):
    """Right-aligned text with stroke — mirrors the website flex card canvas approach."""
    draw.text(
        (x, y), text, font=font,
        fill=fill, anchor='ra',
        stroke_width=stroke_width, stroke_fill=stroke_fill,
    )


def generate_pnl_image(
    symbol: str,
    call_mcap: float,
    ath_mcap: float | None,
    current_mcap: float | None,
    multiplier: float,
    caller: str,
    called_at: int,
) -> io.BytesIO:

    bg = _random_bg()
    if bg:
        W, H = bg.size
        img  = bg.copy()
    else:
        W, H = 1440, 810
        img  = Image.new('RGB', (W, H), (10, 14, 24))

    draw = ImageDraw.Draw(img)

    GOLD   = (255, 200, 50)
    WHITE  = (255, 255, 255)
    GRAY   = (200, 205, 215)
    STROKE = (40, 22, 50)   # #281632 — same dark purple as website flex cards

    # Right anchor x — same proportion as website (w * 0.93)
    rx = int(W * 0.93)

    lw = max(1, int(H * 0.007))

    # ── Font sizes (proportional to height, matching flex card ratios) ────────
    f_symbol = _f_bold(int(H * 0.130))
    f_sub    = _f_bold(int(H * 0.050))
    f_mult   = _f_bold_italic(int(H * 0.240))
    f_caller = _f_bold(int(H * 0.060))
    f_age    = _f_bold(int(H * 0.040))

    # ── Y positions (alphabetic baseline, as % of height) ─────────────────────
    y_symbol = int(H * 0.250)
    y_sub    = int(H * 0.390)
    y_mult   = int(H * 0.445)
    y_caller = int(H * 0.730)
    y_age    = int(H * 0.820)

    # ── Draw ──────────────────────────────────────────────────────────────────

    # $TOKEN
    _draw_text(draw, rx, y_symbol, f'${symbol.upper()}', f_symbol, WHITE, STROKE, lw)

    # called at
    _draw_text(draw, rx, y_sub, f'called at {_mc(call_mcap)}', f_sub, GRAY, STROKE, int(lw * 0.7))

    # Multiplier (gold, bigger stroke)
    mult_str = f'{multiplier:.0f}X' if multiplier >= 100 else f'{multiplier:.1f}X'
    _draw_text(draw, rx, y_mult, mult_str, f_mult, GOLD, STROKE, int(lw * 2))

    # Caller
    _draw_text(draw, rx, y_caller, caller, f_caller, WHITE, STROKE, lw)

    # Age
    _draw_text(draw, rx, y_age, _age(called_at), f_age, GRAY, STROKE, int(lw * 0.6))

    buf = io.BytesIO()
    img.save(buf, format='PNG')
    buf.seek(0)
    return buf


def generate_group_pnl_image(
    group_name: str,
    window_label: str,
    total_return: float,
    avg_x: float,
    median_x: float,
    total_calls: int,
    hit_rate: float,
) -> io.BytesIO:

    bg = _random_bg()
    if bg:
        W, H = bg.size
        img  = bg.copy()
    else:
        W, H = 1440, 810
        img  = Image.new('RGB', (W, H), (10, 14, 24))

    draw = ImageDraw.Draw(img)

    GOLD   = (255, 200, 50)
    WHITE  = (255, 255, 255)
    GRAY   = (200, 205, 215)
    STROKE = (40, 22, 50)

    rx = int(W * 0.93)
    lw = max(1, int(H * 0.007))

    f_symbol = _f_bold(int(H * 0.130))
    f_sub    = _f_bold(int(H * 0.050))
    f_mult   = _f_bold_italic(int(H * 0.240))
    f_caller = _f_bold(int(H * 0.060))
    f_age    = _f_bold(int(H * 0.040))

    y_symbol = int(H * 0.250)
    y_sub    = int(H * 0.390)
    y_mult   = int(H * 0.445)
    y_caller = int(H * 0.730)
    y_age    = int(H * 0.820)

    # Group name
    _draw_text(draw, rx, y_symbol, group_name.upper(), f_symbol, WHITE, STROKE, lw)

    # Timespan
    _draw_text(draw, rx, y_sub, f'last {window_label.lower()}', f_sub, GRAY, STROKE, int(lw * 0.7))

    # Total combined return (gold, big)
    ret_str = f'{total_return:.0f}X' if total_return >= 100 else f'{total_return:.1f}X'
    _draw_text(draw, rx, y_mult, ret_str, f_mult, GOLD, STROKE, int(lw * 2))

    # Avg + Median
    _draw_text(draw, rx, y_caller, f'avg {avg_x:.1f}x  ·  med {median_x:.1f}x', f_caller, WHITE, STROKE, lw)

    # Calls + hit rate
    _draw_text(draw, rx, y_age, f'{total_calls} calls  ·  {hit_rate:.0f}% hit', f_age, GRAY, STROKE, int(lw * 0.6))

    buf = io.BytesIO()
    img.save(buf, format='PNG')
    buf.seek(0)
    return buf
