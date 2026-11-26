import logging
import re


class RedactYouTubeUrls(logging.Filter):
    urls = re.compile(r"((?:/api/v1/youtube/callback/?|/upload/youtube/v3/videos|youtubeanalytics\.googleapis\.com/v2/reports)\?)[^\s\"'<>]+")

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name == "uvicorn.access" and isinstance(record.args, tuple) and len(record.args) == 5:
            client, method, path, version, status = record.args
            record.args = (client, method, self.urls.sub(r"\1[redacted]", str(path)), version, status)
            return True
        message = record.getMessage()
        sanitized = self.urls.sub(r"\1[redacted]", message)
        if sanitized != message:
            record.msg, record.args = sanitized, ()
        return True


def install_youtube_log_redaction() -> None:
    for name in ("uvicorn.access", "httpx", "httpcore.http11", "httpcore.http2"):
        logger = logging.getLogger(name)
        if not any(isinstance(item, RedactYouTubeUrls) for item in logger.filters):
            logger.addFilter(RedactYouTubeUrls())
