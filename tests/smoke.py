"""End-to-end smoke test: real synology-mcp server <-> mock DSM, through an MCP client."""

import asyncio
import base64
import json
import sys

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

URL = "http://127.0.0.1:8765/mcp"
KEY_MAIN, KEY_OTHER = sys.argv[1], sys.argv[2]
failures = 0


def check(label, cond, detail=""):
    global failures
    print(("PASS " if cond else "FAIL ") + label + (f"  [{detail}]" if detail and not cond else ""))
    failures += 0 if cond else 1


async def call(key, tool, **args):
    headers = {"X-Bot-Key": key} if key else {}
    async with streamablehttp_client(URL, headers=headers) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            res = await s.call_tool(tool, args)
            text = res.content[0].text if res.content else ""
            if res.isError:
                return None, text
            return json.loads(text), None


async def main():
    # auth
    _, e = await call(None, "list_dir")
    check("no key rejected", e and "Unauthorized" in e, e)
    _, e = await call("bogus", "list_dir")
    check("wrong key rejected", e and "Unauthorized" in e, e)

    # list root
    d, e = await call(KEY_MAIN, "list_dir")
    check("list root", d is not None and d["path"] == "/", e)

    # text write/read
    d, e = await call(KEY_MAIN, "write_file", path="/notes/a.txt", content="hello world")
    check("write text (creates parent)", d and d["written"], e)
    d, e = await call(KEY_MAIN, "read_file", path="/notes/a.txt")
    check("read text", d and d["encoding"] == "text" and d["content"] == "hello world", e or d)

    # binary
    blob = bytes(range(256)) * 4
    d, e = await call(KEY_MAIN, "write_file", path="/report.pdf",
                      content=base64.b64encode(blob).decode(), encoding="base64")
    check("write binary", d and d["size"] == len(blob), e)
    d, e = await call(KEY_MAIN, "read_file", path="/report.pdf")
    check("read binary as base64", d and d["encoding"] == "base64"
          and base64.b64decode(d["content"]) == blob, e)

    # overwrite protection
    _, e = await call(KEY_MAIN, "write_file", path="/notes/a.txt", content="x", overwrite=False)
    check("overwrite=false refuses existing", e and "414" in e, e)

    # stat / mkdir / move / rename
    d, e = await call(KEY_MAIN, "stat", path="/report.pdf")
    check("stat", d and d["type"] == "file" and d["size"] == len(blob), e)
    d, e = await call(KEY_MAIN, "make_dir", path="/archive/2026")
    check("make_dir nested", d and d["created"], e)
    d, e = await call(KEY_MAIN, "move", source="/report.pdf", destination="/archive/2026/final.pdf")
    check("move + rename", d and d["moved"], e)
    d, e = await call(KEY_MAIN, "list_dir", path="/archive/2026")
    check("moved file present", d and [x["name"] for x in d["entries"]] == ["final.pdf"], e or d)
    d, e = await call(KEY_MAIN, "move", source="/notes/a.txt", destination="/notes/b.txt")
    check("rename in place", d and d["moved"], e)

    # move must not touch an unrelated file that has the source's name in the destination folder
    await call(KEY_MAIN, "write_file", path="/in/x.txt", content="incoming")
    await call(KEY_MAIN, "write_file", path="/out/x.txt", content="bystander")
    _, e = await call(KEY_MAIN, "move", source="/in/x.txt", destination="/out/y.txt")
    check("move refuses name collision in destination folder", e and "already exists" in e, e)
    d, _ = await call(KEY_MAIN, "read_file", path="/out/x.txt")
    check("bystander file untouched", d and d["content"] == "bystander", d)
    d, _ = await call(KEY_MAIN, "read_file", path="/in/x.txt")
    check("source still in place after refusal", d and d["content"] == "incoming", d)

    # overwrite=true with a new name replaces the destination file
    await call(KEY_MAIN, "write_file", path="/out/z.txt", content="old")
    d, e = await call(KEY_MAIN, "move", source="/in/x.txt", destination="/in/w.txt")
    d, e = await call(KEY_MAIN, "move", source="/in/w.txt", destination="/out/z.txt", overwrite=True)
    check("move + rename with overwrite", d and d["moved"], e)
    d, _ = await call(KEY_MAIN, "read_file", path="/out/z.txt")
    check("destination replaced", d and d["content"] == "incoming", d)
    _, e = await call(KEY_MAIN, "move", source="/out/x.txt", destination="/out/z.txt")
    check("rename refuses existing without overwrite", e and "414" in e, e)

    # missing file is an error, not an HTTP error page returned as content
    _, e = await call(KEY_MAIN, "read_file", path="/nope.txt")
    check("read missing file fails", e and "408" in e, e)

    # confinement
    _, e = await call(KEY_MAIN, "read_file", path="/../other/secret.txt")
    check("'..' rejected", e and ".." in e, e)
    d, e = await call(KEY_MAIN, "list_dir", path="/")
    names = [x["name"] for x in (d or {}).get("entries", [])]
    check("can't see other bot's folder", "secret.txt" not in names and "other" not in names, names)
    _, e = await call(KEY_MAIN, "delete", path="/")
    check("can't delete own root", e and "top-level" in e, e)
    d, e = await call(KEY_OTHER, "read_file", path="/secret.txt")
    check("other bot reads its own file", d and d["content"] == "other bot's data", e)
    d, e = await call(KEY_OTHER, "list_dir", path="/")
    check("other bot doesn't see the first bot's files",
          d and "notes" not in [x["name"] for x in d["entries"]], e or d)

    # session expiry -> transparent re-login
    httpx.post("http://127.0.0.1:5999/_expire")
    d, e = await call(KEY_MAIN, "list_dir", path="/notes")
    check("auto re-login after session expiry (106/119)", d and d["entries"][0]["name"] == "b.txt", e or d)

    # delete
    d, e = await call(KEY_MAIN, "delete", path="/archive")
    check("delete folder recursively", d and d["deleted"], e)
    _, e = await call(KEY_MAIN, "stat", path="/archive/2026/final.pdf")
    check("deleted file gone", e and "408" in e, e)

    print(f"\n{'ALL PASSED' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


asyncio.run(main())
