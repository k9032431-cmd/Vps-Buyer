"""Provider errors in plain words for the chat (the raw text stays in the log)."""
import re

# (words in the raw error, lower case) → what to tell the user
RULES = [
    (("usageaggregate",), "Oracle на секунду занят (внутренний конфликт при подсчёте лимитов) — это не лимит, "
                           "бот повторяет запрос сам."),
    (("unsupported location", "not available in the selected region", "plan is not available",
      "не продаётся"), "Этот тариф сейчас не продаётся в выбранной локации — выберите другой тариф или локацию."),
    (("trial",), "На пробном аккаунте провайдера это недоступно — пополните баланс у провайдера."),
    (("sold out", "out of stock", "out of capacity", "resource_pool_exhausted", "not enough resources",
      "no valid host", "insufficient capacity"), "У провайдера сейчас нет свободных серверов в этой локации — "
                                                  "попробуйте позже или другую локацию."),
    (("insufficient", "balance", "credit", "payment", "funds", "billing"),
     "Недостаточно средств на балансе у провайдера — пополните баланс."),
    (("unauthorized", "authentication", "неверный", "invalid token", "invalid api", "forbidden: invalid",
      "authfailure", "bad token", "401"), "Провайдер не принял ключ API — подключите аккаунт заново."),
    (("quota", "limit", "maximum number", "too many"), "Достигнут лимит аккаунта у провайдера "
                                                         "(серверов, IP или ядер). Удалите лишнее или попросите поднять лимит."),
    (("verification", "verify"), "Провайдер требует подтвердить аккаунт — пройдите проверку в его панели."),
    (("timeout", "timed out", "cannot connect", "connection", "temporarily unavailable", "503", "502"),
     "Провайдер не ответил — попробуйте чуть позже."),
]


def _core(raw: str) -> str:
    """The provider's own message without "Provider POST /path → 422:" and JSON wrapping."""
    text = re.sub(r"^\w[\w .]*? (GET|POST|PUT|PATCH|DELETE) \S+ → \d{3}\S*:?\s*", "", raw.strip())
    m = re.search(r'"(?:message|reason|error|detail)"\s*:\s*"([^"]+)"', text)  # Linode: errors[].reason
    if m:
        text = m.group(1)
    return re.sub(r"\s+", " ", text).strip(" .:{}\"")[:160]


def humanize(raw: str) -> str:
    raw = raw or ""
    if "→" not in raw and re.search("[а-яА-ЯёЁ]", raw) and not re.search(r"[A-Za-z]{6,}", raw):
        return raw  # already our own words
    low = raw.lower()
    for words, text in RULES:
        if any(w in low for w in words):
            return text
    core = _core(raw)
    return f"Провайдер ответил ошибкой: {core}" if core else "Провайдер ответил ошибкой."


def detail(raw: str) -> str:
    """The provider's own short message (for the admin)."""
    return _core(raw or "")
