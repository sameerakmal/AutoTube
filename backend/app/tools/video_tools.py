import json
import subprocess
from pathlib import Path
from typing import Any

from app.core.config import AppConfig
from app.core.execution import media_descriptors
from app.graph.state import WorkflowStage


class VideoProblem(Exception):
    def __init__(self, code: str, message: str, retry_at: WorkflowStage | None = None):
        super().__init__(message)
        self.code = code
        self.retry_at = retry_at


class VideoTools:
    def __init__(self, config: AppConfig):
        self.ffmpeg_bin = config.ffmpeg
        self.ffprobe_bin = config.ffprobe

    @staticmethod
    def run(
        executable: str, args: list[str], *, cwd: Path | None = None, timeout: int = 120,
        input_bytes: bytes | None = None,
    ):
        try:
            return subprocess.run(
                [executable, *args], cwd=cwd, capture_output=True, check=True, timeout=timeout,
                input=input_bytes, pass_fds=media_descriptors(),
            )
        except FileNotFoundError:
            raise VideoProblem("media_tool_missing", f"Install or configure {Path(executable).name}.") from None
        except subprocess.TimeoutExpired:
            raise VideoProblem("media_tool_timeout", "The local media command exceeded its time limit.") from None
        except subprocess.CalledProcessError as exc:
            # FFmpeg inputs here are local files. Limit diagnostic output.
            diagnostic = " ".join(exc.stderr.decode(errors="replace").split()[-60:])[:500]
            raise VideoProblem("media_tool_failed", diagnostic or "The local media command failed.") from None

    def ffmpeg(self, args: list[str], **kwargs):
        return self.run(self.ffmpeg_bin, ["-nostdin", "-hide_banner", *args], **kwargs)

    def probe(self, path: Path, *, input_format: str | None = None) -> dict[str, Any]:
        format_args = ["-f", input_format] if input_format else []
        result = self.run(
            self.ffprobe_bin,
            [
                "-v", "error", "-protocol_whitelist", "file", *format_args, "-show_streams", "-show_format",
                "-of", "json", str(path),
            ],
            timeout=30,
        )
        return json.loads(result.stdout)
