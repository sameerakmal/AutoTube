import argparse
import json
import sqlite3
import sys
from pathlib import Path
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.agents.provider import ResearchProblem, utc_now
from app.api.youtube import google_client
from app.core.config import AppConfig
from app.core.execution import media_lock, workspace_lock
from app.core.youtube_logging import install_youtube_log_redaction
from app.database.session import create_database_engine
from app.graph.state import RunStatus
from app.models.database import AutomationRunRow, AutomationSettingsRow, StrategyRunRow
from app.schemas.research import ResearchMode
from app.services.analytics_reports import performance_report
from app.services.automation import Scheduler, daily_slot, open_run
from app.services.dashboard_jobs import dispatch_path, production_id
from app.services.maintenance import backup, prune_temporary_artifacts, restore
from app.services.research_runs import ResearchRunner
from app.services.strategies import decide_strategy, propose_strategy, read_strategy, strategy_view
from app.services.video_runs import VideoRunner
from app.services.youtube_analytics import YouTubeAnalytics
from app.services.youtube_oauth import YouTubeOAuth
from app.tools.video_tools import VideoProblem
from app.tools.youtube import YouTubeProblem


def add_render_options(command: argparse.ArgumentParser) -> None:
    command.add_argument("--voice", help="Override the Kokoro voice for this render")
    command.add_argument("--speed", type=float, help="Override the requested narration speed")
    music = command.add_mutually_exclusive_group()
    music.add_argument("--music", action="store_true", help="Mix AutoTube’s original demo score")
    music.add_argument("--music-manifest", type=Path, help="Use a licensed local track manifest")


def main() -> int:
    install_youtube_log_redaction()
    parser = argparse.ArgumentParser(prog="python -m autotube")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="Start a source-to-script research run")
    mode = run.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="Use synthetic offline fixtures")
    mode.add_argument("--live", action="store_true", help="Use approved RSS sources and Gemini")
    run.add_argument("--strategy", type=UUID, help="Use an operator-approved strategy recommendation")
    collect = commands.add_parser("analytics-collect", help="Read YouTube Analytics for one verified upload")
    collect.add_argument("video_id", type=UUID)
    report = commands.add_parser("analytics-report", help="Analyze locally collected YouTube Analytics")
    report.add_argument("video_id", type=UUID, nargs="?")
    commands.add_parser("strategy-propose", help="Draft editorial experiments for operator review")
    commands.add_parser("strategy-history", help="List the latest strategy drafts and decisions")
    commands.add_parser("strategy-inspect").add_argument("strategy_id", type=UUID)
    decision = commands.add_parser("strategy-decide", help="Record one final approval or rejection")
    decision.add_argument("strategy_id", type=UUID)
    choice = decision.add_mutually_exclusive_group(required=True)
    choice.add_argument("--approve", type=int, metavar="INDEX", help="Approve the zero-based recommendation index")
    choice.add_argument("--reject", action="store_true")
    decision.add_argument("--note", required=True)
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
    commands.add_parser("backup", help="Back up workspace SQLite databases offline").add_argument("directory", type=Path)
    commands.add_parser("restore", help="Restore a backup to empty SQLite paths offline").add_argument("directory", type=Path)
    commands.add_parser("prune-temporary", help="Remove expired scratch files")
    args = parser.parse_args()

    config = AppConfig()
    engine = create_database_engine(config.database_url)
    runner = ResearchRunner(engine, config)
    video_runner = VideoRunner(engine, config)
    run_id = getattr(args, "run_id", None)
    try:
        if args.command in {"backup", "restore"}:
            action = backup if args.command == "backup" else restore
            try:
                action(config, args.directory)
            except (ValueError, KeyError, OSError, sqlite3.Error) as problem:
                print(f"Workspace maintenance failed: {problem}", file=sys.stderr)
                return 1
            print(args.directory)
            return 0
        if args.command == "prune-temporary":
            print(prune_temporary_artifacts(config, utc_now()))
            return 0
        if args.command in {"resume", "video-resume", "video"}:
            parent = args.research_id if args.command == "video" else run_id
            if args.command == "video-resume":
                with Session(engine) as session:
                    parent = UUID(video_runner.row(session, run_id).research_run_id)
                if production_id(parent) != run_id:
                    parent = None
            with Session(engine) as session:
                scheduled = parent is not None and session.get(AutomationRunRow, str(parent)) is not None
            if scheduled:
                if args.command == "video":
                    raise ResearchProblem("scheduled_run", "Recover this workflow through Automation in the dashboard.")
                scheduler = Scheduler(engine, config)
                scheduler.recover(parent)
                scheduler.tick()
                with Session(engine) as session:
                    status = session.get(AutomationRunRow, str(parent)).status
                print(json.dumps({"id": str(parent), "status": status}))
                return 0 if status == "succeeded" else 2
        if args.command == "analytics-collect":
            with google_client() as client:
                result = YouTubeAnalytics(YouTubeOAuth(engine, config, client)).collect(args.video_id)
            print(result.model_dump_json(indent=2))
            if result.reason in {
                "analytics_scope_required", "analytics_api_disabled", "youtube_reconnect", "analytics_quota",
                "youtube_network", "analytics_unavailable", "oauth_unavailable",
            }:
                return 2
            return int(result.reason not in {
                None, "no_report_rows", "no_report_rows_yet", "metrics_unavailable", "reporting_delay_possible",
                "future_video_date", "video_unavailable",
            })
        if args.command == "analytics-report":
            print(performance_report(engine, config, args.video_id).model_dump_json(indent=2))
            return 0
        if args.command == "strategy-propose":
            with google_client() as client:
                result = propose_strategy(engine, config, client)
            print(result.model_dump_json(indent=2))
            return 0
        if args.command == "strategy-decide":
            result = decide_strategy(engine, args.strategy_id, args.approve, args.note)
            print(result.model_dump_json(indent=2))
            return 0
        if args.command in {"strategy-history", "strategy-inspect"}:
            with Session(engine) as session:
                if args.command == "strategy-inspect":
                    result = strategy_view(session, read_strategy(session, args.strategy_id))
                    print(result.model_dump_json(indent=2))
                else:
                    rows = session.scalars(select(StrategyRunRow).order_by(
                        StrategyRunRow.created_at.desc(), StrategyRunRow.id.desc(),
                    ).limit(30))
                    print(json.dumps([strategy_view(session, row).model_dump(mode="json") for row in rows], indent=2))
            return 0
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
                if args.live:
                    with media_lock(config), workspace_lock(dispatch_path(config)), Session(engine) as session:
                        schedule = session.get(AutomationSettingsRow, 1)
                        if open_run(session) or daily_slot(session, ZoneInfo(schedule.timezone), utc_now()):
                            raise ResearchProblem("daily_short_limit", "The automation slot already has a workflow.")
                        run_id = runner.create(ResearchMode.LIVE, strategy_id=args.strategy)
                else:
                    run_id = runner.create(ResearchMode.OFFLINE, strategy_id=args.strategy)
                print(f"Research run {run_id}", file=sys.stderr, flush=True)
            state = runner.load(run_id) if args.command == "inspect" else runner.resume(run_id)
        print(state.model_dump_json(indent=2))
        if args.command in {"inspect", "video-inspect"} or state.status is RunStatus.SUCCEEDED:
            return 0
        return 2 if state.status is RunStatus.PAUSED else 1
    except (ResearchProblem, VideoProblem, YouTubeProblem) as problem:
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
