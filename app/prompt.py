"""Prompt management for the explain service.

This module contains the Prompt class which handles all prompt-related logic,
including loading templates, preparing data, and generating messages for Claude.
"""

import json
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML

from app.explain_api import ExplainRequest

# Constants from explain.py that are needed for data preparation
MAX_ASSEMBLY_LINES = 300  # Maximum number of assembly lines to process

# Character budgets for the input we hand to Claude. The line-based selection
# above bounds the *number* of assembly lines, but not their length, so a few
# pathological long lines (or large source files) can still push the prompt to
# 100k+ input tokens — directly inflating prefill/TTFT and cost. These caps put
# a hard ceiling on input size before the API call.
MAX_CODE_LENGTH = 10000  # 10K chars should be enough for most source files
MAX_ASM_LENGTH = 20000  # 20K chars for assembly output (after line selection)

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
    def select_important_assembly(
        asm_array: list[dict], label_definitions: dict, max_lines: int = MAX_ASSEMBLY_LINES
    ) -> list[dict]:
        """Select the most important assembly lines if the output is too large.

        This function identifies and preserves:
        1. Function boundaries (entry points and returns)
        2. Instructions with source mappings
        3. Important contextual instructions
        """
        if len(asm_array) <= max_lines:
            return asm_array

        # Identify important blocks (function boundaries, etc.)
        important_indices = set()

        # Mark label definitions as important
        for _label, line_idx in label_definitions.items():
            if isinstance(line_idx, int) and 0 <= line_idx < len(asm_array):
                # Add the label line and a few lines after it (function prologue)
                for i in range(line_idx, min(line_idx + 5, len(asm_array))):
                    important_indices.add(i)

        # Mark function epilogues and lines with source mappings
        for idx, asm_item in enumerate(asm_array):
            if not isinstance(asm_item, dict) or "text" not in asm_item:
                continue

            # Source mapping makes this important
            if (
                asm_item.get("source")
                and asm_item["source"] is not None
                and isinstance(asm_item["source"], dict)
                and asm_item["source"].get("line") is not None
            ):
                important_indices.add(idx)

            # Function returns and epilogues are important
            text = asm_item.get("text", "").strip()
            if text in ("ret", "leave", "pop rbp") or text.startswith("ret "):
                # Add the return line and a few lines before it
                for i in range(max(0, idx - 3), idx + 1):
                    important_indices.add(i)

        # Also include context around important lines
        context_indices = set()
        for idx in important_indices:
            # Add a few lines before and after for context
            for i in range(max(0, idx - 2), min(len(asm_array), idx + 3)):
                context_indices.add(i)

        # Combine all important indices
        all_indices = important_indices.union(context_indices)

        # If we still have too many lines, prioritize
        if len(all_indices) > max_lines:
            # Prioritize function boundaries and source mappings over context
            important_indices_list = sorted(important_indices)
            all_indices = set(important_indices_list[:max_lines])

        # Collect selected assembly items
        selected_assembly = []

        # Sort indices to maintain original order
        sorted_indices = sorted(all_indices)

        # Find gaps and add "omitted" markers
        last_idx = -2
        for idx in sorted_indices:
            if idx > last_idx + 1:
                # There's a gap, add a special marker
                selected_assembly.append(
                    {
                        "text": f"... ({idx - last_idx - 1} lines omitted) ...",
                        "isOmissionMarker": True,
                    }
                )

            # Add the actual assembly item
            if 0 <= idx < len(asm_array):
                selected_assembly.append(asm_array[idx])

            last_idx = idx

        # Add a final omission marker if needed
        if last_idx < len(asm_array) - 1:
            selected_assembly.append(
                {
                    "text": f"... ({len(asm_array) - last_idx - 1} lines omitted) ...",
                    "isOmissionMarker": True,
                }
            )

        return selected_assembly

    @staticmethod
    def _truncate_chars(text: str, max_chars: int) -> str:
        """Hard-cap a string to max_chars, leaving a visible marker if cut."""
        if len(text) <= max_chars:
            return text
        omitted = len(text) - max_chars
        return f"{text[:max_chars]}\n... ({omitted} characters truncated) ..."

    @staticmethod
    def cap_assembly_chars(asm_items: list[dict], max_chars: int) -> tuple[list[dict], bool]:
        """Trim an assembly item list so the total `text` length stays under max_chars.

        Runs *after* line-based selection: that bounds line count, this bounds
        total characters so a few very long lines can't blow up the prompt.
        """
        total = 0
        capped: list[dict] = []
        for item in asm_items:
            text = item.get("text", "")
            if total + len(text) > max_chars:
                # Salvage what fits of the overflowing item rather than dropping
                # it outright — otherwise a single line longer than the whole
                # budget would leave Claude with no assembly at all.
                remaining = max_chars - total
                if remaining > 0:
                    capped.append({**item, "text": text[:remaining]})
                capped.append(
                    {
                        "text": f"... (assembly truncated at {max_chars} characters) ...",
                        "isOmissionMarker": True,
                    }
                )
                return capped, True
            total += len(text)
            capped.append(item)
        return capped, False

    @classmethod
    def prepare_structured_data(cls, request: ExplainRequest) -> dict[str, Any]:
        """Prepare a structured JSON object for Claude's consumption."""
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

        if len(asm_dicts) > MAX_ASSEMBLY_LINES:
            # If assembly is too large, we need smart truncation
            selected = cls.select_important_assembly(asm_dicts, request.labelDefinitions or {})
            structured_data["truncated"] = True
            structured_data["originalLength"] = len(asm_dicts)
        else:
            # Use the full assembly if it's within limits
            selected = asm_dicts
            structured_data["truncated"] = False

        # Hard-cap total assembly characters regardless of line count, so a few
        # very long lines can't push input to 100k+ tokens.
        capped_asm, char_truncated = cls.cap_assembly_chars(selected, MAX_ASM_LENGTH)
        structured_data["assembly"] = capped_asm
        if char_truncated:
            structured_data["truncated"] = True

        # Include label definitions
        structured_data["labelDefinitions"] = request.labelDefinitions or {}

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
                    {"type": "text", "text": json.dumps(structured_data)},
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
