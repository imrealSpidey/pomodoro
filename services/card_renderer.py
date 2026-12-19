from __future__ import annotations

import asyncio
import io
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from config import FONTS_DIR
from services.duration_parser import format_seconds


def _find_font(bold: bool = False) -> Path | None:
    candidates: list[Path] = []
    if FONTS_DIR.exists():
        for p in sorted(FONTS_DIR.glob("*.ttf")):
            if bold and "bold" in p.stem.lower():
                candidates.insert(0, p)
            elif not bold and "bold" not in p.stem.lower():
                candidates.insert(0, p)
            else:
                candidates.append(p)
    if bold:
        candidates.extend([
            Path(r"C:\Windows\Fonts\segoeuib.ttf"),
            Path(r"C:\Windows\Fonts\arialbd.ttf"),
            Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
            Path("/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"),
        ])
    else:
        candidates.extend([
            Path(r"C:\Windows\Fonts\segoeui.ttf"),
            Path(r"C:\Windows\Fonts\arial.ttf"),
            Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
            Path("/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf"),
        ])
    for c in candidates:
        if c.exists():
            return c
    return None


def _load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    path = _find_font(bold=bold)
    if path is not None:
        try:
            return ImageFont.truetype(str(path), size=size)
        except OSError:
            pass
    return ImageFont.load_default(size=size)


def _format_mm_ss(total_secs: int) -> str:
    total_secs = max(0, int(total_secs))
    hours, rem = divmod(total_secs, 3600)
    mins, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def _render_card_sync(
    room_name: str,
    state: str,
    paused_from_state: str | None,
    pattern_str: str,
    remaining_secs: int,
    total_stage_secs: int,
    cycle_count: int,
    participants: list[dict[str, Any]],
) -> bytes:
    width = 860
    row_height = 46
    visible_participants = participants[:8]
    extra_count = max(0, len(participants) - 8)
    list_rows = max(1, len(visible_participants)) + (1 if extra_count > 0 else 0)
    height = 250 + list_rows * row_height + 24

    # Theme palette per state
    if state == "focus" or (state == "paused" and paused_from_state == "focus"):
        accent = (239, 83, 80)       # Coral red
        badge_bg = (92, 34, 38)
        badge_fg = (255, 179, 176)
        stage_label = "FOCUS" if state == "focus" else "PAUSED (FOCUS)"
    elif state == "break" or (state == "paused" and paused_from_state == "break"):
        accent = (76, 175, 128)      # Calm emerald
        badge_bg = (28, 72, 52)
        badge_fg = (165, 236, 198)
        stage_label = "BREAK" if state == "break" else "PAUSED (BREAK)"
    else:
        accent = (100, 149, 237)     # Soft slate blue
        badge_bg = (39, 51, 78)
        badge_fg = (182, 206, 255)
        stage_label = "READY TO STUDY"

    bg = (22, 25, 34)
    panel = (32, 36, 49)
    row_bg = (40, 45, 61)
    text_main = (242, 244, 248)
    text_muted = (158, 166, 184)

    img = Image.new("RGB", (width, height), bg)
    draw = ImageDraw.Draw(img)

    font_title = _load_font(28, bold=True)
    font_badge = _load_font(18, bold=True)
    font_clock = _load_font(56, bold=True)
    font_sub = _load_font(19, bold=False)
    font_row = _load_font(20, bold=True)
    font_tag = _load_font(18, bold=False)

    # Main outer card panel
    draw.rounded_rectangle((20, 20, width - 20, height - 20), radius=20, fill=panel)

    # Top row: Room name + Stage badge
    clean_room = room_name[:34] + ("..." if len(room_name) > 34 else "")
    draw.text((44, 40), clean_room, font=font_title, fill=text_main)

    badge_bbox = draw.textbbox((0, 0), stage_label, font=font_badge)
    bw = (badge_bbox[2] - badge_bbox[0]) + 28
    bh = 36
    bx = width - 44 - bw
    by = 40
    draw.rounded_rectangle((bx, by, bx + bw, by + bh), radius=12, fill=badge_bg)
    draw.text((bx + 14, by + 7), stage_label, font=font_badge, fill=badge_fg)

    # Big remaining time + pattern/cycle metadata
    clock_str = _format_mm_ss(remaining_secs)
    draw.text((44, 90), clock_str, font=font_clock, fill=text_main)

    meta_text = f"Pattern {pattern_str} min  •  Completed Cycles: {cycle_count}"
    draw.text((46, 162), meta_text, font=font_sub, fill=text_muted)

    # Progress bar
    bar_x1, bar_y1, bar_x2, bar_y2 = 44, 200, width - 44, 218
    draw.rounded_rectangle((bar_x1, bar_y1, bar_x2, bar_y2), radius=9, fill=(52, 58, 77))
    if total_stage_secs > 0 and state in ("focus", "break", "paused"):
        elapsed_ratio = max(0.0, min(1.0, 1.0 - (remaining_secs / total_stage_secs)))
        fill_w = max(18, int((bar_x2 - bar_x1) * elapsed_ratio))
        draw.rounded_rectangle((bar_x1, bar_y1, bar_x1 + fill_w, bar_y2), radius=9, fill=accent)

    # Participants section header
    y_cursor = 238
    if not visible_participants:
        draw.rounded_rectangle((44, y_cursor, width - 44, y_cursor + 38), radius=10, fill=row_bg)
        draw.text(
            (60, y_cursor + 8),
            "Join the voice channel to start studying together.",
            font=font_tag,
            fill=text_muted,
        )
    else:
        for p in visible_participants:
            draw.rounded_rectangle((44, y_cursor, width - 44, y_cursor + 38), radius=10, fill=row_bg)
            name = str(p.get("name", "Student"))[:22]
            subject = (p.get("subject") or "").strip()
            focus_secs = int(p.get("focus_secs", 0))
            time_str = format_seconds(focus_secs) if focus_secs > 0 else "Just joined"

            draw.ellipse((58, y_cursor + 13, 68, y_cursor + 23), fill=accent)
            draw.text((80, y_cursor + 7), name, font=font_row, fill=text_main)

            right_parts = []
            if subject:
                right_parts.append(subject[:22])
            right_parts.append(time_str)
            right_text = "  •  ".join(right_parts)
            rbox = draw.textbbox((0, 0), right_text, font=font_tag)
            rw = rbox[2] - rbox[0]
            draw.text((width - 60 - rw, y_cursor + 9), right_text, font=font_tag, fill=text_muted)
            y_cursor += row_height

        if extra_count > 0:
            draw.text(
                (54, y_cursor + 6),
                f"+ {extra_count} more student(s) in this study room",
                font=font_tag,
                fill=text_muted,
            )

    out = io.BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


async def render_timer_card(
    room_name: str,
    state: str,
    paused_from_state: str | None,
    pattern_str: str,
    remaining_secs: int,
    total_stage_secs: int,
    cycle_count: int,
    participants: list[dict[str, Any]],
) -> bytes:
    return await asyncio.to_thread(
        _render_card_sync,
        room_name,
        state,
        paused_from_state,
        pattern_str,
        remaining_secs,
        total_stage_secs,
        cycle_count,
        participants,
    )
