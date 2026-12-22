"""Prompt management for the explain service.

This module contains the Prompt class which handles all prompt-related logic,
including loading templates, preparing data, and generating messages for Claude.
"""

import json
import re
from itertools import pairwise
from pathlib import Path, PureWindowsPath
from typing import Any

from ruamel.yaml import YAML

from app.explain_api import ExplainRequest

# Constants from explain.py that are needed for data preparation
MAX_ASSEMBLY_LINES = 300  # Maximum number of assembly lines to process

# Character budgets for the input we hand to Claude, since a few pathological
# long lines (or a large source file) can get past the line limit. These put a
# hard ceiling on input size, and so on cost, before the API call.
MAX_CODE_LENGTH = 10000  # 10K chars should be enough for most source files
MAX_ASM_LENGTH = 20000  # 20K chars for assembly output

# When a listing is cut, longer lines than this (embedded data, mostly) are too.
MAX_CUT_LINE_LENGTH = 1000

# How a function starts, for each style of listing. The first style found in a listing is the one used, as LLVM IR and
# Go have labels inside functions that look like other compilers' function names.
FUNCTION_STARTS = [
    re.compile(r"define\s"),  # LLVM IR
    re.compile(r"TEXT\s"),  # Go
    # An unindented label, unless compiler-local (`.L3:`, `$LN5@f:`) or a comment (`# %bb.0:`); or MSVC's `f PROC`.
    re.compile(r"[^\s.$#;/@].*(:(\s+[#;/@!].*)?$|\sPROC\b)"),
]

# Minimum max_tokens that's safe to pair with extended thinking. Below this,
# adaptive thinking can consume the whole budget on complex inputs and leave
# nothing for the visible response.
MIN_MAX_TOKENS_WITH_THINKING = 4096


