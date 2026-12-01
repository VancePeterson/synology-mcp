"""synology-mcp MCP server.

Each request must carry the calling bot's key in the X-Bot-Key header
(forwarded by the MCP gateway as a passthrough header). The key selects the
bot's DSM account and root folder; every path the bot uses is relative to
that root, and DSM enforces the account's own permissions on top.
"""

from __future__ import annotations

import base64
import binascii
import datetime as dt
import logging
import os
import posixpath
from typing import Literal

from mcp.server.fastmcp import Context, FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations

from . import config as config_mod
from .config import Bot, Config
from .dsm import DSM, DSMError

log = logging.getLogger("synology-mcp")

KEY_HEADER = os.environ.get("SYNOLOGY_MCP_KEY_HEADER", "x-bot-key").lower()

_cfg: Config | None = None
_dsm: DSM | None = None


def _build_server() -> FastMCP:
    kwargs = dict(
        name="synology-mcp",
        instructions=(
            "Files on the Synology NAS. You have one private folder; '/' is its top. "
            "All paths are relative to it and cannot leave it. "
            "read_file/write_file handle any file type: text as plain text, binary as base64."
        ),
        host=os.environ.get("SYNOLOGY_MCP_HOST", "0.0.0.0"),
        port=int(os.environ.get("SYNOLOGY_MCP_PORT", "8765")),
        streamable_http_path=os.environ.get("SYNOLOGY_MCP_PATH", "/mcp"),
        stateless_http=True,
        json_response=True,
    )
    try:
        # Host-header checks are off: the port is expected to be firewalled to the MCP gateway only.
        from mcp.server.transport_security import TransportSecuritySettings

        kwargs["transport_security"] = TransportSecuritySettings(enable_dns_rebinding_protection=False)
    except ImportError:
        pass
    return FastMCP(**kwargs)


mcp = _build_server()


# ---------- helpers ----------


def _bot(ctx: Context) -> Bot:
    assert _cfg is not None
    request = getattr(ctx.request_context, "request", None)
    key = request.headers.get(KEY_HEADER) if request is not None else None
    bot = _cfg.bot_for_key(key)
    if bot is None:
        log.warning("rejected call: %s", "missing bot key" if not key else "unknown bot key")
        raise ToolError(f"Unauthorized: send a valid bot key in the {KEY_HEADER} header")
    return bot


def _abs(bot: Bot, rel: str | None) -> str:
    """Bot-relative path -> absolute DSM path inside the bot's root. Never escapes the root."""
    rel = (rel or "/").strip()
    if "\x00" in rel or "\\" in rel:
        raise ToolError("Invalid path")
    parts = [p for p in rel.split("/") if p not in ("", ".")]
    if ".." in parts:
        raise ToolError("'..' is not allowed in paths")
    return bot.root + ("/" + "/".join(parts) if parts else "")


def _rel(bot: Bot, absolute: str) -> str:
    if absolute == bot.root:
        return "/"
    if absolute.startswith(bot.root + "/"):
        return absolute[len(bot.root):]
    return absolute  # shouldn't happen; DSM only returns paths under what we asked for


def _not_root(bot: Bot, absolute: str, action: str) -> None:
    if absolute == bot.root:
        raise ToolError(f"Can't {action} your top-level folder")


def _entry(bot: Bot, f: dict) -> dict:
    add = f.get("additional") or {}
    mtime = (add.get("time") or {}).get("mtime")
    return {
        "name": f.get("name"),
        "path": _rel(bot, f.get("path", "")),
        "type": "folder" if f.get("isdir") else "file",
        "size": None if f.get("isdir") else add.get("size"),
        "modified": dt.datetime.fromtimestamp(mtime, dt.timezone.utc).isoformat() if mtime else None,
    }


async def _run(bot: Bot, tool: str, path: str, coro):
    try:
        result = await coro
        log.info("%s %s %s ok", bot.name, tool, path)
        return result
    except DSMError as e:
        log.info("%s %s %s failed: %s", bot.name, tool, path, e)
        raise ToolError(str(e)) from e
    except (ValueError, TimeoutError) as e:
        log.info("%s %s %s failed: %s", bot.name, tool, path, e)
        raise ToolError(str(e)) from e


# ---------- tools ----------


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
async def list_dir(ctx: Context, path: str = "/", offset: int = 0, limit: int = 500) -> dict:
    """List a folder. path is relative to your folder ('/' = top). Use offset/limit to page large folders."""
    bot = _bot(ctx)
    p = _abs(bot, path)
    limit = max(1, min(limit, 2000))
    data = await _run(bot, "list_dir", p, _dsm.list_dir(bot, p, offset, limit))
    return {
        "path": _rel(bot, p),
        "total": data.get("total", 0),
        "offset": data.get("offset", offset),
        "entries": [_entry(bot, f) for f in data.get("files") or []],
    }


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
async def stat(ctx: Context, path: str) -> dict:
    """Get info about one file or folder: type, size, modified time."""
    bot = _bot(ctx)
    p = _abs(bot, path)
    return _entry(bot, await _run(bot, "stat", p, _dsm.stat(bot, p)))


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
async def read_file(
    ctx: Context, path: str, encoding: Literal["auto", "text", "base64"] = "auto"
) -> dict:
    """Read a file of any type.

    encoding: 'auto' (default) returns UTF-8 text when the file is text and base64 otherwise;
    'text' forces text (fails on binary); 'base64' always returns base64.
    The response's 'encoding' field says which one you got.
    """
    bot = _bot(ctx)
    p = _abs(bot, path)
    _not_root(bot, p, "read")
    raw = await _run(bot, "read_file", p, _dsm.download(bot, p))
    if encoding in ("auto", "text"):
        try:
            return {"path": _rel(bot, p), "size": len(raw), "encoding": "text", "content": raw.decode("utf-8")}
        except UnicodeDecodeError:
            if encoding == "text":
                raise ToolError("File is not UTF-8 text; read it with encoding='base64'")
    return {
        "path": _rel(bot, p),
        "size": len(raw),
        "encoding": "base64",
        "content": base64.b64encode(raw).decode("ascii"),
    }


