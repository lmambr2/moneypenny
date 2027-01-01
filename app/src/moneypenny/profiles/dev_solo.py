"""Solo workstation domain pack: terminals, whiteboards, and receipts."""

from __future__ import annotations

from pydantic import ConfigDict, Field

from moneypenny.profiles.base import BaseOCRResult, DomainProfile


class TerminalErrorOCR(BaseOCRResult):
    service: str | None = None
    message: str | None = None


class WhiteboardOCR(BaseOCRResult):
    title: str | None = None
    text: str | None = None


class ReceiptOCR(BaseOCRResult):
    model_config = ConfigDict(extra="forbid")

    merchant: str | None = None
    total_cents: int | None = Field(default=None, strict=True)


DEV_SOLO_PROFILE = DomainProfile(
    name="dev_solo",
    persona_prompt=(
        "Domain: solo workstation notes. Read terminal errors, whiteboards, and "
        "receipts. Do not invent totals."
    ),
    command_groups=frozenset(),
    mcp_tool_groups=frozenset(),
    vision_routes={
        "terminal_error": TerminalErrorOCR,
        "whiteboard": WhiteboardOCR,
        "receipt": ReceiptOCR,
    },
    drop_labels=frozenset({"desktop", "lock_screen"}),
)