class Prompt:
    """Manages prompt templates and generates messages for Claude API."""

    def __init__(self, config: dict[str, Any] | Path):
        """Initialize the Prompt with configuration.

        Args:
            config: Either a dict with the configuration, or a Path to a YAML file
        """
        if isinstance(config, Path):
            yaml = YAML(typ="safe")
            with config.open(encoding="utf-8") as f:
                self.config = yaml.load(f)
        else:
            self.config = config

        # Extract model configuration
        self.model = self.config["model"]["name"]
        self.max_tokens = self.config["model"]["max_tokens"]
        # Only pre-5 models accept temperature; unset means don't send one.
        self.temperature = self.config["model"].get("temperature")
        # Optional thinking config, e.g. {"type": "adaptive"} or
        # {"type": "between_tools"}. When set, `temperature` is never sent.
        self.thinking = self.config["model"].get("thinking")
        # Optional effort level ("low" | "medium" | "high" | "xhigh" | "max").
        # Controls the model's reasoning/token spend; unset means the API
        # default (high). Sent as output_config: {effort: ...}.
        self.effort = self.config["model"].get("effort")
        if self.effort is not None and self.effort not in ("low", "medium", "high", "xhigh", "max"):
            raise ValueError(f"invalid model.effort {self.effort!r}")
        if self.thinking and self.max_tokens < MIN_MAX_TOKENS_WITH_THINKING:
            # Adaptive thinking happily consumes the entire token budget on
            # complex inputs and leaves nothing for the visible text block.
            # Fail loudly here rather than silently returning empty responses.
            raise ValueError(
                f"max_tokens={self.max_tokens} is too low for thinking; "
                f"use at least {MIN_MAX_TOKENS_WITH_THINKING} when model.thinking is set."
            )

        # Extract prompt templates
        self.system_prompt_template = self.config["system_prompt"]
        self.user_prompt_template = self.config["user_prompt"]
        self.assistant_prefill = self.config["assistant_prefill"]

        # Extract metadata
        self.audience_levels = self.config["audience_levels"]
        self.explanation_types = self.config["explanation_types"]

    def get_audience_metadata(self, audience: str, for_explanation: str | None = None) -> dict[str, str]:
        """Get metadata for an audience level (and optionally an explanation type)."""
        return self.get_audience_metadata_from_dict(self.config, audience, for_explanation)

    def get_explanation_metadata(self, explanation: str) -> dict[str, str]:
        """Get metadata for an explanation type."""
        return self.explanation_types[explanation]

    @classmethod
    def get_audience_metadata_from_dict(
        cls, prompt_dict: dict[str, Any], audience: str, for_explanation: str | None = None
    ) -> dict[str, str]:
        """Get audience metadata from a prompt dict structure (for use by prompt_advisor).

        This is a class method version of get_audience_metadata that works with
        raw prompt dictionaries instead of Prompt instances.
        """
        if "audience_levels" not in prompt_dict:
            return {}

        audience_metadata = prompt_dict["audience_levels"].get(audience, {})

        if for_explanation and "explanation_types" in prompt_dict:
            explanation_config = prompt_dict["explanation_types"].get(for_explanation, {})
            if "audience_levels" in explanation_config:
                explanation_audience = explanation_config["audience_levels"].get(audience, {})
                if explanation_audience:
                    # Merge base audience metadata with explanation-specific overrides
                    audience_metadata = {**audience_metadata, **explanation_audience}

        return audience_metadata

    @classmethod
    def has_audience_override(cls, prompt_dict: dict[str, Any], explanation: str, audience: str) -> bool:
        """Check if an explanation type has audience-specific overrides."""
        return (
            "explanation_types" in prompt_dict
            and explanation in prompt_dict["explanation_types"]
            and "audience_levels" in prompt_dict["explanation_types"][explanation]
            and audience in prompt_dict["explanation_types"][explanation]["audience_levels"]
        )

    # Note: In the future, prompt_advisor may need the ability to create new
    # explanation-specific audience overrides (like we did manually for haiku).
    # This would involve adding new audience_levels sections within explanation_types.

    @staticmethod
    def _truncate_chars(text: str, max_chars: int) -> str:
        """Hard-cap a string to max_chars, leaving a visible marker if cut."""
        if len(text) <= max_chars:
            return text
        omitted = len(text) - max_chars
        return f"{text[:max_chars]}\n... ({omitted} characters truncated) ..."

    @staticmethod
    def split_functions(asm_items: list[dict]) -> list[range]:
        """Split a listing into ranges of line indices, one per function.

        Anything before the first function gets a range of its own.
        """
        for style in FUNCTION_STARTS:
            starts = [i for i, item in enumerate(asm_items) if style.match(item["text"])]
            if starts:
                break
        return [range(start, end) for start, end in pairwise([0, *starts, len(asm_items)]) if start < end]

    @staticmethod
    def _is_library_source(source: dict, multi_file: bool) -> bool:
        """Whether a line comes from outside the user's own files.

        The site usually leaves `file` empty for the user's source. When there are several files it names them all,
        with `mainsource` set for the main one and paths relative to the project for the rest. Only then does a
        relative path mean a user's file: Rust's LLVM IR has them for the standard library too.
        """
        file = source.get("file")
        if not file or source.get("mainsource"):
            return False
        return not multi_file or bool(PureWindowsPath(file).anchor)

    @classmethod
    def select_assembly(
        cls, asm_items: list[dict], max_lines: int = MAX_ASSEMBLY_LINES, max_chars: int = MAX_ASM_LENGTH
    ) -> list[dict]:
        """Cut a listing down to the budgets, keeping the user's own functions ahead of library code.

        Compilers often emit library functions first, so taking lines from the top can miss the user's code
        entirely. Functions stay in listing order and whole where they fit; omission markers show the gaps.
        """
        if len(asm_items) <= max_lines and sum(len(item["text"]) for item in asm_items) <= max_chars:
            return asm_items

        sources = [item["source"] for item in asm_items if item.get("source")]
        multi_file = any(source.get("file") and source.get("mainsource") for source in sources)

        def is_library(function: range) -> bool:
            sources = [source for i in function if (source := asm_items[i].get("source")) and source["line"]]
            # Inlining can put library lines at either end of a user's function, and a user's lambda in the middle
            # of a library one.
            return not sources or all(
                cls._is_library_source(source, multi_file) for source in (sources[0], sources[-1])
            )

        by_priority = [i for function in sorted(cls.split_functions(asm_items), key=is_library) for i in function]
        chosen: dict[int, dict] = {}
        chars_left = max_chars
        for i in by_priority[:max_lines]:
            item = asm_items[i]
            if len(item["text"]) > MAX_CUT_LINE_LENGTH:
                item = {**item, "text": f"{item['text'][:MAX_CUT_LINE_LENGTH]}... (line truncated)"}
            chars_left -= len(item["text"])
            if chars_left < 0:
                break
            chosen[i] = item

        selected: list[dict] = []
        next_line = 0
        for i in sorted(chosen):
            if i > next_line:
                selected.append(cls._omitted(i - next_line))
            selected.append(chosen[i])
            next_line = i + 1
        if next_line < len(asm_items):
            selected.append(cls._omitted(len(asm_items) - next_line))
        return selected

    @staticmethod
    def _omitted(lines: int) -> dict:
        return {"text": f"... ({lines} lines omitted) ...", "isOmissionMarker": True}

    @staticmethod
    def format_assembly_line(item: dict) -> str:
        """Format one line as `source line|text`, or `file:source line|text` if it isn't from the main source file.

        The site's JSON for a line is several times longer than its text, and none of the rest helps the model.
        """
        if item.get("isOmissionMarker"):
            return item["text"]
        text = item["text"]
        if text[:1].isspace():
            text = " " + text.strip()
        source = item.get("source")
        if not source or not source["line"]:
            return f"|{text}"
        file = source.get("file")
        location = f"{PureWindowsPath(file).name}:" if file and not source.get("mainsource") else ""
        return f"{location}{source['line']}|{text}"

    @classmethod
    def format_request(cls, structured_data: dict[str, Any]) -> str:
        """Format the prepared data as the text Claude is sent."""
        details = {k: v for k, v in structured_data.items() if k not in ("sourceCode", "assembly")}
        assembly = "\n".join(cls.format_assembly_line(item) for item in structured_data["assembly"])
        text = (
            f"{json.dumps(details)}\n\n"
            f"<source_code>\n{structured_data['sourceCode']}\n</source_code>\n\n"
            f"<assembly>\n{assembly}\n</assembly>"
        )
        # Half an emoji (a lone surrogate) is valid in the JSON we receive but can't be sent on as UTF-8.
        return text.encode("utf-8", "replace").decode("utf-8")

    @classmethod
    def prepare_structured_data(cls, request: ExplainRequest) -> dict[str, Any]:
        """Pick out and cap the parts of the request that Claude is sent."""
        # Extract and validate basic fields. Source is hard-capped so a huge
        # source file can't dominate the prompt (and inflate TTFT/cost).
        structured_data = {
            "language": request.language,
            "compiler": request.compiler,
            "sourceCode": cls._truncate_chars(request.code, MAX_CODE_LENGTH),
            "instructionSet": request.instruction_set_with_default,
        }

        # Format compilation options
        structured_data["compilationOptions"] = request.compilationOptions

        # Convert assembly array to dict format for JSON serialization
        asm_dicts = [item.model_dump() for item in request.asm]

        # Very long listings are cut so they can't push the input to 100k+ tokens.
        structured_data["assembly"] = cls.select_assembly(asm_dicts)
        structured_data["truncated"] = structured_data["assembly"] is not asm_dicts
        if structured_data["truncated"]:
            structured_data["originalLength"] = len(asm_dicts)

        return structured_data

    def build_api_payload(self, request: ExplainRequest) -> dict[str, Any]:
        """Return the exact kwargs to pass to ``client.messages.create``.

        Single source of truth: the API call splats this dict directly,
        and the cache-key generator hashes it. Per-request runtime
        overrides (currently just ``useThinking``) are resolved here, and
        mutually-exclusive fields like ``thinking`` vs ``temperature``
        are decided here too — callers don't need to re-derive anything.

        Always returns a fresh dict so callers can mutate freely.
        """
        base = self.generate_messages(request)
        payload: dict[str, Any] = {
            "model": base["model"],
            "max_tokens": base["max_tokens"],
            "system": base["system"],
            "messages": base["messages"],
        }
        # Resolve thinking config: per-request override wins over the YAML.
        if self.effort is not None:
            payload["output_config"] = {"effort": self.effort}
        thinking = {"type": "adaptive"} if request.useThinking else base.get("thinking")
        if thinking is not None:
            payload["thinking"] = thinking
            # Thinking and temperature are mutually exclusive (the API
            # rejects temperature when thinking is set). Floor max_tokens
            # so adaptive thinking can't starve the visible text.
            payload["max_tokens"] = max(payload["max_tokens"], MIN_MAX_TOKENS_WITH_THINKING)
        elif base["temperature"] is not None:
            # anthropic 1.x dropped the `temperature` kwarg; the API still takes it on older models.
            payload["extra_body"] = {"temperature": base["temperature"]}
        return payload

    def generate_messages(self, request: ExplainRequest) -> dict[str, Any]:
        """Generate the complete message structure for Claude API.

        Returns a dict with:
        - model: The model name
        - max_tokens: Max tokens for the response
        - temperature: Temperature setting
        - system: The formatted system prompt
        - messages: The messages array for Claude
        - structured_data: The prepared data (for reference/debugging)
        """
        # Get metadata
        explanation_meta = self.get_explanation_metadata(request.explanation.value)
        audience_meta = self.get_audience_metadata(request.audience.value, request.explanation.value)
        structured_data = self.prepare_structured_data(request)

        prompt_dictionary = {
            "arch": request.instruction_set_with_default,
            "audience_guidance": audience_meta["guidance"],
            "audience": request.audience.value,
            "explanation_focus": explanation_meta["focus"],
            "explanation_type": request.explanation.value,
            "language": request.language,
            "user_prompt_phrase": explanation_meta["user_prompt_phrase"],
        }
        # Format the prompts and prefill
        system_prompt = self.system_prompt_template.format(**prompt_dictionary)
        user_prompt = self.user_prompt_template.format(**prompt_dictionary)
        assistant_prefill = self.assistant_prefill.format(**prompt_dictionary)

        # Build messages array
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": user_prompt},
                    {"type": "text", "text": self.format_request(structured_data)},
                ],
            },
        ]

        # Only include assistant prefill if non-empty (some models like
        # Sonnet 4.6 don't support assistant message prefill)
        if assistant_prefill:
            messages.append(
                {
                    "role": "assistant",
                    "content": [
                        {"type": "text", "text": assistant_prefill},
                    ],
                }
            )

        return {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "temperature": self.temperature,
            "thinking": self.thinking,
            "system": system_prompt,
            "messages": messages,
            "structured_data": structured_data,  # Include for reference
        }
