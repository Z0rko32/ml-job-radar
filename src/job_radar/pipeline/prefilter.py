from __future__ import annotations

import re

from job_radar.config import ProfileConfig
from job_radar.models import PrefilterResult, Vacancy
from job_radar.storage.db import normalize_company_name

_SALARY_RUB_RE = re.compile(
    r"(\d[\d\s\u00a0]{4,8})\s*(?:₽|руб|rub|р\b)",
    re.IGNORECASE,
)
_JUNIOR_HEADER_RE = re.compile(
    r"(?:\bjunior\b|\bintern\b|\btrainee\b|стажер|стажёр|стажировк|младший|начинающ)",
    re.IGNORECASE,
)
_BODY_SENIOR_GRADE_RE = re.compile(
    r"(?:#senior\b|#middle\b|#lead\b|#teamlead\b|"
    r"грейд\s*[:—-]\s*(?:middle|senior|lead|staff)|"
    r"уровня\s+(?:middle|senior|lead)|"
    r"требуемый\s+опыт\s+работы\s*:\s*(?:3–6|более\s+6))",
    re.IGNORECASE,
)
_FAKE_REMOTE_AFTER_PROBATION_RE = re.compile(
    r"испытательн\w+\s+срок\w*[^.\n]{0,60}(?:удален|удалён)",
    re.IGNORECASE,
)
_FOREIGN_ONLY_MARKERS = (
    "german speaking",
    "french speaking",
    "spanish speaking",
    "english native",
    "us only",
    "eu only",
    "uk only",
    "remote - us",
    "remote - eu",
    "remote - united states",
)
_RF_MENTION_RE = re.compile(r"(?:\bрф\b|росси|москв|ростов|спб|₽|\bруб\b)", re.IGNORECASE)
_MIDDLE_ONLY_PATTERNS = {r"\bmiddle\b", r"\bмидл\b", r"\bмиддл\b"}
_TG_APPLY_LINK_RE = re.compile(
    r"(?:hh\.ru/vacancy/\d+|career\.habr\.com/vacancies/\d+|forms\.gle/|docs\.google\.com/forms|"
    r"forms\.yandex\.(?:ru|com)/|"
    r"huntflow\.|potok\.io|talantix\.|rabota\.ru|superjob\.ru|avito\.ru|"
    r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,})",
    re.IGNORECASE,
)


def _is_mostly_non_cyrillic(text: str) -> bool:
    letters = [ch for ch in text if ch.isalpha()]
    if len(letters) < 40 or _RF_MENTION_RE.search(text):
        return False
    cyrillic = sum(1 for ch in letters if "\u0400" <= ch <= "\u04ff")
    if cyrillic == 0:
        return True
    return len(letters) >= 120 and (cyrillic / len(letters)) < 0.15


def _extract_max_salary_rub(text: str) -> int | None:
    amounts: list[int] = []
    for match in _SALARY_RUB_RE.findall(text):
        digits = re.sub(r"\D", "", match)
        if digits:
            val = int(digits)
            if 10_000 <= val <= 5_000_000:
                amounts.append(val)
    return max(amounts) if amounts else None


