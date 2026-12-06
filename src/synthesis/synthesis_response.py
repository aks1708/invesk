"""Parse, validate, and adapt synthesis model responses."""

import json
import re
from collections.abc import Mapping
from typing import Any, Final

from src.core.models import Insight, ReportSections
from src.synthesis.synthesis_errors import SynthesisError
from src.synthesis.synthesis_prompt import InsightTarget

_FENCE_RE = re.compile(r"\A```[^\n]*\n(.*)\n```\Z", re.DOTALL)


def _json_object(text: str) -> Mapping[str, Any]:
    """Model text → JSON object, tolerating fences and stray prose."""
    stripped = text.strip()
    fence = _FENCE_RE.match(stripped)
    candidates = [stripped, fence.group(1) if fence else stripped]
    start, end = stripped.find("{"), stripped.rfind("}")
    if start != -1 and end > start:
        candidates.append(stripped[start : end + 1])
    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            return parsed
    raise SynthesisError(
        "the reply was not a single JSON object", error_code="synthesis_failed"
    )


SECTION_KEYS: Final[tuple[str, ...]] = (
    "company_insights",
    "sector_insights",
)
_SOURCE_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"S(\d+)")
_MARKDOWN_URL_LINK_RE: Final[re.Pattern[str]] = re.compile(
    r"\[([^\]]*)\]\(\s*<?https?://[^)]*(?:\)|$)", re.IGNORECASE | re.DOTALL
)
_OPEN_NUMERIC_URL_LINK_RE: Final[re.Pattern[str]] = re.compile(
    r"\[\s*\d+(?:\s*,\s*\d+)*\s*\]\s*\(\s*<?https?://",
    re.IGNORECASE | re.DOTALL,
)
_URL_RE: Final[re.Pattern[str]] = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)


def _plain_insight_body(text: str) -> str:
    """Remove model-added source markup; citations are rendered separately."""
    # A pipe-prefixed source attribution often arrives as a code-styled line.
    text = re.sub(r"(?im)^\s*\|\s*[^\n]*https?://[^\n]*$", "", text)

    def replace_link(match: re.Match[str]) -> str:
        label = match.group(1).strip()
        # Numeric link labels are inline citations; `citations` is authoritative.
        if re.fullmatch(r"\[?\d+(?:\s*,\s*\d+)*\]?", label):
            return ""
        return label

    text = _MARKDOWN_URL_LINK_RE.sub(replace_link, text)
    # Truncated links may lack a closing `)`, so remove their numeric opener.
    text = _OPEN_NUMERIC_URL_LINK_RE.sub("", text)
    text = _URL_RE.sub("", text)
    text = re.sub(r"\s*\[(?:S\d+|\d+(?:\s*,\s*\d+)*)\]", "", text, flags=re.IGNORECASE)
    # A truncated trailing reference can leave only `32,` after its link is gone.
    text = re.sub(r"(?<=[.!?])\s+\d+(?:\s*,\s*\d+)*\s*,?\s*$", "", text)
    text = re.sub(r"`{1,3}", "", text)
    text = re.sub(r"\*\*(.*?)\*\*|__(.*?)__", lambda m: m.group(1) or m.group(2), text, flags=re.DOTALL)
    text = re.sub(r"(?m)^\s{0,3}(?:>\s?|#{1,6}\s+|[-*+]\s+|\d+\.\s+)", "", text)
    # Remove empty link/citation punctuation left around a stripped URL.
    text = re.sub(r"\(\s*\)|\[\s*\]|\(\s*\]", "", text)
    return " ".join(text.split()).strip()


