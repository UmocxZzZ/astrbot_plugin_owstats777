from __future__ import annotations

import asyncio
from dataclasses import dataclass
from io import BytesIO
from math import ceil

from PIL import Image, ImageOps, ImageChops, ImageDraw

from ..dashen_summary.runtime.render_gate import get_global_render_semaphore
from ..font_resolver import load_font
from ..errors import ModuleError
from ..dashen_summary.runtime.summary_style import C, RADIUS_CARD, RADIUS_CHIP, RADIUS_TILE, horizontal_scrim, mix, themed, with_alpha
from ..dashen_summary.runtime.summary_typography import smooth_mask
from ..map_modes import draw_map_mode_icon
from ..query_tool import get_cached_asset_path
from .engine import QUEUE_LABELS


WIDTH = 1280
MARGIN = 36
GAP = 16
CONTENT_W = WIDTH - 2 * MARGIN
COLUMN_W = (CONTENT_W - GAP) // 2
CARD_PAD = 20
INNER_W = COLUMN_W - 2 * CARD_PAD
BAR_PAD = 16
BAR_GAP = 8
HERO_GAP = 5
BAR_BOTTOM_PAD = 11
HERO_FRAME_GRAY = (130, 132, 137)
HERO_ROSTER_TILE = 30
HERO_ROLE_ORDER = ("Tank", "Damage", "Support", "Unknown")
QUEUES = tuple(QUEUE_LABELS)


@dataclass(frozen=True)
class MapBar:
    row: dict
    rank: int | None
    featured: bool
    hero_slots: tuple[tuple[int, dict], ...]
    hero_size: int
    heroes_per_line: int
    hero_top: int
    height: int


def _pct(value):
    return f"{value:.1f}%" if value is not None else "—"


def _rate_color(value):
    if value is None:
        return C.FAINT
    if value > 50:
        return C.WIN
    return C.LOSS if value < 50 else C.DRAW


def _hero_border_color(value):
    return C.ACCENT if value is not None and value >= 50 else HERO_FRAME_GRAY


def _metric(draw, font, x, y, label, value, color, *, size=26):
    draw.text((x, y), label, font=font(14), fill=C.MUTED, anchor="lm")
    draw.text((x, y + 30), value, font=font(size, bold=True), fill=color, anchor="lm")


def _layout_ranking(maps, key: str) -> list[MapBar]:
    ordered = sorted(maps, key=lambda row: (row[key] is None, -(row[key] or 0), -row["match_count"], row["name"], row["mode"]))
    bars = []
    for index, row in enumerate(ordered, 1):
        rank = index if row[key] is not None else None
        featured = rank is not None and rank <= 3
        groups = {role: [] for role in HERO_ROLE_ORDER}
        for hero in row["heroes"]:
            groups.get(hero.get("role"), groups["Unknown"]).append(hero)
        size = 36 if featured else HERO_ROSTER_TILE
        hero_top = 57 if featured else 48
        per_line = (INNER_W - 2 * BAR_PAD + HERO_GAP) // (size + HERO_GAP)
        hero_slots = []
        next_slot = 0
        for heroes in groups.values():
            if not heroes:
                continue
            if next_slot % per_line:
                next_slot += 1
            hero_slots.extend(enumerate(heroes, start=next_slot))
            next_slot += len(heroes)
        lines = max(1, ceil(next_slot / per_line))
        height = hero_top + lines * (size + HERO_GAP) - HERO_GAP + BAR_BOTTOM_PAD
        bars.append(MapBar(row, rank, featured, tuple(hero_slots), size, per_line, hero_top, height))
    return bars


