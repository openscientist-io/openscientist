"""Tests for knowledge_state module."""

import pytest

from openscientist.database.models.job import Job
from openscientist.knowledge_state import KnowledgeState
from openscientist.knowledge_state_db import sanitize_for_json


@pytest.fixture
def ks() -> KnowledgeState:
    """Create a fresh KnowledgeState for testing."""
    return KnowledgeState(
        job_id="test_job",
        research_question="What drives metabolite X?",
        max_iterations=20,
    )


class TestKnowledgeStateInit:
    """Tests for initialization."""

    def test_initial_iteration_is_one(self, ks):
        assert ks.data["iteration"] == 1

    def test_config_stored(self, ks):
        cfg = ks.data["config"]
        assert cfg["job_id"] == "test_job"
        assert cfg["research_question"] == "What drives metabolite X?"
        assert cfg["max_iterations"] == 20

    def test_empty_collections(self, ks):
        assert ks.data["hypotheses"] == []
        assert ks.data["findings"] == []
        assert ks.data["literature"] == []
        assert ks.data["analysis_log"] == []
        assert ks.data["iteration_summaries"] == []
        assert ks.data["feedback_history"] == []


class TestHypotheses:
    """Tests for hypothesis CRUD."""

    def test_add_hypothesis_returns_id(self, ks):
        hid = ks.add_hypothesis("X correlates with Y")
        assert hid == "H001"

    def test_sequential_ids(self, ks):
        h1 = ks.add_hypothesis("First")
        h2 = ks.add_hypothesis("Second")
        h3 = ks.add_hypothesis("Third")
        assert h1 == "H001"
        assert h2 == "H002"
        assert h3 == "H003"

    def test_hypothesis_initial_status(self, ks):
        ks.add_hypothesis("Test hyp")
        hyp = ks.data["hypotheses"][0]
        assert hyp["status"] == "pending"
        assert hyp["proposed_by"] == "agent"
        assert hyp["iteration_proposed"] == 1

    def test_update_hypothesis(self, ks):
        hid = ks.add_hypothesis("Test hyp")
        ks.update_hypothesis(hid, {"status": "supported", "result": {"p": 0.01}})
        hyp = ks.data["hypotheses"][0]
        assert hyp["status"] == "supported"
        assert hyp["result"]["p"] == 0.01

    def test_update_nonexistent_raises(self, ks):
        with pytest.raises(ValueError, match="not found"):
            ks.update_hypothesis("H999", {"status": "rejected"})


class TestFindings:
    """Tests for finding CRUD."""

    def test_add_finding_returns_id(self, ks):
        fid = ks.add_finding("Discovery 1", "p < 0.01, d = 0.8")
        assert fid == "F001"

    def test_sequential_finding_ids(self, ks):
        f1 = ks.add_finding("First", "evidence1")
        f2 = ks.add_finding("Second", "evidence2")
        assert f1 == "F001"
        assert f2 == "F002"

    def test_finding_optional_fields(self, ks):
        ks.add_finding(
            "Discovery",
            "evidence",
            supporting_hypotheses=["H001"],
            literature_support=["L001"],
            plots=["plot_1.png"],
        )
        finding = ks.data["findings"][0]
        assert finding["supporting_hypotheses"] == ["H001"]
        assert finding["literature_support"] == ["L001"]
        assert finding["plots"] == ["plot_1.png"]

    def test_finding_defaults(self, ks):
        ks.add_finding("Discovery", "evidence")
        finding = ks.data["findings"][0]
        assert finding["supporting_hypotheses"] == []
        assert finding["plots"] == []
        assert finding["citations"] == []

    def test_finding_with_citations(self, ks):
        ks.add_literature("12345678", "A Paper", "mHTT aggregates were observed in 89% of neurons")
        ks.add_finding(
            "HTT aggregation",
            "p < 0.001",
            citations=[
                {
                    "pmid": "12345678",
                    "snippet": "mHTT aggregates were observed in 89% of neurons",
                    "explanation": "Demonstrates aggregation",
                }
            ],
        )
        finding = ks.data["findings"][0]
        assert len(finding["citations"]) == 1
        assert finding["citations"][0]["validation_status"] == "verified"
        assert finding["citations"][0]["pmid"] == "12345678"

    def test_finding_without_citations_backwards_compatible(self, ks):
        ks.add_finding("Old finding", "some evidence")
        finding = ks.data["findings"][0]
        assert finding["citations"] == []


