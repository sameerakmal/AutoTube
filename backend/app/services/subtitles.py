import re
import shutil
from pathlib import Path

from app.schemas.video import Narration
from app.tools.demo_art import ASSETS, font


def format_time(milliseconds: int, ass: bool = False) -> str:
    hours, rest = divmod(milliseconds, 3_600_000)
    minutes, rest = divmod(rest, 60_000)
    seconds, millis = divmod(rest, 1000)
    if ass:
        return f"{hours}:{minutes:02}:{seconds:02}.{millis // 10:02}"
    return f"{hours:02}:{minutes:02}:{seconds:02},{millis:03}"


def sample_to_ms(sample: int, rate: int) -> int:
    return round(sample * 1000 / rate)


def wrapped_caption(text: str, size: int) -> list[str]:
    face = font(size, 600)
    words = text.replace("{", "｛").replace("}", "｝").replace("\\", "＼").split()
    if len(words) == 1 and len(words[0]) > 16:
        if not re.search(r"\s", text) and face.getlength(words[0]) > 840:
            cut = max(index for index in range(1, len(words[0])) if face.getlength(words[0][:index]) <= 840)
            return [words[0][:cut], words[0][cut:]]
    line = ""
    lines = []
    for word in words:
        combined = f"{line} {word}".strip()
        if line and face.getlength(combined) > 840:
            lines.append(line)
            line = word
        else:
            line = combined
    return lines + [line]


def write_subtitles(narration: Narration, folder: Path, style: str) -> tuple[Path, Path]:
    fonts = folder / "fonts"
    fonts.mkdir(exist_ok=True)
    shutil.copyfile(ASSETS / "Outfit.ttf", fonts / "Outfit.ttf")
    size = 56 if style.casefold() in {"compact", "minimal"} else 66
    outline = 6 if style.casefold() != "minimal" else 4
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 2
ScaledBorderAndShadow: yes
YCbCr Matrix: TV.709

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Caption,Outfit,{size},&H00FAF6F0,&H007DCFF9,&H00130A05,&H80150B05,1,0,0,0,100,100,0,0,1,{outline},2,2,110,110,270,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    dialogue, entries = [], []
    for number, cue in enumerate(narration.cues, 1):
        start = sample_to_ms(cue.start_sample, narration.sample_rate)
        end = sample_to_ms(cue.end_sample, narration.sample_rate)
        entries.append(f"{number}\n{format_time(start)} --> {format_time(end)}\n{cue.text}\n")
        lines = wrapped_caption(cue.text, size)
        smaller = len(lines) > 2
        if smaller:
            lines = wrapped_caption(cue.text, size - 12)
        start_ass, end_ass = round(start / 10) * 10, round(end / 10) * 10
        animation = r"{\an2\fad(70,85)\fscx98\fscy98\t(0,150,\fscx100\fscy100)}"
        if smaller:
            animation += "{\\fs" + str(size - 12) + "}"
        dialogue.append(
            f"Dialogue: 0,{format_time(start_ass, True)},{format_time(end_ass, True)},Caption,,0,0,0,,"
            + animation + r"\N".join(lines)
        )
    srt, ass = folder / "captions.srt", folder / "captions.ass"
    srt.write_text("\n".join(entries), encoding="utf-8")
    ass.write_text(header + "\n".join(dialogue) + "\n", encoding="utf-8")
    return srt, ass