def evaluate_vacancy(
    vacancy: Vacancy,
    profile: ProfileConfig,
    blacklisted_companies: set[str] | None = None,
) -> PrefilterResult:
    if blacklisted_companies and vacancy.company:
        if normalize_company_name(vacancy.company) in blacklisted_companies:
            return PrefilterResult(passed=False, reason=f"blacklisted_company:{vacancy.company}")

    f = profile.filters
    title_l = vacancy.title.lower()
    desc_l = vacancy.description.lower()
    loc_l = vacancy.location.lower()
    first_lines = "\n".join(desc_l.splitlines()[:4])
    full_text = f"{title_l}\n{loc_l}\n{vacancy.salary.lower()}\n{desc_l}\n{vacancy.url.lower()}"

    # 1. Resume / promo / ad posts
    for marker in f.resume_markers:
        if marker.lower() in full_text:
            return PrefilterResult(passed=False, reason=f"resume_marker:{marker}")

    # 2. Anti-scam hard-block
    for pattern in f.scam_hard_block:
        if re.search(pattern, full_text, re.IGNORECASE):
            return PrefilterResult(passed=False, reason=f"scam_hard_block:{pattern}")

    # 2b. Unconditional foreign-region / foreign-language rejection
    for marker in _FOREIGN_ONLY_MARKERS:
        if marker in full_text:
            return PrefilterResult(passed=False, reason=f"foreign_region:{marker}")
    if _is_mostly_non_cyrillic(f"{title_l}\n{desc_l}"):
        return PrefilterResult(passed=False, reason="foreign_language")

    # 3. Exclude clearly unrelated roles in title (and explicit sales/marketing markers anywhere)
    for ex_role in f.exclude_roles:
        ex_l = ex_role.lower()
        if ex_l in title_l:
            return PrefilterResult(passed=False, reason=f"excluded_role:{ex_role}")
        if any(k in ex_l for k in ("продаж", "представитель бренда")) and ex_l in full_text:
            return PrefilterResult(passed=False, reason=f"excluded_sales:{ex_role}")

    # 4. Require ML/DS/MLOps/AI/Data relevance in title or description
    if not any(inc.lower() in full_text for inc in f.include_roles):
        return PrefilterResult(passed=False, reason="not_ml_ds_role")

    # 5. Seniority check:
    #    - Explicit Junior/Intern in title/hashtags protects "Junior / Middle" hybrid titles from Middle ban,
    #      and protects Junior titles from prose words ("главный", "ведущий", "senior") in company description.
    is_explicit_junior = bool(
        _JUNIOR_HEADER_RE.search(title_l) or re.search(r"#junior\b|#intern\b|#стажировк", desc_l)
    )
    for pat in f.exclude_seniority:
        is_years_or_body_pat = any(ch in pat for ch in ("3", "4", "2-9", "3-9")) or "менторить" in pat
        if is_years_or_body_pat:
            if not is_explicit_junior and re.search(pat, full_text, re.IGNORECASE):
                return PrefilterResult(passed=False, reason=f"seniority:{pat}")
        elif pat in _MIDDLE_ONLY_PATTERNS:
            # Allow "Junior / Middle", reject pure "Middle"
            if not is_explicit_junior and re.search(pat, f"{title_l}\n{first_lines}", re.IGNORECASE):
                return PrefilterResult(passed=False, reason=f"seniority:{pat}")
        else:
            if re.search(pat, title_l, re.IGNORECASE):
                return PrefilterResult(passed=False, reason=f"seniority:{pat}")
            if (
                vacancy.source.startswith("telegram:")
                and not is_explicit_junior
                and re.search(pat, first_lines, re.IGNORECASE)
            ):
                return PrefilterResult(passed=False, reason=f"seniority:{pat}")

    if not is_explicit_junior and _BODY_SENIOR_GRADE_RE.search(desc_l):
        return PrefilterResult(passed=False, reason="seniority:body_middle_or_senior_grade")

    # 6. Location check: allow genuine remote OR Rostov-on-Don; reject office in other cities
    #    (including "office for 3-month probation, remote after probation")
    cleaned_for_remote = _FAKE_REMOTE_AFTER_PROBATION_RE.sub("", full_text)
    is_remote = any(kw.lower() in cleaned_for_remote for kw in f.remote_keywords)
    is_allowed_city = any(city.lower() in full_text for city in f.allowed_cities)
    has_other_city = any(
        city.lower() in f"{loc_l}\n{title_l}\n{desc_l[:450]}" for city in f.office_only_cities
    )
    if has_other_city and not is_remote and not is_allowed_city:
        return PrefilterResult(passed=False, reason="location:other_city_office")

    # 6b. Telegram posts must have a real way to apply (skip articles/news/memes)
    if vacancy.source.startswith("telegram:") and not vacancy.contact:
        if not _TG_APPLY_LINK_RE.search(vacancy.description):
            return PrefilterResult(passed=False, reason="tg_no_apply_contact")

    # 7. Anti-scam soft warnings (deterministic only — zero LLM hallucinations)
    scam_flags: list[str] = []
    for shortener in f.scam_warning_shorteners:
        if re.search(shortener, full_text, re.IGNORECASE):
            scam_flags.append("Сокращённая ссылка в тексте — проверь URL перед переходом")
            break

    max_sal = _extract_max_salary_rub(f"{vacancy.salary} {vacancy.description}")
    if max_sal and max_sal >= f.max_realistic_intern_salary_rub and is_explicit_junior:
        scam_flags.append(
            f"Подозрительно высокая ЗП для стажёра/джуна ({max_sal:,} ₽) — проверь компанию".replace(",", " ")
        )

    if re.search(r"\b(?:архив|zip|rar|7z|репозиторий)\b", desc_l) and re.search(
        r"\b(?:скачай|запусти|установи)\b", desc_l
    ):
        scam_flags.append("Просят скачать/запустить файлы — не запускай код без проверки!")

    return PrefilterResult(passed=True, scam_flags=scam_flags)
