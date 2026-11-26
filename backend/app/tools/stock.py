import json
import re
import shutil
from contextlib import contextmanager
from email.utils import parsedate_to_datetime
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic, time
from urllib.parse import unquote, urlsplit

import httpx
from PIL import Image, ImageOps, ImageStat
from pydantic import ValidationError

from app.agents.provider import ResearchProblem, utc_now
from app.schemas.video import MediaAsset, MediaCredit
from app.tools.public_media import (
    COMMONS_API, COMMONS_FILES, COMMONS_PROPS, IMAGE_MIMES, NASA_ASSETS, VIDEO_MIMES,
    commons_record, modified, nasa_credit, openverse_page_id, permitted_url,
)
from app.tools.video_tools import VideoProblem, VideoTools

SEARCH_ENDPOINTS = {
    "pexels": "https://api.pexels.com/videos/search",
    "pixabay": "https://pixabay.com/api/videos/",
}
LICENSES = {
    "pexels": ("Pexels License", "https://www.pexels.com/license/"),
    "pixabay": ("Pixabay Content License", "https://pixabay.com/service/license-summary/"),
}
DOWNLOAD_HOSTS = {
    "pexels": {"videos.pexels.com", "images.pexels.com", "player.vimeo.com"},
    "pixabay": {"cdn.pixabay.com", "videos.pixabay.com"},
    "nasa": NASA_ASSETS,
    "wikimedia": COMMONS_FILES,
    "openverse": COMMONS_FILES,
}
PAGE_HOSTS = {"pexels": {"www.pexels.com", "pexels.com"}, "pixabay": {"pixabay.com", "www.pixabay.com"}}
MAX_SEARCH_BYTES = 960_000
MAX_DOWNLOAD_BYTES = 80 * 1024 * 1024
CACHE_SECONDS = 24 * 60 * 60


@dataclass(frozen=True)
class StockCandidate:
    url: str
    credit: MediaCredit
    width: int
    height: int
    seconds: float
    position: int
    kind: str = "video"

    @property
    def rank(self) -> float:
        crop_width = min(self.width, self.height * 9 / 16)
        return (
            min(crop_width, 1080) / 105 + (3 if self.height > self.width else 0)
            + min(self.seconds, 15) / 10 - self.position * 0.9
        )


def video_candidates(provider: str, data: dict, retrieved_at) -> list[StockCandidate]:
    results = data.get("videos" if provider == "pexels" else "hits", [])
    if not isinstance(results, list):
        return []
    candidates = []
    for position, item in enumerate(results[:10]):
        if not isinstance(item, dict) or item.get("editorial") or item.get("is_editorial"):
            continue
        if provider == "pexels":
            user = item.get("user")
            author = user if isinstance(user, dict) else {}
            creator, creator_url = author.get("name"), author.get("url")
            page_url = item.get("url")
            variants = item.get("video_files")
        else:
            creator, creator_url = item.get("user"), None
            page_url = item.get("pageURL")
            widths = item.get("videos")
            variants = list(widths.values()) if isinstance(widths, dict) else None
        if (
            not isinstance(creator, str) or not creator.strip()
            or not permitted_url(page_url, PAGE_HOSTS[provider]) or not isinstance(variants, list)
            or not re.fullmatch(r"[0-9]{1,20}", str(item.get("id", "")))
        ):
            continue
        name, license_url = LICENSES[provider]
        try:
            credit = MediaCredit(
                provider=provider, asset_id=str(item["id"]), creator=creator,
                source_url=page_url,
                creator_url=creator_url if permitted_url(creator_url, PAGE_HOSTS[provider]) else None,
                license_name=name, license_url=license_url, license_evidence_url=page_url,
                retrieved_at=retrieved_at, commercial_use=True, modifications=modified("video"),
            )
        except ValidationError:
            continue

        sizes = []
        for variant in variants[:12]:
            if not isinstance(variant, dict):
                continue
            url = variant.get("link" if provider == "pexels" else "url")
            width, height = variant.get("width"), variant.get("height")
            seconds = item.get("duration")
            if (
                not permitted_url(url, DOWNLOAD_HOSTS[provider])
                or not urlsplit(url).path.lower().endswith(".mp4")
                or type(width) is not int or type(height) is not int
                or min(width, height * 9 / 16) < 540 or max(width, height) > 2560
                or type(seconds) not in (int, float) or not 2 <= seconds <= 180
                or (provider == "pexels" and variant.get("file_type") != "video/mp4")
            ):
                continue
            sizes.append(StockCandidate(url, credit, width, height, seconds, position))
        if sizes:
            candidates.append(max(sizes, key=lambda candidate: (candidate.rank, -candidate.width * candidate.height)))
    return sorted(candidates, key=lambda candidate: candidate.rank, reverse=True)


