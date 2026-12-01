"""Minimal Synology File Station client with one cached session per bot.

Every call runs as the bot's own DSM user, so DSM's share/folder permissions
are always enforced on top of synology-mcp's own path checks.
"""

from __future__ import annotations

import asyncio
import json
import posixpath
from typing import Any

import httpx

from .config import Bot

# Session problems -> sign in again and retry once
_SESSION_ERRORS = {106, 107, 119}

_ERRORS = {
    # auth
    400: "DSM login failed: wrong username or password",
    401: "DSM account is disabled",
    402: "DSM permission denied (check the user's File Station application permission)",
    403: "DSM account requires 2-step verification; turn it off for bot accounts",
    407: "DSM blocked this IP (Auto Block) or the operation is not permitted",
    # common
    105: "Permission denied",
    106: "DSM session timed out",
    119: "DSM session not found",
    # file station
    408: "No such file or directory",
    409: "Non-supported file system",
    414: "File already exists",
    415: "Disk quota exceeded",
    416: "No space left on device",
    418: "Illegal name or path",
    419: "Illegal file name",
    1100: "Failed to create folder (parent missing or no permission)",
    1101: "Too many folders",
    1800: "Upload failed: no Content-Length",
    1802: "Upload failed: incomplete file",
    1805: "Upload failed: could not write the file",
}


class DSMError(Exception):
    def __init__(self, code: int, where: str):
        self.code = code
        super().__init__(f"{_ERRORS.get(code, 'Synology API error')} (code {code}, {where})")


