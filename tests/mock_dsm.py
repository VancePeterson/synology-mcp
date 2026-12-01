"""Tiny in-memory fake of the DSM File Station API, for local testing only."""

import json
import posixpath
import secrets
import time

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

USERS = {"bot-utilities": "pw-util", "bot-other": "pw-other"}
WRITE_ROOT = {"bot-utilities": "/bots/utilities", "bot-other": "/bots/other"}
FS: dict[str, bytes | None] = {"/bots": None, "/bots/utilities": None, "/bots/other": None,
                               "/bots/other/secret.txt": b"other bot's data"}
SIDS: dict[str, str] = {}
TASKS: dict[str, dict] = {}
STATS = {"logins": 0}


def ok(data=None):
    return JSONResponse({"success": True, "data": data or {}})


def err(code):
    return JSONResponse({"success": False, "error": {"code": code}})


def can_read(user, path):
    root = WRITE_ROOT[user]
    return path == "/bots" or path == root or path.startswith(root + "/")


def can_write(user, path):
    root = WRITE_ROOT[user]
    return path.startswith(root + "/")


def arr(v):
    try:
        x = json.loads(v)
        return x if isinstance(x, list) else [x]
    except Exception:
        return [v]


def info(path):
    d = FS[path] is None
    return {"name": posixpath.basename(path), "path": path, "isdir": d,
            "additional": {"size": 0 if d else len(FS[path]), "time": {"mtime": int(time.time())}}}


async def auth(request: Request):
    f = await request.form()
    if USERS.get(f.get("account")) != f.get("passwd"):
        return err(400)
    sid = secrets.token_hex(8)
    SIDS[sid] = f["account"]
    STATS["logins"] += 1
    return ok({"sid": sid})


async def entry(request: Request):
    q = dict(request.query_params)
    if request.method == "POST":
        form = await request.form()
        q.update({k: v for k, v in form.items() if not hasattr(v, "read")})
        upload = form.get("file")
    else:
        upload = None
    user = SIDS.get(q.get("_sid", ""))
    if not user:
        return err(119)
    api, method = q.get("api"), q.get("method")

    if api == "SYNO.FileStation.List" and method == "list":
        p = q["folder_path"]
        if p not in FS or FS[p] is not None:
            return err(408)
        if not can_read(user, p):
            return err(407)
        kids = sorted(k for k in FS if posixpath.dirname(k) == p)
        if p == "/bots":
            kids = [k for k in kids if can_read(user, k)]  # hidden subfolders
        return ok({"total": len(kids), "offset": 0, "files": [info(k) for k in kids]})

    if api == "SYNO.FileStation.List" and method == "getinfo":
        out = []
        for p in arr(q["path"]):
            out.append(info(p) if p in FS and can_read(user, p) else {"path": p, "code": 408})
        return ok({"files": out})

    if api == "SYNO.FileStation.Download":
        p = q["path"]
        if p not in FS or FS[p] is None:
            return Response("<html>404 Not Found</html>", status_code=404, media_type="text/html")
        if not can_read(user, p):
            return err(407)
        return Response(FS[p], media_type="application/octet-stream")

    if api == "SYNO.FileStation.Upload":
        parent = q["path"]
        if not can_write(user, parent + "/x"):
            return err(407)
        name = upload.filename
        target = f"{parent}/{name}"
        if target in FS and q.get("overwrite") != "true":
            return err(414)
        parts = parent.split("/")
        for i in range(2, len(parts) + 1):
            FS.setdefault("/".join(parts[:i]), None)
        FS[target] = await upload.read()
        return ok()

    if api == "SYNO.FileStation.CreateFolder":
        parent, name = arr(q["folder_path"])[0], arr(q["name"])[0]
        target = f"{parent}/{name}"
        if not can_write(user, target):
            return err(1100)
        parts = target.split("/")
        for i in range(2, len(parts) + 1):
            FS.setdefault("/".join(parts[:i]), None)
        return ok({"folders": [info(target)]})

    if api == "SYNO.FileStation.Delete" and method == "start":
        p = arr(q["path"])[0]
        if not can_write(user, p):
            return err(407)
        for k in [k for k in FS if k == p or k.startswith(p + "/")]:
            del FS[k]
        tid = secrets.token_hex(4)
        TASKS[tid] = {"finished": True}
        return ok({"taskid": tid})

    if api == "SYNO.FileStation.Rename":
        p, name = arr(q["path"])[0], arr(q["name"])[0]
        new = f"{posixpath.dirname(p)}/{name}"
        if not can_write(user, p) or not can_write(user, new):
            return err(407)
        if new in FS:
            return err(414)
        for k in sorted([k for k in FS if k == p or k.startswith(p + "/")]):
            FS[new + k[len(p):]] = FS.pop(k)
        return ok()

    if api == "SYNO.FileStation.CopyMove" and method == "start":
        p, dest = arr(q["path"])[0], q["dest_folder_path"]
        new = f"{dest}/{posixpath.basename(p)}"
        if not can_write(user, p) or not can_write(user, new):
            return err(407)
        if new in FS and q.get("overwrite") != "true":
            pass  # overwrite=false: DSM skips existing names without an error
        else:
            for k in sorted([k for k in FS if k == p or k.startswith(p + "/")]):
                FS[new + k[len(p):]] = FS.pop(k)
        tid = secrets.token_hex(4)
        TASKS[tid] = {"finished": True}
        return ok({"taskid": tid})

    if method == "status":
        return ok(TASKS.get(q["taskid"], {"finished": True}))

    return err(102)


async def expire(request: Request):
    SIDS.clear()
    return ok()


app = Starlette(routes=[
    Route("/webapi/auth.cgi", auth, methods=["POST"]),
    Route("/webapi/entry.cgi", entry, methods=["GET", "POST"]),
    Route("/_expire", expire, methods=["POST"]),
])
