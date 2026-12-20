"""Фильтр границы: проверка полей события до подписи и отправки."""

from __future__ import annotations

import copy
from typing import Any

from .catalog import Catalog, load_catalog
from .pseudonym import Vault, pseudonym


class BoundaryError(Exception):
    """Поле запрещено или отсутствует в каталоге."""

    def __init__(self, field: str) -> None:
        self.field = field
        super().__init__(f"поле '{field}': событие отклонено фильтром границы")


def _filter_mapping(
    mapping: dict[str, Any],
    catalog: Catalog,
    vault: Vault,
    changed: list[bool],
    prefix: str = "",
) -> dict[str, Any]:
    result = {}

    for name, value in mapping.items():
        path = f"{prefix}.{name}" if prefix else name
        spec = catalog.spec(name)

        # Любое поле вне каталога блокируется, включая пустые
        # словари и списки: неизвестная структура не пересекает границу.
        if spec is None:
            raise BoundaryError(path)

        if spec.category == "forbidden":
            raise BoundaryError(path)

        if spec.category == "pseudonym":
            if isinstance(value, dict) or (
                isinstance(value, list)
                and any(isinstance(item, (dict, list)) for item in value)
            ):
                raise BoundaryError(path)

            if isinstance(value, list):
                tokens = []
                for item in value:
                    pseudonym_value = pseudonym(name, item)
                    vault.remember(name, item, pseudonym_value)
                    tokens.append(pseudonym_value)
                result[name] = tokens
            else:
                pseudonym_value = pseudonym(name, value)
                vault.remember(name, value, pseudonym_value)
                result[name] = pseudonym_value

            changed[0] = True
            continue

        if spec.category == "open":
            if isinstance(value, dict):
                result[name] = _filter_mapping(
                    value, catalog, vault, changed, path
                )
            elif isinstance(value, list):
                result[name] = _filter_container(
                    value, catalog, vault, changed, path
                )
            else:
                result[name] = value
            continue

        raise BoundaryError(path)

    return result


def _filter_container(
    value: list[Any],
    catalog: Catalog,
    vault: Vault,
    changed: list[bool],
    prefix: str,
) -> list[Any]:
    result = []
    for index, item in enumerate(value):
        path = f"{prefix}[{index}]"
        if isinstance(item, dict):
            result.append(
                _filter_mapping(item, catalog, vault, changed, path)
            )
        elif isinstance(item, list):
            result.append(
                _filter_container(item, catalog, vault, changed, path)
            )
        else:
            result.append(item)
    return result


def filter_event(
    event: dict[str, Any],
    catalog: Catalog | None = None,
    vault: Vault | None = None,
) -> dict[str, Any]:
    """Проверить data и subject; вернуть копию безопасного события."""
    catalog = catalog or load_catalog()
    vault = vault or Vault()
    out = copy.deepcopy(event)

    # Неизвестные атрибуты конверта могут скрыто переносить ПДн.
    allowed_envelope_fields = {
        "specversion", "id", "source", "type", "time",
        "datacontenttype", "subject", "data", "citysig",
    }
    unknown = set(out) - allowed_envelope_fields
    if unknown:
        raise BoundaryError("envelope:" + ",".join(sorted(unknown)))

    changed = [False]

    data = out.get("data")
    if not isinstance(data, dict):
        raise BoundaryError("data")

    out["data"] = _filter_mapping(data, catalog, vault, changed)

    if "subject" in out:
        subject = out["subject"]
        spec = catalog.spec("subject")
        if spec is None:
            raise BoundaryError("subject")
        if spec.category == "forbidden":
            raise BoundaryError("subject")
        if spec.category == "pseudonym":
            if isinstance(subject, (dict, list)):
                raise BoundaryError("subject")
            pseudonym_value = pseudonym("subject", subject)
            vault.remember("subject", subject, pseudonym_value)
            out["subject"] = pseudonym_value
            changed[0] = True

    if changed[0]:
        vault.save()

    return out


def try_filter_event(
    event: dict[str, Any],
    catalog: Catalog | None = None,
    vault: Vault | None = None,
) -> tuple[bool, dict[str, Any] | None, str]:
    """Вернуть результат фильтрации без выброса исключения."""
    try:
        return True, filter_event(event, catalog=catalog, vault=vault), ""
    except BoundaryError as error:
        return False, None, f"blocked: {error.field}"
