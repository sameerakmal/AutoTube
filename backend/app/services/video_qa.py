import re
import wave
from fractions import Fraction
from pathlib import Path

import numpy as np

from app.schemas.video import Narration, VideoQuality
from app.services.subtitles import sample_to_ms
from app.services.video_render import FPS, HEIGHT, WIDTH
from app.tools.video_tools import VideoTools


def timestamp_ms(text: str) -> int:
    h, m, s, fraction = re.split(r"[:,.]", text)
    return (int(h) * 3600 + int(m) * 60 + int(s)) * 1000 + int((fraction + "000")[:3])


def subtitle_metrics(narration: Narration, srt: Path, ass: Path) -> tuple[int, float | None, list[str]]:
    try:
        blocks = re.split(r"\n\s*\n", srt.read_text(encoding="utf-8").strip())
        rendered = [
            line.split(",", 3)[1:3]
            for line in ass.read_text(encoding="utf-8").splitlines() if line.startswith("Dialogue:")
        ]
        if len(blocks) != len(narration.cues) or len(rendered) != len(narration.cues):
            return len(blocks), None, ["Subtitle cue count does not match the narration."]
        previous = 0
        delta = 0
        for block, burn, cue in zip(blocks, rendered, narration.cues):
            _, timing, text = block.split("\n", 2)
            start, end = map(timestamp_ms, timing.split(" --> "))
            ass_start, ass_end = map(timestamp_ms, burn)
            if start < previous or end <= start or end > round(narration.seconds * 1000):
                return len(blocks), None, ["Subtitle cues overlap or fall outside the narration."]
            if " ".join(text.split()) != cue.text:
                return len(blocks), None, ["The subtitle text differs from the spoken phrase."]
            reference = (
                sample_to_ms(cue.start_sample, narration.sample_rate),
                sample_to_ms(cue.end_sample, narration.sample_rate),
            )
            delta = max(
                delta, abs(start - reference[0]), abs(end - reference[1]),
                abs(ass_start - reference[0]), abs(ass_end - reference[1]),
            )
            previous = end
    except (OSError, UnicodeError, ValueError):
        return 0, None, ["Subtitle files are missing or could not be parsed."]
    return len(narration.cues), float(delta), ["Subtitle timing drifted more than 10 ms."] if delta > 10 else []


def dbfs(value: float) -> float | None:
    return round(20 * float(np.log10(value)), 2) if 0 < value < float("inf") else None


