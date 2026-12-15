"""Точечное обновление описаний каталога (только тексты, не цены и не названия).

В отличие от apply_reviewed_catalog (перезаписывает описания ВСЕХ сервисов из
снимка), заплатка трогает только перечисленные позиции и только если текущий
текст в боте равен старому тексту из заплатки. Если владелец успел поправить
описание в админке — позицию пропускаем и сообщаем, ручную правку не затираем.

Формат файла (catalog_patch_*.json):
  {"version": "2026-12-16", "items": [
     {"key": "chatgpt", "plan": null, "old": "...", "new": "...", "sources": [...]},
     {"key": "chatgpt", "plan": "Plus", "old": "...", "new": "..."}]}
"""
import json
import logging
import re
import unicodedata
from pathlib import Path


def _norm(text):
    text = unicodedata.normalize("NFKC", str(text or "")).replace(" ", " ")
    return re.sub(r"\s+", " ", text).strip()


def _ident(value):
    # «+» значим: Pro и Pro+ — разные тарифы (раньше оба становились «pro»).
    value = unicodedata.normalize("NFKC", str(value or "")).casefold().replace("+", " plus ")
    return re.sub(r"[^\w]+", " ", value).strip()


def load_patch(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return str(data["version"]), list(data["items"])


def _aliases(snapshot_key):
    """Имена сервиса из справочника описаний (ключ + aliases)."""
    try:
        from catalog_descriptions import _DATA
        row = _DATA["services"].get(snapshot_key) or {}
        return {_ident(snapshot_key), *(_ident(a) for a in row.get("aliases", []))} - {""}
    except Exception:
        return {_ident(snapshot_key)} - {""}


def resolve_keys(catalog, snapshot_key):
    """Ключи живого каталога для сервиса из справочника: по ключу, имени и псевдонимам
    (в боте ключи бывают другими, чем в справочнике — так же сопоставляет describe())."""
    if snapshot_key in catalog:
        return [snapshot_key]
    names = _aliases(snapshot_key)
    return [k for k, svc in catalog.items() if {_ident(k), _ident(svc.get("name"))} & names]


def plan_patch(catalog, items):
    """Без БД: что применится, что пропустим и почему. Возвращает (apply, skipped)."""
    apply, skipped = [], []
    expanded = []
    for it in items:
        keys = resolve_keys(catalog, it.get("key"))
        if not keys:
            skipped.append((it, "сервиса нет в каталоге"))
            continue
        expanded += [dict(it, key=k) for k in keys]
    for it in expanded:
        key, plan_name = it.get("key"), it.get("plan")
        svc = catalog[key]
        if not _norm(it.get("new")):
            skipped.append((it, "пустой новый текст"))
            continue
        if plan_name in (None, ""):
            cur = svc.get("desc", "")
            target = None
        else:
            plans = svc.get("plans", [])
            target = next((p for p in plans if _ident(p.get("name")) == _ident(plan_name)), None)
            if target is None:
                # Название в каталоге другое («Pro 200$», «Pro (1 мес)»): ищем тариф,
                # у которого описание дословно равно старому тексту — только если он один.
                same = [p for p in plans if _norm(p.get("desc")) in (_norm(it.get("old")), _norm(it.get("new")))]
                target = same[0] if len(same) == 1 else None
            if target is None:
                names = ", ".join(str(p.get("name")) for p in plans[:8])
                skipped.append((it, "тарифа нет в каталоге" + (f" (есть: {names})" if names else "")))
                continue
            cur = target.get("desc", "")
        if _norm(cur) == _norm(it["new"]):
            skipped.append((it, "уже обновлено"))
            continue
        if _norm(cur) != _norm(it.get("old")):
            skipped.append((it, "текст менялся вручную — не трогаю"))
            continue
        apply.append((it, svc, target))
    return apply, skipped


async def apply_catalog_patch(conn, catalog, path, *, force=False):
    """Применяет заплатку один раз (метка в settings). Возвращает отчёт или None."""
    version, items = load_patch(path)
    marker = "catalog_patch_applied:" + version
    async with conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(74110603)")
        if not force and await conn.fetchval("SELECT value FROM settings WHERE key=$1", marker) == "1":
            return None
        apply, skipped = plan_patch(catalog, items)
        backup = []
        for it, svc, plan in apply:
            key, text = it["key"], it["new"].strip()
            if plan is None:
                backup.append({"key": key, "plan": None, "old": svc.get("desc", "")})
                await conn.execute("UPDATE bot_shop_items SET service_desc=$1 WHERE key=$2", text, key)
                await conn.execute(
                    "INSERT INTO shop_desc_overrides(key,plan_name,descr) VALUES($1,'',$2) "
                    "ON CONFLICT(key,plan_name) DO UPDATE SET descr=EXCLUDED.descr,updated_at=NOW()", key, text)
            else:
                sid = plan.get("_db_plan_idx", svc.get("plans", []).index(plan))
                backup.append({"key": key, "plan": plan.get("name"), "id": sid, "old": plan.get("desc", "")})
                await conn.execute("UPDATE bot_shop_items SET plan_desc=$1 WHERE key=$2 AND plan_idx=$3", text, key, sid)
                await conn.execute("DELETE FROM shop_desc_overrides WHERE key=$1 AND plan_name=$2", key, plan.get("name", ""))
                await conn.execute(
                    "INSERT INTO settings(key,value) VALUES($1,$2) ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value",
                    f"admin_plan_desc:{key}:{sid}", text)
        await conn.execute(
            "INSERT INTO settings(key,value) VALUES($1,$2) ON CONFLICT(key) DO NOTHING",
            marker + ":backup", json.dumps(backup, ensure_ascii=False))
        await conn.execute(
            "INSERT INTO settings(key,value) VALUES($1,'1') ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value", marker)
    # Память меняем только после успешной транзакции.
    for it, svc, plan in apply:
        (svc if plan is None else plan)["desc"] = it["new"].strip()
    report = {"version": version, "applied": len(apply),
              "skipped": [(it.get("key"), it.get("plan"), why) for it, why in skipped]}
    logging.info(f"catalog patch {version}: применено {len(apply)}, пропущено {len(skipped)}")
    return report


def report_text(report):
    lines = [f"📝 Обновил описания каталога ({report['version']}): {report['applied']} позиций."]
    manual = [s for s in report["skipped"] if "вручную" in s[2]]
    other = [s for s in report["skipped"] if "вручную" not in s[2] and s[2] != "уже обновлено"]
    if manual:
        lines.append("Не тронул — ты правил их вручную, посмотри сам:")
        lines += [f"• {k}{' · ' + p if p else ''}" for k, p, _ in manual[:20]]
    if other:
        lines.append("Пропущено:")
        lines += [f"• {k}{' · ' + p if p else ''} — {why}" for k, p, why in other[:20]]
    return "\n".join(lines)