class TestValidateCitation:
    """Tests for citation validation."""

    def test_verified_exact_match(self, ks):
        ks.add_literature("111", "Paper", "The protein was detected in all samples.")
        result = ks.validate_citation({"pmid": "111", "snippet": "detected in all samples"})
        assert result["validation_status"] == "verified"

    def test_verified_normalized(self, ks):
        ks.add_literature("222", "Paper", "The  protein\nwas   detected.")
        result = ks.validate_citation({"pmid": "222", "snippet": "the protein was detected."})
        assert result["validation_status"] == "verified_normalized"

    def test_mismatch(self, ks):
        ks.add_literature("333", "Paper", "The protein was detected.")
        result = ks.validate_citation({"pmid": "333", "snippet": "completely unrelated text"})
        assert result["validation_status"] == "mismatch"

    def test_unchecked_pmid_not_found(self, ks):
        result = ks.validate_citation({"pmid": "999", "snippet": "some text"})
        assert result["validation_status"] == "unchecked"

    def test_normalized_strips_trailing_punctuation(self, ks):
        """Snippet missing trailing period + has a case difference."""
        ks.add_literature("555", "Paper", "The Pathway is active in neurons.")
        result = ks.validate_citation(
            {"pmid": "555", "snippet": "the pathway is active in neurons"}
        )
        assert result["validation_status"] == "verified_normalized"

    def test_normalized_strips_leading_punctuation(self, ks):
        """Snippet includes quotes that aren't in the abstract text."""
        ks.add_literature("666", "Paper", "She noted the pathway is active in her review.")
        result = ks.validate_citation({"pmid": "666", "snippet": '"the Pathway is active"'})
        assert result["validation_status"] == "verified_normalized"

    def test_empty_snippet_is_mismatch(self, ks):
        ks.add_literature("444", "Paper", "Some abstract text.")
        result = ks.validate_citation({"pmid": "444", "snippet": ""})
        assert result["validation_status"] == "mismatch"


class TestLiterature:
    """Tests for literature reference tracking."""

    def test_add_literature_returns_id(self, ks):
        lid = ks.add_literature("12345", "A paper", "Abstract text")
        assert lid == "L001"

    def test_literature_fields(self, ks):
        ks.add_literature(
            pmid="99999",
            title="Important paper",
            abstract="We found...",
            relevance_to=["H001"],
            search_query="metabolomics hypothermia",
        )
        lit = ks.data["literature"][0]
        assert lit["pmid"] == "99999"
        assert lit["relevance_to"] == ["H001"]
        assert lit["search_query"] == "metabolomics hypothermia"


class TestAnalysisLog:
    """Tests for analysis logging."""

    def test_log_analysis_basic(self, ks):
        ks.log_analysis("execute_code", code="print('hi')", output="hi")
        assert len(ks.data["analysis_log"]) == 1
        entry = ks.data["analysis_log"][0]
        assert entry["action"] == "execute_code"
        assert entry["code"] == "print('hi')"
        assert entry["iteration"] == 1

    def test_log_analysis_extra_kwargs(self, ks):
        ks.log_analysis("search_pubmed", query="cancer", results=5)
        entry = ks.data["analysis_log"][0]
        assert entry["query"] == "cancer"
        assert entry["results"] == 5


class TestIterationSummaries:
    """Tests for iteration summary tracking."""

    def test_add_summary(self, ks):
        ks.add_iteration_summary(1, "Explored the data", strapline="Data exploration")
        [entry] = ks.data["iteration_summaries"]
        assert (entry["iteration"], entry["summary"], entry["strapline"]) == (
            1,
            "Explored the data",
            "Data exploration",
        )

    def test_update_existing_summary(self, ks):
        ks.add_iteration_summary(1, "First version")
        ks.add_iteration_summary(1, "Updated version", strapline="Second take")
        [entry] = ks.data["iteration_summaries"]
        assert (entry["summary"], entry["strapline"]) == ("Updated version", "Second take")


