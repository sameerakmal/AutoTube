import json
from itertools import groupby
from math import ceil
from pathlib import Path

from app.schemas.video import MediaAsset, MediaCredit, MusicInput, Narration
from app.tools.video_tools import VideoProblem, VideoTools

WIDTH, HEIGHT, FPS = 1080, 1920, 30
FADE_FRAMES = 6


def shot_lengths(narration: Narration, assets: list[MediaAsset]) -> list[int]:
    starts: dict[str, list[int]] = {}
    for cue in narration.cues:
        starts.setdefault(cue.segment_id, []).append(round(cue.start_sample * FPS / narration.sample_rate))
    groups = [(segment, list(shots)) for segment, shots in groupby(assets, key=lambda asset: asset.segment_id)]
    if list(starts) != [segment for segment, _ in groups]:
        raise VideoProblem("media_timeline_invalid", "Each spoken section requires a matching visual.")
    end_frame = ceil(narration.total_samples * FPS / narration.sample_rate)
    boundaries = [0, *(cues[0] for cues in list(starts.values())[1:]), end_frame]
    positions = []
    for (segment, shots), start, end in zip(groups, boundaries, boundaries[1:]):
        fractions = [shot.start_fraction for shot in shots]
        if fractions[0] != 0 or fractions != sorted(set(fractions)) or end - start < len(shots):
            raise VideoProblem("media_timeline_invalid", "The shot plan does not fit the narration timing.")
        positions.append(start)
        cue_frames = sorted({cue for cue in starts[segment][1:] if start < cue < end})
        for index, fraction in enumerate(fractions[1:], 1):
            desired = start + round(fraction * (end - start))
            lower, upper = positions[-1] + 1, end - (len(shots) - index)
            if len(cue_frames) >= len(shots) - index:
                choice = min(range(len(cue_frames) - (len(shots) - index) + 1),
                             key=lambda candidate: abs(cue_frames[candidate] - desired))
                positions.append(cue_frames[choice])
                cue_frames = cue_frames[choice+1:]
            else:
                positions.append(max(lower, min(upper, desired)))
    positions.append(end_frame)
    return [end - start for start, end in zip(positions, positions[1:])]


def still_motion(motion: str, frames: int) -> str:
    eased = f"(0.5-0.5*cos(PI*on/{max(1, frames-1)}))"
    zoom, x, y = {
        "push_in": (f"1.025+0.12*{eased}", "0.5", "0.40"),
        "pull_back": (f"1.145-0.12*{eased}", "0.5", "0.40"),
        "pan_left": ("1.13", f"0.83-0.66*{eased}", "0.42"),
        "pan_right": ("1.13", f"0.17+0.66*{eased}", "0.42"),
        "tilt_up": ("1.13", "0.5", f"0.83-0.66*{eased}"),
    }[motion]
    return (
        f"scale={WIDTH*2}:{HEIGHT*2}:force_original_aspect_ratio=increase:flags=bicubic,"
        f"crop={WIDTH*2}:{HEIGHT*2},"
        f"zoompan=z='{zoom}':x='(iw-iw/zoom)*({x})':y='(ih-ih/zoom)*({y})':"
        f"d={frames}:s={WIDTH}x{HEIGHT}:fps={FPS}"
    )


