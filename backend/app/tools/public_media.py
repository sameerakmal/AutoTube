"""Parse rights and media records from the public catalog APIs."""
import re
from html import unescape
from urllib.parse import quote, urlsplit

from app.schemas.video import MediaCredit

NASA_POLICY = "https://www.nasa.gov/nasa-brand-center/images-and-media/"
NASA_ASSETS = {"images-assets.nasa.gov"}
COMMONS_API = "https://commons.wikimedia.org/w/api.php"
COMMONS_FILES = {"upload.wikimedia.org"}
COMMONS_PROPS = {
    "action": "query", "format": "json", "formatversion": 2, "prop": "imageinfo",
    "iiprop": "url|size|mime|extmetadata", "iiextmetadatalanguage": "en", "maxlag": 5,
    "iiextmetadatafilter": "Artist|LicenseShortName|LicenseUrl|Copyrighted|Restrictions|Permission",
}
# NASA search does not include a license field for most assets. These specific
# SVS visuals were matched to their original NASA production credits.
NASA_REVIEWED = {
    "GSFC_20171208_Archive_e000864": (
        "Moon Phases 2015, Northern Hemisphere", "https://svs.gsfc.nasa.gov/4236/",
    ),
    "GSFC_20171208_Archive_e000868": (
        "Full Moon", "https://svs.gsfc.nasa.gov/4236/",
    ),
}
IMAGE_MIMES = {"image/jpeg", "image/png", "image/webp"}
VIDEO_MIMES = {"video/mp4", "video/webm"}
NASA_RISK = re.compile(
    r"copyright|third.party|all rights reserved|used (?:with|by) permission|courtesy of|"
    r"trademark|\blogo\b|\bastronauts?\b|\bportrait\b|\bportraiture\b",
    re.I,
)


def permitted_url(value: object, hosts: set[str]) -> bool:
    if not isinstance(value, str) or len(value) > 2500:
        return False
    try:
        parts = urlsplit(value)
        return parts.scheme == "https" and parts.netloc in hosts and bool(parts.path)
    except ValueError:
        return False


def text(value: object) -> str:
    return " ".join(unescape(re.sub(r"<[^>]*>", "", value)).split()) if isinstance(value, str) else ""


def modified(kind: str) -> str:
    if kind == "still":
        return "Framed for vertical video, animated with pan and zoom, and edited with transitions."
    return "Framed and edited to match narration, with transitions. Original audio removed."


def nasa_credit(item: dict, kind: str, retrieved_at) -> MediaCredit | None:
    asset_id = item.get("nasa_id")
    if not isinstance(asset_id, str) or not re.fullmatch(r"[A-Za-z0-9_ .-]{1,100}", asset_id):
        return None
    title = text(item.get("title"))
    source = f"https://images.nasa.gov/details/{quote(asset_id, safe='')}"
    notes = " ".join(text(item.get(field)) for field in ("title", "description", "description_508"))
    if not title or NASA_RISK.search(notes):
        return None
    reviewed = NASA_REVIEWED.get(asset_id)
    credit = text(item.get("photographer"))
    secondary = text(item.get("secondary_creator"))
    if reviewed and title == reviewed[0] and item.get("center") == "GSFC" and not (credit or secondary):
        evidence = reviewed[1]
        creator = "NASA Scientific Visualization Studio"
    elif (
        not secondary
        and re.fullmatch(r"NASA(?:/(?:GSFC|JSC|KSC|ARC|GRC|LARC|MSFC|AFRC|Goddard))?", credit, re.I)
        and re.search(r"\bpublic domain\b|\bU\.S\. government work\b", notes, re.I)
    ):
        evidence, creator = source, credit
    else:
        return None
    return MediaCredit(
        provider="nasa", asset_id=asset_id, title=title[:300], creator=creator, source_url=source,
        license_name="NASA media usage guidelines", license_url=NASA_POLICY, license_evidence_url=evidence,
        retrieved_at=retrieved_at, commercial_use=True, modifications=modified(kind),
    )


