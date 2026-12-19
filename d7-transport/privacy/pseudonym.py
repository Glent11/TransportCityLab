"""Псевдонимизация: HMAC-SHA256(соль, поле + значение) -> psn:<hex32>.

Свойства:
- стабильность: одна соль + одно поле + одно значение = один псевдоним всегда;
- необратимость без соли: посторонний по псевдониму человека не восстановит;
- нелинкуемость: соль своя у каждого района (PRIVACY_SALT в .env) и в HMAC входит
  имя поля — псевдонимы разных районов и разных полей не склеиваются.

Таблица восстановления (local/vault.json) — только локально, в Git и в шину не идёт.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from functools import lru_cache
from pathlib import Path

SALT_ENV = "PRIVACY_SALT"
VAULT_PATH = Path("local") / "vault.json"


@lru_cache(maxsize=1)
def get_salt() -> bytes:
    """Соль из окружения. Кэшируется на процесс; в коде не хранится."""
    raw = os.environ.get(SALT_ENV, "").strip()
    if not raw:
        raise RuntimeError(
            f"Переменная {SALT_ENV} не задана. Добавьте в .env: "
            f"{SALT_ENV}=$(openssl rand -hex 32) и загрузите .env в окружение."
        )
    return bytes.fromhex(raw)


def _token(field: str, value: str) -> str:
    msg = f"{field}\n{value}".encode("utf-8")
    return "psn:" + hmac.new(get_salt(), msg, hashlib.sha256).hexdigest()[:32]


def pseudonym(field: str, value: object) -> str:
    """Стабильный псевдоним значения поля. value приводится к строке."""
    return _token(field, str(value))


class Vault:
    """Локальная таблица восстановления псевдоним -> исходное значение.

    Хранится в local/vault.json (в Git не коммитить — см. .gitignore набора).
    """

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or VAULT_PATH
        self._data: dict[str, dict[str, str]] = {}
        if self.path.exists():
            self._data = json.loads(self.path.read_text(encoding="utf-8"))

    def remember(self, field: str, value: object, token: str) -> None:
        self._data.setdefault(field, {})[token] = str(value)

    def restore(self, field: str, token: str) -> str | None:
        return self._data.get(field, {}).get(token)

    def save(self) -> None:
        import os
        import tempfile

        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.path.parent, 0o700)

        payload = json.dumps(
            self._data, ensure_ascii=False, indent=1, sort_keys=True
        ).encode("utf-8")

        fd, temporary = tempfile.mkstemp(
            prefix=".vault-", dir=str(self.path.parent)
        )
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
            os.chmod(self.path, 0o600)
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
            raise


def restore(field: str, token: str, vault: Vault | None = None) -> str | None:
    """Восстановить исходное значение по псевдониму (только внутри района)."""
    return (vault or Vault()).restore(field, token)
