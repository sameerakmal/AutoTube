import argparse
import sqlite3
import sys
from pathlib import Path
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from app.agents.provider import ResearchProblem
from app.core.config import AppConfig
from app.database.session import create_database_engine
from app.graph.state import RunStatus
from app.schemas.research import ResearchMode
from app.services.research_runs import ResearchRunner
from app.services.video_runs import VideoRunner
from app.tools.video_tools import VideoProblem


def add_render_options(command: argparse.ArgumentParser) -> None:
    command.add_argument("--voice", help="Override the Kokoro voice for this render")
    command.add_argument("--speed", type=float, help="Override the requested narration speed")
    music = command.add_mutually_exclusive_group()
    music.add_argument("--music", action="store_true", help="Mix AutoTube’s original demo score")
    music.add_argument("--music-manifest", type=Path, help="Use a licensed local track manifest")


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m autotube")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="Start a source-to-script research run")
    mode = run.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="Use synthetic offline fixtures")
    mode.add_argument("--live", action="store_true", help="Use approved RSS sources and Gemini")
    for command in ("resume", "inspect"):
        commands.add_parser(command).add_argument("run_id", type=UUID)
    video = commands.add_parser("video", help="Render a video from a completed research run")
    video.add_argument("research_id", type=UUID)
    add_render_options(video)
    video.add_argument("--pixabay", action="store_true", help="Allow the optional Pixabay fallback")
    video.add_argument("--edge-fallback", action="store_true", help="Allow the authorized Edge narration fallback")
    demo = commands.add_parser("demo", help="Run offline research and render a complete video")
    add_render_options(demo)
    demo.add_argument("--live-media", action="store_true", help="Use live media APIs with the offline fixture script")
    for command in ("video-resume", "video-inspect", "video-rerender"):
        commands.add_parser(command).add_argument("run_id", type=UUID)
    args = parser.parse_args()

    config = AppConfig()
    engine = create_database_engine(config.database_url)
    runner = ResearchRunner(engine, config)
    video_runner = VideoRunner(engine, config)
    run_id = getattr(args, "run_id", None)
    try:
        if args.command in {"demo", "video", "video-resume", "video-inspect", "video-rerender"}:
            if args.command in {"demo", "video"}:
                if args.command == "demo":
                    research_id = runner.create(ResearchMode.OFFLINE)
                    print(f"Research run {research_id}", file=sys.stderr, flush=True)
                    runner.resume(research_id)
                else:
                    research_id = args.research_id
                run_id = video_runner.create(
                    research_id, voice=args.voice, speed=args.speed, music_manifest=args.music_manifest,
                    original_music=args.music, allow_pixabay=getattr(args, "pixabay", False),
                    allow_edge=getattr(args, "edge_fallback", False),
                    use_live_media=getattr(args, "live_media", False),
                )
                print(f"Video run {run_id}", file=sys.stderr, flush=True)
            if args.command == "video-rerender":
                run_id = video_runner.create_visual_rerender(run_id)
                print(f"Video run {run_id}", file=sys.stderr, flush=True)
            state = video_runner.load(run_id) if args.command == "video-inspect" else video_runner.resume(run_id)
        else:
            if args.command == "run":
                run_id = runner.create(ResearchMode.OFFLINE if args.dry_run else ResearchMode.LIVE)
                print(f"Research run {run_id}", file=sys.stderr, flush=True)
            state = runner.load(run_id) if args.command == "inspect" else runner.resume(run_id)
        print(state.model_dump_json(indent=2))
        if args.command in {"inspect", "video-inspect"} or state.status is RunStatus.SUCCEEDED:
            return 0
        return 2 if state.status is RunStatus.PAUSED else 1
    except (ResearchProblem, VideoProblem) as problem:
        print(f"{problem.code}: {problem}", file=sys.stderr)
        return 1
    except ValidationError as problem:
        print(f"Invalid input for {problem.title}. Check configuration and input fields.", file=sys.stderr)
        return 1
    except SQLAlchemyError:
        print("The application database is unavailable. Check configuration and migrations.", file=sys.stderr)
        return 1
    except (OSError, sqlite3.Error):
        print("The research checkpoint or fixture storage is unavailable.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Research interrupted.", file=sys.stderr)
        if run_id is not None:
            command = "video-resume" if args.command in {"demo", "video", "video-resume", "video-rerender"} else "resume"
            print(f"Resume with python -m autotube {command} {run_id}", file=sys.stderr)
        return 130
    finally:
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
