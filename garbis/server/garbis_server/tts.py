"""Text -> speech with edge-tts, in memory (v2's voice settings). Playback happens in the app."""
import edge_tts

from . import config


class Voice:
    async def synthesize(self, text: str, mode: str = config.DEFAULT_MODE) -> bytes:
        """`mode` picks the voice (config.VOICES): regular and locked in sound different."""
        v = config.VOICES.get(mode) or config.VOICES[config.DEFAULT_MODE]
        communicate = edge_tts.Communicate(text=text, voice=v["voice"], rate=v["rate"], pitch=v["pitch"])
        audio = bytearray()
        async for chunk in communicate.stream():
            if chunk["type"] == "audio":
                audio += chunk["data"]
        return bytes(audio)


def mp3_duration(mp3: bytes) -> float:
    """Clip length in seconds, from edge-tts's constant bitrate. Only used for safety timeouts."""
    return len(mp3) * 8 / config.TTS_BITRATE
