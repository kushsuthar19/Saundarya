"""
Core configuration - reads from environment variables.
Never hardcode secrets here.
"""
import hashlib
import os
from functools import lru_cache
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # App
    APP_NAME: str = "Saundarya Beauty Care"
    APP_VERSION: str = "1.0.0"
    ENV: str = "development"
    DEBUG: bool = False

    # Security
    # No usable default: the app refuses to start without a real one (see
    # _check_required below). A known key would let anyone forge logins.
    SECRET_KEY: str = os.getenv("SECRET_KEY", "")
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    REFRESH_TOKEN_EXPIRE_DAYS: int = 1   # owner: a login lasts 1 day
    BCRYPT_ROUNDS: int = 12
    MAX_LOGIN_ATTEMPTS: int = 5
    LOCKOUT_MINUTES: int = 30

    # CORS
    ALLOWED_ORIGINS: str = "http://localhost:3000,http://localhost:8000"

    # Oracle DB
    ORACLE_USER: str = os.getenv("ORACLE_USER", "SAUNDARYA")
    ORACLE_PASSWORD: str = os.getenv("ORACLE_PASSWORD", "")   # required, no default
    ORACLE_DSN: str = os.getenv("ORACLE_DSN", "localhost:1521/FREEPDB1")
    ORACLE_WALLET_DIR: str = os.getenv("ORACLE_WALLET_DIR", "")
    ORACLE_WALLET_PASSWORD: str = os.getenv("ORACLE_WALLET_PASSWORD", "")
    ORACLE_MIN_POOL: int = 2
    ORACLE_MAX_POOL: int = 10
    ORACLE_INCREMENT: int = 1

    # Shared secret the fingerprint-machine bridge program sends on every
    # punch it forwards (X-Bridge-Key header) — not a logged-in user, so it
    # can't use the normal JWT auth. Set a real random value in .env.
    PUNCH_BRIDGE_KEY: str = os.getenv("PUNCH_BRIDGE_KEY", "")

    # Serial number(s) of the fingerprint machine(s) allowed to push punches
    # to /iclock/... (comma-separated). Empty = any device accepted (old
    # behaviour), with a warning at startup.
    ADMS_DEVICE_SN: str = os.getenv("ADMS_DEVICE_SN", "")

    # Starting passwords for the locked sections. A password the owner saves
    # from "Change Passwords" (bcrypt hash in SYSTEM_CONFIG) wins over these.
    SECTION_PW_STAFF: str = os.getenv("SECTION_PW_STAFF", "")
    SECTION_PW_REVENUE: str = os.getenv("SECTION_PW_REVENUE", "")
    SECTION_PW_REPORTS: str = os.getenv("SECTION_PW_REPORTS", "")
    SECTION_PW_ATTENDANCE: str = os.getenv("SECTION_PW_ATTENDANCE", "")

    # Publicly reachable base URL of this server — needed only by background
    # jobs (like the scheduler) that build a media URL to send with a
    # WhatsApp message without an incoming HTTP request to derive it from
    # (routes triggered by a real request build theirs from request.base_url
    # instead, e.g. the Bridal invoice PDF send).
    PUBLIC_BASE_URL: str = os.getenv("PUBLIC_BASE_URL", "")

    # WhatsApp (UltraMsg / CallMeBot / Meta Cloud API / AiSensy)
    WA_API_URL: str = os.getenv("WA_API_URL", "")
    WA_INSTANCE_ID: str = os.getenv("WA_INSTANCE_ID", "")
    WA_TOKEN: str = os.getenv("WA_TOKEN", "")
    # AiSensy sends via a pre-approved WhatsApp template ("campaign"), not
    # free-form text — this is the exact campaign name from the AiSensy
    # dashboard. Only used when WA_PROVIDER=aisensy.
    WA_CAMPAIGN_NAME: str = os.getenv("WA_CAMPAIGN_NAME", "")
    # Provider: 'ultramsg' | 'callmebot' | 'meta' | 'aisensy'
    WA_PROVIDER: str = os.getenv("WA_PROVIDER", "ultramsg")

    # AiSensy — one campaign name per automated template (Daily Entry,
    # Bridal, Clients, Inquiry, scheduled reminders). Each of these is a
    # SEPARATE AiSensy Campaign/Template (AiSensy is one-campaign-per-
    # template, no mixing) — set once each is approved and live.
    # Reuses WA_TOKEN as the AiSensy API key and the AISENSY_URL constant
    # already in whatsapp_service.py as the endpoint — no separate API
    # key/URL setting needed, since it's the same AiSensy account and a
    # fixed endpoint either way.
    AISENSY_CAMPAIGN_DAILY_ENTRY: str = os.getenv("AISENSY_CAMPAIGN_DAILY_ENTRY", "")
    AISENSY_CAMPAIGN_DAILY_ENTRY_PDF: str = os.getenv("AISENSY_CAMPAIGN_DAILY_ENTRY_PDF", "")
    AISENSY_CAMPAIGN_EXCLUSIVE_POINTS: str = os.getenv("AISENSY_CAMPAIGN_EXCLUSIVE_POINTS", "")
    AISENSY_CAMPAIGN_BRIDAL_BRIDE: str = os.getenv("AISENSY_CAMPAIGN_BRIDAL_BRIDE", "")
    AISENSY_CAMPAIGN_BRIDAL_GROOM: str = os.getenv("AISENSY_CAMPAIGN_BRIDAL_GROOM", "")
    AISENSY_CAMPAIGN_BRIDAL_SIDER: str = os.getenv("AISENSY_CAMPAIGN_BRIDAL_SIDER", "")
    # Document-type templates for the "Send with PDF" button — separate from
    # the plain-text confirmation ones above, since a WhatsApp template must
    # be specifically approved with a File/Document header to carry a PDF
    # attachment; the confirmation templates weren't approved that way.
    AISENSY_CAMPAIGN_BRIDAL_BRIDE_PDF: str = os.getenv("AISENSY_CAMPAIGN_BRIDAL_BRIDE_PDF", "")
    AISENSY_CAMPAIGN_BRIDAL_GROOM_PDF: str = os.getenv("AISENSY_CAMPAIGN_BRIDAL_GROOM_PDF", "")
    AISENSY_CAMPAIGN_BRIDAL_SIDER_PDF: str = os.getenv("AISENSY_CAMPAIGN_BRIDAL_SIDER_PDF", "")
    AISENSY_CAMPAIGN_CLIENT_UPDATE: str = os.getenv("AISENSY_CAMPAIGN_CLIENT_UPDATE", "")
    AISENSY_CAMPAIGN_INQUIRY: str = os.getenv("AISENSY_CAMPAIGN_INQUIRY", "")
    AISENSY_CAMPAIGN_INQUIRY_PDF: str = os.getenv("AISENSY_CAMPAIGN_INQUIRY_PDF", "")
    AISENSY_CAMPAIGN_WINBACK: str = os.getenv("AISENSY_CAMPAIGN_WINBACK", "")
    # First, gentler reminder at 30 days since last visit — the existing
    # WINBACK one above stays as the second, 60-day follow-up.
    AISENSY_CAMPAIGN_WINBACK_30: str = os.getenv("AISENSY_CAMPAIGN_WINBACK_30", "")
    AISENSY_CAMPAIGN_MEMBERSHIP: str = os.getenv("AISENSY_CAMPAIGN_MEMBERSHIP", "")
    # Manual "WA" button on the bridal notification card — day-before
    # reminder for a specific function (Haldi/Sangeet/Bridal/etc).
    AISENSY_CAMPAIGN_MAKEUP_REMINDER: str = os.getenv("AISENSY_CAMPAIGN_MAKEUP_REMINDER", "")
    # Manual "WA" button on the membership-expiry notification card —
    # separate from AISENSY_CAMPAIGN_MEMBERSHIP above, which is the
    # scheduled 7/3/0-day auto-send; this one is its own template with
    # its own wording for the one-off manual click.
    AISENSY_CAMPAIGN_MEMBERSHIP_EXPIRY: str = os.getenv("AISENSY_CAMPAIGN_MEMBERSHIP_EXPIRY", "")
    # Per-date Bridal Bookings digest — the owner's own WhatsApp number
    # (entered on the date-click reminder screen), not sent to any client.
    # Template body is just "{{1}}" wrapped in static text (makeup_detail_message).
    AISENSY_CAMPAIGN_BRIDAL_DATE_DIGEST: str = os.getenv("AISENSY_CAMPAIGN_BRIDAL_DATE_DIGEST", "")
    # Appointment reminder, sent the day before by the morning job (09:05)
    # to Confirmed appointments with a phone. Empty = not sent (one log line).
    AISENSY_CAMPAIGN_APPT_REMINDER: str = os.getenv("AISENSY_CAMPAIGN_APPT_REMINDER", "")

    # Rate limiting
    RATE_LIMIT_PER_MINUTE: int = 300
    RATE_LIMIT_LOGIN: int = 10

    # PDF generation
    PDF_DIR: str = "/tmp/saundarya_pdfs"
    # Admin-uploaded static files (currently just the Inquiry service
    # booklet PDF) — NOT /tmp, since these are manually uploaded assets
    # with no way to regenerate them, and /tmp can be wiped on reboot.
    UPLOAD_DIR: str = os.getenv("UPLOAD_DIR", "uploads")

    class Config:
        env_file = ".env"
        case_sensitive = True


# sha256 of the database password this file used to ship with as its
# default, so that value is refused too without being written here.
_OLD_DEFAULT_DB_PW_SHA256 = "d9b5f58f0b38198293971865a14074f59eba3e82595becbe86ae51f1d9f1f65e"


def _check_required(s: Settings) -> None:
    """Refuse to start with a missing or well-known secret. The message
    names the setting, never its value."""
    problems = []
    if not s.SECRET_KEY.strip() or s.SECRET_KEY.startswith("CHANGE_ME"):
        problems.append("SECRET_KEY is missing, empty or still the CHANGE_ME placeholder")
    if not s.ORACLE_PASSWORD:
        problems.append("ORACLE_PASSWORD is missing or empty")
    elif hashlib.sha256(s.ORACLE_PASSWORD.encode()).hexdigest() == _OLD_DEFAULT_DB_PW_SHA256:
        problems.append("ORACLE_PASSWORD is still the old built-in default")
    if problems:
        raise RuntimeError("Saundarya will not start - fix these settings in .env: " + "; ".join(problems))


@lru_cache()
def get_settings() -> Settings:
    s = Settings()
    _check_required(s)
    return s


settings = get_settings()