def render(
    tools: VideoTools, folder: Path, assets: list[MediaAsset], narration: Narration,
    music: MusicInput | None, *, crossfade: bool = True,
) -> Path:
    lengths = shot_lengths(narration, assets)
    total_frames = sum(lengths)
    args = ["-v", "error", "-y", "-filter_complex_threads", "4"]
    filters = []
    fades = [0] + [
        min(FADE_FRAMES, lengths[i-1] // 3, lengths[i] // 3)
        if crossfade and asset.transition == "fade" else 0
        for i, asset in enumerate(assets[1:], 1)
    ] + [0]
    for i, (asset, length) in enumerate(zip(assets, lengths)):
        if asset.kind == "video":
            args.extend(["-stream_loop", "-1", "-f", "matroska" if asset.path.suffix == ".webm" else "mov"])
        args.extend(["-threads", "2", "-protocol_whitelist", "file", "-i", str(asset.path)])
        frames = length + fades[i+1]
        if asset.kind == "still":
            transform = still_motion(asset.motion or ("push_in" if i % 2 == 0 else "pull_back"), frames)
        else:
            transform = (
                f"fps={FPS},scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=increase:flags=lanczos,"
                f"crop={WIDTH}:{HEIGHT}"
            )
        filters.append(
            f"[{i}:v:0]{transform},setsar=1,format=yuv444p,trim=end_frame={frames},"
            f"settb=1/{FPS},setpts=PTS-STARTPTS[shot{i}]"
        )

    args.extend(["-protocol_whitelist", "file", "-i", str(narration.path)])
    composition, offset = "shot0", 0
    clips = []
    for i in range(1, len(assets)):
        if fades[i]:
            offset += lengths[i-1]
            filters.append(
                f"[{composition}][shot{i}]xfade=transition=fade:duration={fades[i]/FPS:.6f}:"
                f"offset={offset/FPS:.6f}[blend{i}]"
            )
            composition = f"blend{i}"
        else:
            clips.append(composition)
            composition, offset = f"shot{i}", 0
    clips.append(composition)
    if len(clips) > 1:
        composition = "sequence"
        sequence = "".join(f"[{clip}]" for clip in clips)
        filters.append(f"{sequence}concat=n={len(clips)}:v=1:a=0[{composition}]")

    filters.append(
        f"[{composition}]trim=end_frame={total_frames},settb=1/{FPS},setpts=N,scale=out_range=tv,"
        "ass=filename=captions.ass:fontsdir=fonts,"
        "format=yuv420p[video]"
    )
    voice = len(assets)
    if music is None:
        args.extend(["-map", "[video]", "-map", f"{voice}:a:0"])
    else:
        args.extend(["-stream_loop", "-1", "-protocol_whitelist", "file", "-i", str(music.path)])
        duration = narration.seconds
        filters.extend([
            f"[{voice+1}:a:0]aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo,"
            f"atrim=end={duration:.6f},volume=0.13,afade=t=in:d=0.7,"
            f"afade=t=out:st={max(0, duration-1.3):.6f}:d=1.3[bed]",
            f"[{voice}:a:0][bed]amix=inputs=2:duration=first:normalize=0,"
            "alimiter=limit=0.87:level=0:latency=1[sound]",
        ])
        args.extend(["-map", "[video]", "-map", "[sound]"])

    final = folder / "candidate.mp4"
    temporary = folder / ".render.mp4"
    args.extend([
        "-filter_complex", ";".join(filters),
        "-frames:v", str(total_frames),
        "-c:v", "libx264", "-threads:v", "6", "-preset", "medium" if crossfade else "fast", "-crf", "17",
        "-pix_fmt", "yuv420p", "-color_range", "tv", "-colorspace", "bt709", "-color_trc", "bt709", "-color_primaries", "bt709",
        "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2", "-movflags", "+faststart",
        "-map_metadata", "-1", str(temporary),
    ])
    try:
        tools.ffmpeg(args, cwd=folder, timeout=360)
        temporary.replace(final)
    finally:
        temporary.unlink(missing_ok=True)
    return final


def write_credits(folder: Path, assets: list[MediaAsset], music: MusicInput | None) -> Path:
    payload = {"visuals": [asset.model_dump(mode="json", exclude={"path"}) for asset in assets]}
    if music:
        payload["music"] = music.credit.model_dump(mode="json")
    json_path = folder / "licenses.json"
    temporary = folder / ".licenses.json"
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(json_path)

    all_credits: list[MediaCredit] = []
    for asset in assets:
        all_credits.extend([asset.credit, *asset.additional_credits])
    if music:
        all_credits.append(music.credit)
    lines: list[str] = []
    seen = set()
    for credit in all_credits:
        key = (credit.asset_id, credit.creator, credit.source_url, credit.license_name)
        if key in seen:
            continue
        seen.add(key)
        if credit.title:
            lines.append(credit.title)
        lines.append(f"{credit.creator} • {credit.license_name}")
        if credit.source_url:
            lines.append(str(credit.source_url))
        if credit.creator_url:
            lines.append(str(credit.creator_url))
        if credit.license_url:
            lines.append(str(credit.license_url))
        if credit.modifications:
            lines.append(credit.modifications)
        lines.append("")
    (folder / "credits.txt").write_text("\n".join(lines), encoding="utf-8")
    return json_path
