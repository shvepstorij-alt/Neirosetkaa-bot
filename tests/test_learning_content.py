"""Уроки раздела «Обучение» читаются и укладываются в лимиты Telegram."""
from learning import lessons as L
from learning.catalog import COURSES


def test_lessons_valid():
    for cid, course in COURSES.items():
        if not course["ready"]:
            continue
        items = L.load_course(cid)
        assert items, f"нет уроков у курса {cid}"
        problems = [p for lesson in items for p in L.validate(lesson)]
        assert not problems, problems


def test_covers_exist():
    for cid, course in COURSES.items():
        if course["ready"]:
            assert L.cover_path(cid)
            for lesson in L.load_course(cid):
                assert L.cover_path(cid, lesson["id"]), lesson["id"]
