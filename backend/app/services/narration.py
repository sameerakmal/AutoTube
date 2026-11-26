import asyncio
import re
import wave
from collections.abc import Iterator
from pathlib import Path
from threading import Lock
from typing import Protocol

import numpy as np
from numpy.typing import NDArray

from app.core.config import AppConfig
from app.schemas.research import ScriptDraft
from app.schemas.video import Cue, Narration
from app.tools.video_tools import VideoProblem, VideoTools

SAMPLE_RATE = 24_000
VOICE_LANGUAGE = {
    "a": "en-us", "b": "en-gb", "e": "es", "f": "fr-fr",
    "h": "hi", "i": "it", "j": "ja", "p": "pt-br", "z": "cmn",
}


class SpeechEngine(Protocol):
    name: str

    def synthesize(self, text: str, voice: str, speed: float) -> NDArray[np.float32]: ...


class KokoroSpeech:
    name = "kokoro-82m"
    lock = Lock()  # The phonemizer uses a shared native eSpeak library.

    def __init__(self, config: AppConfig):
        self.config = config
        self.model = None

    def synthesize(self, text: str, voice: str, speed: float) -> NDArray[np.float32]:
        if not self.config.kokoro_model_path.is_file() or not self.config.kokoro_voices_path.is_file():
            raise VideoProblem("kokoro_assets_missing", "Install the local Kokoro model and voice files.")
        if not voice or voice[0] not in VOICE_LANGUAGE:
            raise VideoProblem("kokoro_voice_invalid", "Choose a supported Kokoro voice.")

        try:
            from kokoro_onnx import Kokoro
            from onnxruntime import InferenceSession, SessionOptions, disable_telemetry_events

            with self.lock:
                if self.model is None:
                    disable_telemetry_events()
                    options = SessionOptions()
                    options.intra_op_num_threads = 4
                    options.inter_op_num_threads = 1
                    session = InferenceSession(
                        str(self.config.kokoro_model_path), sess_options=options,
                        providers=["CPUExecutionProvider"],
                    )
                    self.model = Kokoro.from_session(session, str(self.config.kokoro_voices_path))
                if voice not in self.model.get_voices():
                    raise VideoProblem("kokoro_voice_invalid", "Choose a voice from the installed Kokoro voice file.")
                samples, rate = self.model.create(text, voice=voice, speed=speed, lang=VOICE_LANGUAGE[voice[0]])
        except VideoProblem:
            raise
        except ImportError:
            raise VideoProblem("kokoro_unavailable", "Install the media dependencies for local Kokoro narration.") from None
        except Exception as exc:
            raise VideoProblem("kokoro_failed", f"Kokoro synthesis failed ({type(exc).__name__}).") from None
        if rate != SAMPLE_RATE:
            raise VideoProblem("narration_sample_rate", "Kokoro returned an unsupported sample rate.")
        return np.asarray(samples, dtype=np.float32)


class EdgeSpeech:
    name = "edge-tts"

    def __init__(self, tools: VideoTools, folder: Path, reserve):
        self.tools = tools
        self.folder = folder
        self.reserve = reserve

    def synthesize(self, text: str, voice: str, speed: float) -> NDArray[np.float32]:
        try:
            import edge_tts
        except ImportError:
            raise VideoProblem("edge_unavailable", "Install the optional Edge TTS dependencies.") from None

        path = self.folder / ".edge-part.mp3"

        async def download():
            await asyncio.wait_for(
                edge_tts.Communicate(text, voice, rate=f"{round((speed - 1) * 100):+d}%").save(str(path)),
                timeout=25,
            )

        self.reserve()
        try:
            asyncio.run(download())
            decoded = self.tools.ffmpeg([
                "-v", "error", "-protocol_whitelist", "file", "-i", str(path),
                "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "f32le", "-",
            ], timeout=30)
            return np.frombuffer(decoded.stdout, dtype="<f4")
        except Exception as exc:
            raise VideoProblem("edge_failed", f"Edge TTS synthesis failed ({type(exc).__name__}).") from None
        finally:
            path.unlink(missing_ok=True)


