"""The speech model prompt is British, and it does not claim to hear the music."""

from moneypenny.personaplex_duplex_server import DEFAULT_PERSONA_PROMPT


def test_speech_prompt_uses_british_mannerisms_and_does_not_hear_the_music() -> None:
    prompt = DEFAULT_PERSONA_PROMPT.lower()
    assert "whilst" in prompt
    assert "british" in prompt
    assert "do not hear" in prompt
    assert "playing in your head" in prompt