class TestFeedback:
    """Tests for scientist feedback system."""

    def test_add_and_get_feedback(self, ks):
        ks.add_feedback("Focus on pathway X", after_iteration=3)
        result = ks.get_feedback_for_iteration(4)  # feedback for iter 4 = after iter 3
        assert result == "Focus on pathway X"

    def test_no_feedback_returns_none(self, ks):
        assert ks.get_feedback_for_iteration(1) is None

    def test_multiple_feedback_returns_latest(self, ks):
        ks.add_feedback("First note", after_iteration=2)
        ks.add_feedback("Second note", after_iteration=2)
        result = ks.get_feedback_for_iteration(3)
        assert result == "Second note"


class TestGetSummary:
    """Tests for the text summary generation."""

    def test_includes_research_question(self, ks):
        summary = ks.get_summary()
        assert "What drives metabolite X?" in summary

    def test_includes_iteration(self, ks):
        summary = ks.get_summary()
        assert "Iteration 1" in summary

    def test_counts_each_kind_and_each_hypothesis_status(self, ks):
        ks.add_finding("Key discovery", "p=0.001")
        ks.add_hypothesis("X causes Y")
        hid = ks.add_hypothesis("Bad idea")
        ks.update_hypothesis(hid, {"status": "rejected", "result": {"conclusion": "No effect"}})
        ks.add_literature("1", "A paper", "An abstract")
        ks.add_iteration_summary(1, "Looked at X", "X")
        ks.add_feedback("Try Y", after_iteration=1)
        summary = ks.get_summary()
        assert "- Findings: 1\n" in summary
        assert (
            "- Hypotheses: 2 (1 pending, 0 testing, 0 supported, 0 partially supported, "
            "1 rejected, 0 inconclusive)\n"
        ) in summary
        assert "- Papers: 1\n" in summary
        assert "- Iteration summaries: 1\n" in summary
        assert "- Owner feedback: 1\n" in summary
        for recorded in ("Key discovery", "X causes Y", "Bad idea", "A paper", "Try Y"):
            assert recorded not in summary

    def test_keeps_its_size_as_the_job_grows(self, ks):
        small = len(ks.get_summary())
        for number in range(60):
            ks.add_finding(f"Finding {number}", "p=0.01")
            ks.add_hypothesis(f"Hypothesis {number}")
        for number in range(2000):
            ks.add_literature(str(number), f"Paper {number}", "An abstract")
        for iteration in range(1, 21):
            ks.add_iteration_summary(iteration, "Summary", "Strapline")
            ks.add_feedback("Feedback", after_iteration=iteration)
        assert len(ks.get_summary()) <= small + 10

    def test_data_section_states_only_what_setup_records(self, ks):
        """Setup records file names, type and size, never sample or feature
        counts, so the summary must not claim them as unknown."""
        ks.set_data_summary({"files": ["data.csv"], "file_type": "csv", "file_size_mb": 1.5})
        summary = ks.get_summary()
        assert "data.csv" in summary
        assert "Samples:" not in summary
        assert "Features:" not in summary


class TestVersionInfo:
    """The version stamp is written to the job by the discovery run, not by the
    knowledge state."""

    async def test_saving_the_state_keeps_the_recorded_version_stamp(self, ks, db_session):
        recorded = {"agent_harness": "omp", "agent_harness_version": "17.4.0"}
        job = Job(
            research_question="What drives metabolite X?", status="running", version_info=recorded
        )
        db_session.add(job)
        await db_session.commit()

        await ks.save_to_database(str(job.id), session=db_session)
        await db_session.refresh(job)

        assert job.version_info == recorded


class TestAgentStatus:
    """Tests for agent status management."""

    def test_set_agent_status(self, ks):
        ks.set_agent_status("Analyzing data distribution")
        assert ks.data["agent_status"] == "Analyzing data distribution"
        assert ks.data["agent_status_updated_at"] is not None


