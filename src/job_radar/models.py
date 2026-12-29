from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class Vacancy(BaseModel):
    source: str
    external_id: str
    title: str
    company: str = ""
    url: str = ""
    description: str = ""
    location: str = ""
    salary: str = ""
    contact: str = ""
    published_at: str = ""


class PrefilterResult(BaseModel):
    passed: bool
    reason: str = ""
    scam_flags: list[str] = Field(default_factory=list)


class ScoredVacancy(BaseModel):
    vacancy: Vacancy
    score: int | None = None
    summary: list[str] = Field(default_factory=list)
    cover_letter: str = ""
    scam_flags: list[str] = Field(default_factory=list)
    llm_used: bool = False


class ApplyOutcome(BaseModel):
    status: Literal[
        "applied",
        "dry_run",
        "needs_manual",
        "captcha_or_auth",
        "already_applied",
        "error",
    ]
    reason: str = ""
    blocker_type: Literal[
        "",
        "captcha",
        "auth",
        "external_site",
        "test_task",
        "extra_fields",
        "file_upload",
        "phishing",
        "other",
    ] = ""
    action_url: str = ""
    manual_steps: list[str] = Field(default_factory=list)


class EmailEvent(BaseModel):
    uid: str
    sender: str
    subject: str
    snippet: str = ""
    full_body: str = ""
    mailbox: str = ""
    email_rowid: int | None = None
    category: Literal["interview", "test_task", "reply", "rejection", "other"] = "other"
    matched_vacancy_id: int | None = None
    matched_company: str = ""
    matched_title: str = ""


class RunStats(BaseModel):
    collected: int = 0
    new: int = 0
    prefiltered: int = 0
    sent: int = 0
    auto_applied: int = 0
    needs_manual: int = 0
    errors: list[str] = Field(default_factory=list)
