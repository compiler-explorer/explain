"""Tests for what the correctness reviewer is shown."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from app.prompt import MAX_ASSEMBLY_LINES
from prompt_testing.reviewer import TRUNCATION_NOTE, CorrectnessReviewer


@pytest.mark.parametrize("lines,truncated", [(MAX_ASSEMBLY_LINES, False), (MAX_ASSEMBLY_LINES + 1, True)])
def test_reviewer_sees_the_listing_the_model_was_sent(monkeypatch, lines, truncated):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    reviewer = CorrectnessReviewer()
    reviewer.review = AsyncMock(return_value={})
    case = {
        "input": {
            "language": "c",
            "compiler": "gcc",
            "code": "int x;",
            "asm": [{"text": f"insn{i}", "source": {"line": 1}} for i in range(lines)],
        }
    }
    asyncio.run(reviewer.review_test_result(case, "explanation"))
    assembly = reviewer.review.call_args.kwargs["assembly"]
    assert assembly.startswith(TRUNCATION_NOTE.format(lines=lines)) == truncated
    assert (f"insn{lines - 1}" in assembly) != truncated