NASA_SEARCH = "https://images-api.nasa.gov/search"
OPENVERSE_SEARCH = "https://api.openverse.org/v1/images/"
SPACE_TERMS = re.compile(
    r"\b(?:moon|lunar|nasa|space|planet\w*|astronom\w*|galax\w*|solar|eclipse|"
    r"mars|jupiter|saturn|asteroid\w*|comet\w*|earth|nebul\w*|telescope\w*)\b", re.I,
)
STOP_WORDS = set("a an and are at by do does for from how in is it of on or the to what why with".split())


def words(phrase: str) -> list[str]:
    return [word.removesuffix("s") for word in re.findall(r"[^\W_]+", phrase.casefold()) if word not in STOP_WORDS]


def relevance(query: str, title: str) -> float:
    tokens = set(words(query))
    title_words = words(title)
    if not tokens:
        return 0.0
    # Distant mentions in a long caption often refer to unrelated objects.
    window = len(tokens) + 1
    return max(
        (len(tokens.intersection(title_words[start:start + window])) / len(tokens)
         for start in range(len(title_words))),
        default=0.0,
    )


def media_identity(provider: str, asset_id: str) -> tuple[str, str]:
    return ("wikimedia" if provider == "openverse" else provider, asset_id)


@contextmanager
def temporary_near(path: Path):
    with NamedTemporaryFile(prefix=f".{path.stem}-", suffix=path.suffix, dir=path.parent, delete=False) as output:
        temporary = Path(output.name)
    try:
        yield temporary
    finally:
        temporary.unlink(missing_ok=True)


