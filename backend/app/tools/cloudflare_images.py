import base64
import json
import re
import sqlite3
from contextlib import closing
from decimal import Decimal, ROUND_CEILING
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import sleep
from uuid import UUID

import httpx
from PIL import Image

from app.agents.provider import ResearchProblem, retry_delay, utc_now
from app.core.config import AppConfig

MODEL = "@cf/black-forest-labs/flux-2-klein-4b"
WIDTH, HEIGHT = 720, 1280
DAILY_LIMIT = 9_000
# Six output tiles at the published rate cost about 156.55 Neurons.
# Reserve with headroom and account in thousandths to preserve fractional charges.
RESERVATION = 200
EXTRA_ATTEMPTS = 4
MAX_RESPONSE_BYTES = 16 * 1024 * 1024


def reported_neurons(response: httpx.Response) -> int | None:
    value = response.headers.get("cf-ai-neurons", "")
    if not re.fullmatch(r"[0-9]{1,8}(?:\.[0-9]{1,12})?", value):
        return None
    return int((Decimal(value) * 1000).to_integral_value(rounding=ROUND_CEILING))


class ImageLedger:
    def __init__(self, path: Path, account: str):
        self.path = path
        self.account = account.lower()
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS image_runs (
                    account TEXT NOT NULL, utc_day TEXT NOT NULL, run_id TEXT NOT NULL,
                    PRIMARY KEY (account, utc_day)
                );
                CREATE TABLE IF NOT EXISTS image_requests (
                    id INTEGER PRIMARY KEY, account TEXT NOT NULL, utc_day TEXT NOT NULL,
                    run_id TEXT NOT NULL, target TEXT NOT NULL, initial INTEGER NOT NULL,
                    reserved INTEGER NOT NULL, actual INTEGER, status INTEGER
                );
                CREATE INDEX IF NOT EXISTS image_requests_day ON image_requests (account, utc_day);
                CREATE INDEX IF NOT EXISTS image_requests_run ON image_requests (account, run_id);
            """)

    def reserve(self, run_id: UUID, target: str, *, strict_quota: bool = False, allow_additional_run: bool = False) -> int | None:
        day = utc_now().date().isoformat()
        run = str(run_id)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            owner = db.execute(
                "SELECT run_id FROM image_runs WHERE account = ? AND utc_day = ?", (self.account, day),
            ).fetchone()
            total, blocked = db.execute(
                """SELECT COALESCE(SUM(COALESCE(actual, reserved)), 0),
                          COALESCE(MAX(status IN (401, 402, 403, 429)
                                       OR (status = 200 AND actual IS NULL)), 0)
                   FROM image_requests WHERE account = ? AND utc_day = ?""",
                (self.account, day),
            ).fetchone()
            estimate = RESERVATION * 1000
            slot_owned = owner is not None and owner[0] != run
            if blocked or total + estimate > DAILY_LIMIT * 1000 or (slot_owned and not allow_additional_run):
                if strict_quota:
                    raise ResearchProblem("cloudflare_quota", "Cloudflare's free-tier allowance is unavailable for this run.")
                return None
            first, extras, target_attempts = db.execute(
                """SELECT COALESCE(SUM(initial), 0), COALESCE(SUM(1 - initial), 0),
                          COALESCE(SUM(target = ?), 0)
                   FROM image_requests WHERE account = ? AND run_id = ?""",
                (target, self.account, run),
            ).fetchone()
            if (
                target_attempts >= 2 or (target_attempts and extras >= EXTRA_ATTEMPTS)
                or (not target_attempts and first >= 8)
            ):
                return None
            if owner is None:
                db.execute("INSERT INTO image_runs VALUES (?, ?, ?)", (self.account, day, run))
            cursor = db.execute(
                """INSERT INTO image_requests (account, utc_day, run_id, target, initial, reserved)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (self.account, day, run, target, int(not target_attempts), estimate),
            )
            return cursor.lastrowid

    def settle(self, request_id: int, response: httpx.Response) -> None:
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "UPDATE image_requests SET actual = ?, status = ? WHERE id = ? AND account = ?",
                (reported_neurons(response), response.status_code, request_id, self.account),
            )


