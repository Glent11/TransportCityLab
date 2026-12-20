#!/usr/bin/env python3
"""check-harden: 8 проверок укрепления района (неделя 7).

Запуск из корня репозитория района (где лежат Dockerfile, docker-compose.yml, docs/):
    python3 scripts/check-harden.py

Проверки смотрят НА РЕПОЗИТОРИЙ КАК ЕСТЬ: Dockerfile, compose, секреты в тексте,
.dockerignore, CI, журналирование в коде, плейбук. Тесты не править.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path.cwd()

CHECKS: list[tuple[str, callable]] = []  # (название, fn) -> True / "fail: причина" / "skip: причина"


def check(title: str):
    def deco(fn):
        CHECKS.append((title, fn))
        return fn
    return deco


def _text_files() -> list[Path]:
    """Текстовые файлы репозитория без .git, .env и бинарников."""
    skip_dirs = {".git", "__pycache__", ".venv", "node_modules", "local", "out", "dist"}
    exts = {".py", ".php", ".js", ".ts", ".yml", ".yaml", ".json", ".toml", ".md",
            ".txt", ".cfg", ".ini", ".sh", ".sql", ".html", ".css", ".xml", ""}
    out = []
    for p in ROOT.rglob("*"):
        if not p.is_file() or p.suffix.lower() not in exts:
            continue
        if any(part in skip_dirs for part in p.parts):
            continue
        if p.name in (".env", ".env.local") or p.name.endswith(".zip"):
            continue
        out.append(p)
    return out


def _dockerfiles() -> list[Path]:
    dfs = sorted(ROOT.rglob("Dockerfile*"))
    return [p for p in dfs if ".git" not in p.parts and p.is_file()]


def _compose_files() -> list[Path]:
    pats = ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml")
    return sorted(p for pat in pats for p in ROOT.rglob(pat) if ".git" not in p.parts)


@check("Dockerfile: сервис не под root (USER)")
def _docker_user():
    dfs = _dockerfiles()
    if not dfs:
        return "fail: Dockerfile не найден в репозитории"
    bad = []
    for df in dfs:
        users = re.findall(r"^\s*USER\s+(\S+)", df.read_text(encoding="utf-8", errors="ignore"), re.M)
        if not users or users[-1] in ("root", "0"):
            bad.append(df.name)
    if bad:
        return f"fail: в {', '.join(bad)} сервис остаётся под root — добавьте «RUN useradd …» и «USER appuser»"
    return True


@check("Dockerfile: базовый образ с тегом, не latest")
def _docker_pinned():
    dfs = _dockerfiles()
    if not dfs:
        return "fail: Dockerfile не найден в репозитории"
    bad = []
    for df in dfs:
        for m in re.finditer(r"^\s*FROM\s+(\S+)", df.read_text(encoding="utf-8", errors="ignore"), re.M):
            img = m.group(1)
            if img.endswith(":latest") or ":" not in img.split("/")[-1]:
                bad.append(f"{df.name}: FROM {img}")
    if bad:
        return "fail: незакреплённый базовый образ: " + "; ".join(bad) + " — укажите конкретный тег (python:3.12-slim и т. п.)"
    return True


@check("compose: наружу публикует только шлюз")
def _compose_ports():
    comps = _compose_files()
    if not comps:
        return "fail: docker-compose.yml не найден в репозитории"
    allowed = re.compile(r"gateway|shluza|шлюз|caddy|nginx|traefik|frontend", re.I)
    bad = []
    for cf in comps:
        text = cf.read_text(encoding="utf-8", errors="ignore")
        for svc, body in re.findall(r"^\s{2}(\w[\w-]*):\s*\n((?:\s{4,}.*\n?)+)", text, re.M):
            if re.search(r"^\s{4}ports:", body, re.M) and not allowed.search(svc):
                bad.append(f"{cf.name}: сервис «{svc}» публикует порт наружу")
    if bad:
        return "fail: " + "; ".join(bad) + " — внутренние сервисы общаются по внутренней сети, наружу — только точка входа"
    return True


@check("секреты: не в Git, .env — в .gitignore")
def _secrets():
    gi = (ROOT / ".gitignore").read_text(encoding="utf-8", errors="ignore") if (ROOT / ".gitignore").exists() else ""
    if not re.search(r"^\.env", gi, re.M):
        return "fail: .env не в .gitignore"
    pat = re.compile(r"(?i)(password|passwd|secret|token|api[_-]?key|private[_-]?key)\s*[=:]\s*['\"]?[^\s'\"]{8,}")
    hits = []
    for p in _text_files():
        if p.name == ".env.example":
            continue
        for i, line in enumerate(p.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
            if pat.search(line) and "example" not in p.name and "placeholder" not in line.lower() and "example" not in line.lower():
                hits.append(f"{p.name}:{i}")
                break
    if hits:
        return "fail: похожие на секреты строки в: " + ", ".join(hits[:5]) + " — секреты живут только в .env (не в Git)"
    return True


@check(".dockerignore: есть и не пускает .env в образ")
def _dockerignore():
    di = ROOT / ".dockerignore"
    if not di.exists():
        return "fail: .dockerignore не найден — .env, local/ и .git попадут в образ"
    text = di.read_text(encoding="utf-8", errors="ignore")
    if not re.search(r"^\.env", text, re.M):
        return "fail: в .dockerignore нет .env"
    return True


@check("CI: trivy + semgrep + gitleaks + тесты в пайплайне")
def _ci():
    gl = ROOT / ".gitlab-ci.yml"
    ghw = list((ROOT / ".github" / "workflows").glob("*.yml")) if (ROOT / ".github" / "workflows").exists() else []
    files = ([gl] if gl.exists() else []) + ghw
    if not files:
        return "fail: ни .gitlab-ci.yml, ни .github/workflows/*.yml не найдены"
    text = "\n".join(f.read_text(encoding="utf-8", errors="ignore") for f in files)
    missing = [t for t in ("trivy", "semgrep", "gitleaks") if t not in text]
    if missing:
        return f"fail: в CI нет: {', '.join(missing)} — возьмите шаблон из harden-kit/ci/"
    if not re.search(r"pytest|npm test|phpunit|test", text):
        return "fail: в CI нет прогона тестов"
    return True


@check("журналы: в коде есть фиксация событий безопасности")
def _logging():
    pat = re.compile(r"audit\(|security_log|journal\.write|event\.published|log\.(info|warning)\(.{0,40}(login|access|denied|failed)")
    for p in _text_files():
        if p.suffix not in (".py", ".php", ".js", ".ts"):
            continue
        if pat.search(p.read_text(encoding="utf-8", errors="ignore")):
            return True
    return "fail: не нашёл журналирования действий (audit()/журнал событий) в коде — вернитесь к ЛР4, журнал обязан писаться"


@check("плейбук: docs/playbook.md заполнен (контакты, пороги, шаги)")
def _playbook():
    pb = ROOT / "docs" / "playbook.md"
    if not pb.exists():
        return "fail: docs/playbook.md не найден — возьмите docs/playbook.example.md из harden-kit"
    text = pb.read_text(encoding="utf-8", errors="ignore").lower()
    miss = []
    if not re.search(r"контакт|телефон|тг|telegram", text):
        miss.append("контакты")
    if "pb-" not in text:
        miss.append("шаги PB-N")
    if not re.search(r"порог|severity|критичн", text):
        miss.append("пороги реакции")
    if miss:
        return "fail: в плейбуке не заполнено: " + ", ".join(miss)
    return True


def main() -> int:
    print("check-harden: укрепление района (8 проверок)\n")
    passed = 0
    for title, fn in CHECKS:
        try:
            res = fn()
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
