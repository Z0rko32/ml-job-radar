# ML Job Radar — Design Specification

**Date:** 2026-12-09  
**Owner:** Радион Кныш (4 курс ДГТУ, ML / DS / MLOps)  
**Target directory:** `d:\Projects\Job-search`

## 1. Intent & Why

Пробиться на первую стажировку или junior-позицию в ML / Data Science / MLOps в РФ вручную крайне тяжело: на HeadHunter стажёрские вакансии собирают по 1 000–5 000 откликов, а значительная часть тёплых вакансий с прямым контактом HR или лида выходит в нишевых Telegram-каналах и на Habr Career.

**Цель проекта:** автономный локальный инструмент, который непрерывно мониторит релевантные источники, отсеивает шум (сеньоров, чужой офис, резюме, рекламу), оценивает совпадение вакансии с резюме Радиона, готовит короткое персонализированное сопроводительное письмо и присылает готовую карточку в личный Telegram-бот для отклика за 10 секунд.

### Профиль кандидата (база для фильтрации и писем)
- **Роли:** Intern / Junior — ML Engineer, Data Scientist, MLOps Engineer, AI / LLM Engineer, Junior Python (с уклоном в ML/Data).
- **Опыт:** без коммерческого опыта (проектная и академическая практика в ДГТУ, 4 курс «Машинное обучение и ИИ»).
- **Локация и формат:** удалённо (РФ / откуда угодно) **или** офис/гибрид в **Ростове-на-Дону**.
- **Ключевой стек и проекты:** Python, PyTorch, TensorFlow/Keras, Scikit-learn, Pandas, NumPy, SQL/PostgreSQL, FastAPI, Flask, Docker/Docker Compose, Git, базовый CI/CD, Whisper, локальные LLM (Ollama), Streamlit. Главные пет-проекты: микросервисный ASR+NLP пайплайн (Whisper + Ollama + FastAPI + Docker + Streamlit) и MLP-классификатор матчей Dota 2 (20k+ матчей, OpenDota API, SQL, Flask).

## 2. Goals, Non-Goals & Anti-Goals

**Goals:**
- Автоматический сбор новых вакансий каждые 30 минут (и вручную по команде `/scan`) из **HH.ru**, **Habr Career** и **8+ проверенных живых Telegram-каналов**.
- Детерминированная предфильтрация (отсечение `#резюме`, рекламы, ролей Senior/Lead/3+ лет, офиса не в Ростове без удалёнки).
- Дедупликация между источниками и запусками (SQLite).
- LLM-скоринг (1–10) + краткая выжимка + персонализированное сопроводительное (3–5 предложений с опорой на реальные проекты).
- Удобный Telegram-бот с карточками, отдельной кнопкой для копирования письма в 1 тап и трекером откликов (`new / sent / applied / skipped`).

**Non-Goals:**
- Автоматическая отправка откликов на HH или авто-рассылка в личку HR в Telegram.
- Парсинг Avito, SuperJob, Работа.ру (нерелевантны для ML/DS).
- Обход капч или антибот-защит.

**Anti-Goals:**
- Спам нерелевантными сеньорскими вакансиями в бота.
- Дублирование одной вакансии из Habr и репостов в Telegram.
- Любой риск спам-блока личного Telegram-аккаунта или теневого бана на HH.

## 3. Environment & Recon Constraints

Проверено локально на машине пользователя (09.12.2026):
- **Runtime:** Python 3.11.9, `uv 0.11.15`, Ollama 0.24.0 (RTX 3060 Ti, 32 GB RAM).
- **HH.ru:** `api.hh.ru/vacancies` без OAuth возвращает `403 Forbidden`, но web-выдача `hh.ru/search/vacancy` отдаёт `200 OK` (HTML с embedded JSON) — парсим её с вежливыми задержками и `User-Agent`.
- **Habr Career:** `career.habr.com/vacancies/rss` отдаёт `200 OK` (готовая RSS-лента).
- **Telegram:** публичный веб-превью `t.me/s/...` напрямую с ПК не открывается (таймаут), но MTProto работает. Поэтому:
  - чтение каналов делаем через **Telethon** (строго read-only, ничего не отправляем от личного аккаунта) с опциональной поддержкой `PROXY_URL`;
  - если Telethon не настроен (нет `TG_API_ID/HASH`), сборщик всё равно работает по HH + Habr;
  - бот (`aiogram 3`) также поддерживает опциональный `PROXY_URL`.

### Проверенный стартовый список живых Telegram-каналов (активны в декабре 2026)
1. `@data_science_ml_vakansii` — Data Science ML | Вакансии (5.7k)
2. `@datajob` — Data jobs: DS, анализ данных, AI (15.3k)
3. `@foranalysts` — Job for Analysts & Data Scientists (38.3k)
4. `@juniors_rabota_jobs` — Джуниор Вакансии Стажировки IT (69.5k)
5. `@it_vakansii_jobs` — СЕТИ — IT & Digital вакансии (102.8k)
6. `@python_jobs` — Python — вакансии и аналитика (8.2k; фильтровать `#резюме`)
7. `@devops_jobs_feed` — DevOps Jobs (22.5k; под MLOps, фильтровать `#резюме`)
8. `@it_jobs_data_science_ml` — Data Science/ML Jobs | Стажировки

Список хранится в `config/profile.yaml` и редактируется без правки кода.

## 4. Approaches Considered

