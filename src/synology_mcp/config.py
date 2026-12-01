"""Loads bots.yaml and maps a bot's key to its DSM account and root folder."""

from __future__ import annotations

import hashlib
import hmac
import os
from dataclasses import dataclass
from pathlib import Path

import yaml


@dataclass(frozen=True)
class Bot:
    name: str
    key_sha256: str
    dsm_user: str
    dsm_password: str
    root: str  # absolute DSM path, e.g. /bots/utilities


@dataclass(frozen=True)
class Config:
    nas_url: str
    verify_ssl: bool
    max_file_bytes: int
    bots: tuple[Bot, ...]

    def bot_for_key(self, key: str | None) -> Bot | None:
        if not key:
            return None
        digest = hashlib.sha256(key.encode()).hexdigest()
        match = None
        for bot in self.bots:
            # compare every entry (constant-time) so timing doesn't reveal which bot matched
            if hmac.compare_digest(digest, bot.key_sha256):
                match = bot
        return match


def load(path: str | None = None) -> Config:
    path = path or os.environ.get("SYNOLOGY_MCP_CONFIG", "/config/bots.yaml")
    raw = yaml.safe_load(Path(path).read_text()) or {}

    nas = raw.get("nas") or {}
    url = str(nas.get("url", "")).rstrip("/")
    if not url:
        raise SystemExit(f"{path}: nas.url is required")

    bots: list[Bot] = []
    for name, b in (raw.get("bots") or {}).items():
        b = b or {}
        missing = [k for k in ("key_sha256", "dsm_user", "dsm_password_env", "root") if not b.get(k)]
        if missing:
            raise SystemExit(f"{path}: bot '{name}' is missing {', '.join(missing)}")
        pw_env = b["dsm_password_env"]
        password = os.environ.get(pw_env)
        if not password:
            raise SystemExit(f"bot '{name}': environment variable {pw_env} is not set (put it in .env)")
        root = "/" + str(b["root"]).strip("/")
        if root == "/":
            raise SystemExit(f"bot '{name}': root must be a folder, not /")
        key_hash = str(b["key_sha256"]).strip().lower()
        if len(key_hash) != 64:
            raise SystemExit(f"bot '{name}': key_sha256 must be a 64-char hex SHA-256 (use synology-mcp-keygen)")
        bots.append(Bot(name, key_hash, str(b["dsm_user"]), password, root))

    if not bots:
        raise SystemExit(f"{path}: no bots defined")

    return Config(
        nas_url=url,
        verify_ssl=bool(nas.get("verify_ssl", True)),
        max_file_bytes=int(nas.get("max_file_mb", 25)) * 1024 * 1024,
        bots=tuple(bots),
    )
