"""The language each page declares in the first HTML the server sends."""

import json
import os
import subprocess
import sys
from pathlib import Path

# NiceGUI has one global app per process, and its real setup runs only once.
_FIRST_HTML = """
import asyncio, json, sys
from pathlib import Path

import httpx
from nicegui import core

from openscientist.web_app import create_app


async def main() -> None:
    core.loop = asyncio.get_running_loop()
    transport = httpx.ASGITransport(app=create_app(Path(sys.argv[1])))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        print(json.dumps({path: (await client.get(path)).text for path in sys.argv[2:]}))


asyncio.run(main())
"""


def test_the_first_html_of_a_page_declares_its_language(tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, "-c", _FIRST_HTML, str(tmp_path / "jobs"), "/login", "/no-such-page"],
        env=os.environ | {"NICEGUI_STORAGE_PATH": str(tmp_path / "storage")},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    pages = json.loads(result.stdout.splitlines()[-1])
    assert "Page not found" in pages["/no-such-page"]
    for path, html in pages.items():
        assert '<html lang="en-US">' in html, path
