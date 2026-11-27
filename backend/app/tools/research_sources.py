import logging
import re
from collections.abc import Callable
from datetime import datetime
from email.utils import parsedate_to_datetime
from hashlib import sha256
from html.parser import HTMLParser
from time import monotonic
from typing import Protocol, TypeVar
from urllib.parse import urlencode, urljoin, urlsplit
from xml.etree.ElementTree import ParseError

import httpx
from defusedxml.ElementTree import fromstring
from defusedxml.common import DefusedXmlException

from app.agents.provider import ResearchProblem, utc_now
from app.schemas.research import RankedTopic, SourceDocument
from app.schemas.settings import ChannelSettings

logger = logging.getLogger(__name__)
NASA_HOSTS = {"www.nasa.gov", "science.nasa.gov"}
APPROVED_FEEDS = {
    "https://www.nasa.gov/feed/": NASA_HOSTS,
    "https://science.nasa.gov/feed/": NASA_HOSTS,
    "https://www.nasa.gov/news-release/feed/": NASA_HOSTS,
    "https://www.nasa.gov/centers-and-facilities/jpl/feed/": NASA_HOSTS,
    "https://esahubble.org/news/feed/": {"esahubble.org", "www.esahubble.org"},
    "https://esawebb.org/news/feed/": {"esawebb.org", "www.esawebb.org"},
}
SUPPLEMENTAL_FEEDS = (
    "https://www.nasa.gov/news-release/feed/",
    "https://www.nasa.gov/centers-and-facilities/jpl/feed/",
    "https://esahubble.org/news/feed/",
    "https://esawebb.org/news/feed/",
)
ARTICLE_HOSTS = set().union(*APPROVED_FEEDS.values(), {"www.esa.int", "spaceplace.nasa.gov", "www.jpl.nasa.gov"})
EVERGREEN_TOPICS = (
    ("How Astronomers Find Exoplanets", "Explain how starlight reveals planets beyond our Solar System.", (
        "https://science.nasa.gov/exoplanets/how-we-find-and-characterize/",
        "https://www.esa.int/articles/about-us/directorates/science/exoplanets/how-to-find-an-exoplanet",
    )),
    ("Why Solar and Lunar Eclipses Look Different", "Explain which object blocks sunlight during each type of eclipse.", (
        "https://science.nasa.gov/eclipses/",
        "https://science.nasa.gov/eclipses/types/",
    )),
)
MAX_FEED_BYTES = 512 * 1024
MAX_PAGE_BYTES = 1024 * 1024
MAX_FEED_ENTRIES = 10
MAX_FEED_SECONDS = 12
MAX_REDIRECTS = 2
MAX_ARTICLE_ATTEMPTS = 3
TRANSIENT_STATUS = {408, 425, 429, 500, 502, 503, 504}
SourceResult = TypeVar("SourceResult")


def approved_url(url: str, hosts: set[str]) -> bool:
    try:
        parts = urlsplit(url)
        return parts.scheme == "https" and parts.netloc in hosts
    except ValueError:
        return False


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
    except (DefusedXmlException, ParseError) as exc:
        raise ResearchProblem("invalid_feed", f"A feed returned invalid or unsafe XML ({exc})") from None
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


class ArticleParser(HTMLParser):
    """Extract paragraphs and search-result links inside an official page's main content."""
    def __init__(self) -> None:
        super().__init__()
        self.in_content = False
        self.excluded = 0
        self.current: list[str] | None = None
        self.paragraphs: list[str] = []
        self.links: list[str] = []
        self.title = ""
        self.capture_title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == "meta" and attributes.get("property") == "og:title":
            self.title = attributes.get("content") or self.title
        if tag == "title" and not self.title:
            self.capture_title = True
        if tag in {"main", "article"}:
            self.in_content = True
        if tag in {"script", "style", "nav", "aside", "footer"}:
            self.excluded += 1
        if not self.in_content or self.excluded:
            return
        if tag == "p":
            self.current = []
        if tag == "a" and (href := attributes.get("href")):
            self.links.append(href)

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self.capture_title = False
        if tag in {"script", "style", "nav", "aside", "footer"}:
            self.excluded = max(0, self.excluded - 1)
        if tag == "p" and self.current is not None:
            paragraph = " ".join("".join(self.current).split())
            if len(paragraph.split()) >= 8:
                self.paragraphs.append(paragraph)
            self.current = None
        if tag == "main":
            self.in_content = False

    def handle_data(self, data: str) -> None:
        if self.capture_title:
            self.title += data
        if self.current is not None and not self.excluded:
            self.current.append(data)


