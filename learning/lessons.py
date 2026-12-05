"""Чтение уроков из content/<курс>/*.md и перевод разметки в HTML для Telegram."""
import html
import re
from functools import lru_cache
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent
CONTENT = ROOT / "content"
COVERS = ROOT / "assets" / "covers"

# Порядок, в котором бот показывает части урока
FLOW = [
    "Как это работает",
    "Шаг за шагом",
    "Пример",
    "Шаблон",
    "Типичные ошибки",
    "Лайфхак",
]
HIDDEN = {"Проверить автору"}


def lesson_key(lesson_id: str):
    return tuple(int(x) for x in lesson_id.split("."))


def parse_lesson(path: Path) -> dict:
    raw = path.read_text(encoding="utf-8")
    m = re.match(r"^---\n(.*?)\n---\n(.*)$", raw, re.S)
    if not m:
        raise ValueError(f"{path.name}: нет шапки --- ... ---")
    meta = yaml.safe_load(m.group(1))
    body = m.group(2)

    sections, current, buf = {}, None, []
    for line in body.splitlines():
        h = re.match(r"^## (.+?)\s*$", line)
        if h:
            if current:
                sections[current] = "\n".join(buf).strip()
            current, buf = h.group(1), []
        else:
            buf.append(line)
    if current:
        sections[current] = "\n".join(buf).strip()

    lesson = {
        "id": str(meta["id"]),
        "title": meta["title"],
        "module": meta.get("module", ""),
        "minutes": int(meta.get("minutes", 10)),
        "free": bool(meta.get("free", False)),
        "updated": meta.get("updated", ""),
        "goals": meta.get("goals") or {},
        "sections": sections,
        "quiz": parse_quiz(sections.get("Мини-тест", "")),
        "templates": re.findall(r"```(?:text)?\n(.*?)\n```", sections.get("Шаблон", ""), re.S),
    }
    return lesson


def parse_quiz(text: str) -> list[dict]:
    questions = []
    for block in re.split(r"^### ", text, flags=re.M)[1:]:
        lines = [l.rstrip() for l in block.strip().splitlines() if l.strip()]
        q = {"question": lines[0].strip(), "options": [], "correct": None, "explanation": ""}
        for l in lines[1:]:
            if l.startswith("- [x] "):
                q["correct"] = len(q["options"])
                q["options"].append(l[6:].strip())
            elif l.startswith("- "):
                q["options"].append(l[2:].strip())
            elif l.startswith("Пояснение:"):
                q["explanation"] = l.split(":", 1)[1].strip()
        questions.append(q)
    return questions


@lru_cache(maxsize=None)
def _load(course_id: str) -> tuple:
    folder = CONTENT / course_id
    if not folder.exists():
        return tuple()
    lessons = [parse_lesson(p) for p in folder.glob("*.md")]
    lessons.sort(key=lambda l: lesson_key(l["id"]))
    return tuple(lessons)


def load_course(course_id: str) -> list[dict]:
    return list(_load(course_id))


def get_lesson(course_id: str, lesson_id: str) -> dict | None:
    for l in _load(course_id):
        if l["id"] == lesson_id:
            return l
    return None


def next_lesson(course_id: str, lesson_id: str) -> dict | None:
    lessons = _load(course_id)
    for i, l in enumerate(lessons):
        if l["id"] == lesson_id and i + 1 < len(lessons):
            return lessons[i + 1]
    return None


def cover_path(course_id: str, lesson_id: str | None = None) -> Path | None:
    p = COVERS / course_id / (f"{lesson_id}.png" if lesson_id else "course.png")
    return p if p.exists() else None


# ---------- Разметка ----------

def _inline(text: str) -> str:
    text = html.escape(text, quote=False)
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)
    text = re.sub(r"`([^`]+?)`", r"<code>\1</code>", text)
    return text


