from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

logger = logging.getLogger(__name__)

VALID_VIEW_MODES: tuple[str, ...] = ("carousel", "comic", "masonry", "grid")
SUPPORTED_VIDEO_CODECS: tuple[str, ...] = ("libsvtav1", "libvpx-vp9", "libx265")
DEFAULT_VIDEO_PRESETS: dict[str, str] = {
    "libsvtav1": "4",
    "libvpx-vp9": "1",
    "libx265": "slower",
}
DEFAULT_TRUSTED_PROXIES: tuple[str, ...] = ("192.168.50.2", "127.0.0.1")
DEFAULT_IGNORE_NOTICE_TEXT = "⚠️ Бот временно приостановлен. Ваше сообщение проигнорировано."
PLACEHOLDER_DISCORD_TOKEN = "your_discord_bot_token_here"


def is_discord_token_configured(token: str | None) -> bool:
    if not token:
        return False
    cleaned = token.strip()
    return bool(cleaned and cleaned != PLACEHOLDER_DISCORD_TOKEN)


def mask_secret(value: str | None) -> str:
    if not is_discord_token_configured(value):
        return ""
    cleaned = str(value).strip()
    if len(cleaned) < 12:
        return "***"
    return f"{cleaned[:4]}…{cleaned[-4:]}"


def _parse_bool(value: str | None, default: bool) -> bool:
    if value is None or not value.strip():
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_int(value: str | None, default: int, minimum: int | None = None) -> int:
    if value is None or not value.strip():
        result = default
    else:
        try:
            result = int(value.strip())
        except ValueError:
            logger.warning("Invalid integer value '%s', falling back to %d", value, default)
            result = default
    if minimum is not None:
        return max(minimum, result)
    return result


def _parse_float(value: str | None, default: float, minimum: float | None = None) -> float:
    if value is None or not value.strip():
        result = default
    else:
        try:
            result = float(value.strip())
        except ValueError:
            logger.warning("Invalid float value '%s', falling back to %.2f", value, default)
            result = default
    if minimum is not None:
        return max(minimum, result)
    return result


def _parse_csv_tuple(value: str | None, default: tuple[str, ...]) -> tuple[str, ...]:
    if value is None:
        return default
    cleaned = value.strip()
    if not cleaned:
        return ()
    return tuple(part.strip() for part in cleaned.split(",") if part.strip())


@dataclass(frozen=True)
class Config:
    discord_token: str
    public_base_url: str
    web_host: str
    web_port: int
    proxy_url: str | None

    base_dir: Path
    env_file: Path
    data_dir: Path
    temp_dir: Path
    cookies_dir: Path
    legacy_cookies_file: Path
    web_dir: Path

    cookie_cooldown_sec: int
    allow_anonymous_fallback: bool
    cookie_test_url: str

    min_free_space_gb: float
    min_free_ram_mb: int
    max_concurrent_jobs: int
    max_concurrent_encodes: int

    max_comment_length: int
    default_view_mode: str

    video_codec: str
    video_preset: str
    preview_format: str
    preview_quality: int

    delete_original_message: bool
    add_delete_reaction: bool
    add_like_reaction: bool
    delete_files_on_retract: bool
    bot_ignore_notice_text: str

    admin_enabled: bool
    admin_host: str
    admin_port: int
    admin_trusted_proxies: tuple[str, ...]
    admin_auth_header: str | None
    admin_allowed_users: tuple[str, ...]

    @property
    def min_free_space_bytes(self) -> int:
        return int(self.min_free_space_gb * (1024 ** 3))

    @property
    def min_free_ram_bytes(self) -> int:
        return int(self.min_free_ram_mb * (1024 ** 2))

    @property
    def has_valid_discord_token(self) -> bool:
        return is_discord_token_configured(self.discord_token)