class ApprovedRssSources:
    def __init__(self, client: httpx.Client) -> None:
        self.client = client

    def read(self, url: str, hosts: set[str], limit: int, *, html: bool = False) -> tuple[bytes, str]:
        started = monotonic()
        for _ in range(MAX_REDIRECTS + 1):
            if not approved_url(url, hosts):
                raise ResearchProblem("blocked_redirect", "redirect outside approved HTTPS hosts")
            remaining = MAX_FEED_SECONDS - (monotonic() - started)
            if remaining <= 0:
                raise ResearchProblem("source_timeout", "download exceeded its time limit", pause=True)
            with self.client.stream("GET", url, follow_redirects=False, timeout=min(6, remaining)) as response:
                if response.is_redirect and response.has_redirect_location:
                    url = urljoin(url, response.headers["Location"])
                    continue
                status = response.status_code
                if status != 200:
                    raise ResearchProblem(
                        "source_http", f"HTTP {status}", pause=status in TRANSIENT_STATUS,
                        retry_after=1 if status == 429 or "Retry-After" in response.headers else None,
                    )
                content_type = response.headers.get("content-type", "").split(";", 1)[0].lower()
                if html and content_type and content_type not in {"text/html", "application/xhtml+xml", "text/plain"}:
                    raise ResearchProblem("not_html", f"expected HTML and received {content_type}")
                data = bytearray()
                for chunk in response.iter_bytes(chunk_size=16 * 1024):
                    data.extend(chunk)
                    if len(data) > limit:
                        raise ResearchProblem("oversize_source", "response exceeded its size limit")
                    if monotonic() - started > MAX_FEED_SECONDS:
                        raise ResearchProblem("source_timeout", "download exceeded its time limit", pause=True)
                return bytes(data), str(response.url)
        raise ResearchProblem("redirect_limit", "exceeded the approved redirect limit")

    def attempt(self, url: str, load: Callable[[], SourceResult], notes: list[str], *,
                retry_transient: bool = False) -> SourceResult | None:
        for attempt in range(2 if retry_transient else 1):
            defer_retry = False
            try:
                return load()
            except ResearchProblem as problem:
                reason, transient = str(problem), problem.pause
                defer_retry = problem.retry_after is not None
            except httpx.TimeoutException as problem:
                reason, transient = type(problem).__name__, True
            except httpx.TransportError as problem:
                reason, transient = type(problem).__name__, True
            except (httpx.HTTPError, ValueError) as problem:
                reason, transient = type(problem).__name__, False
            retry = transient and retry_transient and not defer_retry and attempt == 0
            note = f"Source {url} failed ({'transient' if transient else 'unusable'}). {reason.rstrip('.')}."
            if retry:
                note += " Retrying this endpoint once."
            notes.append(note)
            logger.warning("%s", note)
            if not retry:
                return None

    def feed(self, url: str) -> list[SourceDocument]:
        raw, _ = self.read(url, APPROVED_FEEDS[url], MAX_FEED_BYTES)
        documents = parse_feed(raw, APPROVED_FEEDS[url])
        if not documents:
            raise ResearchProblem("empty_feed", "feed had no usable approved entries")
        return documents

    def discover(self, settings: ChannelSettings) -> tuple[list[SourceDocument], list[str]]:
        preferred = [str(feed) for feed in settings.preferred_sources]
        if any(feed not in APPROVED_FEEDS for feed in preferred):
            raise ResearchProblem("unapproved_source", "Configure only supported RSS feed URLs in channel settings")

        feeds = dict.fromkeys([*preferred, *SUPPLEMENTAL_FEEDS])
        # The News Release feed duplicates the general NASA feed, so use it only if the latter failed.
        general = "https://www.nasa.gov/feed/"
        news = "https://www.nasa.gov/news-release/feed/"
        healthy_general = False
        batches = []
        notes: list[str] = []
        for feed in feeds:
            if feed == news and healthy_general:
                continue
            documents = self.attempt(feed, lambda: self.feed(feed), notes, retry_transient=True)
            if documents:
                healthy_general |= feed == general
                batches.append(documents)
        # Interleave publishers while eliminating syndicated entries with identical titles.
        documents_by_title: dict[str, SourceDocument] = {}
        for offset in range(MAX_FEED_ENTRIES):
            for batch in batches:
                if offset < len(batch):
                    document = batch[offset]
                    documents_by_title.setdefault(document.title.casefold(), document)
        return list(documents_by_title.values()), notes

    def page(self, url: str) -> tuple[str, ArticleParser]:
        raw, final_url = self.read(url, ARTICLE_HOSTS, MAX_PAGE_BYTES, html=True)
        parser = ArticleParser()
        parser.feed(raw.decode("utf-8", errors="replace"))
        parser.close()
        return final_url, parser

    def article(self, url: str, original: SourceDocument | None = None) -> SourceDocument:
        final_url, parser = self.page(url)
        return self.article_document(final_url, parser, original)

    def article_document(self, final_url: str, parser: ArticleParser,
                         original: SourceDocument | None) -> SourceDocument:
        text = " ".join(dict.fromkeys(parser.paragraphs))[:4000].strip()
        title = original.title if original else parser.title.strip()[:400]
        if not title or not text:
            raise ResearchProblem("empty_article", "no readable article paragraphs")
        return SourceDocument(
            source_id=sha256(f"article:{final_url}".encode()).hexdigest()[:16], url=final_url,
            title=title, text=text, retrieved_at=utc_now(),
            published_at=original.published_at if original else None,
        )

    def alternatives(self, topic: RankedTopic, documents: list[SourceDocument]) -> tuple[list[SourceDocument], list[str]]:
        by_url = {str(document.url): document for document in documents}
        selected = [document for document in documents if document.source_id in topic.source_ids]
        # Search the official site using terms from the publisher's headline, when available.
        basis = selected[0].title if selected else topic.title
        stop = {"about", "after", "from", "into", "nasa", "prepares", "space", "stars", "that", "their", "these", "this", "through", "what", "when", "with"}
        terms = list(dict.fromkeys(word for word in re.findall(r"[a-z0-9]{4,}", basis.lower()) if word not in stop))

        def matches(value: str) -> int:
            words = set(re.findall(r"[a-z0-9]+", value.lower()))
            return len(words.intersection(terms))

        notes: list[str] = []
        articles: list[SourceDocument] = []
        visited: set[str] = set()

        def relevant_links(base: str, page: ArticleParser) -> list[str]:
            links = []
            for link in page.links:
                try:
                    url = urljoin(base, link).split("#", 1)[0]
                    parts = urlsplit(url)
                except ValueError:
                    continue
                if (
                    approved_url(url, ARTICLE_HOSTS) and not parts.query
                    and not parts.path.startswith("/wp-content/")
                    and not re.search(r"\.(?:avif|gif|jpe?g|mp[34]|pdf|png|svg|webp|zip)$", parts.path, re.I)
                    and matches(parts.path) >= max(1, min(2, len(terms)))
                ):
                    links.append(url)
            return links

        if selected:
            original = selected[0]
            url = str(original.url)
            visited.add(url)
            result = self.attempt(url, lambda: self.page(url), notes)
            if result:
                base, page = result
                visited.add(base)
                article = self.attempt(base, lambda: self.article_document(base, page, original), notes)
                if article and article.text != original.text:
                    articles.append(article)
                linked = relevant_links(base, page)
            else:
                linked = []
        else:
            linked = []

        search_hits: list[str] = []
        # Mission or object names in both titles often form a less restrictive query.
        shared = [term for term in terms if term in topic.title.lower()]
        query = " ".join((shared if len(shared) >= 2 else terms)[:3])
        if query:
            search = "https://science.nasa.gov/?" + urlencode({"s": query})
            result = self.attempt(search, lambda: self.page(search), notes)
            if result:
                base, page = result
                search_hits = relevant_links(base, page)
        related = sorted(
            (document for document in documents if document not in selected and matches(document.title) >= 2),
            key=lambda document: -matches(document.title),
        )
        targets = dict.fromkeys([
            *linked, *search_hits, *(str(document.url) for document in related),
            *(str(document.url) for document in selected[1:]),
        ])
        available_slots = MAX_ARTICLE_ATTEMPTS - int(bool(selected))
        for url in [target for target in targets if target not in visited][:available_slots]:
            original = by_url.get(url)
            document = self.attempt(url, lambda: self.article(url, original), notes)
            if document and (original is None or document.text != original.text):
                articles.append(document)
        articles.extend(related[:2])
        return articles, notes

    def evergreen(self, urls: tuple[str, ...]) -> tuple[list[SourceDocument], list[str]]:
        notes: list[str] = []
        documents = []
        for url in urls:
            document = self.attempt(url, lambda: self.article(url), notes, retry_transient=True)
            if document:
                documents.append(document)
        return documents, notes
