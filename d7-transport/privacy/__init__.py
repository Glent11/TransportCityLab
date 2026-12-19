"""Границы данных и приватность: псевдонимизация, фильтр границы, каталог ПДн.

Учебный набор курса «Цифровой город», неделя 6. Только стандартная библиотека Python (3.11+).
Соль псевдонимизации — в .env (PRIVACY_SALT), никогда в коде и в Git.
"""

from .pseudonym import Vault, get_salt, pseudonym, restore
from .catalog import Catalog, FieldSpec, load_catalog
from .boundary import BoundaryError, filter_event, try_filter_event

__all__ = [
    "Vault",
    "get_salt",
    "pseudonym",
    "restore",
    "Catalog",
    "FieldSpec",
    "load_catalog",
    "BoundaryError",
    "filter_event",
    "try_filter_event",
]