def commons_license(metadata: dict) -> tuple[str, str | None] | None:
    label = metadata.get("LicenseShortName", "").casefold()
    raw = metadata.get("LicenseUrl", "")
    if metadata.get("Restrictions") or metadata.get("Permission"):
        return None
    if label == "public domain" and metadata.get("Copyrighted", "").casefold() == "false":
        if not raw or re.fullmatch(r"https?://creativecommons\.org/publicdomain/mark/1\.0/?(?:deed\.[a-z-]+)?", raw):
            return "Public domain", None
        return None
    if label in {"cc0", "cc-zero", "cc0 1.0"} and re.fullmatch(
        r"https?://creativecommons\.org/publicdomain/zero/1\.0/?(?:deed\.[a-z-]+)?", raw,
    ):
        return "CC0 1.0", "https://creativecommons.org/publicdomain/zero/1.0/"
    match = re.fullmatch(r"cc by (1\.0|2\.0|2\.5|3\.0|4\.0)", label)
    if match:
        version = match[1]
        path = f"creativecommons.org/licenses/by/{version}/"
        if re.fullmatch(r"https?://" + re.escape(path[:-1]) + r"/?(?:deed\.[a-z-]+)?", raw):
            return f"CC BY {version}", "https://" + path
    return None


def commons_record(page: dict, kind: str, retrieved_at, *, discovery: str | None = None):
    items = page.get("imageinfo", [])
    if not isinstance(items, list) or not items or not isinstance(items[0], dict):
        return None
    info = items[0]
    title, asset_id = page.get("title"), page.get("pageid")
    source = info.get("descriptionurl")
    if (
        type(asset_id) is not int or asset_id < 1 or page.get("ns") != 6
        or page.get("imagerepository") != "local" or not isinstance(title, str)
        or not permitted_url(source, {"commons.wikimedia.org"})
        or info.get("mime") not in (IMAGE_MIMES if kind == "still" else VIDEO_MIMES)
    ):
        return None
    ext = info.get("extmetadata")
    if not isinstance(ext, dict):
        return None
    metadata = {key: text(value.get("value")) for key, value in ext.items() if isinstance(value, dict)}
    license_info = commons_license(metadata)
    creator = metadata.get("Artist", "")
    if not license_info or not creator or len(creator) > 200 or creator.casefold() in {"unknown", "unknown author"}:
        return None
    license_name, license_url = license_info
    size = info.get("size")
    url, width, height = info.get("url"), info.get("width"), info.get("height")
    # Use the original image when reasonably sized. Commons may rate-limit
    # thumbnail generation for arbitrary widths.
    if kind == "still" and type(size) is int and size > 10 * 1024 * 1024:
        url, width, height = info.get("thumburl"), info.get("thumbwidth"), info.get("thumbheight")
    elif type(size) is int and size > 80 * 1024 * 1024:
        return None
    if not permitted_url(url, COMMONS_FILES):
        return None
    credit = MediaCredit(
        provider="openverse" if discovery else "wikimedia", asset_id=str(asset_id),
        title=title.removeprefix("File:")[:300], creator=creator, source_url=source,
        license_name=license_name, license_url=license_url, license_evidence_url=source,
        discovery_url=discovery, retrieved_at=retrieved_at, commercial_use=True, modifications=modified(kind),
    )
    return url, width, height, info.get("duration", 0), credit


def openverse_page_id(result: dict) -> int | None:
    source = result.get("foreign_landing_url")
    if not permitted_url(source, {"commons.wikimedia.org"}) or result.get("mature"):
        return None
    match = re.fullmatch(r"curid=([1-9][0-9]{0,14})", urlsplit(source).query)
    return int(match[1]) if match and urlsplit(source).path == "/w/index.php" else None
