"""PubMed, job ID and skill name badge rendering for the web app."""

import html
import re
from collections.abc import Callable

from nicegui import ui

# The report has no Tailwind and styles ``pubmed-badge`` and ``pubmed-icon`` in ``report.css``.
PUBMED_BADGE_CLASSES = (
    "pubmed-badge mx-0.5 inline-flex items-center rounded border border-[#326599] bg-[#e8f4f8] "
    "py-px pr-1.5 pl-1 text-[0.85em] font-medium whitespace-nowrap text-[#326599] no-underline "
    "[transition:background-color_0.2s] [&:hover]:bg-[#cce5ed]"
)
PUBMED_ICON_CLASSES = "pubmed-icon mr-[3px]"

JOB_ID_BADGE_CLASSES = (
    "inline-flex cursor-pointer items-center rounded border border-[#9ca3af] bg-gray-100 px-2 "
    "py-0.5 font-[ui-monospace,SFMono-Regular,Menlo,Monaco,Consolas,monospace] text-[0.8em] "
    "font-medium whitespace-nowrap text-[#374151] no-underline "
    "[transition:background-color_0.2s,border-color_0.2s] "
    "[&:hover]:border-[#6b7280] [&:hover]:bg-gray-200 [&:hover]:text-[#111827]"
)
JOB_ID_BADGE_ICON = (
    '<svg class="mr-1 fill-current" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" '
    'width="14" height="14">'
    '<path d="M20 6h-4V4c0-1.1-.9-2-2-2h-4c-1.1 0-2 .9-2 2v2H4c-1.1 0-2 .9-2 2v12c0 1.1.9 2 2 2h16c1.1 0 2-.9 2-2V8c0-1.1-.9-2-2-2zm-6 0h-4V4h4v2z"/>'
    "</svg>"
)


def render_skill_name_slot() -> str:
    """Quasar slot template rendering skill names as links to the detail page."""
    return r"""
        <q-td :props="props">
            <a
                class="os-table-link font-medium text-[#0891b2]"
                :href="'/skill/' + encodeURIComponent(props.row.category) + '/' + encodeURIComponent(props.row.slug)"
            >
                {{ props.row.name }}
            </a>
            <div v-if="props.row.description" class="text-caption text-grey-7 line-clamp-1 max-w-[400px]">
                {{ props.row.description }}
            </div>
        </q-td>
    """


def _get_pubmed_badge_html(pmid: str) -> str:
    """HTML for a PubMed badge with logo, PMID and a new-tab link."""
    url = f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/"
    tooltip = f"Visit PubMed page for PMID {pmid}"

    pubmed_icon = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16" '
        f'width="14" height="14" class="{PUBMED_ICON_CLASSES}">'
        '<rect x="1" y="1" width="14" height="14" rx="2" fill="#326599"/>'
        '<text x="8" y="12" text-anchor="middle" '
        'font-size="11px" font-weight="bold" font-family="Arial,sans-serif" fill="white">'
        "P</text></svg>"
    )

    return (
        f'<a href="{url}" rel="noopener noreferrer" '
        f'title="{tooltip}" class="{PUBMED_BADGE_CLASSES}">'
        f"{pubmed_icon}{html.escape(pmid)}</a>"
    )


def register_badge_head_html() -> None:
    """Register the badges' click handlers and the table link CSS in the app-wide page head.

    Call exactly once at app bootstrap. ``add_head_html(shared=True)`` appends
    to a process-global string, so repeated calls accumulate the block instead
    of deduplicating.
    """
    ui.add_head_html(
        """
        <style>
        .os-table-link:hover {
            text-decoration: underline;
        }
        .os-table-link:focus-visible {
            outline: 2px solid #0891b2;
            outline-offset: 2px;
        }
        </style>
        <script>
        // Make all PubMed links open in new tab (event delegation)
        if (!window._pubmedClickHandlerAdded) {
            window._pubmedClickHandlerAdded = true;
            document.addEventListener('click', function(e) {
                var link = e.target.closest('.pubmed-badge');
                if (link) {
                    e.preventDefault();
                    window.open(link.href, '_blank', 'noopener,noreferrer');
                }
            });
        }
        // Make job ID badges navigate on click (event delegation)
        if (!window._jobIdClickHandlerAdded) {
            window._jobIdClickHandlerAdded = true;
            document.addEventListener('click', function(e) {
                var badge = e.target.closest('[data-job-id]');
                if (badge) {
                    e.preventDefault();
                    window.location.href = '/job/' + badge.dataset.jobId;
                }
            });
        }
        </script>
        """,
        shared=True,
    )


