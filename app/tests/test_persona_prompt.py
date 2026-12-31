"""Verify both text and speech persona prompts enforce British mannerisms and no music-hearing claims."""

from moneypenny.config import LlmSettings
from moneypenny.personaplex_duplex_server import DEFAULT_PERSONA_PROMPT


def test_speech_prompt_uses_british_mannerisms_and_does_not_hear_the_music() -> None:
    prompt = DEFAULT_PERSONA_PROMPT.lower()
    assert "whilst" in prompt
    assert "british" in prompt
    assert "do not hear" in prompt
    assert "playing in your head" in prompt


def test_text_persona_uses_british_mannerisms_and_does_not_hear_the_music() -> None:
    prompt = LlmSettings().persona_prompt.lower()
    assert "whilst" in prompt
    assert "british" in prompt
    assert "do not hear" in prompt
