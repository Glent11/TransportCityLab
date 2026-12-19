#!/usr/bin/env python3
"""check-privacy: 9 проверок фильтра границы района.

Запуск из корня репозитория района (где лежат privacy/, config/privacy.toml, docs/):
    python3 scripts/check-privacy.py

Проверки смотрят НА КОД РАЙОНА: импортируют privacy-каталог ученика, читают их
config/privacy.toml, гоняют события через ИХ фильтр. Тесты не править.
"""

from __future__ import annotations

import hashlib
import hmac as hmac_mod
import importlib.util
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

ROOT = Path.cwd()
sys.path.insert(0, str(ROOT))

CHECKS: list[tuple[str, callable]] = []  # (название, fn) -> True/False/"skip:причина"


def check(title: str):
    def deco(fn):
        CHECKS.append((title, fn))
        return fn
    return deco


def _load_privacy():
    """Импортировать privacy-пакет ученика из корня репозитория."""
    if not (ROOT / "privacy" / "__init__.py").exists():
        raise RuntimeError("каталог privacy/ не найден в корне репозитория")
    import privacy  # noqa: PLC0415
    return privacy


def _event(district: str, data: dict, minutes_ago: int = 0) -> dict:
    import datetime
    return {
        "id": str(uuid.uuid4()),
        "source": f"/d-{district}/api",
        "type": f"city.{district}.demo.event.v1",
        "time": (datetime.datetime.now(datetime.timezone.utc)
                 - datetime.timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "data": data,
    }


def _sign(event: dict, key: str) -> str:
    """Та же каноническая строка, что в city-bus-kit/bus/sign.py."""
    canonical_data = json.dumps(event["data"], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(canonical_data.encode("utf-8")).hexdigest()
    msg = f"{event['type']}\n{event['id']}\n{event['time']}\n{digest}".encode("utf-8")
    return hmac_mod.new(key.encode(), msg, hashlib.sha256).hexdigest()


@check("1. Псевдонимы на границе: поля каталога заменены, open — как есть")
def c1(p):
    cat = p.load_catalog()
    if not cat.pseudonym_fields:
        return "fail: в каталоге нет ни одного поля категории pseudonym"
    field = cat.pseudonym_fields[0]
    open_field = next((n for n, s in cat.fields.items() if s.category == "open"), None)
    data = {field: "4510 123456", open_field or "status": "ok"}
    ok, out, why = p.try_filter_event(_event(cat.district, data))
    if not ok:
        return f"fail: фильтр отклонил обычное событие ({why})"
    got = out["data"][field]
    if not (isinstance(got, str) and got.startswith("psn:") and "4510" not in json.dumps(out["data"], ensure_ascii=False)):
        return f"fail: поле {field} ушло как есть или в неверном формате: {got!r}"
    if open_field and out["data"][open_field] != "ok":
        return "fail: open-поле изменилось"
    return True


@check("2. Стабильность: тот же житель -> тот же псевдоним")
def c2(p):
    cat = p.load_catalog()
    field = cat.pseudonym_fields[0]
    _, a, _ = p.try_filter_event(_event(cat.district, {field: "4510 123456"}))
    _, b, _ = p.try_filter_event(_event(cat.district, {field: "4510 123456"}))
    return True if a["data"][field] == b["data"][field] else "fail: псевдоним меняется между вызовами"


@check("3. Контекст поля: паспорт и телефон одного жителя -> разные псевдонимы")
def c3(p):
    cat = p.load_catalog()
    pseudo = cat.pseudonym_fields
    if len(pseudo) < 2:
        return "fail: в каталоге меньше двух pseudonym-полей (нужно минимум два)"
    f1, f2 = pseudo[0], pseudo[1]
    _, out, _ = p.try_filter_event(_event(cat.district, {f1: "999", f2: "999"}))
    return True if out["data"][f1] != out["data"][f2] else "fail: одинаковые значения дали одинаковый псевдоним (нет контекста поля)"


@check("4. Нелинкуемость: чужая соль даёт другой псевдоним")
def c4(p):
    import importlib
    pp = importlib.import_module("privacy.pseudonym")
    cat = p.load_catalog()
    field = cat.pseudonym_fields[0]
    _, out, _ = p.try_filter_event(_event(cat.district, {field: "4510 123456"}))
    ours = out["data"][field]
    real_salt = os.environ.get(pp.SALT_ENV)
    os.environ[pp.SALT_ENV] = "ab" * 32
    pp.get_salt.cache_clear()
    try:
        other = pp.pseudonym(field, "4510 123456")
    finally:
        if real_salt is None:
            os.environ.pop(pp.SALT_ENV, None)
        else:
            os.environ[pp.SALT_ENV] = real_salt
        pp.get_salt.cache_clear()
    return True if ours != other else "fail: чужая соль даёт тот же псевдоним"


@check("5. Подмена после фильтра ломает citysig")
def c5(p):
    cat = p.load_catalog()
    field = cat.pseudonym_fields[0]
    _, out, _ = p.try_filter_event(_event(cat.district, {field: "4510 123456"}))
    key = "demo-key"
    good = _sign(out, key)
    tampered = json.loads(json.dumps(out))
    tampered["data"][field] = "psn:00000000000000000000000000000000"
    bad = _sign(tampered, key)
    return True if good != bad and good == _sign(out, key) else "fail: подпись не зависит от данных"


@check("6. Forbidden не пересекает границу")
def c6(p):
    cat = p.load_catalog()
    if not cat.forbidden_fields:
        return "fail: в каталоге нет forbidden-поля (добавьте хотя бы одно, например balance/diagnosis)"
    field = cat.forbidden_fields[0]
    ok, _, why = p.try_filter_event(_event(cat.district, {field: "секрет"}))
    return True if (not ok and "blocked" in why) else f"fail: forbidden-поле прошло фильтр (ok={ok})"


@check("7. Соль и vault не в Git")
def c7(p):
    if not (ROOT / ".git").exists():
        return True  # вне git-репозитория локальные .env/local допустимы
    tracked = subprocess.run(["git", "ls-files", "local/", ".env"],
                             capture_output=True, text=True).stdout.split()
    tracked = [t for t in tracked if t == ".env" or t.startswith("local/")]
    return True if not tracked else "fail: в git добавлены секреты: " + ", ".join(tracked)


@check("8. Восстановление по псевдониму (локально)")
def c8(p):
    cat = p.load_catalog()
    field = cat.pseudonym_fields[0]
    value = "4510 123456"
    _, out, _ = p.try_filter_event(_event(cat.district, {field: value}))
    token = out["data"][field]
    got = p.restore(field, token)
    return True if got == value else f"fail: restore вернул {got!r}, ждали {value!r}"


@check("9. docs/recovery.md: раздел «ПДн»")
def c9(p):
    path = ROOT / "docs" / "recovery.md"
    if not path.exists():
        return "fail: docs/recovery.md не найден"
    text = path.read_text(encoding="utf-8", errors="ignore").lower()
    need = ["пдн", "срок"]
    missing = [k for k in need if k not in text]
    return True if not missing else "fail: в recovery.md не хватает раздела про ПДн/сроки хранения"


def main() -> int:
    print("check-privacy: проверка фильтра границы района\n")
    try:
        priv = _load_privacy()
    except Exception as e:
        print(f"НЕ ЗАПУСК: {e}")
        return 2
    passed = 0
    for title, fn in CHECKS:
        try:
            res = fn(priv)
        except Exception as e:
            res = f"fail: исключение {type(e).__name__}: {e}"
        if res is True:
            print(f"[OK]   {title}")
            passed += 1
        elif isinstance(res, str) and res.startswith("skip"):
            print(f"[SKIP] {title} — {res[5:]}")
        else:
            reason = res[5:] if isinstance(res, str) and res.startswith("fail") else str(res)
            print(f"[FAIL] {title}\n       {reason}")
    print(f"\nпройдено {passed} из {len(CHECKS)}")
    return 0 if passed == len(CHECKS) else 1


if __name__ == "__main__":
    raise SystemExit(main())