1. **Автономный Python-сервис + Telegram-бот (полуавтомат) — ВЫБРАН.**  
   Локальный `asyncio`-процесс (парсеры + SQLite + Ollama/OpenAI-compatible LLM + `aiogram 3` бот). Ноль риска бана, бесплатный локальный LLM, удобно реагировать с телефона, не тратит квоту IDE.
2. **То же самое + Playwright-автоотклик на HH.**  
   Отклонён: хрупкая вёрстка HH, капчи и обязательные вопросы в форме отклика всё равно ломают автомат.
3. **Расписание внутри Antigravity без бота.**  
   Отклонён: расходует квоту на каждый запуск, не работает без открытого редактора, неудобно с телефона.

## 5. Architecture & Data Flow

```mermaid
flowchart LR
    HH["HH.ru Search"] --> Norm["Normalizer"]
    Habr["Habr Career RSS"] --> Norm
    TG["TG Channels (Telethon)"] --> Norm
    Norm --> Dedup["SQLite Dedup"]
    Dedup --> Pre["Rule Prefilter"]
    Pre --> LLM["LLM Scorer + Cover Letter (Ollama / API)"]
    LLM -->|"score >= min_score"| Bot["Telegram Bot (aiogram 3)"]
    Bot -->|"Applied / Skip"| DB[("SQLite DB")]
    Dedup --> DB
```

### Структура проекта
```text
d:\Projects\Job-search\
├── config/
│   └── profile.yaml          # Резюме, запросы, стоп-слова, TG-каналы, пороги
├── src/job_radar/
│   ├── main.py               # Точка входа: bot + периодический планировщик
│   ├── config.py             # Pydantic-настройки (.env + profile.yaml)
│   ├── models.py             # Vacancy, ScoredVacancy, RunStats
│   ├── storage/
│   │   └── db.py             # SQLite (vacancies, channel_cursors, runs)
│   ├── collectors/
│   │   ├── hh.py             # Парсер hh.ru/search/vacancy
│   │   ├── habr.py           # Парсер career.habr.com/vacancies/rss
│   │   └── telegram_ch.py    # Telethon read-only сборщик каналов
│   ├── pipeline/
│   │   ├── prefilter.py      # Быстрые regex/keyword фильтры
│   │   ├── dedup.py          # Дедупликация по URL и (company, title)
│   │   ├── llm.py            # Ollama / OpenAI-compatible клиент + fallback
│   │   └── runner.py         # Оркестратор одного цикла сканирования
│   └── bot/
│       └── app.py            # aiogram 3: карточки, кнопки, команды
├── tests/                    # Юнит-тесты prefilter, dedup, парсеров, db
├── .env.example              # Шаблон токенов и настроек
├── .antigravityignore        # Исключение .venv, data, logs
├── pyproject.toml            # Зависимости (uv)
├── run.bat                   # Запуск в один клик на Windows
└── README.md                 # Пошаговый запуск и получение токенов
```

### Поведение бота (UX)
Каждая прошедшая вакансия приходит карточкой:
- **Заголовок, компания, источник** (HH / Habr / `@channel`)
- **Оценка совпадения:** например `8/10` + 2–3 буллита (стек, формат, почему подходит или на что обратить внимание)
- **Антискам-проверка:** детерминированные и LLM-проверки на признаки мошенничества (крипта/казино/арбитраж, нереалистичная ЗП для стажёра, требование скачать архив/бинарник, предоплата, запрос документов/Госуслуг) — откровенный скам режется до отправки, подозрительные получают пометку `🚨 ОСТОРОЖНО` с указанием причины.
- **Inline-кнопки:**
  - `🔗 Открыть / Написать` (прямая ссылка на вакансию или `https://t.me/<hr_username>`)
  - `📝 Письмо` (бот присылает готовое короткое сопроводительное отдельным сообщением без лишнего текста — скопировал одним тапом и вставил)
  - `✅ Откликнулся` / `❌ Скрыть` (обновляет статус в SQLite и убирает кнопки)
- **Команды:** `/scan` (запустить поиск сейчас), `/stats` (сколько найдено/отправлено/откликнулся), `/status` (состояние источников и Ollama), `/pause`, `/resume`.

### Отказоустойчивость (Graceful Degradation)
- Если **Ollama не запущена** (и не задан внешний LLM API) — пайплайн не падает: вакансии, прошедшие строгий `prefilter`, отправляются с пометкой `⚠️ Без LLM-оценки` и компактным базовым шаблоном письма.
- Если один из источников упал (например, сеть/таймаут) — ошибка логируется, остальные источники отрабатывают штатно.
- Telethon-сборщик опционален: без `TG_API_ID` / `TG_API_HASH` сервис сразу работает на HH + Habr.

## 6. Decisions Made (Agent Calls)

- **Стек:** Python 3.11 + `uv`, `httpx`, `beautifulsoup4`, `feedparser`, `aiogram 3`, `telethon`, `pydantic-settings`, `sqlite3` (stdlib). Без тяжёлых БД и Docker-обвязки, чтобы сервис запускался на Windows одним кликом через `run.bat`.
- **LLM по умолчанию:** локальная Ollama (`http://localhost:11434/v1` — OpenAI-compatible endpoint), чтобы можно было одной переменной в `.env` переключить модель или подключить любой облачный API (OpenRouter/Groq/etc.) без изменения кода.
- **Прокси:** единая опциональная переменная `TELEGRAM_PROXY` в `.env` (поддержка HTTP и SOCKS5) на случай, если `api.telegram.org` / MTProto требует прокси.
