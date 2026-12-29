from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class CandidateProfile(BaseModel):
    name: str
    city: str = ""
    github: str = ""
    telegram: str = ""
    hh_resume_url: str = ""
    resume_text: str


class FilterConfig(BaseModel):
    include_roles: list[str] = Field(default_factory=list)
    exclude_roles: list[str] = Field(default_factory=list)
    exclude_seniority: list[str] = Field(default_factory=list)
    allowed_cities: list[str] = Field(default_factory=list)
    remote_keywords: list[str] = Field(default_factory=list)
    office_only_cities: list[str] = Field(default_factory=list)
    resume_markers: list[str] = Field(default_factory=list)
    scam_hard_block: list[str] = Field(default_factory=list)
    scam_warning_shorteners: list[str] = Field(default_factory=list)
    max_realistic_intern_salary_rub: int = 220000


class ProfileConfig(BaseModel):
    candidate: CandidateProfile
    hh_queries: list[str] = Field(default_factory=list)
    bigtech_employer_ids: list[str] = Field(default_factory=list)
    habr_queries: list[str] = Field(default_factory=list)
    telegram_channels: list[str] = Field(default_factory=list)
    telegram_bots: list[str] = Field(default_factory=list)
    filters: FilterConfig = Field(default_factory=FilterConfig)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    tg_bot_token: str = ""
    tg_owner_id: int = 0

    tg_api_id: int | None = None
    tg_api_hash: str = ""
    tg_session_path: Path = Path("data/telethon_readonly")

    telegram_proxy: str = ""

    llm_base_url: str = "http://localhost:11434/v1"
    llm_api_key: str = "ollama"
    llm_model: str = "qwen2.5:7b"
    llm_timeout_seconds: float = 60.0
    max_llm_per_run: int = 35

    scan_interval_minutes: int = 30
    min_score: int = 6
    db_path: Path = Path("data/job_radar.db")
    profile_path: Path = Path("config/profile.yaml")

    # Safe HH.ru auto-apply settings
    auto_apply_enabled: bool = False
    auto_apply_dry_run: bool = True
    auto_apply_min_score: int = 8
    auto_apply_daily_limit: int = 8
    auto_apply_delay_min_sec: int = 45
    auto_apply_delay_max_sec: int = 120
    hh_profile_dir: Path = Path("data/hh_profile")

    # Read-only IMAP reply tracker (Yandex Mail / any IMAP)
    imap_host: str = "imap.yandex.ru"
    imap_port: int = 993
    imap_user: str = ""
    imap_password: str = ""
    imap_check_interval_minutes: int = 15

    # Optional second read-only IMAP mailbox (Gmail App Password with 2FA)
    gmail_imap_host: str = "imap.gmail.com"
    gmail_imap_port: int = 993
    gmail_imap_user: str = ""
    gmail_imap_password: str = ""

    # Optional read-only reuse of local Gmail OAuth authorized_user token.json (never modified)
    gmail_oauth_token_path: Path | None = None

    # Email SMTP auto-apply & PDF resume attachment
    resume_pdf_path: Path = Path("data/Radion_Knysh_ML_Resume.pdf")
    smtp_host: str = "smtp.yandex.ru"
    smtp_port: int = 465
    candidate_phone: str = ""

    # Safe Telegram DM auto-apply (Telethon)
    tg_dm_enabled: bool = True
    tg_dm_min_score: int = 8
    tg_dm_daily_limit: int = 5
    tg_dm_delay_min_sec: int = 180
    tg_dm_delay_max_sec: int = 300

    # Quiet hours for non-urgent vacancy notifications (empty disables quiet hours)
    quiet_hours: str = "23:00-08:00"
    quiet_hours_tz_offset: int = 3

    # Direct BigTech RF career portals monitor (runs on rare interval to avoid WAF/captcha)
    bigtech_portals_enabled: bool = True
    bigtech_scan_interval_hours: int = 6

    @field_validator("tg_api_id", "tg_owner_id", "gmail_oauth_token_path", mode="before")
    @classmethod
    def _empty_str_to_default(cls, value: object, info) -> object:
        if value == "":
            return None if info.field_name in ("tg_api_id", "gmail_oauth_token_path") else 0
        return value

    @property
    def telethon_enabled(self) -> bool:
        return bool(self.tg_api_id and self.tg_api_hash.strip())

    @property
    def imap_enabled(self) -> bool:
        return bool(self.imap_user.strip() and self.imap_password.strip())

    @property
    def gmail_imap_enabled(self) -> bool:
        return bool(self.gmail_imap_user.strip() and self.gmail_imap_password.strip())

    @property
    def gmail_oauth_enabled(self) -> bool:
        return bool(self.gmail_oauth_token_path and self.gmail_oauth_token_path.exists())

    @property
    def any_imap_enabled(self) -> bool:
        return self.imap_enabled or self.gmail_imap_enabled or self.gmail_oauth_enabled


def load_settings(env_file: Path | None = None) -> Settings:
    if env_file is not None:
        return Settings(_env_file=env_file)
    return Settings()


def load_profile(path: Path) -> ProfileConfig:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    return ProfileConfig.model_validate(raw)
