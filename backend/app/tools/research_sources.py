from datetime import datetime
from email.utils import parsedate_to_datetime
from hashlib import sha256
from html.parser import HTMLParser
from time import monotonic
from typing import Protocol
from urllib.parse import urlsplit
from xml.etree.ElementTree import ParseError

import httpx
from defusedxml.ElementTree import fromstring
from defusedxml.common import DefusedXmlException

from app.agents.provider import ResearchProblem, utc_now
from app.schemas.research import SourceDocument
from app.schemas.settings import ChannelSettings

APPROVED_FEEDS = {
    "https://www.nasa.gov/feed/": {"www.nasa.gov", "science.nasa.gov"},
    "https://science.nasa.gov/feed/": {"science.nasa.gov", "www.nasa.gov"},
}
MAX_FEED_BYTES = 512 * 1024
MAX_FEED_ENTRIES = 10
MAX_FEED_SECONDS = 30


class ResearchSources(Protocol):
    def discover(self, settings: ChannelSettings) -> tuple[list[SourceDocument], list[str]]: ...


class SummaryParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def clean_text(raw: str) -> str:
    parser = SummaryParser()
    parser.feed(raw)
    return " ".join(" ".join(parser.parts).split())


def published_time(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        parsed = parsedate_to_datetime(text)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if parsed and parsed.tzinfo is not None else None


def parse_feed(raw: bytes, trusted_hosts: set[str]) -> list[SourceDocument]:
    try:
        root = fromstring(raw, forbid_dtd=True)
    except (DefusedXmlException, ParseError):
        raise ResearchProblem("invalid_feed", "A feed returned invalid or unsafe XML") from None
    if root.tag != "rss":
        raise ResearchProblem("invalid_feed", "A feed returned an unsupported format")

    sources = []
    retrieved_at = utc_now()
    for item in root.findall("./channel/item")[:MAX_FEED_ENTRIES]:
        url = (item.findtext("link") or "").strip()
        try:
            parts = urlsplit(url)
            if (
                parts.scheme != "https" or parts.netloc not in trusted_hosts
                or not parts.path or parts.path == "/"
            ):
                continue
        except ValueError:
            continue
        title = clean_text(item.findtext("title") or "")[:400]
        text = clean_text(item.findtext("description") or "")[:4000]
        if title and text:
            sources.append(SourceDocument(
                source_id=sha256(url.encode()).hexdigest()[:16],
                url=url,
                title=title,
                text=text,
                retrieved_at=retrieved_at,
                published_at=published_time(item.findtext("pubDate")),
            ))
    return sources


class ApprovedRssSources:
    def __init__(self, client: httpx.Client) -> None:
        self.client = client

    def discover(self, settings: ChannelSettings) -> tuple[list[SourceDocument], list[str]]:
        feeds = list(dict.fromkeys(str(feed) for feed in settings.preferred_sources))
        if not feeds or any(feed not in APPROVED_FEEDS for feed in feeds):
            raise ResearchProblem(
                "unapproved_source", "Configure one or more supported RSS feed URLs in channel settings"
            )

        documents: dict[str, SourceDocument] = {}
        notes: list[str] = []
        for feed in feeds:
            try:
                feed_start = monotonic()
                with self.client.stream("GET", feed, follow_redirects=False) as response:
                    response.raise_for_status()
                    data = bytearray()
                    for chunk in response.iter_bytes(chunk_size=16 * 1024):
                        data.extend(chunk)
                        if len(data) > MAX_FEED_BYTES:
                            raise ResearchProblem("oversize_feed", "An RSS feed exceeded its size limit")
                        if monotonic() - feed_start > MAX_FEED_SECONDS:
                            raise ResearchProblem("slow_feed", "An RSS feed exceeded its download time limit")
                for document in parse_feed(bytes(data), APPROVED_FEEDS[feed]):
                    documents.setdefault(document.source_id, document)
            except (httpx.HTTPError, ResearchProblem, ValueError):
                notes.append(f"Could not read approved feed {feed}")

        if not documents:
            raise ResearchProblem("sources_unavailable", "No usable entries were retrieved from approved feeds", pause=True)
        return list(documents.values()), notes