class TestSanitizeForJson:
    """Tests for the sanitize_for_json helper."""

    def test_nan_replaced_with_none(self):
        assert sanitize_for_json(float("nan")) is None

    def test_inf_replaced_with_none(self):
        assert sanitize_for_json(float("inf")) is None

    def test_neg_inf_replaced_with_none(self):
        assert sanitize_for_json(float("-inf")) is None

    def test_normal_float_unchanged(self):
        assert sanitize_for_json(3.14) == 3.14

    def test_zero_unchanged(self):
        assert sanitize_for_json(0.0) == 0.0

    def test_non_float_types_unchanged(self):
        assert sanitize_for_json(42) == 42
        assert sanitize_for_json("hello") == "hello"
        assert sanitize_for_json(True) is True
        assert sanitize_for_json(None) is None

    def test_nan_in_list(self):
        result = sanitize_for_json([1.0, float("nan"), 3.0])
        assert result == [1.0, None, 3.0]

    def test_nan_in_dict(self):
        result = sanitize_for_json({"a": float("nan"), "b": 2.0})
        assert result == {"a": None, "b": 2.0}

    def test_deeply_nested(self):
        data = {"groups": [{"values": [float("nan"), float("inf"), 1.5]}]}
        result = sanitize_for_json(data)
        assert result == {"groups": [{"values": [None, None, 1.5]}]}

    def test_none_passthrough(self):
        assert sanitize_for_json(None) is None

    def test_empty_containers(self):
        assert sanitize_for_json({}) == {}
        assert sanitize_for_json([]) == []


