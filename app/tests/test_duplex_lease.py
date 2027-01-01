"""Tests for duplex lease behavior in DuplexVoiceEngine."""

import time
from unittest.mock import AsyncMock, MagicMock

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
        silero_vad_path="",  # Disable ONNX for testing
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


class TestDuplexLease:
    """Test duplex lease behavior."""

    @pytest.mark.asyncio
    async def test_no_lease_with_two_speakers_no_wake(
        self, duplex_engine, voice_settings, mock_ipc
    ):
        """Two speakers, human count 2, no wake and no whisper -> neither frame is sent."""
        # Set channel human count to 2
        duplex_engine._channel_human_count = 2
        
        # Create a mock WebSocket
        mock_ws = AsyncMock()
        duplex_engine._ws = mock_ws
        duplex_engine._ws_connected = True
        
        # Push audio from speaker 1 (no whisper, no wake word)
        pcm_data = b"\x00" * 3200  # 100ms at 16kHz mono s16le
        
        await duplex_engine.push_rx_pcm(1, False, pcm_data, sample_rate=16000, is_whisper=False)
        
        # Push audio from speaker 2 (no whisper, no wake word)
        await duplex_engine.push_rx_pcm(2, False, pcm_data, sample_rate=16000, is_whisper=False)

        assert mock_ws.send_json.call_count == 0
        assert duplex_engine._rx_queue.empty()

    @pytest.mark.asyncio
    async def test_whisper_frame_opens_lease(
        self, duplex_engine, voice_settings, mock_ipc
    ):
        """A whisper frame (is_whisper=True) opens the lease and that speaker's next frame is sent."""
        # Set channel human count to 2 (would normally not open lease)
        duplex_engine._channel_human_count = 2
        
        # Create a mock WebSocket
        mock_ws = AsyncMock()
        duplex_engine._ws = mock_ws
        duplex_engine._ws_connected = True
        
        # Push whisper frame from speaker 1 - this should open the lease
        pcm_data = b"\x00" * 3200
        
        await duplex_engine.push_rx_pcm(1, False, pcm_data, sample_rate=16000, is_whisper=True)
        
        # Lease should be opened for speaker 1
        assert duplex_engine._lease_speaker_id == 1
        
        # Next frame from speaker 1 should be sent (lease is active)
        await duplex_engine.push_rx_pcm(1, False, pcm_data, sample_rate=16000, is_whisper=False)
        
        # Frame should be queued for transmission
        assert not duplex_engine._rx_queue.empty()

    @pytest.mark.asyncio
    async def test_lease_expiration_sends_idle_silence(
        self, duplex_engine, voice_settings, mock_ipc
    ):
        """After the lease TTL, an idle_silence JSON is sent and a later frame is not sent."""
        # Set channel human count to 2
        duplex_engine._channel_human_count = 2
        
        # Create a mock WebSocket
        mock_ws = AsyncMock()
        duplex_engine._ws = mock_ws
        duplex_engine._ws_connected = True
        
        # Open lease with whisper frame
        pcm_data = b"\x00" * 3200
        
        await duplex_engine.push_rx_pcm(1, False, pcm_data, sample_rate=16000, is_whisper=True)
        
        # Manually expire the lease by setting expires_at to a past time
        duplex_engine._lease_expires_at = time.time() - 1

        # This frame discovers the expiry: idle_silence, and it is not queued.
        await duplex_engine.push_rx_pcm(1, False, pcm_data, sample_rate=16000, is_whisper=False)

        assert mock_ws.send_json.call_count == 1
        call_args = mock_ws.send_json.call_args[0][0]
        assert call_args["type"] == "idle_silence"
        assert duplex_engine._lease_speaker_id is None
        assert duplex_engine._rx_queue.qsize() == 1

    @pytest.mark.asyncio
    async def test_expired_frame_does_not_reopen_a_solo_lease(
        self, duplex_engine, voice_settings, mock_ipc
    ):
        """When duplex_require_wake is False, the expiry frame is dropped and the next reopens solo lease."""
        duplex_engine.settings.duplex_require_wake = False
        duplex_engine._channel_human_count = 1
        mock_ws = AsyncMock()
        duplex_engine._ws = mock_ws
        duplex_engine._ws_connected = True
        pcm_data = b"\x00" * 3200
        await duplex_engine.push_rx_pcm(1, False, pcm_data, sample_rate=16000, is_whisper=False)
        duplex_engine._lease_expires_at = time.time() - 1
        await duplex_engine.push_rx_pcm(1, False, pcm_data, sample_rate=16000, is_whisper=False)
        assert duplex_engine._lease_speaker_id is None
        assert duplex_engine._rx_queue.qsize() == 1
        await duplex_engine.push_rx_pcm(1, False, pcm_data, sample_rate=16000, is_whisper=False)
        assert duplex_engine._lease_speaker_id == 1
        assert duplex_engine._rx_queue.qsize() == 2

    @pytest.mark.asyncio
    async def test_human_count_1_requires_wake_by_default(
        self, duplex_engine, voice_settings, mock_ipc
    ):
        """Default duplex_require_wake=True holds solo-channel audio off the model until wake word."""
        duplex_engine._channel_human_count = 1
        mock_ws = AsyncMock()
        duplex_engine._ws = mock_ws
        duplex_engine._ws_connected = True

        pcm_data = b"\x00" * 3200
        await duplex_engine.push_rx_pcm(1, False, pcm_data, sample_rate=16000, is_whisper=False)
        assert duplex_engine._lease_speaker_id is None
        assert duplex_engine._rx_queue.empty()

    @pytest.mark.asyncio
    async def test_human_count_1_opens_lease_when_require_wake_disabled(
        self, duplex_engine, voice_settings, mock_ipc
    ):
        """Human count 1 opens the lease without a wake word only when duplex_require_wake=False."""
        duplex_engine.settings.duplex_require_wake = False
        duplex_engine._channel_human_count = 1
        mock_ws = AsyncMock()
        duplex_engine._ws = mock_ws
        duplex_engine._ws_connected = True

        pcm_data = b"\x00" * 3200
        await duplex_engine.push_rx_pcm(1, False, pcm_data, sample_rate=16000, is_whisper=False)

        assert duplex_engine._lease_speaker_id == 1
        assert not duplex_engine._rx_queue.empty()

    @pytest.mark.asyncio
    async def test_wake_word_opens_lease(self, duplex_engine):
        """A transcript containing a wake word opens the lease for that speaker."""
        duplex_engine._channel_human_count = 2
        duplex_engine.note_transcript(3, "hello there")
        assert duplex_engine._lease_speaker_id is None
        duplex_engine.note_transcript(3, "moneypenny what is the doctrine")
        assert duplex_engine._lease_speaker_id == 3
        assert duplex_engine._lease_expires_at > time.time()