def caption_phrases(text: str) -> Iterator[str]:
    sentences = re.split(r"(?<=[.!?。！？])\s+|(?<=[。！？])(?=\S)", text.strip())
    for sentence in sentences:
        words = sentence.split()
        if len(words) == 1 and len(words[0]) > 24 and re.search(r"[\u3040-\u30ff\u3400-\u9fff]", sentence):
            for i in range(0, len(sentence), 18):
                yield sentence[i:i + 18]
            continue
        while len(words) > 11:
            # End at a clause boundary where possible and keep the final phrase readable.
            cuts = [i + 1 for i in range(4, 10) if words[i].endswith((",", ";", ":", "—"))]
            end = cuts[-1] if cuts else min(9, (len(words) + 1) // 2)
            yield " ".join(words[:end])
            words = words[end:]
        if words:
            yield " ".join(words)


def trim_speech(samples: NDArray[np.float32]) -> NDArray[np.float32]:
    if samples.ndim != 1 or samples.size < SAMPLE_RATE // 10 or not np.isfinite(samples).all():
        raise VideoProblem("narration_invalid", "The synthesizer returned invalid audio.")

    # Trim model-added silence using 10 ms RMS windows and keep short breath margins.
    window = SAMPLE_RATE // 100
    rounded = samples[:samples.size // window * window].reshape(-1, window)
    rms = np.sqrt(np.mean(rounded**2, axis=1))
    voiced = np.flatnonzero(rms >= max(0.004, float(rms.max()) * 0.035))
    if not voiced.size:
        raise VideoProblem("narration_silent", "The synthesizer returned silence.")
    start = max(0, (int(voiced[0]) - 2) * window)
    stop = min(samples.size, (int(voiced[-1]) + 4) * window)
    trimmed = samples[start:stop].copy()
    ramp = min(100, trimmed.size // 2)
    trimmed[:ramp] *= np.linspace(0, 1, ramp)
    trimmed[-ramp:] *= np.linspace(1, 0, ramp)
    return trimmed


def save_wav(path: Path, samples: NDArray[np.float32]) -> None:
    temporary = path.with_suffix(".tmp.wav")
    try:
        with wave.open(str(temporary), "wb") as output:
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(SAMPLE_RATE)
            output.writeframes((np.clip(samples, -1.0, 1.0) * 32767).astype("<i2").tobytes())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def narrate(
    draft: ScriptDraft, engine: SpeechEngine, voice: str, speed: float, output: Path
) -> Narration:
    chunks = [np.zeros(2640, dtype=np.float32)]
    position = chunks[0].size
    cues = []
    for segment_id, segment in draft.segments().items():
        phrases = list(caption_phrases(segment.narration))
        for index, phrase in enumerate(phrases):
            spoken = trim_speech(engine.synthesize(phrase, voice, speed))
            cues.append(Cue(
                segment_id=segment_id, text=phrase, start_sample=position,
                end_sample=position + spoken.size,
            ))
            gap_seconds = 0.20 if index == len(phrases) - 1 else 0.12 if phrase[-1] in ".!?。！？" else 0.075
            gap = np.zeros(round(SAMPLE_RATE * gap_seconds), dtype=np.float32)
            chunks.extend([spoken, gap])
            position += spoken.size + gap.size

    speech = np.concatenate(chunks)
    voiced = np.abs(speech) > 0.008
    rms = float(np.sqrt(np.mean(speech[voiced] ** 2)))
    peak = float(np.max(np.abs(speech)))
    speech *= min(0.13 / rms, 0.83 / peak, 6)
    save_wav(output, speech)
    return Narration(
        path=output, engine=engine.name, voice=voice, speed=speed,
        sample_rate=SAMPLE_RATE, total_samples=speech.size, cues=cues,
    )


def retime_factor(narration: Narration, target: float) -> float:
    spoken = sum(cue.end_sample - cue.start_sample for cue in narration.cues) / narration.sample_rate
    target_spoken = target - (narration.seconds - spoken)
    return spoken / target_spoken if target_spoken > 0 else 0.0


def retime_narration(narration: Narration, target: float, tools: VideoTools) -> Narration:
    """Gently time-stretch the rendered phrases while preserving pitch and measuring the resulting cue offsets."""
    try:
        with wave.open(str(narration.path), "rb") as source:
            samples = np.frombuffer(source.readframes(source.getnframes()), dtype="<i2").astype("<f4") / 32768
    except (OSError, wave.Error):
        raise VideoProblem("narration_invalid", "The narration WAV could not be read.") from None
    factor = retime_factor(narration, target)
    if not 0.84 <= factor <= 1.16 or samples.size != narration.total_samples:
        raise VideoProblem("narration_retime", "The narration cannot be safely retimed at the requested ratio.")
    chunks = []
    position = 0
    previous = 0
    cues = []
    for cue in narration.cues:
        gap = samples[previous:cue.start_sample]
        chunks.append(gap)
        position += gap.size
        phrase = samples[cue.start_sample:cue.end_sample]
        adjusted = tools.ffmpeg([
            "-v", "error", "-f", "f32le", "-ar", str(SAMPLE_RATE), "-ac", "1", "-i", "pipe:0",
            "-af", f"atempo={factor:.6f}", "-f", "f32le", "pipe:1",
        ], input_bytes=phrase.tobytes(), timeout=20)
        stretched = np.frombuffer(adjusted.stdout, dtype="<f4")
        if stretched.size < SAMPLE_RATE // 12 or not np.isfinite(stretched).all():
            raise VideoProblem("narration_retime", "The timing filter returned an invalid phrase.")
        cues.append(cue.model_copy(update={"start_sample": position, "end_sample": position + stretched.size}))
        chunks.append(stretched)
        position += stretched.size
        previous = cue.end_sample
    chunks.append(samples[previous:])
    audio = np.concatenate(chunks)
    output = narration.path.with_name("narration-retimed.wav")
    save_wav(output, audio)
    return narration.model_copy(update={"path": output, "total_samples": audio.size, "cues": cues, "tempo": factor})


def demo_music(path: Path, duration: float) -> None:
    """Create an original, unobtrusive synthesized score with a beginning and end."""
    t = np.arange(round(duration * SAMPLE_RATE), dtype=np.float32) / SAMPLE_RATE
    bed = np.zeros_like(t)
    chords = [(55.0, 82.41, 130.81), (49.0, 73.42, 116.54), (58.27, 87.31, 130.81)]
    for index, frequencies in enumerate(chords):
        start = index * duration / len(chords)
        local = np.clip(t - start, 0, None)
        end = min(duration + 2, start + duration / len(chords) + 2)
        shape = np.minimum(np.clip(local / 2, 0, 1), np.clip((end - t) / 3.4, 0, 1))
        for freq in frequencies:
            bed += shape * (
                np.sin(2 * np.pi * freq * local)
                + 0.17 * np.sin(2 * np.pi * freq * 2.003 * local)
            ) * 0.075
    bed *= np.minimum(np.clip(t / 1.8, 0, 1), np.clip((duration - t) / 1.8, 0, 1))
    save_wav(path, bed)
