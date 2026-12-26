"""Prompt text shared by the context manager and the agent protocol."""
from __future__ import annotations

from .protocol import (
    CONTINUE_NUDGE, OUTPUT_REMINDER, REPAIR_PROMPT, SYSTEM_PROMPT, build_system_prompt,
)

__all__ = ["SYSTEM_PROMPT", "OUTPUT_REMINDER", "REPAIR_PROMPT", "CONTINUE_NUDGE", "build_system_prompt"]
