"""What a job has recorded, read a page or a few ids at a time, so that no
answer grows with the job."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import ColumnElement, Select, SQLColumnExpression, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from openscientist.database.models.analysis_log import AnalysisLog, AnalysisLogOutput
from openscientist.database.models.feedback_history import FeedbackHistory
from openscientist.database.models.finding import Finding
from openscientist.database.models.hypothesis import Hypothesis
from openscientist.database.models.iteration_summary import IterationSummary
from openscientist.database.models.literature import Literature
from openscientist.database.paging import count_rows
from openscientist.database.search import contains
from openscientist.knowledge_state import HYPOTHESIS_STATUSES

Kind = Literal["findings", "hypotheses", "literature", "summaries", "feedback", "runs"]

RUN_ACTIONS = ("execute_code", "read_document", "parse_alphafold_confidence", "run_phenix_tool")
RUN_STATUSES = ("succeeded", "failed")

PAGE_LINES = 50
OVERVIEW_LINES = 5
LINE_CHARS = 160
FIELD_CHARS = 10_000
DETAILS_CHARS = 45_000
MOST_IDS = 50

type _Recorded = (
    Finding | Hypothesis | Literature | IterationSummary | FeedbackHistory | AnalysisLog
)


@dataclass(frozen=True)
class _Kind[M: _Recorded]:
    """How one kind of record is numbered, filtered and written out."""

    label: str
    prefix: str
    model: type[M]
    searched: tuple[SQLColumnExpression[str | None], ...]
    line: Callable[[M, int], str]
    details: Callable[[M, int, AnalysisLogOutput | None], list[str]]
    scope: tuple[ColumnElement[bool], ...] = ()
    statuses: tuple[str, ...] = ()
    status_filter: Callable[[str], ColumnElement[bool]] | None = None
    numbered_by_iteration: bool = False

    def ident(self, number: int) -> str:
        """The id the agent sees for the record numbered ``number``."""
        if self.prefix in ("I", "O"):
            return f"{self.prefix}{number}"
        return f"{self.prefix}{number:03d}"


def _json_text(column: SQLColumnExpression[object], *path: str) -> ColumnElement[str | None]:
    return func.jsonb_extract_path_text(column, *path)


def _flat(text: object) -> str:
    """``text`` on one line, cut to fit an index line."""
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= LINE_CHARS else f"{flat[: LINE_CHARS - 1].rstrip()}…"


def _cut(text: object) -> str:
    value = str(text or "")
    if len(value) <= FIELD_CHARS:
        return value
    return f"{value[:FIELD_CHARS]}\n[cut at {FIELD_CHARS:,} of {len(value):,} characters]"


def _field(label: str, text: object) -> list[str]:
    value = _cut(text)
    if not value:
        return []
    return [f"{label}:", value] if "\n" in value else [f"{label}: {value}"]


def _mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _finding_line(finding: Finding, number: int) -> str:
    return f"F{number:03d} · iteration {finding.iteration} · {_flat(finding.text)}"


def _finding_details(finding: Finding, number: int, _: AnalysisLogOutput | None) -> list[str]:
    data = _mapping(finding.data)
    lines = [
        f"## F{number:03d} · iteration {finding.iteration}",
        *_field("Title", finding.text),
        *_field("Evidence", data.get("evidence")),
        *_field("Interpretation", data.get("biological_interpretation")),
    ]
    citations = [_mapping(citation) for citation in data.get("citations") or []]
    if citations:
        lines.append("Citations:")
    for citation in citations:
        status = citation.get("validation_status", "unchecked")
        snippet = _cut(citation.get("snippet"))
        lines.append(f'- PMID {citation.get("pmid", "?")} [{status}]: "{snippet}"')
        if citation.get("explanation"):
            lines.append(f"  Explanation: {_cut(citation['explanation'])}")
    if plots := data.get("plots"):
        lines.append(f"Figures: {', '.join(map(str, plots))}")
    return lines


def _hypothesis_line(hypothesis: Hypothesis, number: int) -> str:
    return (
        f"H{number:03d} [{hypothesis.status}] · iteration {hypothesis.iteration} · "
        f"{_flat(hypothesis.text)}"
    )


def _hypothesis_details(
    hypothesis: Hypothesis, number: int, _: AnalysisLogOutput | None
) -> list[str]:
    heading = (
        f"## H{number:03d} [{hypothesis.status}] · proposed in iteration {hypothesis.iteration}"
    )
    if hypothesis.tested_at_iteration is not None:
        heading += f", tested in iteration {hypothesis.tested_at_iteration}"
    result = _mapping(_mapping(hypothesis.supporting_evidence).get("result"))
    return [
        heading,
        *_field("Statement", hypothesis.text),
        *_field("Result", result.get("summary")),
        *_field("p-value", result.get("p_value")),
        *_field("Effect size", result.get("effect_size")),
        *_field("Conclusion", result.get("conclusion")),
    ]


def _paper_line(paper: Literature, number: int) -> str:
    pmid = _mapping(paper.extra_metadata).get("pmid") or "?"
    return f"L{number:03d} · PMID {pmid} · iteration {paper.iteration} · {_flat(paper.title)}"


def _paper_details(paper: Literature, number: int, _: AnalysisLogOutput | None) -> list[str]:
    extra = _mapping(paper.extra_metadata)
    return [
        f"## L{number:03d} · PMID {extra.get('pmid') or '?'} · iteration {paper.iteration}",
        *_field("Title", paper.title),
        *_field("Authors", paper.authors),
        *_field("Year", paper.year),
        *_field("Found by the search", extra.get("search_query")),
        *_field("Abstract", paper.abstract),
    ]


def _summary_line(summary: IterationSummary, number: int) -> str:
    return f"I{number} · {_flat(summary.strapline or summary.summary_text)}"


def _summary_details(
    summary: IterationSummary, number: int, _: AnalysisLogOutput | None
) -> list[str]:
    return [
        f"## I{number}",
        *_field("Strapline", summary.strapline),
        *_field("Summary", summary.summary_text),
    ]


def _feedback_line(feedback: FeedbackHistory, number: int) -> str:
    return f"O{number} · after iteration {feedback.iteration} · {_flat(feedback.feedback_text)}"


def _feedback_details(
    feedback: FeedbackHistory, number: int, _: AnalysisLogOutput | None
) -> list[str]:
    submitted = feedback.created_at.strftime("%Y-%m-%d %H:%M UTC")
    return [
        f"## O{number} · after iteration {feedback.iteration} · {submitted}",
        *_field("Feedback", feedback.feedback_text),
    ]


def _run_tool(run: AnalysisLog) -> str:
    language = _mapping(run.input_data).get("language")
    if run.action_type == "execute_code" and language:
        return f"execute_code {language}"
    return run.action_type


def _run_line(run: AnalysisLog, number: int) -> str:
    outcome = RUN_STATUSES[0] if run.success else RUN_STATUSES[1]
    return (
        f"R{number:03d} · iteration {run.iteration} · {_run_tool(run)} · {outcome} · "
        f"{_flat(run.description)}"
    )


def _run_details(run: AnalysisLog, number: int, output: AnalysisLogOutput | None) -> list[str]:
    outcome = RUN_STATUSES[0] if run.success else RUN_STATUSES[1]
    heading = f"## R{number:03d} · iteration {run.iteration} · {_run_tool(run)} · {outcome}"
    if run.duration_seconds is not None:
        heading += f" · {run.duration_seconds:.1f}s"
    inputs = _mapping(run.input_data)
    input_files = inputs.get("input_files")
    plots = inputs.get("plots")
    return [
        heading,
        *_field("Description", run.description),
        *_field("File", inputs.get("file_path")),
        *_field("Tool", inputs.get("tool_name")),
        *_field("Input files", ", ".join(map(str, input_files)) if input_files else None),
        *_field("Code", inputs.get("code")),
        *_field("Output", output.output if output else None),
        *_field("Error", output.error if output else None),
        *_field("Traceback", output.traceback if output else None),
        *_field("Figures", ", ".join(map(str, plots)) if plots else None),
    ]


# A registry of kinds over different models, each typed by its own model.
_KINDS: dict[str, _Kind[Any]] = {
    "findings": _Kind(
        label="Findings",
        prefix="F",
        model=Finding,
        searched=(
            Finding.text,
            _json_text(Finding.data, "evidence"),
            _json_text(Finding.data, "biological_interpretation"),
        ),
        line=_finding_line,
        details=_finding_details,
    ),
    "hypotheses": _Kind(
        label="Hypotheses",
        prefix="H",
        model=Hypothesis,
        searched=(
            Hypothesis.text,
            Hypothesis.status,
            _json_text(Hypothesis.supporting_evidence, "result", "summary"),
            _json_text(Hypothesis.supporting_evidence, "result", "conclusion"),
        ),
        line=_hypothesis_line,
        details=_hypothesis_details,
        statuses=HYPOTHESIS_STATUSES,
        status_filter=lambda status: Hypothesis.status == status,
    ),
    "literature": _Kind(
        label="Literature",
        prefix="L",
        model=Literature,
        searched=(
            Literature.title,
            Literature.abstract,
            _json_text(Literature.extra_metadata, "pmid"),
        ),
        line=_paper_line,
        details=_paper_details,
    ),
    "summaries": _Kind(
        label="Iteration summaries",
        prefix="I",
        model=IterationSummary,
        searched=(IterationSummary.strapline, IterationSummary.summary_text),
        line=_summary_line,
        details=_summary_details,
        numbered_by_iteration=True,
    ),
    "feedback": _Kind(
        label="Owner feedback",
        prefix="O",
        model=FeedbackHistory,
        searched=(FeedbackHistory.feedback_text,),
        line=_feedback_line,
        details=_feedback_details,
    ),
    "runs": _Kind(
        label="Runs",
        prefix="R",
        model=AnalysisLog,
        searched=(
            AnalysisLog.description,
            _json_text(AnalysisLog.input_data, "code"),
            AnalysisLogOutput.output,
            AnalysisLogOutput.error,
        ),
        line=_run_line,
        details=_run_details,
        scope=(AnalysisLog.action_type.in_(RUN_ACTIONS),),
        statuses=RUN_STATUSES,
        status_filter=lambda status: AnalysisLog.success.is_(status == RUN_STATUSES[0]),
    ),
}
_BY_PREFIX = {kind.prefix: kind for kind in _KINDS.values()}
_ID = re.compile(r"([FHLIOR])0*(\d+)")


def _numbered(kind: _Kind[Any], job_uuid: UUID) -> tuple[Select[Any], ColumnElement[int]]:
    """The job's records of ``kind`` with the number in their id, which counts
    them in the order they were recorded."""
    model = kind.model
    if kind.numbered_by_iteration:
        number: ColumnElement[int] = model.iteration
        statement = select(model, number).where(model.job_id == job_uuid)
    else:
        numbers = (
            select(
                model.id,
                func.row_number().over(order_by=(model.created_at, model.id)).label("number"),
            )
            .where(model.job_id == job_uuid, *kind.scope)
            .subquery()
        )
        number = numbers.c.number
        statement = select(model, number).join(numbers, numbers.c.id == model.id)
    if model is AnalysisLog:
        statement = statement.outerjoin(
            AnalysisLogOutput, AnalysisLogOutput.analysis_log_id == AnalysisLog.id
        )
    return statement, number


def _filtered(
    kind: _Kind[Any], statement: Select[Any], iteration: int | None, status: str, words: list[str]
) -> Select[Any]:
    if iteration is not None:
        statement = statement.where(kind.model.iteration == iteration)
    if status and kind.status_filter is not None:
        statement = statement.where(kind.status_filter(status))
    if words:
        text = func.concat_ws(" ", *kind.searched)
        statement = statement.where(*(contains(text, word) for word in words))
    return statement


async def _page(
    session: AsyncSession,
    kind: _Kind[Any],
    job_uuid: UUID,
    *,
    iteration: int | None,
    status: str,
    words: list[str],
    cursor: int,
    limit: int,
) -> tuple[list[str], int]:
    """The index lines of one page of ``kind`` from ``cursor``, and how many
    records match in all."""
    statement, number = _numbered(kind, job_uuid)
    statement = _filtered(kind, statement, iteration, status, words)
    total = await count_rows(session, statement)
    if cursor >= total:
        return [], total
    rows = await session.execute(statement.order_by(number).offset(cursor).limit(limit))
    return [kind.line(record, record_number) for record, record_number in rows.tuples()], total


def _refusal(
    kind: str | None,
    ids: Sequence[str],
    iteration: int | None,
    status: str,
    query: str,
    cursor: int,
) -> str | None:
    """Why the arguments cannot be applied together, if they cannot."""
    if ids:
        if kind is not None or iteration is not None or status or query or cursor:
            return (
                "❌ Give ids alone, since kind, iteration, status, query and cursor "
                "narrow a listing."
            )
        if len(ids) > MOST_IDS:
            return f"❌ Ask for at most {MOST_IDS} ids at a time."
        for raw in ids:
            if not _ID.fullmatch(raw.strip().upper()):
                return f"❌ Unknown id '{raw}'. Ids look like F003, H002, L041, I4, O1 or R017."
        return None
    if kind is not None and kind not in _KINDS:
        return f"❌ Unknown kind '{kind}'. Use one of: {', '.join(_KINDS)}."
    if cursor < 0:
        return "❌ cursor starts at 0."
    if cursor and kind is None:
        return "❌ cursor pages one kind, so give kind as well."
    if iteration is not None and iteration < 1:
        return "❌ iteration starts at 1."
    if status:
        filters = " and ".join(
            f"{name} ({', '.join(spec.statuses)})" for name, spec in _KINDS.items() if spec.statuses
        )
        if kind is None or not _KINDS[kind].statuses:
            return f"❌ status filters one kind, {filters}."
        statuses = _KINDS[kind].statuses
        if status not in statuses:
            return f"❌ Unknown status '{status}' for {kind}. Use one of: {', '.join(statuses)}."
    return None


async def _overview(
    session: AsyncSession, job_uuid: UUID, iteration: int | None, words: list[str]
) -> str:
    """The first index lines of every kind, with how many records each holds."""
    filtered = iteration is not None or bool(words)
    parts: list[str] = []
    recorded = 0
    for name, kind in _KINDS.items():
        lines, total = await _page(
            session,
            kind,
            job_uuid,
            iteration=iteration,
            status="",
            words=words,
            cursor=0,
            limit=OVERVIEW_LINES,
        )
        recorded += total
        if filtered and not total:
            continue
        parts.append(f"## {kind.label}: {total}")
        parts.extend(lines)
        if total > len(lines):
            parts.append(f'({total - len(lines)} more with kind="{name}" and cursor={len(lines)})')
    if not recorded:
        return "Nothing recorded matches these filters." if filtered else "Nothing recorded yet."
    return "\n".join(parts)


async def _listing(
    session: AsyncSession,
    kind: _Kind[Any],
    job_uuid: UUID,
    *,
    iteration: int | None,
    status: str,
    words: list[str],
    cursor: int,
) -> str:
    lines, total = await _page(
        session,
        kind,
        job_uuid,
        iteration=iteration,
        status=status,
        words=words,
        cursor=cursor,
        limit=PAGE_LINES,
    )
    if not total:
        filtered = iteration is not None or status or words
        return (
            "Nothing recorded matches these filters."
            if filtered
            else f"No {kind.label.lower()} recorded yet."
        )
    if not lines:
        return f"{kind.label}: nothing past cursor {cursor}, {total} in all."
    end = cursor + len(lines)
    parts = [f"{kind.label} {cursor + 1}–{end} of {total}", *lines]
    if end < total:
        parts.append(f"Next page: cursor={end}")
    return "\n".join(parts)


async def _details(session: AsyncSession, job_uuid: UUID, ids: Sequence[str]) -> str:
    """The full record of each id, in the order asked, as many as fit the
    answer, naming the ids left out."""
    wanted: dict[str, tuple[_Kind[Any], int]] = {}
    for raw in ids:
        match = _ID.fullmatch(raw.strip().upper())
        if match:
            kind = _BY_PREFIX[match[1]]
            wanted.setdefault(kind.ident(int(match[2])), (kind, int(match[2])))
    found: dict[str, str] = {}
    for kind in _KINDS.values():
        numbers = [number for wanted_kind, number in wanted.values() if wanted_kind is kind]
        if not numbers:
            continue
        statement, number = _numbered(kind, job_uuid)
        if kind.model is AnalysisLog:
            statement = statement.add_columns(AnalysisLogOutput)
        rows = await session.execute(statement.where(number.in_(numbers)))
        for row in rows.tuples():
            output = row[2] if kind.model is AnalysisLog else None
            text = "\n".join(kind.details(row[0], row[1], output))
            if len(text) > DETAILS_CHARS:
                text = f"{text[:DETAILS_CHARS]}\n[cut at {DETAILS_CHARS:,} characters]"
            found[kind.ident(row[1])] = text

    shown: list[str] = []
    missing: list[str] = []
    withheld: list[str] = []
    used = 0
    for ident in wanted:
        rendered = found.get(ident)
        if rendered is None:
            missing.append(ident)
        elif withheld or (shown and used + len(rendered) > DETAILS_CHARS):
            withheld.append(ident)
        else:
            shown.append(rendered)
            used += len(rendered)
    if missing:
        shown.append(f"Not recorded: {', '.join(missing)}")
    if withheld:
        shown.append(
            f"Not shown, to keep this answer under {DETAILS_CHARS:,} characters: "
            f"{', '.join(withheld)}. Ask for them again."
        )
    return "\n\n".join(shown)


async def read_recorded(
    session: AsyncSession,
    job_uuid: UUID,
    *,
    kind: str | None = None,
    ids: Sequence[str] = (),
    iteration: int | None = None,
    status: str = "",
    query: str = "",
    cursor: int = 0,
) -> str:
    """The answer of ``read_knowledge_state`` for the job ``job_uuid``."""
    if refusal := _refusal(kind, ids, iteration, status, query, cursor):
        return refusal
    if ids:
        return await _details(session, job_uuid, ids)
    words = query.split()
    if kind is None:
        return await _overview(session, job_uuid, iteration, words)
    return await _listing(
        session,
        _KINDS[kind],
        job_uuid,
        iteration=iteration,
        status=status,
        words=words,
        cursor=cursor,
    )
