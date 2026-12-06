"""Structured synthesis response validation."""
import json

import pytest

from _synthesis_support import Insight, ReportSections, SynthesisError, parse_sections, raw_sections


def test_parse_sections_returns_structured_insights_and_maps_tokens():
    sections = parse_sections(
        raw_sections(),
        source_numbers={"url1": 1},
    )
    assert sections == ReportSections(
        company_insights=(Insight("Balfour Beatty PLC", "1%", "Balfour Beatty won a contract and its order book is full.", (1,)),),
        sector_insights=(Insight("Industrials", "12%", "Construction demand is expected to keep rising.", (1,)),),
    )


def test_parse_sections_removes_all_source_tokens_from_text():
    data = json.loads(raw_sections())
    data["company_insights"][0]["text"] += " Growth is accelerating [S1]."
    parsed = parse_sections(json.dumps(data), source_numbers={"url1": 1})
    assert "[S1]" not in parsed.company_insights[0].text
    assert parsed.company_insights[0].citations == (1,)
@pytest.mark.parametrize("bad", [[], ["S99"], ["S01"], ["Sx"]])
def test_parse_sections_rejects_empty_or_untrusted_citations(bad):
    data = json.loads(raw_sections())
    data["company_insights"][0]["citations"] = bad
    with pytest.raises(SynthesisError):
        parse_sections(json.dumps(data), source_numbers={"url1": 1})


@pytest.mark.parametrize("text", ["", "no json", "{not json"])
def test_parse_sections_rejects_malformed_responses(text):
    with pytest.raises(SynthesisError):
        parse_sections(text)