@mcp.tool()
async def write_file(
    ctx: Context,
    path: str,
    content: str,
    encoding: Literal["text", "base64"] = "text",
    overwrite: bool = True,
) -> dict:
    """Create or replace a file of any type. Missing parent folders are created.

    encoding: 'text' writes content as UTF-8; 'base64' decodes content first (use for PDFs, images, etc.).
    overwrite: if false, fails when the file already exists.
    """
    bot = _bot(ctx)
    p = _abs(bot, path)
    _not_root(bot, p, "overwrite")
    if encoding == "base64":
        try:
            data = base64.b64decode(content, validate=True)
        except (binascii.Error, ValueError):
            raise ToolError("content is not valid base64")
    else:
        data = content.encode("utf-8")
    await _run(bot, "write_file", p, _dsm.upload(bot, p, data, overwrite))
    return {"path": _rel(bot, p), "size": len(data), "written": True}


@mcp.tool()
async def make_dir(ctx: Context, path: str) -> dict:
    """Create a folder (and any missing parents)."""
    bot = _bot(ctx)
    p = _abs(bot, path)
    _not_root(bot, p, "create")
    await _run(bot, "make_dir", p, _dsm.make_dir(bot, p))
    return {"path": _rel(bot, p), "created": True}


@mcp.tool()
async def move(ctx: Context, source: str, destination: str, overwrite: bool = False) -> dict:
    """Move and/or rename a file or folder. destination is the full new path, e.g. '/archive/2026/report.pdf'."""
    bot = _bot(ctx)
    src, dst = _abs(bot, source), _abs(bot, destination)
    _not_root(bot, src, "move")
    _not_root(bot, dst, "replace")
    if dst == src or dst.startswith(src + "/"):
        raise ToolError("Destination can't be the source or inside it")

    async def do() -> None:
        src_parent, src_name = posixpath.split(src)
        dst_parent, dst_name = posixpath.split(dst)
        try:
            dst_info = await _dsm.stat(bot, dst)
        except DSMError as e:
            if e.code != 408:
                raise
            dst_info = None
        if dst_info and not overwrite:
            raise DSMError(414, "move")

        if src_name == dst_name:  # plain move, name unchanged
            if not await _dsm.exists(bot, dst_parent):
                await _dsm.make_dir(bot, dst_parent)
            await _dsm.move_into(bot, src, dst_parent, overwrite)
            return

        # The name changes. DSM can't rename onto an existing entry, so an overwritten
        # file is deleted just before the rename; folders are never replaced this way.
        if dst_info and dst_info.get("isdir"):
            raise ValueError("Can't overwrite a folder when the name changes; delete it first")
        current = src
        if src_parent != dst_parent:
            # DSM moves keep the name, so the item lands here first and is renamed after.
            # Refuse if something else already has that name: DSM would skip or overwrite it.
            current = f"{dst_parent}/{src_name}"
            if await _dsm.exists(bot, current):
                raise ValueError(
                    f"Can't move: '{_rel(bot, current)}' already exists in the destination folder. "
                    "Rename the source first, then move it."
                )
            if not await _dsm.exists(bot, dst_parent):
                await _dsm.make_dir(bot, dst_parent)
            await _dsm.move_into(bot, src, dst_parent, False)
        if dst_info:
            await _dsm.delete(bot, dst)
        await _dsm.rename(bot, current, dst_name)

    await _run(bot, "move", f"{src} -> {dst}", do())
    return {"source": _rel(bot, src), "destination": _rel(bot, dst), "moved": True}


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
async def delete(ctx: Context, path: str) -> dict:
    """Delete a file, or a folder and everything in it. This can't be undone from here."""
    bot = _bot(ctx)
    p = _abs(bot, path)
    _not_root(bot, p, "delete")
    await _run(bot, "delete", p, _dsm.delete(bot, p))
    return {"path": _rel(bot, p), "deleted": True}


def main() -> None:
    global _cfg, _dsm
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # httpx logs full URLs at INFO, and DSM download URLs carry the session id
    logging.getLogger("httpx").setLevel(logging.WARNING)
    _cfg = config_mod.load()
    _dsm = DSM(_cfg.nas_url, _cfg.verify_ssl, _cfg.max_file_bytes)
    log.info(
        "synology-mcp starting: %d bot(s) [%s] -> %s",
        len(_cfg.bots), ", ".join(f"{b.name}:{b.root}" for b in _cfg.bots), _cfg.nas_url,
    )
    mcp.run(transport="streamable-http")


if __name__ == "__main__":
    main()
