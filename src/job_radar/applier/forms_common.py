from __future__ import annotations

import re

_PHISHING_PATTERNS = (
    (r"паспорт\w*", "запрос паспортных данных"),
    (r"\bснилс\b", "запрос СНИЛС"),
    (r"госуслуг\w*", "упоминание Госуслуг"),
    (r"номер\s+карт\w*", "запрос номера карты"),
    (r"\b(?:cvv|cvc)\b", "запрос CVV/CVC"),
    (r"код\s+из\s+(?:смс|sms)", "запрос кода из СМС"),
    (r"предоплат\w*", "требование предоплаты"),
    (r"\bвзнос\w*", "требование взноса"),
    (r"криптокошел\w*", "запрос криптокошелька"),
    (r"seed[- ]?фраз\w*", "запрос seed-фразы"),
    (r"пароль\s+от\s+аккаунт\w*", "запрос пароля от аккаунта"),
    (r"банковск\w*\s+карт\w*", "запрос банковской карты"),
)


def detect_phishing_form(page_text: str) -> str | None:
    """Return a warning reason if the form asks for sensitive/scam data, else None."""
    low = (page_text or "").lower()
    for pat, label in _PHISHING_PATTERNS:
        if re.search(pat, low, re.IGNORECASE):
            return f"Антифишинг: обнаружен {label} — форма НЕ заполнялась"
    return None
