"""Сертификат о прохождении курса (PNG, A4 альбомный)."""
import io
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

FONTS = Path(__file__).resolve().parent / "assets" / "fonts"
W, H = 2480, 1754  # A4 при 300 dpi

INK = "#26215C"
ACCENT = "#7F77DD"
LIGHT = "#EEEDFE"
MID = "#CECBF6"
MUTED = "#534AB7"

MONTHS = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля",
          "августа", "сентября", "октября", "ноября", "декабря"]


def _font(name: str, size: int):
    return ImageFont.truetype(str(FONTS / name), size)


def _center(d, y, text, fnt, fill):
    w = d.textlength(text, font=fnt)
    d.text(((W - w) / 2, y), text, font=fnt, fill=fill)


def _fit(d, text, name, size, max_w):
    while size > 40 and d.textlength(text, font=_font(name, size)) > max_w:
        size -= 4
    return _font(name, size)


def render(name: str, course_title: str, number: str, issued_at: str,
           skills: list[str], author: str) -> bytes:
    """issued_at — 'YYYY-MM-DD ...'. Возвращает PNG в байтах."""
    img = Image.new("RGB", (W, H), "#FFFFFF")
    d = ImageDraw.Draw(img)

    # Рамка и спокойная геометрия
    d.rectangle((0, 0, W, H), fill=LIGHT)
    d.rounded_rectangle((90, 90, W - 90, H - 90), radius=48, fill="#FFFFFF")
    d.ellipse((W - 640, -260, W + 260, 640), fill=MID)
    d.ellipse((-260, -260, 340, 340), outline=ACCENT, width=14)
    d.rounded_rectangle((90, 90, W - 90, H - 90), radius=48, outline=MID, width=6)

    _center(d, 250, "СЕРТИФИКАТ", _font("Inter-SemiBold.otf", 64), MUTED)
    _center(d, 340, "о прохождении курса", _font("Inter-Medium.otf", 56), INK)
    _center(d, 440, f"«{course_title}»", _font("InterDisplay-Bold.otf", 110), INK)

    _center(d, 680, "Выдан", _font("Inter-Medium.otf", 52), MUTED)
    _center(d, 760, name, _fit(d, name, "InterDisplay-Bold.otf", 150, W - 500), INK)
    d.rounded_rectangle((W / 2 - 260, 960, W / 2 + 260, 968), radius=4, fill=ACCENT)

    _center(d, 1030, "Умеет:", _font("Inter-SemiBold.otf", 46), MUTED)
    y = 1100
    for line in skills[:3]:
        _center(d, y, line, _fit(d, line, "Inter-Regular.otf", 46, W - 600), INK)
        y += 66

    year, month, day = issued_at[:10].split("-")
    date = f"{int(day)} {MONTHS[int(month) - 1]} {year} года"
    small = _font("Inter-Medium.otf", 40)
    d.text((220, H - 300), date, font=small, fill=INK)
    d.text((220, H - 240), f"№ {number}", font=small, fill=MUTED)
    aw = d.textlength(author, font=small)
    d.text((W - 220 - aw, H - 300), author, font=small, fill=INK)
    label = "автор курса"
    lw = d.textlength(label, font=small)
    d.text((W - 220 - lw, H - 240), label, font=small, fill=MUTED)

    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()


if __name__ == "__main__":
    data = render("Иванова Айгерим", "Нейросети с нуля", "BASIC-2026-0001",
                  "2026-12-05 12:00:00",
                  ["писать промпты и проверять ответы ИИ",
                   "разбирать документы, таблицы и источники с нейросетью",
                   "делать картинки, презентации и своего ИИ-помощника"],
                  "Клишин А. Ю.")
    Path("certificate_sample.png").write_bytes(data)
    print("certificate_sample.png")
