"""A report written in Chinese, Japanese or Korean prints its own characters in the PDF."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import Response

from openscientist.report.download import report_download_response
from openscientist.report.pdf import render_report_pdf
from tests.cjk_report import assert_cjk_drawn, write_cjk_report


@pytest.mark.requires_weasyprint
def test_cjk_text_is_drawn_with_real_glyphs(tmp_path: Path) -> None:
    write_cjk_report(tmp_path)
    assert_cjk_drawn(render_report_pdf(tmp_path, public_reader=True))


@pytest.mark.requires_weasyprint
@pytest.mark.asyncio
@pytest.mark.parametrize("public_reader", [False, True])
async def test_a_download_renders_over_a_stale_stored_pdf(
    tmp_path: Path, public_reader: bool
) -> None:
    write_cjk_report(tmp_path)
    stale = b"%PDF-1.4 stored before the CJK fonts"
    (tmp_path / "final_report.pdf").write_bytes(stale)
    app = FastAPI()

    @app.get("/report")
    async def report() -> Response:
        return await report_download_response(tmp_path, "report", public_reader=public_reader)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/report")

    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/pdf"
    assert_cjk_drawn(response.content)
    assert (tmp_path / "final_report.pdf").read_bytes() == stale