def _get_job_id_badge_html(job_id: str, truncate: bool = True) -> str:
    """HTML for a job ID badge. ``truncate`` shows only the last 8 characters."""
    display_id = job_id[-8:] if truncate and len(job_id) > 8 else job_id
    tooltip = f"View job {job_id}"

    return (
        f'<span class="{JOB_ID_BADGE_CLASSES}" data-job-id="{html.escape(job_id)}" '
        f'title="{tooltip}">'
        f"{JOB_ID_BADGE_ICON}{html.escape(display_id)}</span>"
    )


def render_job_id_badge(job_id: str, truncate: bool = True) -> None:
    """Render a job ID as a badge linking to the job detail page."""
    badge_html = _get_job_id_badge_html(job_id, truncate)
    ui.html(badge_html)


def render_pmid_badge(pmid: str) -> None:
    """Render a standalone PMID as a clickable PubMed badge.

    For PMIDs embedded in text, use ``render_text_with_pmid_links``.
    """
    badge_html = _get_pubmed_badge_html(pmid)
    ui.html(badge_html)


def render_text_with_pmid_links(
    text: str,
    text_classes: str = "text-sm text-gray-700",
) -> None:
    """Render text with PMID references converted to clickable PubMed badges.

    Supports ``PMID:`` and ``PMID`` prefixes with single or comma-separated PMIDs.
    """
    if not text:
        return

    # 5-8 digits avoids matching years (e.g. 2025) as PMIDs
    pattern = re.compile(r"(PMID[:\s]+)(\d{5,8}(?:\s*,\s*\d{5,8})*)", re.IGNORECASE)

    result_parts = []
    last_end = 0

    for match in pattern.finditer(text):
        if match.start() > last_end:
            result_parts.append(html.escape(text[last_end : match.start()]))

        # group(2) holds the PMIDs. The prefix is dropped since badges are self-explanatory
        pmid_list = match.group(2)

        pmids = [p.strip() for p in pmid_list.split(",")]
        pmid_badges = [_get_pubmed_badge_html(pmid) for pmid in pmids]
        result_parts.append(" ".join(pmid_badges))

        last_end = match.end()

    if last_end < len(text):
        result_parts.append(html.escape(text[last_end:]))

    html_content = "".join(result_parts)
    ui.html(f'<p class="{text_classes} m-0 wrap-anywhere">{html_content}</p>')


def transform_pmid_references(text: str, wrap: Callable[[str], str] = str) -> str:
    """Transform PMID references in text to clickable badge HTML.

    Surrounding text is not HTML-escaped. Only call on content rendered as
    markdown/HTML. ``wrap`` receives each badge and returns what to put in the
    text for it.
    """
    if not text:
        return text

    # 5-8 digits avoids matching years (e.g. 2025) as PMIDs.
    # The lookbehind skips matches inside markdown links [text](url)
    pattern = re.compile(r"(?<!\[)(PMID[:\s]+)(\d{5,8}(?:\s*,\s*\d{5,8})*)", re.IGNORECASE)

    def replace_pmid(match: re.Match[str]) -> str:
        pmid_list = match.group(2)
        pmids = [p.strip() for p in pmid_list.split(",")]
        badges = [wrap(_get_pubmed_badge_html(pmid)) for pmid in pmids]
        return " ".join(badges)

    return pattern.sub(replace_pmid, text)