class StockSelector:
    def __init__(
        self, client: httpx.Client, keys: dict[str, str], reserve: Callable[[], None],
        cache: Path, tools: VideoTools, *, public: bool = False, openverse: bool = False,
        user_agent: str = "AutoTube/0.1 (local editorial video production; httpx)",
    ):
        self.client = client
        self.keys = keys
        self.reserve = reserve
        self.cache = cache
        self.tools = tools
        self.public = public
        self.openverse = openverse
        self.headers = {"User-Agent": user_agent}
        self.cache.mkdir(parents=True, exist_ok=True)

    def cooldown(self, provider: str, value: str | None = None, *, default: float = 60) -> None:
        path = self.cache / f"{provider}.retry"
        if value is not None:
            try:
                delay = float(value) if value.isdigit() else parsedate_to_datetime(value).timestamp() - time()
            except (ValueError, OverflowError, TypeError):
                delay = default
            with temporary_near(path) as temporary:
                temporary.write_text(str(time() + max(5, delay)), encoding="utf-8")
                temporary.replace(path)
        try:
            if float(path.read_text(encoding="utf-8")) > time():
                raise VideoProblem("stock_rate_limited", f"{provider.title()} is temporarily rate-limited.")
        except (OSError, ValueError):
            pass

    def check_response(self, provider: str, response: httpx.Response, *, asset: bool = False) -> None:
        if response.status_code == 429 or (response.status_code == 503 and "retry-after" in response.headers):
            self.cooldown(provider, response.headers.get("retry-after", ""), default=300)
        if not asset and response.status_code in {401, 403, 500, 502, 503, 504}:
            self.cooldown(provider, "")
        response.raise_for_status()

    def json_request(self, provider: str, url: str, params: dict | None = None, headers: dict | None = None):
        key = sha256(json.dumps([provider, url, params], sort_keys=True).encode()).hexdigest()
        path = self.cache / f"{key}.json"
        try:
            saved_at = path.stat().st_mtime
            if time() - saved_at < CACHE_SECONDS:
                return json.loads(path.read_bytes()), datetime.fromtimestamp(saved_at, UTC)
        except (OSError, ValueError):
            pass
        self.cooldown(provider)
        self.reserve()
        try:
            with self.client.stream(
                "GET", url, params=params, headers=self.headers | (headers or {}), follow_redirects=False,
            ) as response:
                self.check_response(provider, response)
                raw = bytearray()
                for chunk in response.iter_bytes(chunk_size=16_384):
                    raw.extend(chunk)
                    if len(raw) > MAX_SEARCH_BYTES:
                        raise ValueError("Search response is too large")
            data = json.loads(raw)
            if isinstance(data, dict) and isinstance(data.get("error"), dict) and data["error"].get("code") == "maxlag":
                self.cooldown(provider, "60")
            if not isinstance(data, (dict, list)) or (isinstance(data, dict) and "error" in data):
                raise ValueError("Unexpected provider response")
        except httpx.TransportError:
            self.cooldown(provider, "")
            raise VideoProblem("stock_search_failed", f"{provider.title()} is unavailable.") from None
        except (httpx.HTTPError, ValueError):
            raise VideoProblem("stock_search_failed", f"{provider.title()} media request failed.") from None
        with temporary_near(path) as temporary:
            temporary.write_bytes(raw)
            temporary.replace(path)
        return data, utc_now()

    def search(self, provider: str, query: str, portrait: bool = False, *, kind: str = "video") -> list[StockCandidate]:
        if provider == "nasa":
            return self.nasa_search(query, kind)
        if provider in {"wikimedia", "openverse"}:
            return self.commons_search(provider, query, kind)
        headers = {"Authorization": self.keys[provider]} if provider == "pexels" else {}
        if provider == "pexels":
            params = {"query": query, "per_page": 8}
            if portrait:
                params["orientation"] = "portrait"
        else:
            params = {"q": query, "per_page": 8, "safesearch": "true"}
            params["key"] = self.keys[provider]
        data, retrieved_at = self.json_request(provider, SEARCH_ENDPOINTS[provider], params, headers)
        return video_candidates(provider, data, retrieved_at) if isinstance(data, dict) else []

    def nasa_search(self, query: str, kind: str) -> list[StockCandidate]:
        media_type = "image" if kind == "still" else "video"
        data, retrieved_at = self.json_request(
            "nasa", NASA_SEARCH, {"q": query, "media_type": media_type, "page_size": 12},
        )
        collection = data.get("collection") if isinstance(data, dict) else None
        items = collection.get("items") if isinstance(collection, dict) else None
        result = []
        for position, item in enumerate(items if isinstance(items, list) else []):
            if not isinstance(item, dict) or not isinstance(item.get("data"), list) or not item["data"]:
                continue
            entry = item["data"][0]
            if not isinstance(entry, dict) or entry.get("media_type") != media_type:
                continue
            credit = nasa_credit(entry, kind, retrieved_at)
            if credit is None:
                continue
            tags = entry.get("keywords")
            catalog_keywords = " ".join(tag for tag in tags if isinstance(tag, str)) if isinstance(tags, list) else ""
            if max(relevance(query, credit.title or ""), relevance(query, catalog_keywords)) < 0.75:
                continue
            prefix = f"/{media_type}/{credit.asset_id}/"
            matches = []
            if kind == "still":
                links = item.get("links")
                for link in links if isinstance(links, list) else []:
                    if isinstance(link, dict) and link.get("rel") in {"alternate", "canonical"}:
                        matches.append((link.get("href"), link.get("width", 1920), link.get("height", 1080)))
            else:
                href = item.get("href")
                if not permitted_url(href, NASA_ASSETS) or unquote(urlsplit(href).path) != prefix + "collection.json":
                    continue
                variants, _ = self.json_request("nasa", href)
                for variant in variants if isinstance(variants, list) else []:
                    if isinstance(variant, str) and variant.startswith("http://images-assets.nasa.gov/"):
                        variant = "https://" + variant[7:]
                    if isinstance(variant, str) and re.search(r"~(?:medium|large)\.mp4$", variant):
                        matches.append((variant, 1280 if variant.endswith("~large.mp4") else 960, 720 if variant.endswith("~large.mp4") else 540))
            for url, width, height in matches:
                if (
                    permitted_url(url, NASA_ASSETS) and unquote(urlsplit(url).path).startswith(prefix)
                    and type(width) is int and type(height) is int and min(width, height) >= 360
                ):
                    result.append(StockCandidate(url, credit, width, height, 0, position, kind))
        return result

    def commons_search(self, provider: str, query: str, kind: str) -> list[StockCandidate]:
        params = COMMONS_PROPS | {"iiurlwidth": 1280}
        discoveries = {}
        if provider == "openverse":
            data, _ = self.json_request("openverse", OPENVERSE_SEARCH, {
                "q": query, "license": "cc0,pdm,by", "source": "wikimedia", "page_size": 8, "mature": "false",
            })
            results = data.get("results") if isinstance(data, dict) else None
            for item in results if isinstance(results, list) else []:
                if isinstance(item, dict) and (page_id := openverse_page_id(item)):
                    identifier = item.get("id")
                    if isinstance(identifier, str) and re.fullmatch(r"[0-9a-f-]{36}", identifier):
                        discoveries[page_id] = f"https://openverse.org/image/{identifier}"
            if not discoveries:
                return []
            params["pageids"] = "|".join(map(str, discoveries))
        else:
            filetype = "bitmap" if kind == "still" else "video"
            params.update(generator="search", gsrnamespace=6, gsrsearch=f"{query} filetype:{filetype}", gsrlimit=9)
        data, retrieved_at = self.json_request("wikimedia", COMMONS_API, params)
        result = data.get("query") if isinstance(data, dict) else None
        pages = result.get("pages") if isinstance(result, dict) else None
        candidates = []
        for position, page in enumerate(pages if isinstance(pages, list) else []):
            if not isinstance(page, dict):
                continue
            page_id = page.get("pageid")
            discovery = discoveries.get(page_id) if isinstance(page_id, int) else None
            if provider == "openverse" and not discovery:
                continue
            record = commons_record(page, kind, retrieved_at, discovery=discovery)
            if not record:
                continue
            url, width, height, seconds, credit = record
            if (
                type(width) is int and type(height) is int and min(width, height) >= 360
                and type(seconds) in (int, float) and relevance(query, credit.title or "") >= 0.75
            ):
                candidates.append(StockCandidate(url, credit, width, height, seconds, position, kind))
        return candidates

    def download(self, candidate: StockCandidate, path: Path) -> None:
        url, provider = candidate.url, candidate.credit.provider
        if not permitted_url(url, DOWNLOAD_HOSTS[provider]):
            raise VideoProblem("stock_download_failed", "The asset URL is outside its approved host.")
        asset_format = "webm" if urlsplit(url).path.casefold().endswith(".webm") else "mp4"
        if candidate.kind == "still":
            asset_format = "jpg"
        folder = self.cache / "assets"
        folder.mkdir(exist_ok=True)
        cached = folder / f"{sha256(url.encode()).hexdigest()}.{asset_format}"
        try:
            if not cached.is_file() or time() - cached.stat().st_mtime >= CACHE_SECONDS:
                self.fetch_asset(provider, url, candidate.kind, asset_format, cached)
            elif candidate.kind == "still":
                with Image.open(cached, formats=["JPEG"]) as picture:
                    self.require_detail(picture)
            with temporary_near(path) as temporary:
                shutil.copyfile(cached, temporary)
                temporary.replace(path)
        except (httpx.HTTPError, ValueError, OSError, Image.DecompressionBombError, VideoProblem):
            raise VideoProblem("stock_download_failed", "The selected asset was unavailable or invalid.") from None

    @staticmethod
    def require_detail(picture: Image.Image) -> None:
        preview = picture.convert("L").resize((64, 64), Image.Resampling.BOX)
        if ImageStat.Stat(preview).stddev[0] < 4:
            raise ValueError("Still image lacks visible detail")

    def fetch_asset(self, provider: str, url: str, kind: str, asset_format: str, cached: Path) -> None:
        images = kind == "still"
        start = monotonic()
        size = 0
        limit = 16 * 1024 * 1024 if images else MAX_DOWNLOAD_BYTES
        cooldown = "wikimedia-files" if provider in {"openverse", "wikimedia"} else provider
        self.cooldown(cooldown)
        with temporary_near(cached) as raw:
            with self.client.stream("GET", url, follow_redirects=False, headers=self.headers) as response:
                self.check_response(cooldown, response, asset=True)
                content_type = response.headers.get("content-type", "").split(";")[0].lower()
                if content_type not in (IMAGE_MIMES if images else VIDEO_MIMES | {"application/octet-stream"}):
                    raise ValueError("Unexpected download type")
                with raw.open("wb") as output:
                    for chunk in response.iter_bytes(chunk_size=64 * 1024):
                        size += len(chunk)
                        if size > limit or monotonic() - start > 70:
                            raise ValueError("Download exceeded its limits")
                        output.write(chunk)
            if images:
                with Image.open(raw, formats=["JPEG", "PNG", "WEBP"]) as picture, temporary_near(cached) as normalized:
                    if min(picture.size) < 360 or picture.width * picture.height > 32_000_000 or getattr(picture, "n_frames", 1) != 1:
                        raise ValueError("Invalid still image")
                    image = ImageOps.exif_transpose(picture).convert("RGBA")
                    image.thumbnail((2880, 2880), Image.Resampling.LANCZOS)
                    canvas = Image.new("RGB", image.size, "#101827")
                    canvas.paste(image, mask=image.getchannel("A"))
                    self.require_detail(canvas)
                    canvas.save(normalized, "JPEG", quality=94)
                    normalized.replace(cached)
            else:
                info = self.tools.probe(raw, input_format="matroska" if asset_format == "webm" else "mov")
                if not any(
                    stream.get("codec_type") == "video"
                    and stream.get("codec_name") in {"h264", "hevc", "av1", "vp8", "vp9"}
                    and min(stream.get("width", 0), stream.get("height", 0)) >= 360
                    and max(stream.get("width", 0), stream.get("height", 0)) <= 4096
                    for stream in info.get("streams", [])
                ):
                    raise ValueError("No supported video stream")
                raw.replace(cached)

    def select(
        self, keywords: list[str], segment_id: str, used: set[tuple[str, str]], path: Path,
    ) -> MediaAsset:
        queries = list(dict.fromkeys(
            " ".join(re.findall(r"[^\W_]+", phrase)[:9])[:100] for phrase in keywords
        ))
        queries = [query for query in queries if query]
        if not queries:
            raise VideoProblem("missing_media", f"No visual search terms were supplied for {segment_id}.")
        queries = queries[:3]
        searches = [
            (provider, query, portrait, "video")
            for provider in ("pexels", "pixabay") if provider in self.keys
            for query, portrait in (
                [(query, True) for query in queries[:2]] + [(queries[0], False)]
                if provider == "pexels" else [(queries[0], False)]
            )
        ]
        if self.public:
            primary = "nasa" if SPACE_TERMS.search(" ".join(queries)) else "wikimedia"
            public_searches = []
            for query in queries:
                if primary == "nasa":
                    public_searches.append(("nasa", query, False, "still"))
                public_searches.append(("wikimedia", query, False, "still"))
                if self.openverse:
                    public_searches.append(("openverse", query, False, "still"))
                public_searches.append(("wikimedia", query, False, "video"))
                if primary == "nasa":
                    public_searches.append(("nasa", query, False, "video"))
            # Motion terms prefer moving footage. The default favors stills which
            # preserve their framing and consume less of the providers' bandwidth.
            if re.search(r"\b(footage|animation|timelapse|time lapse|video|launching)\b", " ".join(queries), re.I):
                public_searches.sort(key=lambda entry: entry[3] != "video")
            searches = public_searches + searches
        used = {media_identity(*identity) for identity in used}
        attempted = set()
        for provider, query, portrait, kind in searches:
            try:
                candidates = self.search(provider, query, portrait, kind=kind)
            except ResearchProblem as problem:
                if problem.code != "daily_request_limit" or not problem.pause:
                    raise
                continue
            except VideoProblem:
                continue
            candidates.sort(key=lambda candidate: (
                relevance(query, candidate.credit.title or ""), candidate.rank,
            ), reverse=True)
            for candidate in candidates[:8]:
                identity = media_identity(provider, candidate.credit.asset_id)
                if identity in used or candidate.url in attempted:
                    continue
                attempted.add(candidate.url)
                extension = ".jpg" if kind == "still" else ".webm" if candidate.url.split("?")[0].endswith(".webm") else ".mp4"
                target = path.with_suffix(extension)
                try:
                    self.download(candidate, target)
                except VideoProblem:
                    continue
                return MediaAsset(
                    segment_id=segment_id, query=query, path=target, kind=kind,
                    credit=MediaCredit.model_validate(candidate.credit.model_dump() | {"media_url": candidate.url}),
                )
        raise VideoProblem("missing_media", f"No relevant rights-cleared external media was available for {segment_id}.")
