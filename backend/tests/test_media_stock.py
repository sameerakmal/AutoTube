from io import BytesIO
from unittest.mock import Mock

import httpx
import pytest
from PIL import Image, ImageDraw

from app.agents.provider import utc_now
from app.tools.public_media import commons_record, nasa_credit
from app.tools.video_tools import VideoProblem
from app.tools.stock import StockSelector, video_candidates


def pexels_clip(asset_id=108, host="videos.pexels.com"):
    return {
        "id": asset_id, "url": f"https://www.pexels.com/video/scene-{asset_id}/", "duration": 14,
        "user": {"name": "Test Creator", "url": "https://www.pexels.com/@test/"},
        "video_files": [
            {"width": 1080, "height": 1920, "link": f"https://{host}/{asset_id}.mp4", "file_type": "video/mp4"},
        ],
    }


def test_pexels_filters_unapproved_hosts_and_keeps_license_data():
    clips = video_candidates("pexels", {"videos": [
        pexels_clip(1, "unapproved.example"), pexels_clip(2), pexels_clip(3, "user@videos.pexels.com"),
    ]}, utc_now())
    [result] = clips
    assert result.credit.asset_id == "2"
    assert result.credit.creator == "Test Creator"
    assert str(result.credit.license_url) == "https://www.pexels.com/license/"