def _validated_insights(
    entries: Any,
    *,
    section: str,
    targets: tuple[InsightTarget, ...],
) -> tuple[Insight, ...]:
    """Map model-written bodies and evidence IDs onto code-owned targets.

    Prompt tokens (`[S<n>]`) use the source's position in the full deduplicated
    NewsItem list. Only tokens for items actually supplied to the model are
    accepted.
    """
    if not isinstance(entries, list):
        raise SynthesisError(f"{section} must be a list", error_code="synthesis_failed")
    if len(entries) != len(targets):
        raise SynthesisError(
            f"{section} must return one body for each supplied target",
            error_code="synthesis_failed",
        )
    targets_by_id = {target.id: target for target in targets}
    validated: dict[str, Insight] = {}
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict) or set(entry) != {"id", "text", "citations"}:
            raise SynthesisError(f"{section}[{index}] has invalid fields", error_code="synthesis_failed")
        target_id, text, citations = (entry.get(key) for key in ("id", "text", "citations"))
        if not isinstance(target_id, str) or target_id not in targets_by_id:
            raise SynthesisError(f"{section}[{index}] has an unknown target id", error_code="synthesis_failed")
        if target_id != targets[index].id:
            raise SynthesisError(f"{section}[{index}] is out of target order", error_code="synthesis_failed")
        if target_id in validated:
            raise SynthesisError(f"{section} repeats target {target_id}", error_code="synthesis_failed")
        if not isinstance(text, str) or not text.strip():
            raise SynthesisError(f"{section}[{index}] has empty or invalid body text", error_code="synthesis_failed")
        clean_text = _plain_insight_body(text)
        if not clean_text:
            raise SynthesisError(f"{section}[{index}] body is empty after source cleanup", error_code="synthesis_failed")
        if not isinstance(citations, list) or not citations:
            raise SynthesisError(f"{section}[{index}] must include citations", error_code="synthesis_failed")
        target = targets_by_id[target_id]
        allowed_source_numbers = set(target.source_numbers)
        numbers: list[int] = []
        for token in citations:
            if not isinstance(token, str) or not _SOURCE_TOKEN_RE.fullmatch(token):
                raise SynthesisError(f"{section}[{index}] has malformed citation {token!r}", error_code="synthesis_failed")
            number = int(token[1:])
            if str(number) != token[1:]:
                raise SynthesisError(f"{section}[{index}] has malformed citation {token}", error_code="synthesis_failed")
            if number not in allowed_source_numbers:
                raise SynthesisError(f"{section}[{index}] has unknown citation {token}", error_code="synthesis_failed")
            numbers.append(number)
        validated[target_id] = Insight(
            target.name, target.weight, clean_text, tuple(dict.fromkeys(numbers))
        )
    if set(validated) != set(targets_by_id):
        raise SynthesisError(f"{section} is missing a target body", error_code="synthesis_failed")
    return tuple(validated[target.id] for target in targets)


def parse_sections(
    text: str,
    *,
    insight_targets: Mapping[str, tuple[InsightTarget, ...]],
) -> ReportSections:
    """Boundary adapter: the model's reply text → validated ReportSections.

    Malformed means: not a JSON object, a missing/empty/non-string section,
    invalid/missing citation tokens. All are `synthesis_failed` — eligible
    for the one corrective retry (FR4).
    """
    data = _json_object(text)
    unexpected = sorted(set(data) - set(SECTION_KEYS))
    if unexpected:
        raise SynthesisError(
            f"unexpected response fields: {', '.join(unexpected)}",
            error_code="synthesis_failed",
        )
    company_insights = _validated_insights(
        data.get("company_insights"),
        section="company_insights",
        targets=insight_targets.get("company_insights", ()),
    )
    sector_insights = _validated_insights(
        data.get("sector_insights"),
        section="sector_insights",
        targets=insight_targets.get("sector_insights", ()),
    )
    return ReportSections(
        company_insights=company_insights,
        sector_insights=sector_insights,
    )


def reply_text(response: Any) -> str | None:
    """ChatResponse → the assistant text, or None when there is none.

    `response.message.content` is the assistant reply; a response without a
    message or text (a stream-less error shape, a test double's stub) yields
    None. The read is guarded — a double may raise, the real client will
    not. None means malformed output, eligible for the FR4 corrective retry.
    """
    try:
        content = getattr(response, "message", None)
        text = getattr(content, "content", None)
    except Exception:
        return None
    return text if isinstance(text, str) and text.strip() else None


def usage_tokens(response: Any) -> tuple[int, int]:
    """response → (prompt_tokens, completion_tokens); 0 when absent.

    The chat endpoint reports `prompt_eval_count` and `eval_count`.
    """
    prompt = getattr(response, "prompt_eval_count", None)
    completion = getattr(response, "eval_count", None)
    return (
        prompt if isinstance(prompt, int) and not isinstance(prompt, bool) else 0,
        completion
        if isinstance(completion, int) and not isinstance(completion, bool)
        else 0,
    )