class DSM:
    def __init__(self, base_url: str, verify_ssl: bool, max_file_bytes: int):
        self.base = base_url
        self.max_file_bytes = max_file_bytes
        self.http = httpx.AsyncClient(verify=verify_ssl, timeout=httpx.Timeout(30, read=120))
        self._sids: dict[str, str] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    # ---------- session ----------

    async def _login(self, bot: Bot) -> str:
        r = await self.http.post(
            f"{self.base}/webapi/auth.cgi",
            data={
                "api": "SYNO.API.Auth",
                "version": "6",
                "method": "login",
                "account": bot.dsm_user,
                "passwd": bot.dsm_password,
                "session": "FileStation",
                "format": "sid",
            },
        )
        body = r.json()
        if not body.get("success"):
            raise DSMError(body.get("error", {}).get("code", 0), "login")
        return body["data"]["sid"]

    async def _sid(self, bot: Bot, refresh: bool = False) -> str:
        lock = self._locks.setdefault(bot.name, asyncio.Lock())
        async with lock:
            if refresh or bot.name not in self._sids:
                self._sids[bot.name] = await self._login(bot)
            return self._sids[bot.name]

    async def _call(self, bot: Bot, api: str, version: int, method: str, **params: Any) -> dict:
        """GET/POST a File Station API, re-logging in once if the session expired."""
        for attempt in (0, 1):
            sid = await self._sid(bot, refresh=attempt == 1)
            data = {"api": api, "version": str(version), "method": method, "_sid": sid}
            data.update({k: _enc(v) for k, v in params.items()})
            r = await self.http.post(f"{self.base}/webapi/entry.cgi", data=data)
            body = r.json()
            if body.get("success"):
                return body.get("data") or {}
            code = _error_code(body)
            if code in _SESSION_ERRORS and attempt == 0:
                continue
            raise DSMError(code, f"{api}.{method}")
        raise AssertionError("unreachable")

    async def _wait_task(self, bot: Bot, api: str, version: int, taskid: str, timeout: float = 300) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            data = await self._call(bot, api, version, "status", taskid=taskid)
            if data.get("finished"):
                if data.get("error"):
                    raise DSMError(_error_code({"error": data["error"]}), f"{api}.status")
                return
            if loop.time() > deadline:
                raise TimeoutError(f"{api} task still running after {timeout:.0f}s")
            await asyncio.sleep(0.5)

    # ---------- operations (all paths are absolute DSM paths) ----------

    async def list_dir(self, bot: Bot, path: str, offset: int, limit: int) -> dict:
        return await self._call(
            bot, "SYNO.FileStation.List", 2, "list",
            folder_path=path, offset=offset, limit=limit,
            sort_by="name", additional=["size", "time", "type"],
        )

    async def stat(self, bot: Bot, path: str) -> dict:
        data = await self._call(
            bot, "SYNO.FileStation.List", 2, "getinfo",
            path=[path], additional=["size", "time", "type"],
        )
        files = data.get("files") or []
        if not files or files[0].get("code"):
            raise DSMError(files[0].get("code", 408) if files else 408, "getinfo")
        return files[0]

    async def exists(self, bot: Bot, path: str) -> bool:
        try:
            await self.stat(bot, path)
            return True
        except DSMError as e:
            if e.code == 408:
                return False
            raise

    async def download(self, bot: Bot, path: str) -> bytes:
        for attempt in (0, 1):
            sid = await self._sid(bot, refresh=attempt == 1)
            params = {
                "api": "SYNO.FileStation.Download", "version": "2", "method": "download",
                "path": path, "mode": "download", "_sid": sid,
            }
            async with self.http.stream("GET", f"{self.base}/webapi/entry.cgi", params=params) as r:
                ctype = r.headers.get("content-type", "")
                if "application/json" in ctype:
                    body = json.loads(await r.aread())
                    code = _error_code(body)
                    if code in _SESSION_ERRORS and attempt == 0:
                        continue
                    raise DSMError(code, "download")
                if r.status_code == 404:
                    raise DSMError(408, "download")
                if r.status_code >= 400:
                    raise ValueError(f"DSM download failed (HTTP {r.status_code})")
                chunks, total = [], 0
                async for chunk in r.aiter_bytes():
                    total += len(chunk)
                    if total > self.max_file_bytes:
                        raise ValueError(f"File is larger than the {self.max_file_bytes // 1048576} MB limit")
                    chunks.append(chunk)
                return b"".join(chunks)
        raise AssertionError("unreachable")

    async def upload(self, bot: Bot, path: str, content: bytes, overwrite: bool) -> None:
        if len(content) > self.max_file_bytes:
            raise ValueError(f"File is larger than the {self.max_file_bytes // 1048576} MB limit")
        if not overwrite and await self.exists(bot, path):
            raise DSMError(414, "upload")
        parent, name = posixpath.split(path)
        for attempt in (0, 1):
            sid = await self._sid(bot, refresh=attempt == 1)
            r = await self.http.post(
                f"{self.base}/webapi/entry.cgi",
                params={"api": "SYNO.FileStation.Upload", "version": "2", "method": "upload", "_sid": sid},
                data={"path": parent, "create_parents": "true", "overwrite": "true" if overwrite else "false"},
                files={"file": (name, content, "application/octet-stream")},
            )
            body = r.json()
            if body.get("success"):
                return
            code = _error_code(body)
            if code in _SESSION_ERRORS and attempt == 0:
                continue
            raise DSMError(code, "upload")

    async def make_dir(self, bot: Bot, path: str) -> None:
        parent, name = posixpath.split(path)
        await self._call(
            bot, "SYNO.FileStation.CreateFolder", 2, "create",
            folder_path=[parent], name=[name], force_parent=True,
        )

    async def delete(self, bot: Bot, path: str) -> None:
        data = await self._call(bot, "SYNO.FileStation.Delete", 2, "start", path=[path], recursive=True)
        await self._wait_task(bot, "SYNO.FileStation.Delete", 2, data["taskid"])

    async def rename(self, bot: Bot, path: str, new_name: str) -> None:
        await self._call(bot, "SYNO.FileStation.Rename", 2, "rename", path=[path], name=[new_name])

    async def move_into(self, bot: Bot, path: str, dest_folder: str, overwrite: bool) -> None:
        data = await self._call(
            bot, "SYNO.FileStation.CopyMove", 3, "start",
            path=[path], dest_folder_path=dest_folder, overwrite=overwrite, remove_src=True,
        )
        await self._wait_task(bot, "SYNO.FileStation.CopyMove", 3, data["taskid"])

    async def aclose(self) -> None:
        await self.http.aclose()


def _enc(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (list, dict)):
        return json.dumps(v)
    return str(v)


def _error_code(body: dict) -> int:
    err = body.get("error") or {}
    code = err.get("code", 0)
    # some File Station errors nest the real code per file
    for sub in err.get("errors") or []:
        if sub.get("code"):
            return int(sub["code"])
    return int(code)