def portrait(raw: bytes) -> Image.Image:
    with Image.open(BytesIO(raw), formats=["JPEG", "PNG", "WEBP"]) as image:
        if image.size != (WIDTH, HEIGHT):
            raise ValueError("Unexpected Cloudflare portrait dimensions")
        image.load()
        return image.convert("RGB")


class CloudflareImages:
    def __init__(self, config: AppConfig, client: httpx.Client):
        self.config = config
        self.client = client
        self.ledger = None
        if config.cloudflare_workers_free_confirmed and config.cloudflare_account_id and config.cloudflare_api_token:
            try:
                self.ledger = ImageLedger(config.cloudflare_usage_path, config.cloudflare_account_id)
            except (sqlite3.Error, OSError):
                pass

    def generate(self, run_id: UUID, target: str, prompt: str, *, strict_quota: bool = False,
                 allow_additional_run: bool = False) -> tuple[Path, str] | None:
        signature = json.dumps([MODEL, WIDTH, HEIGHT, prompt], ensure_ascii=False)
        key = sha256(signature.encode()).hexdigest()
        cache = self.config.video_output_dir.resolve() / ".image-cache" / f"{key}.png"
        if cache.is_file():
            try:
                portrait(cache.read_bytes())
                return cache, key
            except (OSError, ValueError, Image.DecompressionBombError):
                pass
        if self.ledger is None:
            return None
        fields = {"prompt": prompt, "width": WIDTH, "height": HEIGHT, "seed": int(key[:8], 16)}
        url = f"https://api.cloudflare.com/client/v4/accounts/{self.ledger.account}/ai/run/{MODEL}"
        headers = {"Authorization": f"Bearer {self.config.cloudflare_api_token.get_secret_value()}"}
        for attempt in range(2):
            delay = None
            try:
                options = {"strict_quota": True} if strict_quota else {}
                if allow_additional_run:
                    options["allow_additional_run"] = True
                request_id = self.ledger.reserve(run_id, target, **options)
                if request_id is None:
                    return None
                with self.client.stream(
                    "POST", url, files={key: (None, str(value)) for key, value in fields.items()},
                    headers=headers, follow_redirects=False, timeout=45,
                ) as response:
                    self.ledger.settle(request_id, response)
                    status = response.status_code
                    if status == 200:
                        result = self.decode(response)
                        self.cache(cache, result)
                        return cache, key
                    if status in {402, 429} and strict_quota:
                        raise ResearchProblem("cloudflare_quota", "Cloudflare rejected the request under its free-tier quota.")
                    if status != 408 and status < 500:
                        return None
                    delay = retry_delay(response)
            except sqlite3.Error:
                self.ledger = None
                return None
            except (httpx.HTTPError, ValueError, OSError, Image.DecompressionBombError):
                pass
            if attempt == 0 and (delay is None or delay <= 5):
                sleep(max(0.5, delay or 0))
            else:
                break
        return None

    @staticmethod
    def decode(response: httpx.Response) -> Image.Image:
        data = bytearray()
        for chunk in response.iter_bytes(chunk_size=65_536):
            if len(data) + len(chunk) > MAX_RESPONSE_BYTES:
                raise ValueError("Cloudflare response exceeds the image size limit")
            data.extend(chunk)
        if response.headers.get("content-type", "").partition(";")[0].strip().lower() == "application/json":
            body = json.loads(data)
            result = body.get("result") if isinstance(body, dict) else None
            if not isinstance(result, dict) or not isinstance(result.get("image"), str):
                raise ValueError("Cloudflare response has no image")
            data = base64.b64decode(result["image"], validate=True)
        return portrait(data)

    @staticmethod
    def cache(path: Path, image: Image.Image) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=path.parent, delete=False) as file:
            temporary = Path(file.name)
        try:
            image.save(temporary, format="PNG")
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
