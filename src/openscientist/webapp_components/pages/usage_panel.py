"""The admin Usage tab, histograms of the scheduler window refreshed while the page is open."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta

from nicegui import ui

from openscientist.admin.usage import Usage, load_usage
from openscientist.admin.usage_histograms import Histogram, usage_histograms
from openscientist.admin_settings import AdminSettingsValues, current_admin_settings
from openscientist.webapp_components.components.banners import render_alert_banner
from openscientist.webapp_components.utils import session_checked_timer
from openscientist.webapp_components.utils.permissions import AdminAccess, admin_access

logger = logging.getLogger(__name__)

REFRESH_SECONDS = 30

# Draws every chart onto one white canvas, two per row under a heading, and
# downloads it as a PNG.
_DOWNLOAD_ALL_JS = """
(async (ids, heading, fileName) => {
  const scale = 2, pad = 24 * scale, headingHeight = 40 * scale, columns = 2;
  const images = await Promise.all(ids.map((id) => new Promise((resolve, reject) => {
    const image = new Image();
    image.onload = () => resolve(image);
    image.onerror = reject;
    image.src = getElement(id).chart.getDataURL({type: "png", pixelRatio: scale,
      backgroundColor: "#fff", excludeComponents: ["toolbox"]});
  })));
  const width = Math.max(...images.map((image) => image.width));
  const height = Math.max(...images.map((image) => image.height));
  const rows = Math.ceil(images.length / columns);
  const canvas = document.createElement("canvas");
  canvas.width = columns * width + (columns + 1) * pad;
  canvas.height = headingHeight + rows * height + (rows + 1) * pad;
  const context = canvas.getContext("2d");
  context.fillStyle = "#fff";
  context.fillRect(0, 0, canvas.width, canvas.height);
  context.fillStyle = "#222";
  context.font = `${16 * scale}px sans-serif`;
  context.fillText(heading, pad, pad + 16 * scale);
  images.forEach((image, index) => {
    const column = index % columns, row = Math.floor(index / columns);
    context.drawImage(image, pad + column * (width + pad),
      headingHeight + pad + row * (height + pad));
  });
  const blob = await new Promise((resolve) => canvas.toBlob(resolve, "image/png"));
  const link = document.createElement("a");
  link.href = URL.createObjectURL(blob);
  link.download = fileName;
  link.click();
  URL.revokeObjectURL(link.href);
})
"""


def chart_options(histogram: Histogram, now: datetime) -> dict[str, object]:
    """The ECharts options of one histogram read at ``now``, with a button that
    downloads it as a PNG."""
    return {
        "title": {
            "text": histogram.title,
            "subtext": histogram.note,
            "left": "center",
            "textStyle": {"fontSize": 14},
        },
        "tooltip": {"trigger": "axis", "axisPointer": {"type": "shadow"}},
        "toolbox": {
            "right": 0,
            "top": 0,
            "feature": {
                "saveAsImage": {
                    "title": "Download PNG",
                    "name": f"openscientist-{histogram.key}-{now:%Y%m%d-%H%M}",
                    "pixelRatio": 2,
                    "backgroundColor": "#fff",
                }
            },
        },
        "legend": {"bottom": 0, "type": "scroll"},
        "grid": {"top": 64, "bottom": 64, "left": 12, "right": 12, "containLabel": True},
        "xAxis": {
            "type": "category",
            "data": histogram.categories,
            "name": histogram.x_name,
            "nameLocation": "middle",
            "nameGap": 44,
            "axisLabel": {"interval": 0, "rotate": 30, "fontSize": 10},
        },
        "yAxis": {"type": "value", "name": histogram.y_name},
        "series": [
            {
                "name": name,
                "type": "bar",
                "data": values,
                **({"stack": "all"} if histogram.stacked else {}),
            }
            for name, values in histogram.series.items()
        ],
        # On a phone the note wraps, the plot starts below it, and axis labels
        # that would collide are dropped.
        "media": [
            {
                "query": {"maxWidth": 447},
                "option": {
                    "title": {"subtextStyle": {"width": 220, "overflow": "break"}},
                    "grid": {"top": 100},
                    "xAxis": {"axisLabel": {"hideOverlap": True}},
                },
            }
        ],
    }


async def _read(access: AdminAccess) -> tuple[Usage, AdminSettingsValues] | None:
    """The usage of the scheduler window, or None when it cannot be read."""
    try:
        admin = await current_admin_settings()
        async with access.session() as session:
            usage = await load_usage(
                session,
                now=datetime.now(UTC),
                window=timedelta(hours=admin.scheduler_window_hours),
                executor_timeout_seconds=admin.executor_timeout_seconds,
            )
    except Exception:
        logger.exception("Failed to read the usage for the Usage tab")
        return None
    return usage, admin


async def render_usage_panel(page_user_id: str) -> None:
    """Render the Usage tab. Every tick rechecks the caller's admin rights, and
    the first tick without them stops the timer."""
    access = await admin_access()
    if access is None:
        return
    with ui.row().classes("w-full items-center justify-between"):
        caption = ui.label().classes("text-sm text-gray-600")
        download = ui.button("Download all", icon="download").props("flat dense")
    failure = ui.column().classes("w-full")
    grid = ui.element("div").classes(
        "w-full grid gap-4 grid-cols-[repeat(auto-fill,minmax(min(28rem,100%),1fr))]"
    )
    charts: dict[str, ui.echart] = {}
    # The heading and file name of the last good read, for the all-charts download.
    shown = {"heading": "", "file": ""}

    def show(read: tuple[Usage, AdminSettingsValues] | None) -> None:
        failure.clear()
        if read is None:
            with failure:
                render_alert_banner(
                    title="Error",
                    message="The usage could not be read. Check server logs.",
                    severity="error",
                )
            download.set_enabled(bool(charts))
            return
        usage, admin = read
        caption.set_text(
            f"The last {admin.scheduler_window_hours:g} h, the scheduler window. "
            f"Updated {usage.now:%H:%M:%S} UTC, every {REFRESH_SECONDS} s."
        )
        shown["heading"] = (
            f"OpenScientist usage over the {admin.scheduler_window_hours:g} h "
            f"to {usage.now:%Y-%m-%d %H:%M} UTC"
        )
        shown["file"] = f"openscientist-usage-{usage.now:%Y%m%d-%H%M}.png"
        for histogram in usage_histograms(usage, admin):
            options = chart_options(histogram, usage.now)
            chart = charts.get(histogram.key)
            if chart is None:
                with grid:
                    charts[histogram.key] = (
                        ui.echart(options)
                        .classes("w-full")
                        .style("height: 22rem")
                        .props(f'data-histogram="{histogram.key}"')
                    )
            else:
                chart.options.clear()
                chart.options.update(options)
                chart.update()
        download.set_enabled(True)

    def download_all() -> None:
        ids = [chart.id for chart in charts.values()]
        ui.run_javascript(
            f"{_DOWNLOAD_ALL_JS}({json.dumps(ids)}, "
            f"{json.dumps(shown['heading'])}, {json.dumps(shown['file'])})"
        )

    download.on_click(download_all)
    show(await _read(access))

    async def guarded_refresh() -> None:
        tick_access = await admin_access()
        if tick_access is None:
            timer.deactivate()
            return
        show(await _read(tick_access))

    timer = session_checked_timer(REFRESH_SECONDS, guarded_refresh, page_user_id)