def longest_silence(samples: np.ndarray, rate: int) -> float:
    step = rate // 50
    blocks = samples[:samples.size // step * step].reshape(-1, step)
    quiet = np.sqrt(np.mean(blocks**2, axis=1)) < 0.004
    edges = np.flatnonzero(np.diff(np.r_[False, quiet, False]))
    lengths = edges[1::2] - edges[::2]
    return round(int(lengths.max(initial=0)) * step / rate, 3)


def audio_alignment(
    reference: np.ndarray, encoded: np.ndarray, narration: Narration,
) -> tuple[float | None, list[str]]:
    # Compare each phrase's first half-second against the muxed AAC waveform, within 160 ms.
    stride = 4
    rate = narration.sample_rate // stride
    window = round(0.160 * rate)
    offsets = []
    for cue in narration.cues:
        start = cue.start_sample // stride
        end = min(cue.end_sample // stride, start + rate // 2)
        signal = reference[::stride][start:end].astype(np.float64)
        lower = max(0, start - window)
        upper = min(encoded.size // stride, end + window)
        candidate = encoded[::stride][lower:upper].astype(np.float64)
        if not len(signal) or len(candidate) < len(signal):
            return None, ["Muxed audio ends before the last narration phrase."]
        product = np.correlate(candidate, signal, mode="valid")
        power = np.r_[0, np.cumsum(candidate**2)]
        norms = np.sqrt(np.sum(signal**2) * (power[len(signal):] - power[:-len(signal)]))
        corr = product / np.maximum(norms, 1e-12)
        index = int(np.argmax(corr))
        if corr[index] < 0.72:
            return None, ["A spoken phrase could not be matched to the muxed audio."]
        offsets.append(abs(lower + index - start) * 1000 / rate)
    drift = round(max(offsets), 2)
    return drift, ["Muxed narration timing drifted more than 50 ms."] if drift > 50 else []


def quality_check(
    tools: VideoTools, video: Path, narration: Narration, srt: Path, ass: Path,
    minimum: int, maximum: int,
) -> VideoQuality:
    result = VideoQuality()
    info = tools.probe(video)
    streams = info.get("streams", [])
    visual = [stream for stream in streams if stream.get("codec_type") == "video"]
    audible = [stream for stream in streams if stream.get("codec_type") == "audio"]
    if len(visual) != 1 or len(audible) != 1:
        result.issues.append("The file needs exactly one video and one audio stream.")
        return result

    v, a = visual[0], audible[0]
    result.width, result.height = v.get("width", 0), v.get("height", 0)
    result.video_codec, result.audio_codec = v.get("codec_name", ""), a.get("codec_name", "")
    try:
        result.fps = float(Fraction(v.get("avg_frame_rate", "0/1")))
        result.duration_seconds = round(float(info.get("format", {}).get("duration", 0)), 3)
        video_seconds = float(v.get("duration", 0))
        audio_seconds = float(a.get("duration", 0))
    except (ValueError, TypeError, ZeroDivisionError):
        result.issues.append("FFprobe reported invalid duration or frame rate.")
        return result
    if (result.width, result.height, result.fps) != (WIDTH, HEIGHT, FPS):
        result.issues.append("Video dimensions or frame rate do not match the export profile.")
    if (
        (result.video_codec, result.audio_codec) != ("h264", "aac")
        or v.get("pix_fmt") != "yuv420p"
        or "mp4" not in info.get("format", {}).get("format_name", "").split(",")
    ):
        result.issues.append("The file is outside the H.264/AAC MP4 export profile.")
    if not minimum - 0.04 <= result.duration_seconds <= maximum + 0.04:
        result.issues.append("Video duration is outside the configured range.")
    if abs(audio_seconds - narration.seconds) > 0.10 or abs(video_seconds - narration.seconds) > 0.10:
        result.issues.append("Audio or video stream duration differs from the narration timeline.")

    result.caption_count, result.max_caption_delta_ms, issues = subtitle_metrics(narration, srt, ass)
    result.issues.extend(issues)
    decoded = tools.ffmpeg([
        "-v", "info", "-xerror", "-protocol_whitelist", "file", "-i", str(video),
        "-map", "0:v:0", "-map", "0:a:0", "-vf", "blackdetect=d=0.45:pix_th=0.08:pic_th=0.995",
        "-f", "null", "-",
    ], timeout=120)
    result.decoded = True
    black = re.findall(r"black_duration:([\d.]+)", decoded.stderr.decode(errors="replace"))
    result.longest_black_seconds = max(map(float, black), default=0)
    if result.longest_black_seconds >= 0.45:
        result.issues.append("A sustained black section was detected.")

    pcm = tools.ffmpeg([
        "-v", "error", "-xerror", "-protocol_whitelist", "file", "-i", str(video),
        "-vn", "-ac", "1", "-ar", str(narration.sample_rate), "-f", "f32le", "-",
    ], timeout=45)
    audio = np.frombuffer(pcm.stdout, dtype="<f4")
    if audio.size == 0 or not np.isfinite(audio).all():
        result.issues.append("No usable audio samples were decoded.")
        return result
    result.audio_peak_dbfs = dbfs(float(np.max(np.abs(audio))))
    result.audio_rms_dbfs = dbfs(float(np.sqrt(np.mean(audio**2))))
    if result.audio_peak_dbfs is None or result.audio_peak_dbfs > -0.12:
        result.issues.append("The audio is silent or contains clipped peaks.")
    if result.audio_rms_dbfs is None or not -30 <= result.audio_rms_dbfs <= -11:
        result.issues.append("The audio level is outside the acceptable range.")

    with wave.open(str(narration.path), "rb") as source:
        reference = np.frombuffer(source.readframes(source.getnframes()), dtype="<i2") / 32768
    result.longest_silence_seconds = longest_silence(reference, narration.sample_rate)
    if result.longest_silence_seconds > 1.0:
        result.issues.append("Narration contains an extended silent gap.")
    result.max_cue_onset_delay_ms, issues = audio_alignment(reference, audio, narration)
    result.issues.extend(issues)
    return result
