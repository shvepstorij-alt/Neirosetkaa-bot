# -*- coding: utf-8 -*-
"""Оформление урока для Telegram: значки разделов, цитаты, жирные «зацепки».

Уроки пишутся простым текстом (learning/content/FORMAT.md), а здесь из них
делается живое сообщение, а не серая простыня:
  • у каждого раздела свой значок и заголовок;
  • «До:» / «После:» в примерах — ❌ и ✅ с цитатой;
  • в списках жирное начало пункта («ChatGPT — …», «Роль без контекста. …»);
  • «Подпись: текст» в начале абзаца — подпись жирным;
  • лайфхак, задание практики, «в копилку», «дальше» — цитатой;
  • итоги и цели — с галочками.
Все значки проходят через PremiumEmojiMiddleware и становятся премиум-эмодзи,
если для них задан id (/admin → 🎨 Премиум-эмодзи).
"""
import html
import re

ICONS = {
    "Цель урока": "🎯",
    "Как это работает": "💡",
    "Шаг за шагом": "🪜",
    "Пример": "📌",
    "Шаблон": "📋",
    "Типичные ошибки": "⚠️",
    "Лайфхак": "⚡",
    "Мини-тест": "📝",
    "Практика": "✍️",
    "Самопроверка": "☑️",
    "Теперь вы умеете": "🏆",
    "В копилку": "🗂",
    "Дальше": "➡️",
}

# Значок пункта списка в разделе
BULLETS = {
    "Цель урока": "✅",
    "Теперь вы умеете": "✅",
    "Типичные ошибки": "❌",
    "Самопроверка": "☑️",
}
QUOTED = {"Лайфхак", "Практика", "В копилку", "Дальше"}

_BAD = re.compile(r"^(До|Плохо|Было)\s*:\s*(.*)$")
_GOOD = re.compile(r"^(После|Хорошо|Стало)\s*:\s*(.*)$")
_LABEL = re.compile(r"^([А-ЯЁA-Z][^:.!?«»]{1,38}):\s+(.+)$")


def inline(text: str) -> str:
    text = html.escape(text, quote=False)
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)
    text = re.sub(r"`([^`]+?)`", r"<code>\1</code>", text)
    return text


_WORD_LABEL = re.compile(r"(^|[.!?]\s+)([А-ЯЁ][а-яё]{2,14}):(?=\s)")


def _words(text: str) -> str:
    """«…. Роль: кем быть. Контекст: …» — однословные подписи внутри абзаца жирным."""
    return _WORD_LABEL.sub(lambda m: f"{m.group(1)}<b>{m.group(2)}:</b>", text)


def _lead(item: str, numbered: bool) -> str:
    """Жирное начало пункта: до « — », «: » или первой точки, если оно короткое."""
    for sep in (" — ", ": ", ". "):
        i = item.find(sep)
        if 0 < i <= 44:
            head, tail = item[:i], item[i:]
            if sep == ". ":
                head, tail = item[:i + 1], item[i + 1:]
            return f"<b>{inline(head)}</b>{inline(tail)}"
    return inline(item)


def body(name: str, md: str) -> str:
    """Тело раздела в HTML Telegram."""
    out, code, quote = [], [], []
    in_code = collecting = False

    def flush_quote():
        nonlocal collecting
        if quote:
            out.append("<blockquote>" + "\n".join(quote) + "</blockquote>")
        quote.clear()
        collecting = False

    for raw in md.splitlines():
        line = raw.rstrip()
        if line.startswith("```"):
            if in_code:
                out.append("<pre>" + html.escape("\n".join(code), quote=False) + "</pre>")
                code, in_code = [], False
            else:
                flush_quote()
                in_code = True
            continue
        if in_code:
            code.append(line)
            continue
        if not line.strip():
            flush_quote()
            out.append("")
            continue
        if collecting:                  # «После:» с текстом на следующих строках
            m_q = _LABEL.match(line)
            quote.append(f"<b>{inline(m_q.group(1))}:</b> {inline(m_q.group(2))}" if m_q else inline(line))
            continue

        m_pair = _BAD.match(line) or _GOOD.match(line)
        # длинные пункты списка разделяем пустой строкой — читается легче
        if re.match(r"^\s*([-*]|\d+\.) ", line) and len(line) > 90 and out and out[-1] \
                and re.match(r"^(<b>\d|[✅❌☑▫])", out[-1]):
            out.append("")
        m_bul = re.match(r"^\s*[-*] (.+)$", line)
        m_num = re.match(r"^\s*(\d+)\. (.+)$", line)
        if m_pair:
            mark = "❌" if _BAD.match(line) else "✅"
            out.append(f"{mark} <b>{m_pair.group(1)}</b>")
            collecting = True
            if m_pair.group(2):
                quote.append(inline(m_pair.group(2)))
        elif m_bul:
            text = m_bul.group(1)
            mark = BULLETS.get(name, "▫️")
            out.append(f"{mark} " + (_lead(text, False) if name == "Типичные ошибки" else inline(text)))
        elif m_num:
            lead = _lead(m_num.group(2), True)
            if lead.startswith("<b>"):
                out.append(f"<b>{m_num.group(1)}. " + lead[3:])
            else:
                out.append(f"<b>{m_num.group(1)}.</b> " + lead)
        else:
            m_lab = _LABEL.match(line)
            if m_lab:
                out.append(f"<b>{inline(m_lab.group(1))}:</b> {_words(inline(m_lab.group(2)))}")
            elif name == "Как это работает" and not any(x.strip() for x in out):
                # первый абзац: первое предложение — жирная «зацепка»
                m_s = re.match(r"^(.{20,160}?[.!?])(\s+.+)?$", line)
                if m_s:
                    out.append(f"<b>{inline(m_s.group(1))}</b>{_words(inline(m_s.group(2) or ''))}")
                else:
                    out.append(_words(inline(line)))
            else:
                out.append(_words(inline(line)))
    flush_quote()
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()
    if name in QUOTED and "<pre>" not in text and "<blockquote>" not in text:
        text = f"<blockquote>{text}</blockquote>"
    return text


def header(name: str, step: str = "") -> str:
    icon = ICONS.get(name, "▫️")
    return f"{icon} <b>{name}</b>" + (f"  ·  <i>{step}</i>" if step else "")


def section(name: str, md: str, step: str = "") -> str:
    return f"{header(name, step)}\n\n{body(name, md)}"