def load_config(
    env_path: Path | str | None = None,
    require_token: bool = True,
    override_env: bool = False,
) -> Config:
    base_dir = Path(__file__).resolve().parent.parent
    dotenv_target = Path(env_path).resolve() if env_path else (base_dir / ".env").resolve()
    load_dotenv(dotenv_target, override=override_env)

    discord_token = os.getenv("DISCORD_TOKEN", "").strip()
    if require_token and not is_discord_token_configured(discord_token):
        raise ValueError("DISCORD_TOKEN is missing or left as placeholder in .env")

    public_base_url = os.getenv("PUBLIC_BASE_URL", "http://localhost:8080").strip().rstrip("/")
    web_host = os.getenv("WEB_HOST", "0.0.0.0").strip() or "0.0.0.0"
    web_port = _parse_int(os.getenv("WEB_PORT"), 8080, minimum=1)

    raw_proxy = os.getenv("PROXY_URL", "").strip()
    proxy_url = raw_proxy if raw_proxy else None

    raw_data_dir = Path(os.getenv("DATA_DIR", "./data").strip() or "./data")
    data_dir = raw_data_dir if raw_data_dir.is_absolute() else (base_dir / raw_data_dir).resolve()

    raw_temp_dir = Path(os.getenv("TEMP_DIR", "./tmp").strip() or "./tmp")
    temp_dir = raw_temp_dir if raw_temp_dir.is_absolute() else (base_dir / raw_temp_dir).resolve()

    raw_cookies_dir = Path(os.getenv("COOKIES_DIR", "./config/cookies").strip() or "./config/cookies")
    cookies_dir = raw_cookies_dir if raw_cookies_dir.is_absolute() else (base_dir / raw_cookies_dir).resolve()
    legacy_cookies_file = (base_dir / "config" / "cookies.txt").resolve()

    cookie_cooldown_sec = _parse_int(os.getenv("COOKIE_COOLDOWN_SEC"), 900, minimum=1)
    allow_anonymous_fallback = _parse_bool(os.getenv("ALLOW_ANONYMOUS_FALLBACK"), False)
    cookie_test_url = os.getenv("COOKIE_TEST_URL", "").strip()

    web_dir = (base_dir / "web").resolve()

    default_view_mode = os.getenv("DEFAULT_VIEW_MODE", "carousel").strip().lower()
    if default_view_mode not in VALID_VIEW_MODES:
        logger.warning(
            "Unsupported DEFAULT_VIEW_MODE '%s' (allowed: %s), falling back to 'carousel'",
            default_view_mode,
            ", ".join(VALID_VIEW_MODES),
        )
        default_view_mode = "carousel"

    video_codec = os.getenv("VIDEO_CODEC", "libsvtav1").strip().lower()
    if video_codec not in SUPPORTED_VIDEO_CODECS:
        logger.warning(
            "Unsupported VIDEO_CODEC '%s' (supported: %s), falling back to 'libsvtav1'",
            video_codec,
            ", ".join(SUPPORTED_VIDEO_CODECS),
        )
        video_codec = "libsvtav1"

    raw_preset = os.getenv("VIDEO_PRESET", "").strip().lower()
    video_preset = raw_preset if raw_preset else DEFAULT_VIDEO_PRESETS[video_codec]

    preview_format = os.getenv("PREVIEW_FORMAT", "webp").strip().lower() or "webp"
    preview_quality = min(100, _parse_int(os.getenv("PREVIEW_QUALITY"), 90, minimum=1))

    raw_notice = os.getenv("BOT_IGNORE_NOTICE_TEXT")
    bot_ignore_notice_text = (
        raw_notice.strip() if (raw_notice is not None and raw_notice.strip()) else DEFAULT_IGNORE_NOTICE_TEXT
    )

    admin_enabled = _parse_bool(os.getenv("ADMIN_ENABLED"), True)
    admin_host = os.getenv("ADMIN_HOST", "0.0.0.0").strip() or "0.0.0.0"
    admin_port = _parse_int(os.getenv("ADMIN_PORT"), 8081, minimum=1)
    admin_trusted_proxies = _parse_csv_tuple(
        os.getenv("ADMIN_TRUSTED_PROXIES"),
        DEFAULT_TRUSTED_PROXIES,
    )

    raw_auth_header = os.getenv("ADMIN_AUTH_HEADER")
    if raw_auth_header is None:
        admin_auth_header: str | None = "Remote-User"
    else:
        cleaned_hdr = raw_auth_header.strip()
        admin_auth_header = cleaned_hdr if cleaned_hdr else None

    admin_allowed_users = _parse_csv_tuple(os.getenv("ADMIN_ALLOWED_USERS"), ())

    return Config(
        discord_token=discord_token,
        public_base_url=public_base_url,
        web_host=web_host,
        web_port=web_port,
        proxy_url=proxy_url,
        base_dir=base_dir,
        env_file=dotenv_target,
        data_dir=data_dir,
        temp_dir=temp_dir,
        cookies_dir=cookies_dir,
        legacy_cookies_file=legacy_cookies_file,
        web_dir=web_dir,
        cookie_cooldown_sec=cookie_cooldown_sec,
        allow_anonymous_fallback=allow_anonymous_fallback,
        cookie_test_url=cookie_test_url,
        min_free_space_gb=_parse_float(os.getenv("MIN_FREE_SPACE_GB"), 5.0, minimum=0.0),
        min_free_ram_mb=_parse_int(os.getenv("MIN_FREE_RAM_MB"), 256, minimum=0),
        max_concurrent_jobs=_parse_int(os.getenv("MAX_CONCURRENT_JOBS"), 2, minimum=1),
        max_concurrent_encodes=_parse_int(os.getenv("MAX_CONCURRENT_ENCODES"), 1, minimum=1),
        max_comment_length=_parse_int(os.getenv("MAX_COMMENT_LENGTH"), 50, minimum=0),
        default_view_mode=default_view_mode,
        video_codec=video_codec,
        video_preset=video_preset,
        preview_format=preview_format,
        preview_quality=preview_quality,
        delete_original_message=_parse_bool(os.getenv("DELETE_ORIGINAL_MESSAGE"), True),
        add_delete_reaction=_parse_bool(os.getenv("ADD_DELETE_REACTION"), True),
        add_like_reaction=_parse_bool(os.getenv("ADD_LIKE_REACTION"), True),
        delete_files_on_retract=_parse_bool(os.getenv("DELETE_FILES_ON_RETRACT"), True),
        bot_ignore_notice_text=bot_ignore_notice_text,
        admin_enabled=admin_enabled,
        admin_host=admin_host,
        admin_port=admin_port,
        admin_trusted_proxies=admin_trusted_proxies,
        admin_auth_header=admin_auth_header,
        admin_allowed_users=admin_allowed_users,
    )
