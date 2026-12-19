"""Каталог ПДн района: какие поля псевдонимизировать, какие запрещены наружу.

Формат config/privacy.toml (стандартный tomllib, Python 3.11+):

    district = "bank"

    [field.passport]
    category = "pseudonym"      # open | pseudonym | forbidden
    reason = "идентификация при открытии счёта"

Категории:
    open       — публичные данные, уходят как есть;
    pseudonym  — ПДн, наружу только псевдоним psn:…;
    forbidden  — не пересекают границу: фильтр отказывает в отправке события.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

CATEGORIES = ("open", "pseudonym", "forbidden")
DEFAULT_CATALOG = Path("config") / "privacy.toml"


@dataclass(frozen=True)
class FieldSpec:
    name: str
    category: str
    reason: str = ""


@dataclass(frozen=True)
class Catalog:
    district: str
    fields: dict[str, FieldSpec]

    def spec(self, name: str) -> FieldSpec | None:
        return self.fields.get(name)

    @property
    def pseudonym_fields(self) -> list[str]:
        return [n for n, s in self.fields.items() if s.category == "pseudonym"]

    @property
    def forbidden_fields(self) -> list[str]:
        return [n for n, s in self.fields.items() if s.category == "forbidden"]


def load_catalog(path: Path | str = DEFAULT_CATALOG) -> Catalog:
    path = Path(path)
    if not path.exists():
        raise RuntimeError(f"Каталог ПДн не найден: {path}. Скопируйте config/privacy.example.toml в config/privacy.toml и заполните.")
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    district = raw.get("district", "").strip()
    if not district:
        raise RuntimeError(f"В {path} не задан district")
    fields: dict[str, FieldSpec] = {}
    for name, spec in raw.get("field", {}).items():
        cat = spec.get("category", "")
        if cat not in CATEGORIES:
            raise RuntimeError(f"Поле {name}: неизвестная категория {cat!r} (допустимы {CATEGORIES})")
        fields[name] = FieldSpec(name=name, category=cat, reason=spec.get("reason", ""))
    if not fields:
        raise RuntimeError(f"В {path} нет ни одного поля ([field.<имя>])")
    return Catalog(district=district, fields=fields)