def md_to_html(text: str) -> str:
    """Мини-markdown урока → HTML Telegram: абзацы, списки, жирный, код, блоки ```."""
    out, in_code, code = [], False, []
    for line in text.splitlines():
        if line.startswith("```"):
            if in_code:
                out.append("<pre>" + html.escape("\n".join(code), quote=False) + "</pre>")
                code, in_code = [], False
            else:
                in_code = True
            continue
        if in_code:
            code.append(line)
            continue
        m_bullet = re.match(r"^\s*[-*] (.+)$", line)
        m_num = re.match(r"^\s*(\d+)\. (.+)$", line)
        if m_bullet:
            out.append("• " + _inline(m_bullet.group(1)))
        elif m_num:
            out.append(f"<b>{m_num.group(1)}.</b> " + _inline(m_num.group(2)))
        else:
            out.append(_inline(line))
    text = "\n".join(out)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def split_message(text: str, limit: int = 3800) -> list[str]:
    """Режет длинный HTML по абзацам, чтобы влезть в лимит Telegram."""
    if len(text) <= limit:
        return [text]
    parts, cur = [], ""
    for para in text.split("\n\n"):
        if cur and len(cur) + len(para) + 2 > limit:
            parts.append(cur)
            cur = para
        else:
            cur = f"{cur}\n\n{para}" if cur else para
    if cur:
        parts.append(cur)
    return parts


# ---------- Проверка уроков ----------

REQUIRED = ["Цель урока", "Как это работает", "Пример", "Шаблон", "Лайфхак",
            "Мини-тест", "Практика", "Самопроверка", "Теперь вы умеете", "В копилку", "Дальше"]
GOAL_KEYS = ["work", "study", "business", "creative", "curious"]


def validate(lesson: dict) -> list[str]:
    problems = []
    lid = lesson["id"]
    for name in REQUIRED:
        if not lesson["sections"].get(name):
            problems.append(f"{lid}: нет раздела «{name}»")
    for name in lesson["sections"]:
        if name not in REQUIRED + FLOW + list(HIDDEN):
            problems.append(f"{lid}: неизвестный раздел «{name}»")
    for key in GOAL_KEYS:
        if not lesson["goals"].get(key):
            problems.append(f"{lid}: нет цели для «{key}»")
        elif len(lesson["goals"][key]) > 160:
            problems.append(f"{lid}: длинная цель «{key}»")
    if len(lesson["title"]) > 45:
        problems.append(f"{lid}: длинное название")
    if len(lesson["quiz"]) != 3:
        problems.append(f"{lid}: в тесте {len(lesson['quiz'])} вопросов вместо 3")
    for i, q in enumerate(lesson["quiz"], 1):
        if q["correct"] is None:
            problems.append(f"{lid}: вопрос {i} без правильного ответа")
        if not 2 <= len(q["options"]) <= 10:
            problems.append(f"{lid}: вопрос {i}: {len(q['options'])} вариантов")
        if len(q["question"]) > 300:
            problems.append(f"{lid}: вопрос {i} длиннее 300 символов")
        if any(len(o) > 100 for o in q["options"]):
            problems.append(f"{lid}: вопрос {i}: вариант длиннее 100 символов")
        if len(q["explanation"]) > 200:
            problems.append(f"{lid}: вопрос {i}: пояснение длиннее 200 символов")
    if not lesson["templates"]:
        problems.append(f"{lid}: нет шаблона в блоке ```text")
    for name, text in lesson["sections"].items():
        if name in HIDDEN:
            continue
        if len(md_to_html(text)) > 3800:
            problems.append(f"{lid}: раздел «{name}» будет разбит на части ({len(text)} символов)")
    return problems


if __name__ == "__main__":
    import sys  # noqa: E401
    total = 0
    for cid in sys.argv[1:] or ["basic"]:
        for l in load_course(cid):
            for p in validate(l):
                print(p)
                total += 1
            print(f"ок: {l['id']} {l['title']}") if not validate(l) else None
    print(f"Замечаний: {total}")