def test_stock_uses_pixabay_after_pexels_miss_and_caches_queries(tmp_path):
    calls = []
    charges = Mock()
    tools = Mock()
    tools.probe.return_value = {
        "streams": [{"codec_type": "video", "codec_name": "h264", "width": 1080, "height": 1920}],
    }

    def handler(request):
        calls.append(request.url.host)
        if request.url.host == "api.pexels.com":
            assert request.headers["Authorization"] == "mock"
            assert request.url.params["query"] == "crescent moon"
            return httpx.Response(200, json={"videos": []})
        if request.url.host == "pixabay.com":
            return httpx.Response(200, json={"hits": [{
                "id": 17, "duration": 10, "user": "Test Astronomer",
                "pageURL": "https://pixabay.com/videos/moon-17/",
                "videos": {"large": {"width": 1080, "height": 1920, "url": "https://cdn.pixabay.com/moon.mp4"}},
            }]})
        assert request.url.host == "cdn.pixabay.com"
        assert "Authorization" not in request.headers
        return httpx.Response(200, content=b"mock footage", headers={"Content-Type": "video/mp4"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        stock = StockSelector(client, {"pexels": "mock", "pixabay": "mock"}, charges, tmp_path / "cache", tools)
        asset = stock.select(["crescent moon"], "scene_1", set(), tmp_path / "shot.mp4")
        assert asset.credit.provider == "pixabay"
        assert asset.path.read_bytes() == b"mock footage"
        cached = stock.search("pixabay", "crescent moon", portrait=False)
        assert cached[0].credit.asset_id == "17"
    assert calls == ["api.pexels.com", "api.pexels.com", "pixabay.com", "cdn.pixabay.com"]
    assert charges.call_count == 3


def test_stock_prefers_unique_portrait_and_accounts_for_search_only(tmp_path):
    charges = Mock()
    tools = Mock()
    tools.probe.return_value = {"streams": [{"codec_type": "video", "codec_name": "h264", "width": 1080, "height": 1920}]}

    def handler(request):
        if request.url.host == "api.pexels.com":
            assert request.url.params["orientation"] == "portrait"
            return httpx.Response(200, json={"videos": [pexels_clip(), pexels_clip(109)]})
        assert request.url.path == "/109.mp4"
        return httpx.Response(200, content=b"clip", headers={"Content-Type": "video/mp4"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        selector = StockSelector(client, {"pexels": "mock"}, charges, tmp_path / "cache", tools)
        asset = selector.select(["moon"], "scene_2", {("pexels", "108")}, tmp_path / "second.mp4")
    charges.assert_called_once()
    assert asset.credit.asset_id == "109"


def test_stock_rate_limit_skips_provider_and_survives_new_selector(tmp_path):
    calls = []

    def handler(request):
        calls.append(request.url.host)
        return httpx.Response(429, headers={"Retry-After": "120"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        for _ in range(2):
            selector = StockSelector(client, {"pexels": "fake", "pixabay": "fake"}, Mock(), tmp_path, Mock())
            with pytest.raises(VideoProblem) as caught:
                selector.select(["moon"], "scene_2", set(), tmp_path / "clip.mp4")
            assert caught.value.code == "missing_media"
    assert calls == ["api.pexels.com", "pixabay.com"]


def commons_image(**overrides):
    metadata = {
        "Artist": "<a href='/User:Jane'>Jane Example</a>", "LicenseShortName": "CC BY 4.0",
        "LicenseUrl": "https://creativecommons.org/licenses/by/4.0", "Restrictions": "",
    } | overrides
    return {
        "pageid": 512, "title": "File:Crescent moon.jpg", "ns": 6, "imagerepository": "local",
        "imageinfo": [{
            "url": "https://upload.wikimedia.org/wikipedia/commons/a/b/Crescent_moon.jpg",
            "descriptionurl": "https://commons.wikimedia.org/wiki/File:Crescent_moon.jpg",
            "mime": "image/jpeg", "width": 720, "height": 540, "size": 25000,
            "extmetadata": {key: {"value": value} for key, value in metadata.items()},
        }],
    }


@pytest.mark.parametrize("overrides", [
    {"Restrictions": "personality"}, {"Permission": "Editorial use only"},
    {"LicenseShortName": "CC BY-NC 4.0"}, {"LicenseShortName": "CC BY-ND 4.0"},
    {"LicenseShortName": "CC BY-SA 4.0"}, {"LicenseUrl": "https://unverified.example/by/4.0"},
])
def test_commons_excludes_uncleared_adaptations_and_inconsistent_rights(overrides):
    assert commons_record(commons_image(**overrides), "still", utc_now()) is None


def test_nasa_unmarked_or_third_party_records_are_excluded():
    entry = {"nasa_id": "GSFC_20171208_Archive_e000864", "center": "GSFC",
             "title": "Moon Phases 2015, Northern Hemisphere"}
    assert nasa_credit(entry, "still", utc_now()).commercial_use
    assert nasa_credit(entry | {"description": "Courtesy of another photographer"}, "still", utc_now()) is None
    assert nasa_credit(entry | {"nasa_id": "unverified"}, "still", utc_now()) is None


def test_keyless_openverse_fallback_checks_origin_and_caches_download(tmp_path):
    calls = []
    jpeg = BytesIO()
    picture = Image.new("RGB", (720, 540), "#303c6a")
    ImageDraw.Draw(picture).ellipse((140, 90, 580, 450), fill="white")
    picture.save(jpeg, "JPEG")

    def handler(request):
        calls.append(request.url.host)
        if request.url.host == "images-api.nasa.gov":
            return httpx.Response(429)
        if request.url.host == "api.openverse.org":
            return httpx.Response(200, json={"results": [{
                "id": "f141fded-f98e-4c2d-973e-ae32a9588df6", "title": "Crescent moon",
                "foreign_landing_url": "https://commons.wikimedia.org/w/index.php?curid=512",
                "url": "https://unverified.example/image.jpg",
            }]})
        if request.url.host == "commons.wikimedia.org":
            pages = [commons_image()] if request.url.params.get("pageids") == "512" else []
            return httpx.Response(200, json={"query": {"pages": pages}})
        assert request.url.host == "upload.wikimedia.org"
        return httpx.Response(200, content=jpeg.getvalue(), headers={"Content-Type": "image/jpeg"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        for index in range(2):
            selector = StockSelector(client, {}, Mock(), tmp_path, Mock(), public=True, openverse=True)
            asset = selector.select(["crescent moon"], "hook", set(), tmp_path / f"shot-{index}.mp4")
            assert asset.path.suffix == ".jpg"
            assert asset.path.is_file()
            assert asset.credit.provider == "openverse"
            assert asset.credit.creator == "Jane Example"
            assert asset.credit.commercial_use
            assert asset.credit.license_evidence_url.host == "commons.wikimedia.org"
            assert asset.credit.discovery_url.host == "openverse.org"
    assert calls == [
        "images-api.nasa.gov", "commons.wikimedia.org", "api.openverse.org", "commons.wikimedia.org", "upload.wikimedia.org",
    ]
