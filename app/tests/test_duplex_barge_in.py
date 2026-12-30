"""Tests for duplex barge-in behavior in DuplexVoiceEngine."""

import time
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest

from moneypenny.config import VoiceSettings
from moneypenny.ipc_client import MediaIpcClient
from moneypenny.voice import DuplexVoiceEngine


@pytest.fixture
def voice_settings():
    """Create a VoiceSettings instance for testing."""
    return VoiceSettings(
        mode="duplex",
        duplex_lease_sec=25.0,
        duplex_rx_rate=16000,
        wake_words=["moneypenny", "penny"],
        silero_vad_path="",  # Disable ONNX for testing (uses RMS fallback)
    )


@pytest.fixture
def mock_ipc():
    """Create a mock MediaIpcClient."""
    ipc = MagicMock(spec=MediaIpcClient)
    ipc.connected = True
    ipc.flush_voice = AsyncMock()
    ipc.set_duck = AsyncMock()
    return ipc


@pytest.fixture
def duplex_engine(voice_settings, mock_ipc):
    """Create a DuplexVoiceEngine with mocked dependencies."""
    engine = DuplexVoiceEngine(
        settings=voice_settings,
        ipc=mock_ipc,
        on_transcript=None,
        on_tool_call=None,
    )
    return engine


class TestDuplexBargeIn:
    """Test duplex barge-in behavior."""

    @pytest.mark.asyncio
    async def test_barge_in_with_lease_speaker(
        self, duplex_engine, voice_settings, mock_ipc
    ):
        """While _bot_speaking and the lease speaker's VAD reports speech, 
        push_rx_pcm calls ipc.flush_voice and ipc.set_duck(False) and sends 
        {"type":"response.cancel"}, and the PCM is still queued."""
        
        # Set up initial state: bot is speaking, lease is held by speaker 1
        duplex_engine._bot_speaking = True
        duplex_engine._lease_speaker_id = 1
        duplex_engine._lease_expires_at = time.time() + 25.0
        
        # Create a mock WebSocket
        mock_ws = AsyncMock()
        duplex_engine._ws = mock_ws
        duplex_engine._ws_connected = True
        
        # Mock VAD to report speech (RMS fallback will trigger with loud audio)
        # Create loud PCM data that will trigger RMS VAD (>= 500.0)
        samples = np.full(3200, 10000, dtype=np.int16)  # 100ms at 16kHz
        pcm_data = samples.tobytes()
        
        # Push audio from the lease speaker (speaker 1)
        await duplex_engine.push_rx_pcm(1, False, pcm_data, sample_rate=16000, is_whisper=False)
        
        # Verify interrupt was called: flush_voice and set_duck(False) should be called
        assert mock_ipc.flush_voice.call_count == 1
        assert mock_ipc.set_duck.call_count == 1
        
        # Verify response.cancel was sent to websocket
        assert mock_ws.send_json.call_count == 1
        call_args = mock_ws.send_json.call_args[0][0]
        assert call_args["type"] == "response.cancel"
        
        # Verify PCM is still queued (not dropped after interrupt)
        assert not duplex_engine._rx_queue.empty()

    @pytest.mark.asyncio
    async def test_no_barge_in_with_different_speaker(
        self, duplex_engine, voice_settings, mock_ipc
    ):
        """A different speaker does not cancel."""
        
        # Set up initial state: bot is speaking, lease is held by speaker 1
        duplex_engine._bot_speaking = True
        duplex_engine._lease_speaker_id = 1
        duplex_engine._lease_expires_at = time.time() + 25.0
        
        # Create a mock WebSocket
        mock_ws = AsyncMock()
        duplex_engine._ws = mock_ws
        duplex_engine._ws_connected = True
        
        # Generate loud audio that would trigger VAD
        samples = np.full(3200, 10000, dtype=np.int16)
        pcm_data = samples.tobytes()
        
        # Push audio from a different speaker (speaker 2, not the lease speaker)
        await duplex_engine.push_rx_pcm(2, False, pcm_data, sample_rate=16000, is_whisper=False)
        
        # Verify no interrupt was called (different speaker)
        assert mock_ipc.flush_voice.call_count == 0
        assert mock_ipc.set_duck.call_count == 0
        
        # Verify no response.cancel was sent
        assert mock_ws.send_json.call_count == 0
