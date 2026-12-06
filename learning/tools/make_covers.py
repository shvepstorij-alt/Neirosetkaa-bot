"""Генерирует обложки уроков и курса в едином стиле.

Запуск: python tools/make_covers.py
Берёт названия и модули из content/<курс>/*.md и кладёт PNG в assets/covers/<курс>/.
Нужен Pillow и шрифт Inter (путь в FONT_DIR).
"""
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT.parent))
from learning.lessons import load_course  # noqa: E402

FONT_DIR = ROOT / "assets" / "fonts"
W, H = 1280, 720
PAD = 80

# Палитры курсов: фон, основной текст, акцент, светлый акцент, второстепенный текст
PALETTES = {
    "basic": {"bg": "#EEEDFE", "text": "#26215C", "accent": "#7F77DD",
              "light": "#CECBF6", "muted": "#534AB7"},
    "visual": {"bg": "#FAECE7", "text": "#4A1B0C", "accent": "#D85A30",
               "light": "#F5C4B3", "muted": "#993C1D"},
    "earn": {"bg": "#FAEEDA", "text": "#412402", "accent": "#BA7517",
             "light": "#FAC775", "muted": "#854F0B"},
    "sites": {"bg": "#E1F5EE", "text": "#04342C", "accent": "#1D9E75",
              "light": "#9FE1CB", "muted": "#0F6E56"},
    "auto": {"bg": "#E6F1FB", "text": "#042C53", "accent": "#378ADD",
             "light": "#B5D4F4", "muted": "#185FA5"},
}

COURSE_NAMES = {
    "basic": "Нейросети с нуля",
    "visual": "ИИ-визуал и видео",
    "earn": "Первые деньги на нейросетях",
    "sites": "Сайты через нейросети",
    "auto": "Связки и автоматизация",
}


def font(name: str, size: int):
    return ImageFont.truetype(str(FONT_DIR / name), size)


def glue(text: str) -> list[str]:
    """Слова для переноса: короткие предлоги и числа не остаются в конце строки."""
    words, out = text.split(" "), []
    i = 0
    while i < len(words):
        w = words[i]
        while i + 1 < len(words) and ((words[i].islower() and len(words[i]) <= 2) or words[i].isdigit()):
            i += 1
            w += " " + words[i]
        out.append(w)
        i += 1
    return out


def wrap(draw, text, fnt, max_width):
    words, lines, line = glue(text), [], ""
    for w in words:
        test = f"{line} {w}".strip()
        if draw.textlength(test, font=fnt) <= max_width:
            line = test
        else:
            lines.append(line)
            line = w
    if line:
        lines.append(line)
    return lines


def plural(n: int, one: str, few: str, many: str) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return one
    if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14):
        return few
    return many


def minutes_word(n: int) -> str:
    return plural(n, "минута", "минуты", "минут")


def decor(draw, p, number: str):
    # Крупный номер урока справа и два круга — спокойная геометрия без градиентов
    draw.ellipse((W - 420, -140, W + 140, 420), fill=p["light"])
    draw.ellipse((W - 250, H - 230, W - 40, H - 20), outline=p["accent"], width=6)
    size = 220
    num_font = font("InterDisplay-Bold.otf", size)
    while draw.textlength(number, font=num_font) > 330 and size > 120:
        size -= 10
        num_font = font("InterDisplay-Bold.otf", size)
    tw = draw.textlength(number, font=num_font)
    draw.text((W - tw - 70, 40 + (220 - size) // 2), number, font=num_font, fill=p["bg"])


def lesson_cover(course_id: str, lesson: dict, index: int, total: int, out: Path):
    p = PALETTES[course_id]
    img = Image.new("RGB", (W, H), p["bg"])
    d = ImageDraw.Draw(img)
    decor(d, p, lesson["id"])

    d.text((PAD, PAD), COURSE_NAMES[course_id], font=font("Inter-SemiBold.otf", 30), fill=p["muted"])
    d.text((PAD, PAD + 46), lesson["module"], font=font("Inter-Medium.otf", 28), fill=p["muted"])

    title_font = font("InterDisplay-Bold.otf", 78)
    lines = wrap(d, lesson["title"], title_font, W - PAD * 2 - 360)
    y = 250
    for line in lines[:3]:
        d.text((PAD, y), line, font=title_font, fill=p["text"])
        y += 92

    # Прогресс по курсу: сегмент на каждый урок
    seg_w, gap, bar_y = 34, 8, H - PAD - 10
    for i in range(total):
        x = PAD + i * (seg_w + gap)
        color = p["accent"] if i <= index else p["light"]
        d.rounded_rectangle((x, bar_y, x + seg_w, bar_y + 10), radius=5, fill=color)

    meta = f"Урок {index + 1} из {total}  ·  {lesson['minutes']} {minutes_word(lesson['minutes'])}"
    d.text((PAD, bar_y - 52), meta, font=font("Inter-Medium.otf", 30), fill=p["text"])

    if lesson.get("free"):
        badge_font = font("Inter-SemiBold.otf", 26)
        label = "Бесплатно"
        bw = d.textlength(label, font=badge_font) + 40
        bx, by = PAD + d.textlength(meta, font=font("Inter-Medium.otf", 30)) + 24, bar_y - 56
        d.rounded_rectangle((bx, by, bx + bw, by + 46), radius=23, fill=p["accent"])
        d.text((bx + 20, by + 7), label, font=badge_font, fill="#FFFFFF")

    img.save(out, optimize=True)


def course_cover(course_id: str, total: int, out: Path):
    p = PALETTES[course_id]
    img = Image.new("RGB", (W, H), p["bg"])
    d = ImageDraw.Draw(img)
    decor(d, p, "ИИ")
    d.text((PAD, PAD), "Курс в Telegram-боте", font=font("Inter-SemiBold.otf", 30), fill=p["muted"])
    title_font = font("InterDisplay-Bold.otf", 96)
    y = 230
    for line in wrap(d, COURSE_NAMES[course_id], title_font, W - PAD * 2 - 300):
        d.text((PAD, y), line, font=title_font, fill=p["text"])
        y += 110
    sub_font = font("Inter-Medium.otf", 30)
    d.text((PAD, H - PAD - 86), f"{total} {plural(total, 'урок', 'урока', 'уроков')}  ·  практика на ваших задачах",
           font=sub_font, fill=p["text"])
    d.text((PAD, H - PAD - 40), "Итоговый проект и сертификат", font=sub_font, fill=p["muted"])
    img.save(out, optimize=True)


def main():
    for course_dir in sorted((ROOT / "content").iterdir()):
        if not course_dir.is_dir():
            continue
        cid = course_dir.name
        lessons = load_course(cid)
        if not lessons:
            continue
        out_dir = ROOT / "assets" / "covers" / cid
        out_dir.mkdir(parents=True, exist_ok=True)
        course_cover(cid, len(lessons), out_dir / "course.png")
        for i, lesson in enumerate(lessons):
            lesson_cover(cid, lesson, i, len(lessons), out_dir / f"{lesson['id']}.png")
        print(f"{cid}: {len(lessons)} обложек")


if __name__ == "__main__":
    main()