def _draw_artwork(canvas, draw, box, artwork, radius, scrim, fill):
    draw.rounded_rectangle(box, radius=radius, fill=fill)
    if artwork is not None:
        left, top, right, bottom = box
        size = right - left + 1, bottom - top + 1
        cover = ImageOps.fit(artwork, size, Image.Resampling.LANCZOS, centering=(.5, .44))
        cover = Image.alpha_composite(cover, horizontal_scrim(size, scrim))
        # Keep the photo payload compact while preserving the colors of the text and hero frames.
        cover = cover.convert("RGB").quantize(colors=128, dither=Image.Dither.NONE).convert("RGB")
        canvas.paste(cover, (left, top), smooth_mask(*size, radius))


def _draw_map_bar(canvas, draw, font, bar, artwork, portraits, key, scale, x, y):
    row = bar.row
    left, right = x + BAR_PAD, x + INNER_W - BAR_PAD - 1
    value = row[key]
    color = C.INFO if key == "pick_rate" else _rate_color(value)
    box = (x, y, x + INNER_W - 1, y + bar.height - 1)
    scrim = (240, 222, 191, 128 if bar.featured else 145, 234)
    _draw_artwork(canvas, draw, box, artwork, RADIUS_TILE, scrim, C.SURFACE_RAISED)
    if artwork is None:
        draw_map_mode_icon(canvas, row["mode"], right - 123, y + (bar.height - 86) // 2,
                           size=86, color=mix(C.MUTED, C.SURFACE_RAISED, .17))
    outline = mix(color, C.SURFACE_RAISED, .64 if bar.featured else .34)
    draw.rounded_rectangle(box, radius=RADIUS_TILE, outline=outline, width=2 if bar.featured else 1)

    title_y = y + (23 if bar.featured else 20)
    rank_size = 27 if bar.featured else 23
    rank_color = C.ACCENT if bar.featured else C.MUTED
    draw.rounded_rectangle((left, title_y - rank_size // 2, left + rank_size + 3, title_y + rank_size // 2),
                           radius=7, fill=C.SURFACE_RAISED, outline=with_alpha(rank_color, 110))
    draw.text((left + (rank_size + 3) / 2, title_y), str(bar.rank) if bar.rank is not None else "—",
              font=font(17 if bar.featured else 14, bold=True), fill=rank_color, anchor="mm")
    name_x = left + rank_size + 12
    rate = _pct(value)
    rate_font = font(30 if bar.featured else 25, bold=True)
    rate_width = draw.textlength(rate, font=rate_font)
    meta_font = font(12)
    meta = (
        row["mode"], f'{row["match_count"]}场',
        *(f'{QUEUE_LABELS[queue]}{_pct(row["queues"][queue]["win_rate"]).replace(".0%", "%")}' for queue in QUEUES),
    )
    meta_gap = 8
    meta_widths = [draw.textlength(text, font=meta_font) for text in meta]
    meta_width = sum(meta_widths) + meta_gap * (len(meta) - 1)
    name_width = right - name_x - rate_width - meta_width - 2 * (meta_gap + 2)
    name_font = fit_font(draw, row["name"], font, name_width, 23 if bar.featured else 20, 15)
    name = _truncate_to_width(draw, row["name"], name_font, name_width, suffix="…")
    draw.text((name_x, title_y), name, font=name_font, fill=C.INK, anchor="lm")
    meta_x = name_x + draw.textlength(name, font=name_font) + meta_gap + 2
    for text, width in zip(meta, meta_widths):
        draw.text((meta_x, title_y), text, font=meta_font, fill=C.TEXT, anchor="lm")
        meta_x += width + meta_gap
    draw.text((right, title_y), rate, font=rate_font, fill=color, anchor="rm")

    track_h = 6 if bar.featured else 4
    track_y = y + bar.hero_top - track_h - 6
    draw.rounded_rectangle((left, track_y, right, track_y + track_h - 1),
                           radius=track_h / 2, fill=with_alpha(C.INK, 48))
    length = min(right - left + 1, round((right - left + 1) * (value or 0) / scale))
    if length:
        draw.rounded_rectangle((left, track_y, left + length - 1, track_y + track_h - 1),
                               radius=track_h / 2, fill=color)

    hero_y = y + bar.hero_top
    if not bar.hero_slots:
        draw.text((left, hero_y + bar.hero_size // 2), "暂无英雄记录", font=font(13), fill=C.MUTED, anchor="lm")
        return
    pitch = bar.hero_size + HERO_GAP
    for slot, hero in bar.hero_slots:
        line, column = divmod(slot, bar.heroes_per_line)
        hx = left + column * pitch
        hy = hero_y + line * pitch
        rate = hero["win_rate"]
        draw_season_hero_tile(canvas, draw, hx, hy, bar.hero_size, hero["name"],
                              portraits.get(hero["hero_guid"]), font, C, border=_hero_border_color(rate))
        if rate == 100:
            _draw_rainbow_border(draw, (hx, hy, hx + bar.hero_size - 1, hy + bar.hero_size - 1),
                                         radius=RADIUS_CHIP, width=3)


def _draw_ranking(canvas, draw, font, bars, artwork, portraits, key, x, y, end):
    pick_rate = key == "pick_rate"
    title = "地图选取率" if pick_rate else "地图胜率"
    hint = "最高选取率为满条" if pick_rate else "100% 为满条"
    scale = (bars[0].row[key] or 100) if pick_rate else 100
    _card(draw, (x, y, x + COLUMN_W - 1, end - 1), title)
    draw.text((x + COLUMN_W - CARD_PAD, y + 33), hint, font=font(13), fill=C.MUTED, anchor="rm")
    top = y + 58
    for bar in bars:
        _draw_map_bar(canvas, draw, font, bar, artwork.get(bar.row["icon_url"]), portraits,
                      key, scale, x + CARD_PAD, top)
        top += bar.height + BAR_GAP


def _draw_map_modes(canvas, draw, font, modes, y, end):
    _card(draw, (MARGIN, y, WIDTH - MARGIN - 1, end - 1), "地图模式")
    for column in range(2):
        x = MARGIN + CARD_PAD + column * (COLUMN_W + GAP)
        draw.text((x + INNER_W - 93, y + 32), "选取率", font=font(13), fill=C.MUTED, anchor="rm")
        draw.text((x + INNER_W, y + 32), "胜率", font=font(13), fill=C.MUTED, anchor="rm")
    for index, row in enumerate(modes):
        x = MARGIN + CARD_PAD + index % 2 * (COLUMN_W + GAP)
        top = y + 58 + index // 2 * 32
        draw.line((x, top, x + INNER_W, top), fill=C.HAIRLINE)
        draw_map_mode_icon(canvas, row["name"], x, top + 7, size=18, color=C.MUTED)
        draw.text((x + 27, top + 16), row["name"], font=font(15, bold=True), fill=C.INK, anchor="lm")
        draw.text((x + INNER_W - 189, top + 16), f'{row["match_count"]} 场', font=font(14), fill=C.MUTED, anchor="rm")
        draw.text((x + INNER_W - 93, top + 16), _pct(row["pick_rate"]), font=font(16, bold=True), fill=C.INFO, anchor="rm")
        draw.text((x + INNER_W, top + 16), _pct(row["win_rate"]), font=font(16, bold=True),
                  fill=_rate_color(row["win_rate"]), anchor="rm")


def draw_season_hero_tile(canvas, draw, x, y, size, name, image, font, colors, *, active=True, border=None):
    box = (x, y, x + size - 1, y + size - 1)
    if border is None:
        border = colors.ROSTER_PLAYED if active else (138, 138, 138)
    draw.rounded_rectangle(box, radius=RADIUS_CHIP, fill=colors.SURFACE_RAISED)
    if image is None:
        draw.text((x + size / 2, y + size / 2), name[:1],
                  font=font(13, bold=True), fill=colors.MUTED, anchor="mm")
    else:
        portrait = ImageOps.fit(image.convert("RGBA"), (size, size), Image.Resampling.LANCZOS)
        alpha = portrait.getchannel("A")
        if not active:
            gray = ImageOps.grayscale(portrait)
            portrait = Image.merge("RGBA", (gray, gray, gray, alpha))
        canvas.paste(portrait, (x, y), ImageChops.multiply(alpha, smooth_mask(size, size, RADIUS_CHIP)))
    draw.rounded_rectangle(box, radius=RADIUS_CHIP, outline=border, width=2 if active else 1)


def fit_font(draw, text, font, width, largest, smallest):
    for size in range(largest, smallest - 1, -1):
        candidate = font(size, bold=True)
        if draw.textlength(text, font=candidate) <= width:
            return candidate
    return font(smallest, bold=True)


def _load_font(size, bold=False):
    return load_font(size, name="simhei.ttf", prefer_cjk=True, bold=bold)


def _truncate_to_width(draw, text, font, width, suffix):
    if draw.textlength(text, font=font) <= width:
        return text
    while text and draw.textlength(text + suffix, font=font) > width:
        text = text[:-1]
    return text + suffix


def _card(draw, box, title):
    draw.rounded_rectangle(box, radius=RADIUS_CARD, fill=C.SURFACE, outline=C.STROKE)
    draw.text((box[0] + 20, box[1] + 28), title, font=_load_font(23, True), fill=C.INK, anchor="lm")


def _draw_rainbow_border(draw, box, radius, width):
    x1, y1, x2, y2 = box
    for a, b in zip(((x1, y1), (x2, y1), (x2, y2), (x1, y2)), ((x2, y1), (x2, y2), (x1, y2), (x1, y1))):
        for index, color in enumerate(C.RAINBOW):
            def point(t):
                return tuple(round(v + (w - v) * t / len(C.RAINBOW)) for v, w in zip(a, b))
            draw.line((point(index), point(index + 1)), fill=color, width=width)


def _draw_winrate_ring(draw, cx, cy, radius, ratio, color, label, caption):
    box = (cx - radius, cy - radius, cx + radius, cy + radius)
    draw.ellipse(box, outline=C.MUTED, width=4)
    if ratio:
        draw.arc(box, -90, -90 + 360 * ratio, fill=color, width=5)
    draw.text((cx, cy - 11), label, font=_load_font(19, True), fill=C.INK, anchor="mm")
    draw.text((cx, cy + 12), caption, font=_load_font(14), fill=C.TEXT, anchor="mm")


def _asset(url, category, size):
    path = get_cached_asset_path(url, category) if url else None
    if path:
        try:
            with Image.open(path) as source:
                source.thumbnail(size, Image.Resampling.LANCZOS)
                return source.convert("RGBA")
        except OSError:
            pass
    return None


@themed
async def render_map_treemap(report) -> bytes:
    async with get_global_render_semaphore():
        return await asyncio.to_thread(_render_cached, report)


def _render_cached(report):
    maps = report["maps"]
    heroes = {hero["hero_guid"]: hero for row in maps for hero in row["heroes"]}
    urls = {row["icon_url"] for row in maps if row["icon_url"]}
    portraits = {guid: _asset(hero["icon_url"], "heroes", (64, 64)) for guid, hero in heroes.items()}
    artwork = {url: _asset(url, "maps", (CONTENT_W, 350)) for url in urls}
    return _render_report(report, portraits, artwork)


def _render_report(report, portraits, artwork):
    maps = report["maps"]
    font = _load_font
    header_y = MARGIN
    header_h = 145
    mode_y = header_y + header_h + GAP
    mode_end = mode_y + 70 + ceil(len(report["map_modes"]) / 2) * 32
    ranking_y = mode_end + 49
    rankings = []
    for column, key in enumerate(("pick_rate", "win_rate")):
        bars = _layout_ranking(maps, key)
        end = ranking_y + 58 + sum(bar.height + BAR_GAP for bar in bars) - BAR_GAP + CARD_PAD
        rankings.append((key, MARGIN + column * (COLUMN_W + GAP), bars, end))
    footer_y = max(end for _, _, _, end in rankings) + GAP

    height = footer_y + 62 if maps else mode_y + 133
    if height * WIDTH > 32_000_000:
        raise ModuleError(error="map_report_too_large", message="地图统计超过图片大小限制。", status_code=422)
    canvas = Image.new("RGB", (WIDTH, height), C.SCRIM)
    draw = ImageDraw.Draw(canvas, "RGBA")
    banner = (MARGIN, header_y, WIDTH - MARGIN - 1, header_y + header_h - 1)
    banner_art = artwork.get(maps[0]["icon_url"]) if maps else None
    _draw_artwork(canvas, draw, banner, banner_art, RADIUS_CARD, C.BANNER_SCRIM, C.SURFACE)
    draw.rounded_rectangle(banner, radius=RADIUS_CARD, outline=C.STROKE)

    name_font = _load_font(40, True)
    name = _truncate_to_width(draw, report["player"]["full_id"].upper(), name_font, 480, suffix="…")
    draw.text((MARGIN + 25, header_y + 56), name, font=name_font, fill=C.INK, anchor="lm")
    draw.text((MARGIN + 25, header_y + 101), f"第{report['season']}赛季 · 地图统计", font=font(18, bold=True), fill=C.TEXT, anchor="lm")

    _metric(draw, font, MARGIN + 541, header_y + 54, "对局", str(report["match_count"]), C.INK, size=31)
    ring_rows = [("总胜率", report), *((f"{QUEUE_LABELS[key]}胜率", report["queues"][key]) for key in QUEUES)]
    for index, (label, stats) in enumerate(ring_rows):
        cx = MARGIN + 730 + index * 165
        value = stats["win_rate"]
        _draw_winrate_ring(draw, cx, header_y + 67, 48, (value or 0) / 100,
                                   _rate_color(value), _pct(value), caption=label)
        if index:
            draw.text((cx, header_y + 127), f'{stats["match_count"]} 场', font=font(12), fill=C.MUTED, anchor="mm")

    if maps:
        _draw_map_modes(canvas, draw, font, report["map_modes"], mode_y, mode_end)
        legend_y = mode_end + 26
        draw.text((MARGIN, legend_y), "英雄框颜色对应英雄在本图的胜率", font=font(14), fill=C.MUTED, anchor="lm")
        legend_x = MARGIN + 272
        for value, label in ((100, "100%"), (50, "50% 至未满 100%"), (None, "低于 50% 或无赛果")):
            box = (legend_x, legend_y - 6, legend_x + 12, legend_y + 6)
            if value == 100:
                _draw_rainbow_border(draw, box, radius=3, width=2)
            else:
                draw.rounded_rectangle(box, radius=3, outline=_hero_border_color(value), width=2)
            legend_font = font(13)
            draw.text((legend_x + 18, legend_y), label, font=legend_font, fill=C.MUTED, anchor="lm")
            legend_x += round(draw.textlength(label, font=legend_font)) + 40
        for key, x, bars, end in rankings:
            _draw_ranking(canvas, draw, font, bars, artwork, portraits, key, x, ranking_y, end)
        draw.text((MARGIN, footer_y), "选取率按对局占比计算。胜率按有结果的对局计算，包含平局。",
                  font=font(13), fill=C.MUTED, anchor="la")
        draw.text((MARGIN, footer_y + 22), "英雄使用记录和胜率按对局列表中记录的英雄统计。",
                  font=font(13), fill=C.MUTED, anchor="la")
    else:
        draw.rounded_rectangle((MARGIN, mode_y, WIDTH - MARGIN, mode_y + 96), radius=RADIUS_CARD,
                               fill=C.SURFACE, outline=C.STROKE)
        draw.text((WIDTH // 2, mode_y + 48), "本赛季暂无对局记录", font=font(21), fill=C.MUTED, anchor="mm")

    buffer = BytesIO()
    canvas.save(buffer, format="PNG")
    return buffer.getvalue()