@pytest.mark.asyncio
async def test_runtime_hello_sends_set_rx_voice_config_for_duplex():
    from types import SimpleNamespace

    from moneypenny.config import AppSettings
    from moneypenny.runtime import AppRuntime

    settings = AppSettings(voice=VoiceSettings(mode="duplex", duplex_rx_rate=24000))
    ipc = MagicMock()
    ipc.set_icecast = AsyncMock()
    ipc.set_rx_voice_config = AsyncMock()
    ipc.ts_connected = False
    fake_rt = SimpleNamespace(
        settings=settings,
        ipc=ipc,
        music=SimpleNamespace(
            arm_saved_queue=MagicMock(),
            play_armed_queue=AsyncMock(),
            paused=False,
            paused_reason=None,
        ),
        _adopt_live_playback=AsyncMock(),
        _radio_paused_alone=False,
        _library_ready=False,
    )
    await AppRuntime._on_ipc_event(fake_rt, {"event": "hello"})
    ipc.set_rx_voice_config.assert_awaited_once_with(24000)

    settings.voice.mode = "cascaded"
    ipc.set_rx_voice_config.reset_mock()
    await AppRuntime._on_ipc_event(fake_rt, {"event": "hello"})
    ipc.set_rx_voice_config.assert_awaited_once_with(16000)
