"""HTTP 入口账号识别：按 Nginx 透传头或 Basic Auth 区分操作者，所有账号权限一致。"""

from __future__ import annotations

import base64
import binascii
import os
import re
from pathlib import Path

from fastapi import Request

DEFAULT_ACCOUNT = "llmautotel"
DEMO_ACCOUNTS: tuple[str, ...] = ("llmautotel", "showcase")
_SAFE_ACCOUNT_RE = re.compile(r"^[A-Za-z0-9._@-]{1,64}$")


def _clean_account(value: str | None) -> str | None:
    if not value:
        return None
    candidate = value.strip()
    if not _SAFE_ACCOUNT_RE.fullmatch(candidate):
        return None
    return candidate


def _basic_username(authorization: str | None) -> str | None:
    if not authorization or not authorization.lower().startswith("basic "):
        return None
    token = authorization[6:].strip()
    try:
        decoded = base64.b64decode(token, validate=True).decode("utf-8", errors="ignore")
    except (binascii.Error, ValueError):
        return None
    username, sep, _ = decoded.partition(":")
    if not sep:
        return None
    return _clean_account(username)


def resolve_account(request: Request) -> str:
    """读取当前请求所属账号；优先 Nginx 透传的 X-Auth-User。"""
    for header in ("x-auth-user", "x-remote-user"):
        if account := _clean_account(request.headers.get(header)):
            return account
    if account := _basic_username(request.headers.get("authorization")):
        return account
    if account := _clean_account(os.environ.get("LLMAUTOTEL_DEFAULT_USER")):
        return account
    return DEFAULT_ACCOUNT


def configured_accounts() -> list[str]:
    """返回已知账号列表（含预置演示账号），供用量统计展示。"""
    seen: list[str] = []

    def add(name: str | None) -> None:
        cleaned = _clean_account(name)
        if cleaned and cleaned not in seen:
            seen.append(cleaned)

    raw = os.environ.get("LLMAUTOTEL_ACCOUNTS", "")
    for item in raw.split(","):
        add(item)

    htpasswd = os.environ.get("LLMAUTOTEL_HTPASSWD_PATH", "")
    if htpasswd:
        path = Path(htpasswd)
        if path.is_file():
            try:
                for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
                    line = line.strip()
                    if line and not line.startswith("#") and ":" in line:
                        add(line.partition(":")[0])
            except OSError:
                pass

    default_user = os.environ.get("LLMAUTOTEL_DEFAULT_USER")
    add(default_user)
    for account in DEMO_ACCOUNTS:
        add(account)
    return seen