class TestGetReportOutline:
    """Tests for get_report_outline() — used by the report-writing agent."""

    def test_includes_short_abstract_in_full(self, ks):
        abstract = "A short grounding abstract."
        ks.add_literature("12345678", "My Paper Title", abstract)
        outline = ks.get_report_outline()
        assert abstract in outline

    def test_includes_full_abstract_within_budget(self, ks):
        # With ample budget, a long abstract is included in full (no truncation).
        abstract = "A" * 2000
        ks.add_literature("12345678", "My Paper Title", abstract)
        outline = ks.get_report_outline(budget_chars=100_000)
        assert abstract in outline

    def test_omits_abstracts_past_budget_with_note(self, ks):
        # A broad literature search must not overflow: abstracts are included in
        # full until the budget is reached, then the rest are omitted with a note.
        for i in range(60):
            ks.add_literature(f"{1000000 + i}", f"Paper {i}", "Z" * 2000)
        outline = ks.get_report_outline(budget_chars=8000)
        abstract_text = "".join(line for line in outline.splitlines() if "Z" in line)
        # Roughly the budget's worth of abstracts (plus one straddling paper).
        assert len(abstract_text) < 8000 + 2000 + 200
        assert "omitted to fit the model context" in outline
        # Every paper is still listed by title (only abstracts are bounded).
        assert "Paper 0" in outline and "Paper 59" in outline

    def test_larger_budget_includes_more_abstracts(self, ks):
        for i in range(60):
            ks.add_literature(f"{2000000 + i}", f"Paper {i}", "Z" * 2000)
        small = ks.get_report_outline(budget_chars=8000).count("Abstract:")
        large = ks.get_report_outline(budget_chars=200_000).count("Abstract:")
        assert large > small
        assert large == 60  # 200k budget fits all 60 x 2000-char abstracts

    def test_includes_literature_titles_and_pmids(self, ks):
        ks.add_literature("99999999", "Some Important Paper", "abstract text")
        outline = ks.get_report_outline()
        assert "Some Important Paper" in outline
        assert "PMID: 99999999" in outline

    def test_omits_abstract_line_when_empty(self, ks):
        ks.add_literature("11111111", "No Abstract Paper", "")
        outline = ks.get_report_outline()
        assert "No Abstract Paper" in outline
        assert "Abstract:" not in outline

    def test_includes_findings_and_hypotheses(self, ks):
        ks.add_finding("Important Discovery", "p < 0.001")
        ks.add_hypothesis("X causes Y")
        outline = ks.get_report_outline()
        assert "Important Discovery" in outline
        assert "X causes Y" in outline

    def test_includes_finding_citations(self, ks):
        ks.add_literature("55555555", "Cited Paper", "relevant abstract text here")
        ks.add_finding(
            "A Finding",
            "p = 0.01",
            citations=[
                {
                    "pmid": "55555555",
                    "snippet": "relevant abstract text here",
                    "explanation": "Supports the finding directly",
                }
            ],
        )
        outline = ks.get_report_outline()
        assert "PMID:55555555" in outline
        assert "relevant abstract text here" in outline
        assert "Supports the finding directly" in outline
        assert "[verified]" in outline

    def test_omits_abstracts_for_cited_papers(self, ks):
        ks.add_literature("77777777", "Cited Paper", "This abstract should be omitted")
        ks.add_literature("88888888", "Uncited Paper", "This abstract should appear")
        ks.add_finding(
            "A Finding",
            "evidence",
            citations=[{"pmid": "77777777", "snippet": "This abstract", "explanation": "test"}],
        )
        outline = ks.get_report_outline()
        # Cited paper's abstract should NOT appear in the literature section
        assert "Abstract: This abstract should be omitted" not in outline
        # Uncited paper's abstract SHOULD appear
        assert "Abstract: This abstract should appear" in outline

    def test_report_outline_counts_every_outcome(self, ks):
        for status in ("supported", "partially_supported", "rejected", "inconclusive", "testing"):
            ks.update_hypothesis(ks.add_hypothesis(f"Stub {status}"), {"status": status})
        outline = ks.get_report_outline()
        assert (
            "- 5 hypotheses (1 supported, 1 partially supported, 1 rejected, 1 inconclusive)"
            in outline
        )

    def test_report_outline_evidence_included(self, ks):
        ks.add_finding("My Finding", "p < 0.001, d = 0.8")
        outline = ks.get_report_outline()
        assert "Statistical evidence: p < 0.001, d = 0.8" in outline

    def test_includes_hypothesis_results_and_conclusions(self, ks):
        hid = ks.add_hypothesis("X causes Y")
        ks.update_hypothesis(
            hid,
            {
                "status": "supported",
                "result": {
                    "summary": "X raised Y in every replicate",
                    "p_value": "0.003",
                    "effect_size": "d = 1.2",
                    "conclusion": "X drives Y",
                },
            },
        )
        outline = ks.get_report_outline()
        assert "X raised Y in every replicate" in outline
        assert "0.003" in outline
        assert "d = 1.2" in outline
        assert "X drives Y" in outline

    def test_includes_finding_interpretations(self, ks):
        ks.add_finding("Y rises", "p < 0.01")
        ks.data["findings"][-1]["biological_interpretation"] = "X activates the Y pathway"
        assert "X activates the Y pathway" in ks.get_report_outline()

    def test_includes_full_iteration_summaries(self, ks):
        summary = "Loaded the data, ran a PCA and found that PC1 separates treated samples. " * 4
        ks.add_iteration_summary(1, summary, strapline="PCA separates treatment")
        outline = ks.get_report_outline()
        assert "PCA separates treatment" in outline
        assert summary.strip() in outline

    def test_includes_the_data_files(self, ks):
        ks.set_data_summary(
            {"files": ["expr.csv", "meta.csv"], "file_type": "csv", "file_size_mb": 1.5}
        )
        outline = ks.get_report_outline()
        assert "expr.csv" in outline
        assert "meta.csv" in outline
        assert "1.5 MB" in outline

    def test_run_facts_take_their_room_from_the_abstracts(self, ks):
        for i in range(10):
            ks.add_literature(f"{3000000 + i}", f"Paper {i}", "Z" * 1000)
        without_facts = ks.get_report_outline(budget_chars=8000).count("Abstract:")
        ks.add_finding("Y rises", "p < 0.01")
        ks.data["findings"][-1]["biological_interpretation"] = "I" * 4000
        with_facts = ks.get_report_outline(budget_chars=8000)
        assert "I" * 4000 in with_facts
        assert with_facts.count("Abstract:") < without_facts

    def test_summaries_fall_back_to_straplines_when_the_facts_alone_overflow(self, ks):
        ks.add_iteration_summary(1, "S" * 9000, strapline="First look at the data")
        ks.add_finding("Y rises", "p < 0.01")
        ks.data["findings"][-1]["biological_interpretation"] = "X activates the Y pathway"
        outline = ks.get_report_outline(budget_chars=8000)
        assert "First look at the data" in outline
        assert "S" * 9000 not in outline
        assert "X activates the Y pathway" in outline


class TestToDict:
    """Tests for raw dict access."""

    def test_returns_data_dict(self, ks):
        d = ks.to_dict()
        assert isinstance(d, dict)
        assert "config" in d
        assert "hypotheses" in d
