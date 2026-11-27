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
from app.models.database import AutomationRunRow, AutomationSettingsRow, StrategyRunRow, YouTubePublicationRow
from app.schemas.research import ResearchMode
from app.services.analytics_reports import performance_report
from app.services import autonomous_release
from app.services.automation import Scheduler, daily_slot, open_run
from app.services.publishing_controls import EPOCHBYTE, PUBLIC_TEST
from app.services.dashboard_jobs import dispatch_path, production_id
from app.services.maintenance import backup, prune_temporary_artifacts, restore
from app.services.research_runs import ResearchRunner
from app.services.strategies import decide_strategy, propose_strategy, read_strategy, strategy_view
from app.services.video_runs import VideoRunner
from app.services.youtube_analytics import YouTubeAnalytics
from app.services.youtube_oauth import YouTubeOAuth
from app.services.youtube_uploads import direct_package
from app.tools.video_tools import VideoProblem
from app.tools.youtube import ANALYTICS_SCOPE, SCOPES, YOUTUBE_API, YouTubeProblem, check_youtube, response_json, send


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
    preflight = commands.add_parser("youtube-publishing-check", help="Inspect EpochByte OAuth without uploading or changing visibility")
    preflight.add_argument("--refresh", action="store_true", help="Verify a token refresh and channel read against Google")
    inspect_public = commands.add_parser("youtube-public-draft", help="Show the exact public upload package")
    inspect_public.add_argument("run_id", type=UUID)
    approve_public = commands.add_parser("youtube-approve-public", help="Authorize this exact direct public YouTube upload")
    approve_public.add_argument("run_id", type=UUID)
    approve_public.add_argument("--approval-sha256", required=True)
    approve_public.add_argument("--certify-community-guidelines", action="store_true", required=True)
    reconcile_public = commands.add_parser("youtube-reconcile-public", help="Verify an existing public upload without writing to YouTube")
    reconcile_public.add_argument("run_id", type=UUID)
    reconcile_public.add_argument("--studio-synthetic-video", metavar="YOUTUBE_VIDEO_ID",
                                  help="Attest that Studio shows AI use enabled on this exact video")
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
    test_resume = commands.add_parser("schedule-test-resume", help="Queue one saved daily test for the scheduler")
    test_resume.add_argument("run_id", type=UUID)
    test_resume.add_argument("--request-limit", type=int, required=True)
    test_resume.add_argument("--replace-shot", nargs=2, action="append", default=[], metavar=("IMAGE", "PROMPT"))
    test_resume.add_argument("--reference-shots", type=Path)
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
        if args.command == "schedule-test-resume":
            try:
                repairs = {int(index): prompt for index, prompt in args.replace_shot}
            except ValueError:
                parser.error("--replace-shot requires a numbered image")
            if repairs and args.reference_shots:
                parser.error("Choose generated or reference shots for a correction.")
            references = json.loads(args.reference_shots.read_text()) if args.reference_shots else None
            Scheduler(engine, config).schedule_test_production_resume(run_id, args.request_limit, repairs, references)
            print(json.dumps({"id": str(run_id), "status": "queued"}))
            return 0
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
        if args.command in {"youtube-public-draft", "youtube-approve-public", "youtube-reconcile-public"}:
            with Session(engine) as session:
                video_id = autonomous_release.release_video_id(session, run_id)
            if args.command == "youtube-public-draft":
                with Session(engine) as session:
                    run = session.get(AutomationRunRow, str(run_id))
                    publication = session.get(YouTubePublicationRow, str(video_id))
                    if not run or not publication or not run.safety or not run.safety.get("passed"):
                        raise YouTubeProblem("public_short_unavailable", "No validated public draft exists for this run.")
                    print(json.dumps(direct_package(publication) | {"safety": run.safety}, indent=2, ensure_ascii=False))
                return 0
            if args.command == "youtube-reconcile-public":
                Scheduler(engine, config).reconcile(run_id, studio_synthetic_video=args.studio_synthetic_video)
            else:
                with Session(engine) as session:
                    row = session.get(AutomationRunRow, str(run_id))
                    one_off = row is not None and row.trigger == PUBLIC_TEST
                if one_off:
                    config = config.model_copy(update={"youtube_uploads_enabled": True, "youtube_nonprivate_enabled": True})
                with google_client() as client:
                    with Session(engine) as session:
                        autonomous_release.require_release_grant(session, YouTubeOAuth(engine, config, client))
                    autonomous_release.approve(engine, config, run_id, video_id, args.approval_sha256, utc_now())
                    if one_off:
                        try:
                            autonomous_release.release(engine, config, client, run_id, video_id, utc_now,
                                                       lambda stage: Scheduler(engine, config).progress(run_id, stage))
                        except (autonomous_release.ReleaseWait, ResearchProblem, YouTubeProblem) as problem:
                            with Session(engine) as session:
                                row = session.get(AutomationRunRow, str(run_id))
                                waiting = isinstance(problem, autonomous_release.ReleaseWait)
                                row.status = "test_verification" if waiting else "failed"
                                if waiting:
                                    row.stage, row.retry_at = problem.stage, problem.until
                                else:
                                    row.error = {"code": problem.code, "message": str(problem)}
                                session.commit()
                            if waiting:
                                print(json.dumps({"stage": problem.stage, "retry_at": problem.until.isoformat()}))
                                return 2
                            raise
            with Session(engine) as session:
                run = session.get(AutomationRunRow, str(run_id))
                print(json.dumps({"status": run.status, "youtube_video_id": run.youtube_video_id,
                                  "published_at": run.published_at.isoformat() if run.published_at else None}))
                awaiting_verification = args.command == "youtube-reconcile-public" and run.published_at is None
            return 2 if awaiting_verification else 0
        if args.command == "youtube-publishing-check":
            with google_client() as client, Session(engine) as session:
                oauth = YouTubeOAuth(engine, config, client)
                row = oauth.connection(session, EPOCHBYTE)
                grant = oauth.open_grant(row)
                result = {
                    "channel_id": row.channel_id, "granted_scopes": sorted(grant.scopes),
                    "refresh_token_saved": bool(grant.refresh_token),
                    "direct_upload_scopes": set(SCOPES).issubset(grant.scopes),
                    "analytics_scope": ANALYTICS_SCOPE in grant.scopes,
                    "uploads_enabled": config.youtube_uploads_enabled,
                    "nonprivate_enabled": config.youtube_nonprivate_enabled,
                }
                if args.refresh:
                    try:
                        # The preflight must leave existing credentials and analytics in place on failure.
                        refreshed = oauth.token_request({
                            "grant_type": "refresh_token", "refresh_token": grant.refresh_token,
                        }, old_grant=grant)
                        response = send(client, "GET", f"{YOUTUBE_API}/channels", params={
                            "part": "id", "mine": "true", "maxResults": 2,
                        }, headers={"Authorization": f"Bearer {refreshed.access_token}"})
                        check_youtube(response)
                        result["refresh_verified"] = True
                        result["remote_channel_verified"] = [item.get("id") for item in response_json(response).get("items", [])] == [EPOCHBYTE]
                        result["granted_scopes"] = sorted(refreshed.scopes)
                        result["direct_upload_scopes"] = set(SCOPES).issubset(refreshed.scopes)
                        result["analytics_scope"] = ANALYTICS_SCOPE in refreshed.scopes
                    except YouTubeProblem as problem:
                        result["remote_check_error"] = problem.code
                print(json.dumps(result, indent=2))
                remote_ok = not args.refresh or result.get("refresh_verified") and result.get("remote_channel_verified")
                return 0 if result["direct_upload_scopes"] and remote_ok else 2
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
