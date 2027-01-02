import os
import re
import json
import time
import hashlib
import html
from collections import deque
from datetime import date
import feedparser
import requests
from urllib.parse import urlparse, parse_qs, urljoin, parse_qsl, urlencode, urlunparse
from bs4 import BeautifulSoup

BOT_TOKEN = os.getenv("TELEGRAM_TOKEN")
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
# llama-3.3-70b-versatile — оптимальний баланс якості й безкоштовної квоти
# на Groq (значно вища за поточний ліміт Gemini free tier, ~20 запитів/день).
GROQ_MODEL = "openai/gpt-oss-120b"
# Ліміти безкоштовного плану Groq рахуються ПО МОДЕЛЯХ (для gpt-oss-120b —
# близько 200 000 токенів на добу), тож коли основна модель вичерпала
# квоту, бот у цьому ж прогоні переходить на наступну з тим самим ключем.
# Недоступна модель (знята з обслуговування, відхилила запит) просто
# пропускається. Список можна змінити змінною GROQ_FALLBACK_MODELS
# (через кому). Кожен новий запуск знову починає з основної моделі.
GROQ_MODELS = [GROQ_MODEL] + [
    m.strip() for m in os.getenv(
        "GROQ_FALLBACK_MODELS",
        "qwen/qwen3.8-27b,openai/gpt-oss-20b").split(",")
    if m.strip() and m.strip() != GROQ_MODEL
]
_groq_models_unusable = set()
_ai_transient_fails = {}  # (провайдер, модель) -> тайм-аути/5xx за запуск
# Другий безкоштовний провайдер — Google Gemini (AI Studio, без картки), через
# OpenAI-сумісний ендпоінт. Окрема квота, тож коли Groq вичерпано, бот
# переходить сюди, а наступного запуску знову починає з Groq. Провайдер без
# ключа пропускається. Моделі можна змінити змінною GEMINI_MODELS (через кому).
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
GEMINI_MODELS = [m.strip() for m in os.getenv(
    "GEMINI_MODELS", "gemini-3.5-flash-lite,gemini-3.1-flash-lite,gemini-3.8-flash,gemini-3.6-flash").split(",") if m.strip()]
# Третій безкоштовний провайдер — Cloudflare Workers AI (10 000 «нейронів» на
# добу, скидання о 00:00 UTC), через OpenAI-сумісний ендпоінт. Потрібні обидва
# секрети: CLOUDFLARE_ACCOUNT_ID і CLOUDFLARE_API_TOKEN. Моделі — змінною
# CLOUDFLARE_MODELS (через кому).
CLOUDFLARE_ACCOUNT_ID = os.getenv("CLOUDFLARE_ACCOUNT_ID")
CLOUDFLARE_API_TOKEN = os.getenv("CLOUDFLARE_API_TOKEN")
if CLOUDFLARE_ACCOUNT_ID and not re.fullmatch(r"[0-9a-fA-F]{32}", CLOUDFLARE_ACCOUNT_ID.strip()):
    # Account ID — рівно 32 шістнадцяткові символи. Інакше (напр. у секрет
    # вставили не те) кожен запит давав би 404 за зламаною адресою.
    print("[AI] CLOUDFLARE_ACCOUNT_ID має неправильний формат (очікується 32 символи 0-9a-f) — "
          "провайдера Cloudflare вимкнено. Перевірте секрет.")
    CLOUDFLARE_ACCOUNT_ID = None
elif CLOUDFLARE_ACCOUNT_ID:
    CLOUDFLARE_ACCOUNT_ID = CLOUDFLARE_ACCOUNT_ID.strip()
CLOUDFLARE_MODELS = [m.strip() for m in os.getenv(
    "CLOUDFLARE_MODELS", "@cf/google/gemma-4-26b-a4b-it,@cf/qwen/qwen3.8-27b").split(",") if m.strip()]
_AI_PROVIDERS = {
    "groq": {"url": "https://api.groq.com/openai/v1/chat/completions",
             "key": GROQ_API_KEY, "models": GROQ_MODELS, "max_tokens": 3072,
             "timeout": 30, "extra": {}},
    "gemini": {"url": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
               "key": GEMINI_API_KEY, "models": GEMINI_MODELS, "max_tokens": 8192,
               "timeout": 60, "extra": {"reasoning_effort": "low"}},
    "cloudflare": {"url": f"https://api.cloudflare.com/client/v4/accounts/{CLOUDFLARE_ACCOUNT_ID}/ai/v1/chat/completions",
                   "key": CLOUDFLARE_API_TOKEN if CLOUDFLARE_ACCOUNT_ID else None,
                   "models": CLOUDFLARE_MODELS, "max_tokens": 3072,
                   "timeout": 60, "extra": {}},
}
# Порядок = пріоритет. (провайдер, модель) для кожного, у кого є ключ.
_AI_CHAIN = [(name, m) for name, cfg in _AI_PROVIDERS.items() if cfg["key"] for m in cfg["models"]]
# Запасні моделі мають жорсткий ліміт токенів НА ХВИЛИНУ (≈8 000), тож майже
# кожен виклик отримує 429 з Retry-After 10–55 с. Без обмеження ці паузи
# розтягували запуск до 64 хв. Сумарне очікування за прогін обмежене: коли
# бюджет вичерпано, модель вважається вичерпаною до наступного запуску.
AI_WAIT_BUDGET_SEC = 240
_ai_wait_spent = 0.0
# Для щоденного AI-пошуку (run_ai_discovery) раніше використовувалась
# groq/compound / compound-mini — агентні моделі Groq з вбудованим
# пошуком. Прибрано після тижня стабільного 429 і офіційного листа від
# Groq про списання compound-mini 21.09.2026. Замінено на окремий
# пошуковий API Tavily (TAVILY_API_KEY) — див. run_ai_discovery.
AI_DISCOVERY_STATE_FILE = "last_ai_discovery.txt"
AI_DISCOVERY_MAX_PER_RUN = 60  # кандидатів, що доходять до AI за добовий запуск

# Щойно один виклик Groq повертає 429 з довгим Retry-After (ознака
# вичерпаної ДЕННОЇ квоти, не короткого RPM-сплеску) — цей прапорець
# піднімається на РЕШТУ поточного прогону. Без нього кожен наступний
# пост із "довірених" джерел (strict_fallback=False) публікувався б
# сирим текстом і БЕЗ перевірки релевантності — нормально для одного
# випадкового збою, але коли AI недоступний систематично цілий день,
# це перетворює "зайвий пост замість втраченого гранту" на потік
# нерелевантного сміття (списки переможців, експертні ради, історії
# про менеджмент — усе, що AI мав би відфільтрувати, але не встиг).
_ai_quota_exhausted_this_run = False

# Пости, де після AI-обробки не лишилось жодної секції (ні тексту, ні
# дедлайну/географії/фінансування) — замість тихого пропуску збираються
# тут і йдуть одним email-дайджестом наприкінці прогону, так само як
# нерозпізнані пости з Instagram/Facebook. Причина найчастіше — сайт
# на JS-фреймворку, що не віддає текст без виконання JavaScript;
# можливо, там є щось цінне, що варто перевірити вручну за посиланням.
_empty_content_items = []

POSTED_LINKS_FILE = "posted_links.txt"
POSTED_TITLES_FILE = "posted_titles.txt"

# ---------------------------------------------------------------------------
# ДЖЕРЕЛА
# ---------------------------------------------------------------------------
CHASZMIN_RSS  = "https://chaszmin.com.ua/category/granty-tut/feed/"
GURT_RSS      = "https://gurt.org.ua/rss/section/grants/"
PROSTIR_RSS   = "https://www.prostir.ua/?feed=rss2&post_type=grants"
GETGRANT_RSS  = "https://getgrant.ua/grants-and-funding/?feed=rss2"
ISAR_URL      = "https://ednannia.ua/181-contests"
IRF_URL       = "https://www.irf.ua/grants/contests/"
UCF_URL       = "https://ucf.in.ua/programs"
VF_RSS        = "https://veteranfund.com.ua/contests/feed/"
VF_COMPETITIONS = "https://veteranfund.com.ua/competitions/"
UMF_RSS       = "https://uyf.gov.ua/rss/"
UMF_NEWS_URL  = "https://uyf.gov.ua/news"

TG_CHANNELS = [
    ("grantsua",        "Гранти UA",              False, False),
    ("grantovyphishky", "Грантові фішки",         False, False),
    ("houseofeurope",   "House of Europe",        False, False),
    ("grants_here",     "Гранти та можливості",   False, False),  # 20K+ підписників, Connection Agency
    ("Mozhlyvosti",     "Можливості",             False, False),  # додано 30.12.2026: лише конкурси для України
    ("GrantUP",          "GrantUP",                True,  False),  # мікс-контент (донати, новини не про гранти) —
                                                              # строгий режим: якщо AI впаде, пост
                                                              # пропускається, а не публікується сирим
    # Нові малі канали (додано за запитом — навіть невеликі можуть давати
    # унікальні можливості, яких немає в великих). Університетські
    # відділи (ІФНМУ, ХНЕУ) — у строгому режимі, бо, найімовірніше,
    # мікс-контент (новини університету, події) — так само, як GrantUP.
    # Ці 5 каналів — самі по собі акселератори/ретранслятори грантів:
    # лінк у їхньому пості найчастіше веде не на сайт донора, а на
    # сторінку-посередник (власний сайт акселератора, university office
    # тощо). resolve_deeper=True — після знаходження лінка в тексті
    # поста бот додатково заходить на ЦЮ сторінку і шукає всередині неї
    # ще глибше справжнє першоджерело (той самий механізм, що і для
    # fundsforngos/GrantHub), а не бере лінк з тексту поста як кінцевий.
    ("grantsifnmu",     "Гранти ІФНМУ",           True,  True),
    ("grants4business", "Гранти для бізнесу",     False, True),
    ("egrants_ua",      "eGrants UA",             False, True),
    ("intdep_khnue",    "Міжнародний відділ ХНЕУ", True,  True),
    ("grantmanagement", "Грант-менеджмент",       False, True),
]

# Google Alerts, перемкнуті на доставку "Стрічка RSS" (не email).
# Турецький алерт (.../6210038733724999691) свідомо лишений на email —
# сюди не додаємо. 3 з 17 алертів ще не перемкнуті — додати URL сюди,
# коли з'являться, окремого коду для цього не треба.
# Скільки постів із Google Alerts (сумарно з усіх 14 фідів + fundsforngos
# збірок) можна опублікувати за ОДИН прогін бота. Спершу стояло 5 —
# на старті, поки не був відкалібрований дедуп і fallback-поведінка при
# збоях AI. Тепер ці запобіжники вже є (strict_fallback пропускає, а не
# публікує сирий текст; дедуп ловить повтори), тож ліміт знято — велике
# число замість жорсткого стелі, лишає можливість повернути обмеження
# одним числом, якщо колись знову буде наплив.
GOOGLE_ALERTS_MAX_PER_RUN = 200

# Другий заїзд алертів — старі 14 (переважно синоніми одного й того самого
# запиту "гранти для НГО") повернуто власнику на ручний перегляд поштою.
# Ці 10 нові, розділені за темами, а не за формулюванням — менше
# перетину, ширше покриття типів можливостей.
GOOGLE_ALERT_FEEDS = [
    "https://www.google.com/alerts/feeds/15035947245000581047/15236870937372162177",  # 1. Базові гранти для ГО
    "https://www.google.com/alerts/feeds/15035947245000581047/2625472572490279199",   # 2. Дослідницькі гранти й стипендії
    "https://www.google.com/alerts/feeds/15035947245000581047/4888643174911372665",   # 3. Open call — мистецтво й культура
    "https://www.google.com/alerts/feeds/15035947245000581047/7208389470481285240",   # 4. Журналістика й медіа
    "https://www.google.com/alerts/feeds/15035947245000581047/9743888981904763628",   # 5. Молодь і студенти
    "https://www.google.com/alerts/feeds/15035947245000581047/13932708013424821002",  # 6. ЄС-програми (Horizon/Erasmus+/Creative Europe)
    "https://www.google.com/alerts/feeds/15035947245000581047/13036247280411465113",  # 7. Довкілля й клімат
    "https://www.google.com/alerts/feeds/15035947245000581047/18066391633318553626",  # 8. Соціальне підприємництво / інновації
    "https://www.google.com/alerts/feeds/15035947245000581047/18066391633318552685",  # 9. Права людини й гендер
    "https://www.google.com/alerts/feeds/15035947245000581047/10689678761986908766",  # 10. Гуманітарна допомога / ВПО
    "https://www.google.com/alerts/feeds/15035947245000581047/5411987023601318510",  # 11. Гранти/конкурси для українських ГО
    "https://www.google.com/alerts/feeds/15035947245000581047/3181451889615251813",  # 12. Ветерани
    "https://www.google.com/alerts/feeds/15035947245000581047/12861483810968747164",  # 13. Open call Ukraine/NGOs/civil society
    "https://www.google.com/alerts/feeds/15035947245000581047/12721037873752129982",  # 14. Стипендії й fellowship для українців
    "https://www.google.com/alerts/feeds/15035947245000581047/14953641420869662780",  # 15. Тренінги/хакатони/резиденції для українців
    "https://www.google.com/alerts/feeds/15035947245000581047/9563162082275143283",  # 16. ЄС-фонди (Erasmus+/Creative Europe/CERV/Visegrad) для України
]

# Міжнародний агрегатор стипендій/стажувань/фелоушипів/конференцій —
# WordPress-стрічка, майже щоденні окремі пости (не збірки).
OPPORTUNITIES_RADAR_RSS = "https://opportunitiesradar.com/feed/"

# Пряма стрічка fundsforngos.org — раніше ми бачили цей сайт лише
# непрямо (через Google Alerts, коли алерт випадково натрапляв на
# /listing/-збірку). Це пропускало окремі /individuals/-сторінки, якщо
# Google ще не проіндексував їх чи жоден алерт не збігся ключовими
# словами. Пряма підписка на власну стрічку сайту закриває цю прогалину.
FUNDSFORNGOS_RSS = "https://www2.fundsforngos.org/feed/"

# Colossal публікує раз на місяць велику статтю-збірку можливостей для
# митців. Використовуємо весь сайтовий фід і фільтруємо за категорією
# "Opportunities" в коді, бо категорійний фід окремо не підтверджений.
COLOSSAL_RSS = "https://www.thisiscolossal.com/feed/"

# Hyperallergic — щомісячна БЕЗКОШТОВНА збірка можливостей для митців
# (Ghost CMS). На відміну від Colossal, посилання не в заголовку, а
# останнім у абзаці.
HYPERALLERGIC_RSS = "https://hyperallergic.com/rss/"

# Impact Funding — Substack-розсилка про гранти по секторах. ПЛАТНА:
# з ~39 позицій у випуску безкоштовно доступні лише ~4, решта за
# paywall. Додано свідомо навіть при частковому покритті.
IMPACTFUNDING_RSS = "https://impactfunding.substack.com/feed"

# Українсько-польське регіональне видання, категорія "Можливості"
# (конкурси/гранти) — окремі статті, не збірка, пагінація не потрібна,
# бо нові записи завжди зверху першої сторінки.
MONITOR_WOLYNSKI_URL = "https://monitorwolynski.com/uk/categories/konkursy"
GRANTHUB_LIST_URL = "https://granthub.org.ua/granty"
CASCADE_BASE = "https://cascadefunding.eu"
CASCADE_LIST_URL = CASCADE_BASE + "/open-calls/"
CASCADE_MAX_PER_RUN = 10  # щоб не з'їсти AI-квоту, якщо в архіві сайту сотні закритих конкурсів

# Сайти-агрегатори/блоги можливостей, які САМІ НЕ Є першоджерелом — вони
# лише переказують і посилаються на офіційну сторінку донора/фонду.
# Коли Google Alert приводить на будь-який із цих доменів, бот заходить
# на сторінку й шукає СПРАВЖНЄ джерело всередині, а не публікує сам блог
# як джерело. Список поповнюється в міру виявлення нових таких сайтів.
KNOWN_AGGREGATOR_DOMAINS = ("grant-radar.app", "grantradar.com.ua", "scientifyresearch.org", "biotecnika.com", "callfor.org", "fundsforngos", "opportunitiesradar", "globalsouthopportunities", "vacancyedu", "opportunitiesforyouth",
                            "callfor.org", "opencallforartists", "callforentry", "artrabbit", "artconnect.com",
                            "wooloo.org", "xhbt.org", "artdeadline.com", "transartists.org", "onthemove.org", "resartis.org",
                            "artistcommunities.org", "mushrooming.fi", "jobleads.com", "jobindex.dk", "jobs.ac.uk", "academictransfer.com", "jobbnorge.no", "jooble.org", "indeed.com", "glassdoor.com",
                            "findaphd.com", "academicpositions.com", "scholarshipdb.net", "scholarshipportal.com", "opencallartist.com", "callforentry.org", "streamlyne", "opportunitytracker", "h-net.org", "triple-funds", "opportunitydesk",
                            "scholars4dev", "youthop", "opportunitiesforafricans", "afterschoolafrica", "recursosculturales", "photocontestguru", "artsmart.co.za", "weda.org.ua", "oneprep.com", "cost-action.eu",
                            "jobijoba.", "jooble.", "jobrapido.", "careerjet.", "adzuna.", "talent.com", "ziprecruiter.", "glassdoor.", "indeed.com", "ukr.ngo", "granthub.org.ua", "getgrant.ua", "osvita-eu.info", "chancehub.ai", "reviewedbyartists.com", "grassrootsjusticenetwork.org", "iowaartistdirectory.org", "thecda.co", "academicjobs.com", "kyekyekule.com", "goodstuffweekly.com", "zanazworld.com", "ukrdiaspora.nauka.gov.ua")

# ---------------------------------------------------------------------------
# ФІЛЬТРИ
# ---------------------------------------------------------------------------
EXCLUDE_KEYWORDS = [
    "psychedelic", "психоделік", "психоделіч", "cannabis", "канабіс",
    "тендер", "закупівл", "запит цінових пропозицій", "зцп", "rfq", "rfp",
    "rfi", "itb", "цінової пропозиції", "тендерн", "постачання", "поставк",
    "цінову пропозицію", "цінові пропозиції", "цінових пропозицій",
    "конкурсні торги", "разовий договір", "разового договору",
    "постачальник", "оцінка цінових пропозицій",
    "місцева закупівля", "procurement", "запрошує подати пропозиц",
    "запрошує надати пропозиц", "надати цінову пропозиц",
    "запрошує кваліфікованих виконавц", "запрошує постачальник",
    "надання тренерських послуг", "надання консультаційних послуг",
    "надання послуг з проведення", "надання послуг тренера",
    "відбір тренер", "відбір фасилітатор", "відбір консультант",
    "відбір виконавц", "залучення виконавц", "пошук виконавц",
    "конкурс на надання послуг", "конкурсний відбір тренер",
    "конкурсний відбір консультант", "конкурсний відбір постачальник",
    "запрошення організацій до подання зацікавлень",
    "запрошення до подання зацікавлень",
    "запрошення до висловлення зацікавленост",
    "подання зацікавлень", "висловлення зацікавленост",
    "expression of interest", "request for expression",
    "reoi", "eoi ",
    "пакет закупівель", "запит пропозицій",
    "уфсі", "уфсі/фонд",
    "послуги страхування", "каско", "добровільного страхування",
    "страхування автомобіл", "страхування транспортн",
    "договір про виконавче партнерство",
    "виконавче партнерство між го",
    "реалізує проєктний захід",
    "пошук експерта", "пошук експертки", "пошук експерт",
    "запрошує експерта", "запрошує консультант",
    "набір консультант", "набір тренер",
    "вакансія", "вакансії", "job opening", "position available",
    "спеціаліст/ка", "спеціаліста/ки", "фахівець/фахівчиня",
    "invites you to submit services", "submit services of",
    "надання послуг соціального", "послуги соціального",
    "реєстрація на отримання", "запис на отримання",
    "цільова благодійна допомога",
    "правова підтримка для", "юридична підтримка для",
    "коротко про бф", "коротко про го", "коротко про нго",
    "про діяльність фонду", "хто ми є",
    # тендери на розробку/послуги
    "оновлення вебсайту", "розробку вебсайту", "розробку сайту",
    "оголошує запит на подання пропозицій",
    "запрошує кандидатів надсилати пропозиції щодо виконання",
    "будівельно ремонтних робіт", "будівельно-ремонтних робіт",
    "комерційних пропозицій на комплексну", "збір комерційних пропозицій",
    "запиту комерційних пропозицій", "відкриття запиту комерційних",
    "послуг водія", "послуги водія", "водія подобово",
    "цивільно-правовою угодою", "цивільно-правова угода", "цпх",
    "технічного завдання (тз)", "технічне завдання тз",
    "технічні специфікації робіт",
    # відбір консультантів/фасилітаторів
    "шукаємо зовнішнього консультанта", "шукаємо фасилітатора",
    "зовнішнього консультанта з розробки стратегії",
    # вакансії у форматі запрошення до команди
    "запрошує приєднатися до команди", "запрошує приєднатись до команди",
    "приєднатися до команди", "приєднатись до команди",
    "до команди головного", "до команди бухгалтер",
    "добірка актуальних вакансій", "добірка вакансій",
    # відбір фахівців/експертів/рецензентів
    "відбір фахівців", "відбір незалежних експертів",
    "відбір рецензентів", "відбір експертів",
    "для залучення у проєкти", "для залучення в проєкти",
    # аналітичні/освітні пости з Telegram-каналів
    "плануєш відкрити бізнес", "думаєш переважно про",
    "є два варіанти", "продати бізнес як працюючу систему",
    "appeared first on getgrant",
    "getgrant отримав", "getgrant service отримав",
    "summit grant fest", "мав честь бути запрошеним",
    "анатомія робочих пакетів", "грантова звітність у horizon",
    "living guidelines", "як керувати deliverables",
    "як писати грантову", "помилки у грантових",
    "чому відхиляють", "секрети успішної заявки",
    "national system",
]

EXCLUDE_ORGANIZATIONS = ["конвіктус україна"]

GETGRANT_ANALYTICS_MARKERS = [
    "як отримати", "як подати заявку", "як написати", "як керувати",
    "покрокова інструкція", "практичний гід", "що потрібно знати",
    "топ-", "рейтинг ", "огляд грантів", "аналіз грантів",
    "підсумки ", "результати конкурсу", "переможці конкурсу",
    "history of", "анатомія ", "секрети ", "помилки ",
    "зміни у правилах", "нові вимоги до",
    "mon запускає", "мон запускає", "нан україни оголошує",
]

TG_JUNK_MARKERS = [
    "замовити консультацію", "мій курс", "мої курси",
    "придбати курс", "навчання у мене", "записатись до мене",
    "підписатись на інстаграм", "підписуйтесь на інстаграм",
    "написати нам",
    "запит цінових пропозицій", "тендер на закупівлю",
    # вакансії у Telegram-каналах
    "добірка актуальних вакансій", "добірка вакансій",
    "приєднатися до команди", "приєднатись до команди",
    # відбір експертів/рецензентів
    "відбір незалежних експертів", "відбір рецензентів",
    "відбір фахівців",
    # аналітичні пости не про гранти
    "плануєш відкрити бізнес",
    # @GrantUP специфічний нерелевантний контент
    "підтримайте нашу роботу підпискою", "підтримайте нашу роботу",
    "причиною більшої поширеності", "хвороби паркінсона",
    "стала відомою після відео", "аналітикиня ",
    "центру досліджень східної",
    "розповідаємо, чому", "дякуємо, клар",
    # @GrantUP новини про держфінансування, вікіпедію і патріотичний контент
    "у вікіджерелах", "у вікіпедії", "вікімандри", "вікіджерела",
    "вичитуючи твори", "опрацюванню творів",
    "визначено перелік",
    # патріотичні/новинні пости (не гранти)
    "коли україну накриває", "тримають лінію фронту",
    "дякуємо кожному, хто тримає фронт",
    "українські військові вміють", "у польових умовах",
    "хвиля спеки", "дрон, який створює",
    "стала відомою після", "запалила команду",
    "підтримайте нашу роботу", "визначено список",
    "отримають державне фінансування", "отримають держфінансування",
    "виділено ", "виділено млрд", "виділено млн",
    "усі новини освіти і науки",
    # @grantovyphishky особисті пости та звіти (не оголошення конкурсів)
    "хочу нарешті поділитися", "хочу поділитися, як пройшов",
    "як пройшов мій", "мій дводенний практикум",
    "відгуки учасників були", "мої коментарі й",
    # @grantovyphishky аналітика про грантодавців (не оголошення конкурсів)
    "аналіз грантодавця:", "аналіз грантодавця ",
    "розібрали структуру фонду", "у статті getgrant",
    # @houseofeurope репортажі про завершені гранти (не нові конкурси)
    "іменем вмираючого народу", "запалила команду",
    "набрав 800 тисяч переглядів", "розповіла нам, як",
    # промо сторонніх каналів/продуктів, не пов'язаних із грантами
    "#промо", "закріплений у каналі", "закріплено в каналі",
    "переходьте в закріплене", "дивіться закріплене повідомлення",
]


# ---------------------------------------------------------------------------
# ХЕШТЕГИ — автоматична категоризація грантів
# ---------------------------------------------------------------------------

HASHTAG_RULES = [
    ("#ветерани",   ["ветеран", "ветеранськ", "варто+", "military", "veteran", "впо", "внутрішньо переміщен"]),
    ("#молодь",     ["молодь", "молодіж", "студент", "youth", "young", "підліток", "школяр"]),
    ("#культура",   ["культур", "мистецтв", "митц", "кіно", "театр", "музик", "літератур", "heritage",
                     "creative", "арт", "художн", "architecture", "design", "film"]),
    ("#медіа",      ["медіа", "журналіст", "ЗМІ", "преса", "видання", "мовлен", "редакц", "journalism",
                     "media", "broadcasting", "documentary"]),
    ("#наука",      ["наук", "дослідж", "університет", "академі", "research", "science", "phd",
                     "аспірант", "postdoc", "докторант"]),
    ("#бізнес",     ["бізнес", "підприємц", "МСБ", "МСП", "стартап", "startup", "business",
                     "підприємств", "фермер", "агро"]),
    ("#ГО",         ["громадськ організац", "нго", "нко", "го", "civil society",
                     "некомерційн", "благодійн", "фонд підтримки"]),
    ("#відновлення",["відновлен", "reconstruction", "rebuild", "територіальн", "реінтеграц", "деокупац"]),
    ("#освіта",     ["освіт", "навчальн", "школ", "коледж", "education", "training", "викладач"]),
    ("#екологія",   ["еколог", "довкілл", "environment", "зелен", "клімат", "climate", "energy",
                     "енергоефектив", "відновлювальн"]),
]


def generate_hashtags(title: str, description: str) -> str:
    """Визначає категорії гранту і повертає рядок хештегів (максимум 3).
    Пошук іде від межі слова (\\b), а не як довільний підрядок — інакше
    короткі ключові слова хибно спрацьовують усередині інших слів
    (наприклад "арт" всередині "стАРТап", "ЗМІ" на початку "ЗМІцнення").
    Короткі абревіатури (ЗМІ, МСБ, МСП, арт) вимагають збігу цілого
    слова; решта ключових слів лишається стемами (щоб "ветеран" і далі
    ловив "ветеранів", "ветеранки" тощо)."""
    combined = (title + " " + description).lower()
    WHOLE_WORD_ONLY = {"змі", "мсб", "мсп", "арт", "го"}
    matched = []
    for hashtag, keywords in HASHTAG_RULES:
        for kw in keywords:
            kw_l = kw.lower()
            if not kw_l:
                continue
            if kw_l in WHOLE_WORD_ONLY:
                pattern = r'\b' + re.escape(kw_l) + r'\b'
            else:
                pattern = r'\b' + re.escape(kw_l)
            if re.search(pattern, combined):
                matched.append(hashtag)
                break
        if len(matched) >= 3:
            break
    return " ".join(matched) if matched else ""


def is_excluded(text: str) -> bool:
    t = text.lower()
    return (
        any(kw in t for kw in EXCLUDE_KEYWORDS)
        or any(org in t for org in EXCLUDE_ORGANIZATIONS)
    )


def is_getgrant_analytics(title: str, description: str) -> bool:
    combined = (title + " " + description).lower()
    return any(m in combined for m in GETGRANT_ANALYTICS_MARKERS)


def is_tg_junk(text: str) -> bool:
    t = text.lower()
    return any(m in t for m in TG_JUNK_MARKERS) or is_excluded(text)


# Слова, якими TG-канали самі називають "дайджест/добірку" — пост, що не
# описує ОДНУ конкретну можливість, а посилається на чиюсь підбірку з
# кількох (приклад: "Грантовий дайджест... від Агенції регіонального
# розвитку Сумської області" з посиланням на папку Google Drive замість
# на сторінку конкретного гранту).
_DIGEST_REPOST_MARKERS = (
    "дайджест", "добірк", "підбірк", "підбірку", "збірк", "збірку",
    "список грант", "перелік грант", "каталог грант",
)

# Чати штучного інтелекту (ukr.ngo має кнопку «Запитати Grok», допис 4718) — не джерела.
KNOWN_AGGREGATOR_DOMAINS = tuple(KNOWN_AGGREGATOR_DOMAINS) + (
    "grok.com", "chatgpt.com", "chat.openai.com", "claude.ai", "perplexity.ai",
    "gemini.google.com", "copilot.microsoft.com",
    "artjobs.com", "opportuning.art", "emprego.com", "applykite.com",
    "netlify.app", "boostgrants", "gurt.org.ua", "grants-ua.com", "moma.co.uk", "ukr.net", "artfond.me",
    "dityam.com.ua", "scholarshipclaude.com", "cert-verify.org",
    "curly.click", "bit.ly", "tinyurl.com", "cutt.ly", "t.ly", "rb.gy", "is.gd", "ow.ly", "goo.gl")

# Домени, які самі по собі НІКОЛИ не є сторінкою конкретного гранту — це
# папка/диск із файлами, яку бот не вміє надійно розібрати на окремі
# пункти (на відміну від звичайної HTML-сторінки). Якщо такий лінк
# трапляється РАЗОМ із "дайджест"-словом у тексті — це чужа підбірка, а
# не першоджерело однієї можливості.
_DIGEST_HOSTING_DOMAINS = ("drive.google.com",)


def is_cross_channel_digest_repost(text: str, source_url: str) -> bool:
    """TG-канал репостить чужий "грантовий дайджест" — підбірку з кількох
    можливостей (найчастіше від іншого каналу/агенції), де "джерело" —
    не сторінка конкретного гранту, а папка Google Drive з файлами.
    Бот не може надійно розкрити таку папку на окремі пункти (на
    відміну від HTML-дайджестів fundsforngos/Google Alerts, де є
    структуровані <a>-посилання на кожен пункт) — тож такі репости
    пропускаються одразу, ще до виклику AI, замість публікації як один
    розмитий пост із посиланням на чужу підбірку."""
    t = text.lower()
    if not any(m in t for m in _DIGEST_REPOST_MARKERS):
        return False
    netloc = urlparse(source_url).netloc.lower() if source_url else ""
    return any(d in netloc for d in _DIGEST_HOSTING_DOMAINS)


# ---------------------------------------------------------------------------
# ТРЕКІНГ
# ---------------------------------------------------------------------------

def load_posted_links() -> set:
    try:
        with open(POSTED_LINKS_FILE, "r", encoding="utf-8") as f:
            return set(f.read().splitlines())
    except FileNotFoundError:
        return set()


def save_posted_link(link: str) -> None:
    with open(POSTED_LINKS_FILE, "a", encoding="utf-8") as f:
        f.write(link + "\n")


def load_posted_titles() -> set:
    try:
        with open(POSTED_TITLES_FILE, "r", encoding="utf-8") as f:
            return set(f.read().splitlines())
    except FileNotFoundError:
        return set()


def title_hash(title: str) -> str:
    normalized = re.sub(r"\s+", " ", title.strip().lower())[:80]
    return hashlib.md5(normalized.encode("utf-8")).hexdigest()


def is_title_duplicate(title: str, posted_titles: set) -> bool:
    return title_hash(title) in posted_titles


def save_title_hash(title: str, posted_titles: set, posted_keywords: list,
                    deadline: str = None) -> None:
    h = title_hash(title)
    if h not in posted_titles:
        posted_titles.add(h)
        with open(POSTED_TITLES_FILE, "a", encoding="utf-8") as f:
            f.write(h + "\n")
    save_keyword_set(title, posted_keywords, deadline)


# ---------------------------------------------------------------------------
# TELEGRAM
# ---------------------------------------------------------------------------

POSTED_KEYWORDS_FILE = "posted_keywords.txt"


def extract_key_words(title: str) -> frozenset:
    STOP_WORDS = {
        "грант", "гранти", "грантів", "грантовий", "грантова", "грантове",
        "конкурс", "конкурси", "конкурсу", "конкурсний",
        "програма", "програми", "програму", "проєкт", "проєкти",
        "для", "на", "та", "і", "й", "від", "до", "з", "із", "по",
        "що", "як", "або", "чи", "the", "and", "for", "with",
        "підтримка", "підтримки", "фінансування", "можливість",
        "оголошує", "оголошення", "запрошує",
        "ukraine", "україна", "україни", "українських", "українські",
    }
    t = title.lower()
    t = "".join(c if (c.isalnum() or c == " ") else " " for c in t)
    words = t.split()
    return frozenset(w for w in words if w not in STOP_WORDS and len(w) > 3)


def load_posted_keywords() -> list:
    try:
        with open(POSTED_KEYWORDS_FILE, "r", encoding="utf-8") as f:
            result = []
            for line in f:
                line = line.strip()
                if line:
                    result.append(frozenset(line.split("|")))
            return result
    except FileNotFoundError:
        return []


_EN_MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july",
     "august", "september", "october", "november", "december"], 1)}


def deadline_token(deadline_str) -> str:
    """Дедлайн у вигляді службового ключового слова "dlРРРРММДД" (або "").
    Розуміє "10 грудня 2026", "1 December 2026", "December 1, 2026",
    "17.11.2026", "2026-12-01". Потрібне, щоб відрізняти той самий грант,
    опублікований з різних джерел із різно сформульованими заголовками."""
    from datetime import date
    if not deadline_str:
        return ""
    t = str(deadline_str).lower()
    months = "|".join(list(UKRAINIAN_MONTHS) + list(_EN_MONTHS))

    def mk(y, m, d):
        try:
            return "dl" + date(int(y), m, int(d)).strftime("%Y%m%d")
        except ValueError:
            return ""
    m = re.search(r"(\d{1,2})(?:st|nd|rd|th)?\s+(" + months + r")\.?,?\s+(\d{4})", t)
    if m:
        return mk(m.group(3), UKRAINIAN_MONTHS.get(m.group(2)) or _EN_MONTHS[m.group(2)], m.group(1))
    m = re.search(r"(" + months + r")\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})", t)
    if m:
        return mk(m.group(3), UKRAINIAN_MONTHS.get(m.group(1)) or _EN_MONTHS[m.group(1)], m.group(2))
    m = re.search(r"(\d{1,2})[./](\d{1,2})[./](\d{4})", t)
    if m:
        return mk(m.group(3), int(m.group(2)), m.group(1))
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})", t)
    if m:
        return mk(m.group(1), int(m.group(2)), m.group(3))
    return ""


def save_keyword_set(title: str, posted_keywords: list, deadline: str = None) -> None:
    kw = extract_key_words(title)
    if kw:
        tok = deadline_token(deadline)
        if tok:
            kw = kw | {tok}
        posted_keywords.append(kw)
        with open(POSTED_KEYWORDS_FILE, "a", encoding="utf-8") as f:
            f.write("|".join(sorted(kw)) + "\n")


def is_semantic_duplicate(title: str, posted_keywords: list, threshold: int = 2,
                          deadline: str = None) -> bool:
    kw = extract_key_words(title)
    if len(kw) < 2:
        return False
    tok = deadline_token(deadline)
    # Службові токени дедлайну не беруть участі в загальному правилі.
    plain = lambda s: {w for w in s if not w.startswith("dl2")}
    # Рік («2027») і загальні слова («стипендія», «молодих») самі по собі не
    # доводять, що це той самий конкурс (хибний «дубль» SCAR INSTANT).
    _generic = {"стипендія", "стипендії", "стипендію", "молодих", "молоді", "вчених",
                "науковців", "митців", "художників", "фільму", "документального"}
    meaningful = lambda s: {w for w in s if not w.isdigit() and w not in _generic}
    for existing_kw in posted_keywords:
        if len(meaningful(kw) & meaningful(plain(existing_kw))) >= threshold:
            return True
    if tok:
        # Той самий дедлайн + спільне РІДКІСНЕ слово назви (наприклад
        # "cuhk"), навіть якщо решта заголовка сформульована інакше.
        freq = {}
        for existing_kw in posted_keywords:
            for w in plain(existing_kw):
                freq[w] = freq.get(w, 0) + 1
        for existing_kw in posted_keywords:
            if tok in existing_kw and any(
                    len(w) > 3 and not w.isdigit() and freq.get(w, 0) <= 3
                    for w in (kw & plain(existing_kw))):
                return True
    return False


def send_telegram_message(message: str, disable_preview: bool = False) -> requests.Response:
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    return requests.post(url, data={
        "chat_id": CHAT_ID,
        "text": message,
        "parse_mode": "HTML",
        "disable_web_page_preview": disable_preview,
    })


def send_notification_email(subject: str, body: str) -> None:
    """Надсилає власнику каналу email-сповіщення (наприклад, список
    Instagram/Facebook постів, які бот не зміг прочитати сам). Не
    критична функція для роботи бота — якщо секрети не задані чи SMTP
    впаде, просто логуємо й продовжуємо, не ламаючи основний прогін."""
    email_address = os.getenv("EMAIL_ADDRESS")
    email_password = os.getenv("EMAIL_APP_PASSWORD")
    if not email_address or not email_password:
        print("[email] EMAIL_ADDRESS/EMAIL_APP_PASSWORD не задані — сповіщення пропущено")
        return
    try:
        import smtplib
        from email.mime.text import MIMEText
        msg = MIMEText(body, "plain", "utf-8")
        msg["Subject"] = subject
        msg["From"] = email_address
        msg["To"] = email_address
        with smtplib.SMTP("smtp.gmail.com", 587, timeout=30) as server:
            server.starttls()
            server.login(email_address, email_password)
            server.send_message(msg)
        print("[email] Сповіщення надіслано")
    except Exception as e:
        print(f"[email] Не вдалось надіслати: {e}")


# ---------------------------------------------------------------------------
# AI-ПЕРЕФОРМАТУВАННЯ (Gemini)
# ---------------------------------------------------------------------------

AI_SYSTEM_PROMPT = """Ти редактор Telegram-каналу про гранти для українських НГО. Розбери оголошення на структуровані поля за схемою нижче. Не вигадуй фактів: немає даних — null.

ЗАГАЛЬНІ ПРАВИЛА
- title: власний короткий (до ~100 знаків) завершений заголовок УКРАЇНСЬКОЮ (навіть якщо джерело англійською), не копія заголовка джерела.
- Кожен факт (дедлайн, сума, аудиторія, посилання) — РІВНО в одне поле, один раз; не дублюй у intro/notes.
- intro: 2-3 речення (хто/що/навіщо); без дедлайну, суми, вимог, посилань і без сирого тексту джерела.
- Прибери декоративні емодзі оригіналу. emoji — ОДИН тематичний (🔐 безпека, 🌱 екологія, ✍️ журналістика, 📸 фото, 🎓 освіта, 🎨 мистецтво, 💻 технології, ⚖️ права людини, 💼 бізнес, 🏥 здоров'я, 🕊️ мир тощо).
- МОВА: слова «особові» не вживай: пиши «особи», «фізичні особи». Усі текстові поля українською (перекладай), англійською лишай лише власні назви й усталені терміни. Без markdown.
- Списки (funding, audience, supported, eligible_categories, evaluation_criteria, application_requirements, priorities, key_conditions): короткі пункти без «•» і крапки, до 8 пунктів.

ПОЛЯ
- geography: звідки можуть подаватись заявники (не місце проведення). Без явного обмеження громадянства/резидентства — «весь світ». Лише назви країн/регіонів, без пояснень у дужках і без уточнень про контекст проєкту.
- ukraine_eligible=false коли можливість явно обмежена однією країною/регіоном, що виключає Україну («лише для Кенії»), або заявник має бути зареєстрований/працювати в одній іншій країні (програма національного уряду, регуляторний sandbox однієї країни). Глобальні, ті де Україна названа, і програми з Україною як асоційованою країною (Horizon Europe, Erasmus+, Creative Europe, COSME тощо) — true. У сумніві — true.
- ukraine_relevance: 1-2 речення, кому в Україні це підходить і чому. Не вигадуй шаблонних «можливостей для України» і не пиши «якщо Україна має право»: лише конкретні факти з тексту, інакше null. Заповнюй, коли geography «весь світ» або Україна названа; null лише коли явно виключає Україну.
- deadline: повний (дата + година + часовий пояс, якщо є); місяці словами українською («5 грудня 2026»), не у форматі 2026-12-05. decision_date: коли оголосять результати. duration: тривалість проєкту після отримання (не дедлайн).
- funding: скільки/що дають переможцю. application_fee: вступний внесок за подачу (сума, валюта, fee waiver); null якщо безкоштовно/не згадано.
- audience: хто може подаватись; audience_excluded: хто не може.
- supported: на що можна витратити кошти. eligible_categories: які типи робіт/дисципліни/жанри приймають (не плутати із supported).
- priorities: теми, які організатор виділяє (до 8). key_conditions: основні умови участі, що не є документами заявки (до 6). evaluation_criteria: критерії оцінювання.
- application_requirements: що готувати і як подавати (обсяги, формати, платформа).
- contact: email/телефон організатора, лише якщо буквально є в тексті.
- extra_links: лише URL, буквально присутні в тексті; не обривай URL; основне посилання джерела сюди не включай.
- source_link_label: 3-6 слів українською, куди веде головне посилання («Офіційна сторінка конкурсу та подача»); null, якщо нічого змістовнішого за домен.
- extra_hashtags: 2-5 конкретних слів без # (OpenCall, фотографи, стипендія...), не повторюй широкі категорії (культура, ГО, наука, освіта, бізнес, медіа, екологія, молодь, ветерани, відновлення, Україна). #наука лише для наукових можливостей; для мистецтва — культура.
- source_is_news: true, якщо джерело — новинна стаття/блог/пересказ чужої програми, а не офіційна сторінка організатора (офіційні сайти, фонди, університети, платформи подачі, агрегатори — false). У сумніві — false.

is_relevant=false, якщо пост НЕ є конкретним оголошенням гранту/стипендії/конкурсу/навчання з реєстрацією з чіткою дією для читача. Зокрема:
- новини, відеоблоги, поради, звіти, подяки донорам, реклама й крос-промоція;
- тендери й закупівлі (шукають підрядника);
- ПЛАТНІ курси/тренінги/консультації, навіть про гранти: гроші платить читач (не плутати з application_fee, де є реальний приз);
- знижки/акції на споживчі підписки й сервіси;
- звичайні оплачувані вакансії (зарплата за обов'язки), навіть зі словом Fellowship/Grant;
- пошук партнера з реальною присутністю в іншій країні для впровадження на місці;
- внутрішнє фінансування лише для вже «своїх» (аспіранти/співробітники ОДНІЄЇ установи вже на момент заявки). Не плутати з програмами для НОВИХ іноземних вступників (вступ — результат стипендії) — це true;
- сторінки, де суть лише у відео/зображенні, а текст без суми, дедлайну, критеріїв і порядку подачі;
- новинні замітки про запуск урядової/установної програми без жодного з: дедлайну, суми, порядку подачі. Не вигадуй geography/ukraine_relevance для компенсації браку фактів."""


AI_PRECLASS_PROMPT = """Ти фільтр Telegram-каналу про гранти для українських НГО. За заголовком і початком тексту визнач, чи це конкретне оголошення можливості (грант, стипендія, конкурс, відкритий збір заявок, навчання/стажування з реєстрацією) з дією для читача.
Відповідай "pass": false ТІЛЬКИ коли це ЯВНО не оголошення: новина про переможців/призначення/відкриття, звіт, подяка, блог, реклама, платний курс, вакансія, тендер, знижка на сервіс, наукова стаття, політична новина.
У сумніві — "pass": true.
Поверни рівно один JSON: {"pass": true} або {"pass": false}"""


AI_RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "is_relevant": {"type": "boolean"},
        "emoji": {"type": "string", "nullable": True},
        "title": {"type": "string"},
        "intro": {"type": "string", "nullable": True},
        "deadline": {"type": "string", "nullable": True},
        "geography": {"type": "string", "nullable": True},
        "funding": {"type": "array", "items": {"type": "string"}, "nullable": True},
        "audience": {"type": "array", "items": {"type": "string"}, "nullable": True},
        "audience_excluded": {"type": "string", "nullable": True},
        "supported": {"type": "array", "items": {"type": "string"}, "nullable": True},
        "eligible_categories": {"type": "array", "items": {"type": "string"}, "nullable": True},
        "application_fee": {"type": "string", "nullable": True},
        "priorities": {"type": "array", "items": {"type": "string"}, "nullable": True},
        "key_conditions": {"type": "array", "items": {"type": "string"}, "nullable": True},
        "contact": {"type": "string", "nullable": True},
        "source_is_news": {"type": "boolean", "nullable": True},
        "evaluation_criteria": {"type": "array", "items": {"type": "string"}, "nullable": True},
        "application_requirements": {"type": "array", "items": {"type": "string"}, "nullable": True},
        "decision_date": {"type": "string", "nullable": True},
        "notes": {"type": "string", "nullable": True},
        "ukraine_relevance": {"type": "string", "nullable": True},
        "duration": {"type": "string", "nullable": True},
        "ukraine_eligible": {"type": "boolean"},
        "source_link_label": {"type": "string", "nullable": True},
        "extra_hashtags": {"type": "array", "items": {"type": "string"}, "nullable": True},
        "extra_links": {
            "type": "array",
            "nullable": True,
            "items": {
                "type": "object",
                "properties": {
                    "label": {"type": "string"},
                    "url": {"type": "string"},
                },
                "required": ["label", "url"],
            },
        },
    },
    "required": ["is_relevant", "title", "intro"],
}

# Groq (на відміну від Gemini) не приймає JSON Schema окремим параметром —
# лише response_format={"type":"json_object"}, який гарантує валідний JSON,
# але не конкретний набір ключів. Тому опис полів додається текстом у
# системний промпт, згенерований з тієї ж AI_RESPONSE_SCHEMA, щоб схема
# лишалась єдиним джерелом правди й не розходилась при майбутніх правках.
def _schema_to_prompt_hint(schema: dict) -> str:
    lines = ["\n\nПоверни РІВНО один JSON-об'єкт (без тексту навколо, без markdown ```),",
             "з такими ключами (null для незаповнених — ключ не можна пропускати):"]
    required = set(schema.get("required", []))
    for key, spec in schema["properties"].items():
        kind = spec["type"]
        if kind == "array":
            kind = f"масив {spec['items']['type']}"
        mark = " (обов'язково)" if key in required else ""
        lines.append(f"- {key}: {kind}{mark}")
    return "\n".join(lines)

AI_SYSTEM_PROMPT_FULL = AI_SYSTEM_PROMPT + _schema_to_prompt_hint(AI_RESPONSE_SCHEMA)


def reformat_post(raw_text: str, source: str, strict_fallback: bool = False,
                  system_prompt: str = None, max_tokens: int = None) -> dict:
    """Переформатовує пост через Groq (llama-3.3-70b-versatile).

    Перейшли з Gemini на Groq у 2026 р., коли Google різко урізав
    безкоштовну квоту Flash-моделей до ~20 запитів/день — цього не
    вистачало навіть на один прогін бота. Груба квота Groq на кілька
    порядків вища для цього ж типу навантаження (багато дрібних запитів).

    При будь-якій помилці — fallback. Для перевірених 9 джерел (кожен
    запис там — уже підтверджений грант з довіреного сайту) fallback
    публікує сирий текст як є (is_relevant=True) — краще зайвий пост,
    ніж мовчки загублений через збій AI.

    Для шумніших джерел (strict_fallback=True, зараз — Google Alerts,
    куди потрапляє будь-що за ключовими словами, включно з новинами,
    що взагалі не про гранти) той самий збій AI натомість пропускає
    публікацію (is_relevant=False) — тут ризик засмітити канал вищий за
    ризик пропустити один грант, який і так, найімовірніше, повториться
    в наступному прогоні алерта.

    Якщо цього прогону вже виявлено вичерпану денну квоту (глобальний
    прапорець _ai_quota_exhausted_this_run) — strict-режим вмикається
    ПРИМУСОВО для ВСІХ джерел, незалежно від їхнього власного
    strict_fallback. Одна вичерпана квота означає, що AI вже не
    відповість на жоден із решти постів цього прогону — тож "краще
    зайвий пост" перестає бути правильним компромісом і перетворюється
    на потік нефільтрованого сміття (списки переможців, адмінтексти,
    зовсім не про гранти)."""
    global _ai_quota_exhausted_this_run, _ai_wait_spent
    effective_strict = strict_fallback or _ai_quota_exhausted_this_run
    fallback = {"is_relevant": not effective_strict, "emoji": None, "title": None,
                "intro": raw_text, "deadline": None, "geography": None, "funding": None,
                "audience": None, "audience_excluded": None, "supported": None,
                "evaluation_criteria": None, "application_requirements": None,
                "decision_date": None, "notes": None, "ukraine_relevance": None,
                "duration": None, "ukraine_eligible": True,
                "priorities": None, "key_conditions": None, "contact": None,
                "extra_links": None}
    if not _AI_CHAIN:
        return fallback
    raw_text = raw_text[:12000]  # 413 Payload Too Large на довгих сторінках
    if _ai_quota_exhausted_this_run:
        # Не витрачаємо навіть одну спробу — вже знаємо, що квота
        # вичерпана до кінця цього прогону.
        fallback["_ai_failed"] = True
        return fallback
    payload = {
        "model": GROQ_MODEL,
        "messages": [
            {"role": "system", "content": system_prompt or AI_SYSTEM_PROMPT_FULL},
            {"role": "user", "content":
                f"Оригінальний пост (джерело: {source}):\n---\n{raw_text}\n---"},
        ],
        "response_format": {"type": "json_object"},
        "max_tokens": 3072,
        "temperature": 0.3,
    }
    # Groq free tier має ліміт запитів НА ХВИЛИНУ (RPM), не лише на день.
    # При сплеску (наприклад, Google Alerts видав 15 нових записів за раз)
    # можна впертись у нього навіть з паузою в 2с між постами. На відміну
    # від вичерпання денної квоти (яку тут все одно не подолати), RPM-ліміт
    # скидається за секунди — тому має сенс почекати й повторити, а не
    # одразу здаватись на сирий текст.
    #
    # КРИТИЧНО: Retry-After від Groq при вичерпаній ДЕННІЙ (не хвилинній)
    # квоті може бути тисячі секунд (до скидання ліміту) — сліпе очікування
    # на це значення зависало весь прогін бота на 20-40+ хвилин на одному
    # пості, блокуючи чергу GitHub Actions на години. Тому чекаємо не
    # більше MAX_WAIT секунд — якщо сервер просить довше, це означає
    # "квоту сьогодні вже не відновити", і краще одразу впасти у fallback,
    # ніж зависнути.
    MAX_WAIT = 65
    max_retries = 6
    attempt = 0
    item_skip = set()  # моделі, що відхилили саме цей запис (400)
    while attempt < max_retries:
        entry = next((e for e in _AI_CHAIN
                      if e not in _groq_models_unusable and e not in item_skip), None)
        if entry is None and any(e not in _groq_models_unusable for e in _AI_CHAIN):
            # Моделі живі, але кожна відхилила САМЕ цей запис (400) — не
            # вважаємо квоту вичерпаною, запис просто повторять наступного разу.
            print(f"[AI] {source}: усі моделі відхилили цей запис (400) — повторю наступного запуску.")
            break
        if entry is None:
            print(f"[AI rate limit] {source}: усі AI-моделі ({', '.join(sorted({e[0] for e in _AI_CHAIN}))}) вичерпали квоту — "
                  f"відкладаю обробку до наступного прогону.")
            _ai_quota_exhausted_this_run = True
            break
        provider, model = entry
        cfg = _AI_PROVIDERS[provider]
        payload["model"] = model
        payload["max_tokens"] = max_tokens or cfg["max_tokens"]
        payload.pop("reasoning_effort", None)
        payload.update(cfg["extra"])
        try:
            resp = requests.post(
                cfg["url"],
                headers={"Authorization": f"Bearer {cfg['key']}",
                         "Content-Type": "application/json"},
                json=payload,
                timeout=cfg["timeout"],
            )
            if resp.status_code >= 500 or (provider in ("gemini", "cloudflare") and resp.status_code == 400):
                # Тимчасова недоступність (503) або невідомий параметр/модель:
                # двічі поспіль — вважаємо модель непридатною до кінця запуску.
                _ai_transient_fails[entry] = _ai_transient_fails.get(entry, 0) + 1
                print(f"[AI] {source}: {provider}/{model}: HTTP {resp.status_code} "
                      f"({_ai_transient_fails[entry]}/2): {resp.text[:120].strip()}")
                if _ai_transient_fails[entry] >= 2 or resp.status_code == 400:
                    _groq_models_unusable.add(entry)
                attempt += 1
                continue
            if resp.status_code == 400 and provider == "groq" and "model" not in resp.text.lower() \
                    and "api key" not in resp.text.lower():
                # Напр. json_validate_failed: модель видала зламаний JSON саме
                # на цьому тексті — пробуємо іншу модель, а не здаємось.
                print(f"[AI] {source}: {provider}/{model}: 400 на цьому записі "
                      f"({resp.text[:100].strip()}) — пробую наступну модель.")
                item_skip.add(entry)
                continue
            if resp.status_code == 429:
                try:
                    raw_wait = max(1, float(resp.headers.get("Retry-After", 10 * (attempt + 1))))
                except (TypeError, ValueError):
                    raw_wait = 10 * (attempt + 1)
                if provider == "cloudflare" and re.search(r"neuron|daily|4006|allocation", resp.text, re.IGNORECASE):
                    raw_wait = 86400  # добову безкоштовну квоту вичерпано (до 00:00 UTC)
                if provider == "gemini":
                    # Gemini не шле Retry-After: денну квоту видно в тілі
                    # ("PerDay"), коротку — за retryDelay.
                    if "PerDay" in resp.text:
                        raw_wait = 86400
                    else:
                        mm = re.search(r'"retryDelay"\s*:\s*"(\d+(?:\.\d+)?)s"', resp.text)
                        if mm:
                            raw_wait = max(1, float(mm.group(1)))
                if raw_wait > MAX_WAIT or _ai_wait_spent + raw_wait > AI_WAIT_BUDGET_SEC:
                    print(f"[AI rate limit] {source}: {provider}/{model}: 429, сервер просить "
                          f"{raw_wait}с (витрачено на очікування {int(_ai_wait_spent)}с) — "
                          f"модель вважаю вичерпаною до наступного запуску, пробую наступну.")
                    _groq_models_unusable.add(entry)
                    continue
                print(f"[AI rate limit] {source}: 429, чекаю {raw_wait}с "
                      f"(спроба {attempt + 1}/{max_retries})")
                time.sleep(raw_wait)
                _ai_wait_spent += raw_wait
                attempt += 1
                continue
            if resp.status_code in (400, 404) and "model" in resp.text.lower():
                print(f"[AI] {source}: модель {provider}/{model} недоступна ({resp.status_code}: {resp.text[:160].strip()}) — пробую наступну.")
                _groq_models_unusable.add(entry)
                continue
            if resp.status_code in (401, 403) or (resp.status_code == 400 and "api key" in resp.text.lower()):
                print(f"[AI] {source}: {provider} відхилив ключ/доступ ({resp.status_code}) — "
                      f"пропускаю провайдера, пробую наступного.")
                _groq_models_unusable.update(e for e in _AI_CHAIN if e[0] == provider)
                continue
            resp.raise_for_status()
            content = resp.json()["choices"][0]["message"]["content"] or ""
            # Деякі моделі (qwen) додають <think>…</think> перед JSON.
            content = re.sub(r"<think>.*?</think>", "", content, flags=re.S).strip()
            if not content.startswith("{") and "{" in content:
                content = content[content.index("{"):content.rindex("}") + 1]
            data = json.loads(content)
            fallback.update({k: v for k, v in data.items() if v is not None})
            return fallback
        except requests.exceptions.Timeout:
            _ai_transient_fails[entry] = _ai_transient_fails.get(entry, 0) + 1
            print(f"[AI] {source}: {provider}/{model}: тайм-аут ({_ai_transient_fails[entry]}/2)")
            if _ai_transient_fails[entry] >= 2:
                _groq_models_unusable.add(entry)
            attempt += 1
            continue
        except Exception as e:
            print(f"[AI reformat failed] {source}: {e}")
            fallback["_ai_failed"] = True
            return fallback
    fallback["_ai_failed"] = True
    return fallback

def ai_preclassify(title: str, description: str, source: str):
    """Етап 1 двоетапної класифікації: дешевий виклик (≈700 токенів замість
    ≈4000) із коротким промптом і початком тексту. Повертає False, лише коли
    AI явно впевнений, що це НЕ оголошення; True — коли оголошення або сумнів;
    None — коли AI недоступний (тоді рішення приймає повний етап)."""
    if not _AI_CHAIN or _ai_quota_exhausted_this_run:
        return None
    res = reformat_post(f"{title}\n\n{(description or '')[:1200]}", source,
                        strict_fallback=True, system_prompt=AI_PRECLASS_PROMPT,
                        max_tokens=200)
    if res.get("_ai_failed") or "pass" not in res:
        return None
    return bool(res["pass"])


def _bullets(items) -> str:
    if not items:
        return ""
    # Прибираємо повтори (допис Kucku: «€800 stipend» + окремо «стипендія», «подорожі»…):
    # однослівний пункт без цифр відкидаємо, якщо його корінь уже є в іншому пункті
    # або це англомовне слово з уже наявного пункту; точні дублі — теж.
    out, seen = [], set()
    for it in items:
        key = re.sub(r"\s+", " ", str(it).strip().lower())
        if key and key not in seen:
            seen.add(key)
            out.append(str(it).strip())
    singles = [x for x in out if len(x.split()) == 1 and not re.search(r"\d", x)]
    others = [x for x in out if x not in singles]
    keep_singles = [x for x in singles
                    if not any(x.lower()[:5] in o.lower() for o in others)]
    # однослівні пункти, що лише повторюють сусідні однослівні, лишаємо тільки якщо вони є єдиними
    final = others + (keep_singles if not others else [])
    return "\n".join(f"• {it}" for it in (final or out))

def _dedupe_paragraphs(msg: str) -> str:
    """Запобіжник на випадок, якщо AI (чи саме джерело) продублювало
    текст кілька разів у різних полях (title/intro/notes тощо) — прибирає
    абзаци, які повністю чи майже повністю повторюють уже показаний текст,
    незалежно від того, наскільки добре модель виконала інструкцію."""
    seen_norm = []
    kept = []
    for para in msg.split("\n\n"):
        plain = re.sub(r"<[^>]+>", "", para)
        norm = re.sub(r"[^\w]+", "", plain.lower())
        if len(norm) < 20:
            kept.append(para)
            continue
        is_dup = False
        for s in seen_norm:
            shorter, longer = (norm, s) if len(norm) <= len(s) else (s, norm)
            if len(shorter) / len(longer) >= 0.6 and shorter in longer:
                is_dup = True
                break
        if not is_dup:
            seen_norm.append(norm)
            kept.append(para)
    return "\n\n".join(kept)

class _PreviewOpportunity:
    pass


class _RetryOpportunity:
    status_code = 503
    text = "retry: temporary processing failure"


class _SkippedDuplicate:
    """Легкий сурогат requests.Response для випадку, коли пост відсіявся
    на stage 2 (дублікат після AI-нормалізації). status_code=200 навмисно —
    виклики-джерела й далі роблять save_posted_link(link) і не намагаються
    обробити цей URL повторно на наступному прогоні cron."""
    status_code = 200
    text = "skipped: duplicate after AI normalization"


# ---------------------------------------------------------------------------
# ГРУБИЙ ФІЛЬТР ДО AI та ЗАПАСНИЙ ШАБЛОН БЕЗ AI
# ---------------------------------------------------------------------------
# Безкоштовна квота AI мала (≈20 викликів на добу), тому на нього не
# відправляємо те, що очевидно не є оголошенням: новини про переможців/
# призначення (Alerts) і матеріали без жодного "грантового" слова
# (шумні регіональні джерела).

_OPPORTUNITY_WORDS_RE = re.compile(
    r"грант|стипенд|конкурс|фінансуванн|підтримк|відбір|набір|нагород|премі|"
    r"заявк|дедлайн|реєстраці|стажуванн|резиденці|програм[аиуі]|можливост|"
    r"grant|fellowship|scholarship|stipend|bursary|funding|award|prize|"
    r"open call|call for|\bcall\b|apply|application|deadline|residency|"
    r"internship|competition|submission|"
    r"dofinansowan|stypendi|konkurs|nabór|nabor", re.IGNORECASE)

_NEWS_TITLE_RE = re.compile(
    r"\b(?:receives?|received|selected for|wins?|won|awarded to|named|appoints?|"
    r"appointed|celebrates?|winners? (?:announced|revealed)|announces? (?:the )?winners?|"
    r"top (?:5|five|10|ten)\b|raises? \$|interview|obituary|jubilee|honou?rs?|"
    r"become[s]? (?:a )?(?:fellow|member))\b|"
    r"\b(?:отриму(?:ють|є|вали|ли)|обрано|став|стала|відзначили|вручили|переможц[іяі] конкурсу)\b",
    re.IGNORECASE)


def looks_like_opportunity(title: str, description: str = "") -> bool:
    return bool(_OPPORTUNITY_WORDS_RE.search(f"{title} {description[:600]}"))


def looks_like_news_headline(title: str) -> bool:
    return bool(_NEWS_TITLE_RE.search(title))


def _clean_catalog_boilerplate(text: str) -> str:
    """GrantHub/GetGrant додає службовий рядок на кшталт «Додано до каталогу
    14 листопада 2026 Додано до каталогу з вивантаження GetGrant від 30
    жовтня, умови звірено на сторінці X Y Французький фонд…». Це не зміст
    гранту, а ще й містить дату публікації, яку раніше помилково брали за
    дедлайн."""
    text = re.sub(r"Додано до каталогу\s+\d{1,2}\s+[А-Яа-яІіЇїЄєҐґ]+\s+\d{4}\s*", "", text)
    text = re.sub(
        r"Додано до каталогу(?:\s+з вивантаження\s+\w+\s+від\s+\d{1,2}\s+[а-яіїєґ]+)?"
        r"(?:,?\s*умови звірено\s+на\s+(?:\S+\s+)*?)?(?=[А-ЯІЇЄҐ])", "", text)
    return text.strip()


def _template_ai_from_source(title: str, description: str, deadline_hint: str = ""):
    """Запасний розбір БЕЗ AI для джерел, де кожен запис — уже підтверджений
    грант українською мовою (GrantHub). З тексту виймаємо вступ, дедлайн,
    суму й тих, хто може подаватися, щоб пост мав ті ж секції, що й
    AI-пост. Повертає dict у форматі відповіді AI або None, коли даних
    замало (тоді запис лишається в черзі на наступний запуск)."""
    cyr = r"[А-Яа-яІіЇїЄєҐґ]"
    title = (title or "").strip()
    text = _clean_catalog_boilerplate(re.sub(r"\s+", " ", description or "").strip())
    if not re.search(cyr, title) or not re.search(cyr, text) or text == title:
        return None
    sentences = [x.strip() for x in re.split(r"(?<=[.!?])\s+", text) if x.strip()]
    if len(text) < 60 or not sentences:
        return None

    months = "|".join(UKRAINIAN_MONTHS)
    date_re = r"\d{1,2}\s+(?:" + months + r")\s+\d{4}"
    deadline = deadline_hint or ""
    if not deadline:
        m = (re.search(r"(?:до|по|не пізніше|дедлайн[:\s]*|подати заявку до)\s+(" + date_re + ")", text, re.IGNORECASE)
             or re.search(r"(" + date_re + ")", text, re.IGNORECASE))
        deadline = m.group(1) if m else ""

    money = re.compile(r"\d[\d\s]*(?:євро|доларів|грн|гривень|€|\$|USD|EUR)|[€$]\s?\d", re.IGNORECASE)
    who = re.compile(r"можуть|подава|право на участь|претендувати|відкрит[аіо] для", re.IGNORECASE)
    dl_sent = re.compile(r"^(?:Заявк\w+ (?:приймаються|приймають|можна подавати)|Дедлайн)", re.IGNORECASE)
    first, rest = sentences[0], sentences[1:]
    funding = [x for x in rest if money.search(x)][:2]
    audience = [x for x in rest if who.search(x) and x not in funding][:2]
    used = set(funding) | set(audience)
    leftovers = [x for x in rest if x not in used and not (deadline and dl_sent.match(x))]
    intro_sents = ([first] + leftovers)[:3]
    intro = " ".join(intro_sents)
    if len(intro) > 600:
        intro = intro[:600].rsplit(" ", 1)[0] + "…"
    if not funding and not audience and len(intro) < 60:
        return None
    return {"is_relevant": True, "title": title, "intro": intro,
            "funding": funding or None, "audience": audience or None,
            "deadline": deadline or None, "ukraine_eligible": True,
            "notes": "Умови участі та географію перевіряйте на сторінці конкурсу."}


class _SkippedIrrelevant:
    """Аналогічний сурогат для випадку, коли AI визначив, що це не
    оголошення гранту/конкурсу (наприклад, відео чи загальний пост
    каналу), а щось інше — не публікуємо, але лінк все одно позначаємо
    обробленим."""
    status_code = 200
    text = "skipped: not a grant/opportunity post"


# Обидва сурогати мають status_code=200, як і справжня відповідь Telegram —
# щоб відрізнити "реально надіслано" від "пропущено", перевіряємо тип,
# а не тільки status_code. Використовується лічильником ліміту публікацій.
_SKIP_SENTINELS = (_SkippedDuplicate, _SkippedIrrelevant)


# Явні маркери "тільки для однієї конкретної країни/регіонального блоку,
# що виключає Україну" — легка перевірка БЕЗ виклику AI, щоб економити
# денну квоту Gemini (безкоштовний рівень — 20 запитів/добу) на записах,
# де відмова майже гарантована. Найгірший сценарій — щось Україна-
# прийнятне помилково відсіється тут; прийнятний компроміс заради
# економії лічених запитів. НЕ вичерпний список — поповнюється за фактом.
COUNTRY_RESTRICTED_PATTERNS = [
    r"\bOIC member state",
    r"\bOrganisation of Islamic Cooperation\b",
    r"\bWB6\b",
    r"\bADB (borrowing )?member countr",
    r"\bASEAN member state",
    r"\bAfrican Union member state",
    r"\bSADC member state",
    r"\bCARICOM\b",
    r"\bcitizens? of [A-Z][a-zA-Z]+(?: [A-Z][a-zA-Z]+)? only\b",
    r"\bnationals? of [A-Z][a-zA-Z]+(?: [A-Z][a-zA-Z]+)? only\b",
    r"\bresidents? of [A-Z][a-zA-Z]+(?: [A-Z][a-zA-Z]+)? only\b",
    r"\bopen only to [A-Z][a-zA-Z]+ (nationals|citizens|residents)\b",
    r"\brestricted to [A-Z][a-zA-Z]+ (nationals|citizens|residents)\b",
]

# Країни/регіони/демонім-прикметники в ЗАГОЛОВКУ запису агрегатора
# (fundsforngos: "(Canada)", "(UK)", "... for Irish Producers", "in
# Tasmania"). fundsforngos чітко маркує країну програми в заголовку —
# це майже завжди "лише для резидентів цієї країни". Такі записи
# відсікаємо ще до завантаження сторінки й до AI. Україна, "Global",
# "International", "Worldwide" у заголовку — виняток (не відсікаємо).
_TITLE_COUNTRY_WORDS = (
    "U.S.", "ASEAN", "Tasmanian", "Whangārei", "Whangarei", "Auckland", "Wellington", "Germany", "German", "Emmy Noether", "Maori", "Māori", "Papua New Guinea", "Papua", "Guinea", "Fiji", "Samoa", "Tonga", "Vanuatu", "Solomon Islands", "Timor", "Laos", "Myanmar", "Mongolia", "Afghanistan", "Haiti", "Jamaica", "Caribbean", "Pacific Islands", "Canada", "Canadian", "Ontario", "Quebec", "British Columbia", "Alberta",
    "Australia", "Australian", "Tasmania", "Victoria", "New South Wales",
    "Queensland", "New Zealand", "UK", "United Kingdom", "England", "Scotland",
    "Wales", "Northern Ireland", "Ireland", "Irish", "Dublin", "Derbyshire",
    "Oxfordshire", "US", "USA", "United States", "American", "India", "Indian",
    "Nepal", "Pakistan", "Bangladesh", "Sri Lanka", "Philippines", "Indonesia",
    "Malaysia", "Thailand", "Vietnam", "Cambodia", "Japan", "Korea", "China",
    "Lebanon", "Iraq", "Iraqi", "Jordan", "Syria", "Yemen", "Egypt", "Libya",
    "Tunisia", "Morocco", "Algeria", "Nigeria", "Kenya", "Uganda", "Tanzania",
    "Malawi", "Zambia", "Zimbabwe", "Ghana", "Ethiopia", "Somalia", "Sudan",
    "South Africa", "Rwanda", "Mozambique", "Finland", "Finnish", "Sweden",
    "Norway", "Denmark", "Iceland", "Bulgaria", "Bulgarian", "Romania",
    "Hungary", "Czech", "Slovakia", "Serbia", "Croatia", "Greece", "Turkey",
    "Brazil", "Mexico", "Colombia", "Peru", "Argentina", "Chile",
)
_TITLE_COUNTRY_RE = re.compile(
    r"(?<![A-Za-z])(?:" + "|".join(re.escape(w) for w in _TITLE_COUNTRY_WORDS) + r")(?![A-Za-z])")
_TITLE_GLOBAL_RE = re.compile(r"Ukrain|Global|Worldwide", re.I)


_C = "(?<![A-Za-z])(?:" + "|".join(
    re.escape(w) for w in sorted(_TITLE_COUNTRY_WORDS, key=len, reverse=True)) + ")(?![A-Za-z])"
# Країна в заголовку означає обмеження лише коли стоїть у "обмежувальній"
# позиції: "(Australia)" в кінці, "... in Canada" в кінці, "for United
# Kingdom Students", "Scotland-Based", "Denmark's". Згадка країни чи міста
# проведення посеред заголовка ("Exhibition in Shanghai, China, December"
# або "(German for pressure)") — це НЕ обмеження для учасників: такий запис
# іде далі й оцінюється за змістом (ukraine_eligible від AI).
_TITLE_COUNTRY_POSITIONAL_RE = re.compile("|".join([
    r"\([^)]*" + _C + r"[^)]*\)\s*$",
    r"\b(?i:in|for|across|within|of)\s+(?i:the\s+)?" + _C + r"[.!?]?\s*$",
    r"\b(?i:for)\s+(?i:the\s+)?" + _C + r"\s+\w+",
    _C + r"(?i:[-\s]based)\b",
    _C + r"['’]s\b",
    r",\s*" + _C + r"(?:\s+https?://\S+)?(?:\s*(?:\.\.\.|…))?\s*$",
]))


def is_title_country_restricted(title: str) -> bool:
    if _TITLE_GLOBAL_RE.search(title):
        return False
    return bool(_TITLE_COUNTRY_POSITIONAL_RE.search(title.strip()))


def is_likely_country_restricted(text: str) -> bool:
    # Якщо Україна згадана в тексті — це не "лише для однієї країни, що
    # виключає Україну" ("citizens of Ukraine only" тощо): не відсікаємо,
    # рішення лишається за AI.
    if re.search(r"\bUkrain|Україн", text, re.IGNORECASE):
        return False
    return any(re.search(p, text, re.IGNORECASE) for p in COUNTRY_RESTRICTED_PATTERNS)


# Програми національних урядових відомств (MHRA/NICE, NIH, Grants.gov, ...) майже
# завжди обмежені своєю країною, навіть коли в тексті є «міжнародні організації».
_NATIONAL_GOV_HOST_RE = re.compile(
    r"(?:^|\.)(?:gov\.uk|nhs\.uk|gov\.au|gc\.ca|canada\.ca|gov\.ie|gov\.in|gov\.za|"
    r"grants\.gov|nih\.gov|nsf\.gov|ed\.gov|usda\.gov|hhs\.gov)$", re.IGNORECASE)


# Позиції/стипендії для дослідників при конкретному університеті, консорціумні
# програми та кадрові бази — не для ГО/митців/молоді (пости 4305–4310 та ін.).
_ACADEMIC_POSITION_RE = re.compile(
    r"research (grant|scholarship|fellowship|position)|bolsa de investiga|bolseiro|"
    r"дослідницьк\w+ стипенді|стипенді\w+ для магістрант|\bph\.?\s?d\b|\bdphil\b|doctoral|doctorate|post-?doc|research fellow|"
    r"докторант|аспірант|постдок|докторськ", re.IGNORECASE)
_CONSORTIUM_RE = re.compile(r"consorti|консорціум", re.IGNORECASE)
_TALENT_POOL_RE = re.compile(r"talent (platform|pool|network)|job board|кадровий резерв|вакансі", re.IGNORECASE)
_UNIVERSITY_HOST_RE = re.compile(r"(\.edu(\.[a-z]{2})?$|\.ac\.[a-z]{2}$|univers|(^|\.)uni-|\.uni[a-z]*\.)")


def is_academic_or_pool_item(title: str, description: str, link: str) -> str:
    """Повертає причину відсіву або "". Працює лише для шумних джерел і лише коли
    Україна в тексті не названа."""
    text = f"{title} {description}"
    if re.search(r"\bUkrain|Україн", text, re.IGNORECASE):
        return ""
    if _TALENT_POOL_RE.search(title):
        return "кадрова база/вакансії, не грант"
    _h0 = (urlparse(link).hostname or "").lower()
    _em = re.match(r"^([a-z0-9-]+)\.usembassy\.gov$", _h0)
    if _em and _em.group(1) != "ua":
        return "програма посольства США в іншій країні"
    if re.search(r"\b(master'?s?|bachelor'?s?|undergraduate|graduate)\s+(students?|scholarship|fellowship|programme|program)\b|"
                 r"\b(магістр\w*|бакалавр\w*)\b.{0,40}\b(стипенд|студент)", text, re.IGNORECASE):
        return "стипендія для студентів університету"
    if _ACADEMIC_POSITION_RE.search(f"{title} {description[:600]}"):
        return "позиція/стипендія для дослідників при університеті"
    host = (urlparse(link).hostname or "").lower()
    if re.search(r"fellowship", title, re.IGNORECASE) and not host.endswith(".ua") and _UNIVERSITY_HOST_RE.search(host):
        return "університетський fellowship"
    if _CONSORTIUM_RE.search(f"{title} {description[:1500]}"):
        return "лише для консорціумів"
    return ""


def is_national_gov_url(url: str) -> bool:
    try:
        return bool(_NATIONAL_GOV_HOST_RE.search(urlparse(url).netloc.lower().split(":")[0]))
    except Exception:
        return False


def _squeeze(s: str) -> str:
    return re.sub(r"[^\w]+", "", s.lower())


_CHANNEL_PROMO_RE = re.compile(
    r"(t\.me/|telegram|телеграм|на\s+(?:нашому\s+)?каналі|в\s+(?:нашому\s+)?каналі|"
    r"підписуйт|підписатис|підписатись|більше\s+(?:грантів|можливостей))",
    re.I)


def _strip_channel_promo(text):
    """Прибирає рядки/речення-рекламу ІНШИХ каналів, що AI переніс з
    оригінального TG-поста ("Більше можливостей — на Telegram-каналі
    «Грантові фішки»"). Для нашого каналу це чужа реклама, не зміст."""
    if not text or not isinstance(text, str):
        return text
    parts = re.split(r"(?<=[.!?»])\s+|\n+", text)
    kept = [x for x in parts if x.strip() and not _CHANNEL_PROMO_RE.search(x)]
    return "\n".join(kept).strip() if len(kept) != len([x for x in parts if x.strip()]) else text


_FILLER_RE = re.compile(
    r"^(знайти|ознайомитись|ознайомтесь|перейти|перейдіть|дивіться|зверніться)\b"
    r"|детальні умови|форм[аиу] подання|за посиланням|на офіційн\w+ (сайті|сторінці)"
    r"|надати документи, передбачені|джерело (містить|не містить)|у джерелі|текст джерела"
    r"|не мають достатньо даних|інші згадані програми|^(примітка|зверніть увагу)[^.]{0,30}джерел"
    r"|^(сума|дедлайн|умови)[^.]{0,40}(не вказан|не зазначен)",
    re.IGNORECASE)


def _is_filler_item(item: str) -> bool:
    """Службові фрази-відписки AI замість фактів («знайти детальні умови на
    сайті», «Сума не вказана») — вони нічого не додають і лише захаращують пост."""
    return bool(item) and bool(_FILLER_RE.search(item.strip()))


def _is_redundant_deadline_item(item: str, deadline: str) -> bool:
    """AI-інструкція прямо каже не повторювати дедлайн поза полем deadline,
    але модель (особливо Groq) це іноді ігнорує — кладе в
    application_requirements/notes пункт типу "Подати заявку до 1 вересня
    2026 12:00 CEST", що просто дублює вже показаний 📅 Дедлайн. Таке не
    ловить _dedupe_paragraphs (різні обгортки-заголовки навколо спільної
    дати не дають ≥60% збігу всього абзацу), тож перевіряємо прицільно:
    якщо сам рядок дедлайну (без пробілів/пунктуації) міститься всередині
    пункту — це майже напевно повторення, а не окрема вимога."""
    if not deadline:
        return False
    squeezed_deadline = _squeeze(deadline)
    return bool(squeezed_deadline) and squeezed_deadline in _squeeze(item)


def build_and_send(emoji: str, title: str, link: str, description: str,
                    source_label: str, posted_titles: set, posted_keywords: list,
                    posted_links: set, deadline_hint: str = "", strict_fallback: bool = False,
                    template_fallback: bool = False,
                    require_opportunity_words: bool = False,
                    form_url: str = None) -> requests.Response:
    """Єдина точка виходу: AI-розбір на секції → фільтр релевантності →
    stage-2 дедуп на нормалізованому заголовку → збірка HTML-повідомлення →
    надсилання. Довгі секції (notes, критерії, вимоги) відкидаються першими,
    якщо повідомлення не влазить у ліміт Telegram (4096 симв.).
    strict_fallback=True — для шумних джерел (Google Alerts): якщо AI
    впаде, пост НЕ публікується (замість публікації сирого тексту).

    posted_links перевіряється ТУТ, а не лише в кожного виклику окремо,
    бо на момент виклику `link` — це вже РЕЗОЛЬВЛЕНЕ першоджерело (після
    find_original_source_link у викликача), а не сира адреса з фіда.
    Різні агрегатори/канали часто цитують той самий грант з різними
    сирими URL, які лише ПІСЛЯ резолюції збігаються — рання перевірка
    на сирому лінку (в самому циклі джерела) цього не ловить, звідси й
    були повтори того самого гранту з кількох українських джерел."""
    link = clean_tracking_params(link)  # fbclid/utm_* не мають потрапляти в пост
    if link in posted_links:
        print(f"[{source_label}] Skipped (дубль після резолюції першоджерела): {title[:60]}")
        return _SkippedIrrelevant()

    if is_ai_chat_share_url(link):
        print(f"[{source_label}] Skipped (посилання на ШІ-чат, не на першоджерело): {title[:60]}")
        return _SkippedIrrelevant()

    if (strict_fallback and is_national_gov_url(link)
            and not re.search(r"\bUkrain|Україн", f"{title} {description}", re.IGNORECASE)):
        print(f"[{source_label}] Skipped (національне урядове відомство без згадки України): {title[:60]}")
        return _SkippedIrrelevant()

    if strict_fallback and "офіційна сторінка" not in source_label and not source_label.startswith("EU Funding"):
        _why = is_academic_or_pool_item(title, description, link)
        if _why:
            print(f"[{source_label}] Skipped ({_why}, Україна не названа): {title[:60]}")
            return _SkippedIrrelevant()

    if strict_fallback and not source_label.startswith("Google Alerts:") and is_likely_country_restricted(f"{title} {description}"):
        print(f"[{source_label}] Skipped (схоже, обмежено конкретною країною — без виклику AI): {title[:60]}")
        return _SkippedIrrelevant()

    if require_opportunity_words and not looks_like_opportunity(title, description):
        print(f"[{source_label}] Skipped (немає ознак гранту/конкурсу — без виклику AI): {title[:60]}")
        return _SkippedIrrelevant()

    _ua_announce = bool(re.search(r"[А-Яа-яІіЇїЄєҐґ]", title or "")
                        and re.search(r"грант|конкурс|програм|заявк|стипенд|прийом", title or "", re.IGNORECASE))
    if strict_fallback and not _ua_announce and ai_preclassify(title, description, source_label) is False:
        print(f"[{source_label}] Skipped (передфільтр AI: не оголошення): {title[:60]}")
        return _SkippedIrrelevant()

    ai = reformat_post(f"{title}\n\n{description}", source_label, strict_fallback=strict_fallback)

    if ai.get("_ai_failed") and template_fallback:
        template_ai = _template_ai_from_source(title, description, deadline_hint)
        if template_ai:
            print(f"[{source_label}] AI недоступний — публікую запасним шаблоном без AI: {title[:60]}")
            ai = template_ai
        else:
            print(f"[{source_label}] Повторити: AI недоступний, даних для шаблону замало — {title[:60]}")
            return _RetryOpportunity()

    if ai.get("_ai_failed") and strict_fallback:
        print(f"[{source_label}] Повторити: ШІ не відповів — {title[:60]}")
        return _RetryOpportunity()

    if not ai.get("is_relevant", True):
        reason = ("AI не відповів, ймовірно вичерпано денну квоту"
                  if ai.get("_ai_failed") else "не грант/захід за визначенням AI")
        print(f"[{source_label}] Skipped ({reason}): {title[:60]}")
        return _SkippedIrrelevant()

    if not ai.get("ukraine_eligible", True):
        print(f"[{source_label}] Skipped (не для України): {title[:60]}")
        return _SkippedIrrelevant()

    final_title = ai.get("title") or title
    if (source_label.startswith("Google Alerts:") and ai.get("source_is_news")
            and not ai.get("extra_links")):
        # Новинна стаття без жодного посилання на офіційну сторінку — за
        # вимогою каналу єдиним джерелом має бути першоджерело, а не ЗМІ.
        print(f"[{source_label}] Skipped (джерело — новинна стаття без офіційного посилання): {final_title[:60]}")
        return _SkippedIrrelevant()
    if source_label.startswith("Google Alerts:") and looks_like_article_url(link):
        # Допис 4048 (fadmagazine.com) і 4050 (austinchronicle.com/columns/…): першоджерелом
        # стала стаття/колонка медіа — детермінована перевірка на додачу до source_is_news.
        print(f"[{source_label}] Skipped (посилання — стаття/колонка медіа, не оголошення): {final_title[:60]}")
        return _SkippedIrrelevant()
    if source_label.startswith("Google Alerts:"):
        duplicate_url = alert_archive_duplicate(link, final_title)
        if duplicate_url:
            print(f"[{source_label}] Дубль в архіві: {duplicate_url}")
            return _SkippedDuplicate()
    deadline = ai.get("deadline") or deadline_hint

    _lh = (urlparse(link).hostname or "").lower()
    if (_lh.endswith("controller.bot") or "/media/files/" in link) and not ai.get("extra_links"):
        print(f"[{source_label}] Skipped (посилання-джерело — файл Telegram-бота, не офіційна сторінка): {final_title[:60]}")
        return _SkippedIrrelevant()

    # AI інколи вигадує «Україна належить до ЄС» (допис 4397): прибираємо таке
    # твердження, а якщо після цього зв'язку з Україною немає — не публікуємо.
    if not source_label.startswith("EU Funding"):
        _digest_title = re.search(
            r"^\W*(\d+|два|три|чотири|п.ять|шість|сім|вісім|дев.ять|десять)\s+(міжнародн\w+\s+)?(фонд|гранти|грантов|програм|конкурс|можливост)|"
            r"\b(збірка|перелік|добірка|підбірка|дайджест|топ-?\d+)\b|та\s+інші\s+(можливост|гранти|програми)", final_title, re.IGNORECASE)
        _paren_named = [f for f in (ai.get("funding") or []) if re.search(r"\([A-Z][^)]{3,}\)", f)]
        _named3 = [f for f in (ai.get("funding") or [])
                   if re.search(r"\d", f) and re.search(r"\b(Fund|Grants?|Programme|Program|Foundation)\b|Фонд|Програм", f)]
        # Порожній допис (4727 «Збірка грантів…»): жодної суми, аудиторії чи умов — нічого опублікувати
        _content = [ai.get("funding"), ai.get("audience"), ai.get("eligible_categories"),
                    ai.get("key_conditions"), ai.get("supported")]
        if not any(_content):
            print(f"[{source_label}] Skipped (порожній допис: немає фінансування/аудиторії/умов): {final_title[:60]}")
            return _SkippedIrrelevant()
        if not deadline and not (ai.get("audience") or ai.get("key_conditions") or ai.get("eligible_categories")):
            print(f"[{source_label}] Skipped (розмитий допис: немає дедлайну, аудиторії й умов): {final_title[:60]}")
            return _SkippedIrrelevant()
        if _digest_title or len(_named3) >= 3 or len(_paren_named) >= 4:
            print(f"[{source_label}] Skipped (дайджест/добірка кількох фондів, не одне оголошення): {final_title[:60]}")
            return _SkippedIrrelevant()
    _rawc = f"{title} {description} {final_title} " + " ".join(ai.get("funding") or [])
    if (re.search(r"\b(руфі\w*|рупі\w*|найр\w*|rufiyaa|MVR|INR|PKR|NGN|KES|BDT|LKR|NPR|GHS|UGX|taka|naira)\b", _rawc, re.IGNORECASE)
            and not re.search(r"\bUkrain|Україн", _rawc, re.IGNORECASE)):
        print(f"[{source_label}] Skipped (місцева валюта іншої країни, Україна не названа): {final_title[:60]}")
        return _SkippedIrrelevant()
    _ur = ai.get("ukraine_relevance") or ""
    if _ur and re.search(r"(до\s+яко\w+\s+належить\s+Україна|Україна\s+(є\s+)?(член|належить)|"
                         r"Україн\w*\s+як\s+(асоційован|член))", _ur, re.IGNORECASE):
        print(f"[{source_label}] Прибрано вигадане твердження про Україну/ЄС: {_ur[:80]}")
        ai["ukraine_relevance"] = None
    if strict_fallback and not source_label.startswith("EU Funding"):
        _raw = f"{title} {description} {final_title} {ai.get('intro') or ''}"
        _ua_in_text = bool(re.search(r"\bUkrain|Україн", _raw, re.IGNORECASE))
        _geo = (ai.get("geography") or "").lower()
        _global = bool(re.search(r"весь світ|world|global|міжнародн|будь-як", _geo))
        if not _ua_in_text and not _global and not ai.get("ukraine_relevance"):
            print(f"[{source_label}] Skipped (географія без України і не глобальна): {final_title[:60]}")
            return _SkippedIrrelevant()
        if not _ua_in_text:
            # Україну не названо в першоджерелі: академічні/консорціумні/кадрові
            # позиції відсікаємо вже по тексту після AI (SCAR INSTANT, допис 4411).
            _blob = " ".join([final_title, ai.get("intro") or ""]
                             + list(ai.get("audience") or []) + list(ai.get("eligible_categories") or [])
                             + list(ai.get("key_conditions") or []))
            _why = is_academic_or_pool_item(final_title, _blob, link)
            if not _why and not deadline:
                _why = "без дедлайну і без згадки України"
            if _why:
                print(f"[{source_label}] Skipped (після AI: {_why}, Україна не названа): {final_title[:60]}")
                return _SkippedIrrelevant()

    # Запобіжник для шумних джерел (strict_fallback=True: Google Alerts,
    # AI-пошук) НА ВИПАДОК, якщо AI (Groq не завжди ідеально дотримується
    # інструкцій промпта) все одно позначив is_relevant=true для звичайної
    # новинної замітки "уряд/установа запустили програму" без жодних
    # даних для реальної подачі заявки (приклад: новина про грант штату
    # Одіша в Індії — ні дедлайну, ні суми, ні форми подачі, лише загальний
    # опис). Якщо немає ОДНОЧАСНО дедлайну, суми фінансування і додаткових
    # посилань (форма/деталі) — найімовірніше, це не оголошення прийому
    # заявок, а журналістське висвітлення. Не застосовуємо до довірених
    # 9 прямих джерел (strict_fallback=False) — там і так кожен запис уже
    # підтверджений грант із довіреного сайту.
    if strict_fallback and not deadline and not ai.get("funding") and not ai.get("extra_links"):
        print(f"[{source_label}] Skipped (новинна замітка без дедлайну/суми/форми подачі, а не оголошення гранту): {final_title[:60]}")
        return _SkippedIrrelevant()

    # Без реальної підтримки і без згадки України — це не грант для нашого каналу
    # (Warwick CIM Fellowship: лише «доступ до експертизи»; «On Being Human»: фінансування
    # «Не зазначено»). EU-портал, офіційні сторінки та тексти з Україною не зачіпаємо.
    if strict_fallback and not source_label.startswith("EU Funding") and "офіційна сторінка" not in source_label:
        _raw2 = f"{title} {description[:3000]} {final_title} {ai.get('intro') or ''}"
        if not re.search(r"\bUkrain|Україн", _raw2, re.IGNORECASE):
            # Програми для інших регіонів (допис 4547: ADA — Вірменія, Ефіопія, Уганда, Африка
            # на південь від Сахари; AI вигадав «можуть подати українські НГО»).
            _other = re.search(r"sub[-\u2010\u2011]?saharan|суб[-\u2010\u2011]?са[хґ]|\bAfrica\b|Афри[кц]|Latin America|Латинськ\w+ Америк|"
                               r"\bCaribbean|Карибськ|Pacific Island|Тихоокеанськ|South(ern)? Asia|Південн\w+ Азі|"
                               r"Middle East|Близьк\w+ Схід|Sahel|Сахел", _raw2, re.IGNORECASE)
            _wide = re.search(r"\bEurope|Європ|Eastern|Східн|worldwide|\bglobal(ly)?\b|всі країни|усі країни|"
                              r"any country|будь-як\w+ країн", _raw2, re.IGNORECASE)
            if _other and not _wide:
                print(f"[{source_label}] Skipped (програма для іншого регіону — {_other.group(0)}, Україна не названа): {final_title[:60]}")
                return _SkippedIrrelevant()
            # Добірка кількох різних програм/фондів в одному дописі (допис 4540: CIVICUS +
            # Front Line Defenders + Urgent Action Fund зі сторінки мережі) — не оголошення.
            _named = [f for f in (ai.get("funding") or [])
                      if re.search(r"\d", f) and re.search(r"\b(Fund|Grants?|Programme|Program|Foundation)\b|Фонд|Програм", f)]
            if len(_named) >= 2:
                print(f"[{source_label}] Skipped (добірка кількох програм, а не одне оголошення): {final_title[:60]}")
                return _SkippedIrrelevant()
            _fund = " ".join((ai.get("funding") or []) + (ai.get("supported") or []))
            if not re.search(r"\d|€|\$|£|грн|стипенд|грант|премі|нагород|оплат|покрит|компенсац|проживан|квитк|гонорар|"
                             r"stipend|prize|award|honorari|scholarship|funded", _fund, re.IGNORECASE):
                print(f"[{source_label}] Skipped (немає реальної підтримки/суми, Україна не названа): {final_title[:60]}")
                return _SkippedIrrelevant()

    # Перевірка на прострочений дедлайн раніше стояла лише в 5 окремих
    # джерелах (ISAR/МФВ/УКФ/ВФ/УМФ), і там звіряла regex-дедлайн зі
    # сторінки ДО AI. Дедлайн, який повертає сам AI (ai.get("deadline")),
    # і TG-канали взагалі не перевірялись — звідси пропуск явно
    # застарілого гранту (наприклад "1 вересня 2020", коли зараз 2026).
    # Перевіряємо тут, централізовано, для ВСІХ джерел одразу.
    if deadline and is_deadline_passed(deadline):
        print(f"[{source_label}] Skipped (дедлайн уже минув): {final_title[:60]} — {deadline}")
        return _SkippedIrrelevant()

    ai_emoji = ai.get("emoji")
    final_emoji = ai_emoji if ai_emoji and len(ai_emoji) <= 4 else emoji

    # Stage 2: дедуп на AI-нормалізованому заголовку — спільний пул для
    # всіх джерел, ловить той самий грант із різних сайтів/каналів,
    # навіть якщо їхні сирі заголовки сформульовані по-різному.
    if is_title_duplicate(final_title, posted_titles) or is_semantic_duplicate(final_title, posted_keywords, deadline=deadline):
        print(f"[{source_label}] Skipped (дубль після AI-нормалізації): {final_title[:60]}")
        return _SkippedDuplicate()

    header = f"{final_emoji} <b>{final_title}</b>"

    meta = []
    if deadline:
        meta.append(f"📅 <b>Дедлайн:</b> {deadline}")
    if ai.get("geography"):
        meta.append(f"🌍 <b>Географія:</b> {ai['geography']}")
    meta_text = "\n".join(meta) if meta else None

    # (пріоритет, текст секції) — пріоритет 1 = найважливіше, викидається останнім
    sections = []
    ai["intro"] = _strip_channel_promo(ai.get("intro"))
    ai["notes"] = _strip_channel_promo(ai.get("notes"))
    # Вільний текст без жодної кириличної літери — AI не переклав (і
    # промпт-правило не спрацювало). Краще без такої примітки, ніж з
    # англійським абзацом посеред українського поста.
    for _k in ("intro", "notes"):
        _v = ai.get(_k)
        if isinstance(_v, str) and len(_v) >= 40 and not re.search(r"[А-Яа-яІіЇїЄєҐґ]", _v):
            ai[_k] = None
    if ai.get("intro"):
        sections.append((1, ai["intro"]))
    if meta_text:
        sections.append((1, meta_text))
    if ai.get("funding"):
        sections.append((2, "💰 <b>Фінансування:</b>\n" + _bullets(ai["funding"])))
    if ai.get("application_fee"):
        sections.append((2, f"💵 <b>Вступний внесок:</b> {ai['application_fee']}"))
    if ai.get("audience"):
        block = "👥 <b>Хто може податися:</b>\n" + _bullets(ai["audience"])
        if ai.get("audience_excluded"):
            block += f"\n🚫 Не підходять: {ai['audience_excluded']}"
        sections.append((2, block))
    if ai.get("ukraine_relevance"):
        sections.append((2, f"🇺🇦 {ai['ukraine_relevance']}"))
    if ai.get("eligible_categories"):
        sections.append((3, "🎨 <b>Допустимі напрями:</b>\n" + _bullets(ai["eligible_categories"])))
    if ai.get("supported"):
        sections.append((3, "💡 <b>Що підтримується:</b>\n" + _bullets(ai["supported"])))
    if ai.get("decision_date"):
        sections.append((3, f"📆 <b>Рішення про фінансування:</b> {ai['decision_date']}"))
    if ai.get("duration"):
        sections.append((3, f"⏳ <b>Тривалість:</b> {ai['duration']}"))
    if ai.get("evaluation_criteria"):
        sections.append((4, "🔬 <b>Оцінюватимуть:</b>\n" + _bullets(ai["evaluation_criteria"])))
    requirements = [r for r in (ai.get("application_requirements") or [])
                     if not _is_redundant_deadline_item(r, deadline) and not _is_filler_item(r)]
    if requirements:
        sections.append((4, "📝 <b>У заявці потрібно надати:</b>\n" + _bullets(requirements)))
    notes = ai.get("notes")
    if notes and not _is_redundant_deadline_item(notes, deadline) and not _is_filler_item(notes):
        sections.append((5, notes))

    total_content_len = sum(len(text) for _, text in sections)
    # Дедлайн/географія — метадані, не ЗМІСТ. Пост типу "Дедлайн: 17
    # липня" без жодного реального опису (intro/funding/audience тощо)
    # проходив повз перевірку нижче, якщо сам рядок дедлайну випадково
    # набирав ≥60 символів — хоча по суті це той самий "порожній
    # контент", що й зовсім без секцій. Рахуємо змістовність ОКРЕМО від
    # meta, щоб meta-блок сам по собі не міг "витягнути" порожній пост.
    substantive_len = sum(len(text) for _, text in sections if text != meta_text)
    if not sections or total_content_len < 60 or substantive_len < 40:
        # Жодної секції (чи сукупно менше 60 символів, чи лишилась лише
        # мета-інформація без реального змісту) — ні intro (навіть
        # fallback на сирий текст порожній чи символічний), ні жодного
        # іншого поля. Найімовірніша причина: сайт-джерело віддає майже
        # порожній HTML без виконання JavaScript (сучасні сайти на React/
        # Webflow тощо) чи дату показує окремим віджетом-іконкою, а не
        # текстом — скрапер фізично не побачив реального тексту сторінки.
        # Публікація голого заголовка з посиланням без жодного змісту
        # гірша за пропуск, АЛЕ там може бути щось цінне (як і з
        # нерозпізнаними Instagram/Facebook постами) — тож не викидаємо
        # мовчки, а збираємо для email-дайджесту наприкінці прогону.
        global _empty_content_items
        _empty_content_items.append((title, link))
        print(f"[{source_label}] Skipped (порожній контент, надіслано на email): {title[:60]}")
        return _RetryOpportunity() if source_label.startswith("Google Alerts:") else _SkippedIrrelevant()

    main_link_label = ai.get("source_link_label") or source_label
    if main_link_label.startswith("Google Alerts:"):
        # Службова мітка черги («Google Alerts: домен») — читачу цікавий лише домен.
        main_link_label = main_link_label.split(":", 1)[1].strip() + " — джерело"
    if urlparse(link).netloc.lower() == "t.me":
        # Основне посилання — пост каналу: підпис від ШІ («Форма подачі заявки»,
        # «Реєстрація…») тут був би хибним (пости 4103/4104).
        main_link_label = source_label
    main_url, main_link_label, extra_links = prefer_official_main(
        link, main_link_label, ai.get("extra_links"), final_title)
    # Підсумковий захист: агрегатор не може бути основним посиланням допису
    # (допис 4604: granthub.org.ua/en/grants/… під підписом «на сайті фонду»).
    _mh = (urlparse(main_url).hostname or "").lower()
    if urlparse(main_url).netloc.lower() != "t.me" and any(d in _mh for d in KNOWN_AGGREGATOR_DOMAINS):
        print(f"[{source_label}] Skipped (основне посилання — агрегатор {_mh}): {final_title[:60]}")
        return _SkippedIrrelevant()
    # Адресу в href екрануємо й кодуємо: інакше Telegram мовчки губить посилання
    # (допис 4582 VALLEYS вийшов без лінка).
    main_url = html.escape(requests.utils.requote_uri(main_url), quote=True)
    links_block = f"🔗 <a href=\"{main_url}\">{main_link_label}</a>"
    if form_url and form_url != main_url:
        # Форма заявки — не першоджерело, але для курсів/програм це єдина дія для
        # читача: лишаємо її другим рядком з чесним підписом.
        links_block += f"\n📝 <a href=\"{form_url}\">Форма реєстрації / подачі заявки</a>"
    for l in extra_links:
        url, label = l.get("url"), l.get("label")
        if url and label:
            links_block += f"\n🔗 <a href=\"{html.escape(requests.utils.requote_uri(url), quote=True)}\">{label}</a>"

    body_for_hashtags = " ".join(
        [ai.get("intro") or "", ai.get("ukraine_relevance") or ""]
        + (ai.get("funding") or []) + (ai.get("supported") or [])
    )
    hashtags = generate_hashtags(final_title, body_for_hashtags)
    if "#Україна" not in hashtags and "#україна" not in hashtags.lower():
        hashtags = (hashtags + " #Україна").strip()

    # Конкретні AI-хештеги — окремий шар ПОВЕРХ системи фільтрів каналу
    # (яка лишається незмінною, бо задокументована для підписників у
    # закріпленому пості). Санітизуємо: лише буквено-цифрові символи,
    # без пробілів, не дублюємо вже наявні широкі категорії/#Україна,
    # максимум 5 штук про запас (AI просили 2-5, але подвір'я не зайве).
    existing_lower = hashtags.lower()
    extra_tags = []
    for raw in (ai.get("extra_hashtags") or [])[:5]:
        clean = re.sub(r"[^\w]", "", str(raw), flags=re.UNICODE)
        if clean and f"#{clean.lower()}" not in existing_lower:
            extra_tags.append(f"#{clean}")
    if extra_tags:
        hashtags = (hashtags + " " + " ".join(extra_tags)).strip()

    reserved = len(header) + len(links_block) + (len(hashtags) + 4 if hashtags else 0) + 20
    budget = 4000 - reserved  # запас нижче ліміту Telegram у 4096

    kept, used = [], 0
    for _, text in sorted(sections, key=lambda s: s[0]):
        if used + len(text) + 2 <= budget:
            kept.append(text)
            used += len(text) + 2

    if source_label.startswith("Google Alerts:"):
        header = f"{final_emoji} <b>{final_title.upper()}</b>"
        deadline_text = deadline or "Не зазначено"
        if ai.get("decision_date"):
            deadline_text += f"\nРезультати відбору: {ai['decision_date']}"
        funding_text = _bullets((ai.get("funding") or []) + (ai.get("supported") or [])) or "Не зазначено"
        if ai.get("application_fee"):
            funding_text += f"\n\n⚠️ Внесок за подачу заявки: {ai['application_fee']}"
        audience_text = _bullets(ai.get("audience") or []) or "Див. офіційні умови"
        if ai.get("audience_excluded"):
            audience_text += f"\n🚫 Не підходять: {ai['audience_excluded']}"
        directions = ai.get("priorities") or ai.get("eligible_categories") or []
        # (пріоритет, текст): що більше число — то раніше секція відкидається,
        # якщо допис не вміщається в ліміт Telegram.
        blocks = []
        if ai.get("intro"):
            blocks.append((0, ai["intro"]))
        blocks += [
            (0, "📅 <b>ДЕДЛАЙН</b>\n" + deadline_text),
            (0, "🌍 <b>ГЕОГРАФІЯ</b>\n" + (ai.get("geography") or "Не зазначено")),
            (1, "💰 <b>ФІНАНСУВАННЯ / ПІДТРИМКА</b>\n" + funding_text),
        ]
        if directions:
            blocks.append((3, "🎯 <b>ПРІОРИТЕТНІ НАПРЯМИ</b>\n" + _bullets(directions)))
        blocks.append((1, "👥 <b>ХТО МОЖЕ ПОДАВАТИСЯ</b>\n" + audience_text))
        if ai.get("key_conditions"):
            blocks.append((3, "📌 <b>ОСНОВНІ УМОВИ</b>\n" + _bullets(ai["key_conditions"])))
        blocks.append((2, "📝 <b>ЯК ПОДАТИ ЗАЯВКУ</b>\n" + (
            _bullets(requirements) or "Див. офіційні умови за посиланням")))
        if ai.get("ukraine_relevance"):
            blocks.append((1, "🇺🇦 <b>МОЖЛИВОСТІ ДЛЯ УКРАЇНИ</b>\n" + ai["ukraine_relevance"]))
        links_block = "🔗 <b>ОФІЦІЙНІ УМОВИ ТА ПОДАННЯ ЗАЯВКИ</b>\n" + links_block
        contact = re.sub(r"[<>]", "", str(ai.get("contact") or "")).strip()
        contact = re.sub(r"\[email[\s\u00a0]*protected\]\s*[,;]?\s*", "", contact).strip(" ,;")
        # Контакт — лише з домену самого оголошення (допис 4540: info@dignitylgbti.org
        # зі сторінки мережі-посередника, не організатора фонду).
        _cm = re.search(r"[\w.+-]+@([\w.-]+\.\w+)", contact)
        if _cm:
            _reg = lambda h: ".".join((h or "").lower().replace("www.", "").split(".")[-2:])
            _lnk = re.search(r'href="([^"]+)"', links_block)
            _lhost = urlparse(_lnk.group(1)).hostname if _lnk else (urlparse(link).hostname or "")
            if _reg(_cm.group(1)) != _reg(_lhost) and _reg(_cm.group(1)) != _reg(urlparse(link).hostname):
                print(f"[{source_label}] Контакт з чужого домену прибрано: {contact[:60]}")
                contact = ""
        if contact:
            links_block += f"\n📧 <b>Контакт організатора:</b> {contact}"

        def _total():
            return (len(header) + len(links_block) + len(hashtags)
                    + sum(len(t) for _, t in blocks) + 2 * (len(blocks) + 2) + 4)
        while _total() > 4000:
            droppable = [i for i, (pr, _) in enumerate(blocks) if pr >= 2]
            if not droppable:
                break
            worst = max(blocks[i][0] for i in droppable)
            blocks.pop(max(i for i in droppable if blocks[i][0] == worst))
        if _total() > 4000:
            blocks = [(pr, t if len(t) <= 450 else t[:447] + "…") for pr, t in blocks]
        if _total() > 4000:
            return _RetryOpportunity()
        kept = [t for _, t in blocks]

    parts = [header] + kept + [links_block]
    if hashtags:
        parts.append(hashtags)
    msg = _dedupe_paragraphs("\n\n".join(parts))

    # Пряме посилання на файл (PDF/DOC/DOCX тощо) замість вебсторінки —
    # Telegram рендерить це як файлову картку "назва.pdf, 72.7 KB", яка
    # виглядає геть інакше за звичне прев'ю сторінки і виламується з
    # усталеного вигляду каналу. Вимикаємо прев'ю саме для таких постів.
    is_file_link = link.split("?")[0].lower().endswith(
        (".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx"))

    if ALERT_DRY_RUN:
        print(f"[Google Alerts] Готовий допис, {len(msg)} символів HTML: {link}")
        return _PreviewOpportunity()

    resp = send_telegram_message(msg, disable_preview=is_file_link)
    print(resp.text)
    if resp.status_code == 200:
        save_title_hash(final_title, posted_titles, posted_keywords, deadline)
    return resp


# ---------------------------------------------------------------------------
# УТИЛІТИ
# ---------------------------------------------------------------------------

def collect_paragraphs(container, min_len: int = 80, exclude: list = None,
                        cap: int = 3000) -> str:
    """Збирає текст УСІХ <p> контейнера (а не лише першого), щоб AI бачив
    повний опис гранту (умови, аудиторію, критерії), а не один абзац."""
    exclude = exclude or []
    chunks, total = [], 0
    for p in container.find_all("p"):
        t = p.get_text(" ", strip=True)
        if len(t) < min_len or any(ex in t.lower() for ex in exclude):
            continue
        chunks.append(t)
        total += len(t)
        if total >= cap:
            break
    return " ".join(chunks)[:cap]


def _fetch_via_reader(url: str, timeout: int = 25):
    """Фолбек через r.jina.ai (проксі-рідер), коли пряме завантаження
    стабільно відбивається антибот-захистом — так стало з
    www2.fundsforngos.org: не поодинокий збій, а систематичний 403 на
    КОЖНУ сторінку (у прогоні 7.10 — усі 14 з 14). Без цього фолбека
    find_original_source_link() взагалі не мала на чому шукати
    першоджерело, і запис ішов одразу в "не знайдено" замість
    нормальної спроби його розв'язати (сценарій 1/2 з логіки
    обробки алертсів — зайти на сторінку можливості й знайти, куди
    вона веде далі).

    r.jina.ai сам ходить на сторінку зі свого боку (інший IP, інший
    User-Agent) і повертає чистий текст/markdown із посиланнями у
    форматі [текст](url). Із цього тексту відтворюємо мінімальний HTML
    (справжні <a href> та <p>-абзаци), щоб ті самі
    find_original_source_link()/collect_paragraphs(), що працюють зі
    звичайною сторінкою, спрацювали й тут без змін."""
    try:
        resp = requests.get(
            f"https://r.jina.ai/{url}",
            headers={"User-Agent": "Mozilla/5.0", "X-With-Links-Summary": "true"},
            timeout=timeout,
        )
        if resp.status_code != 200 or not resp.text:
            return None
        text = resp.text
        # r.jina.ai, коли сам не зміг дістати цільову сторінку (403
        # тощо), все одно повертає 200 із текстом-попередженням ("Warning:
        # Target URL returned error 403"). Це НЕ вміст сторінки — інакше
        # fetch_html повернув би "порожню" сторінку без жодних посилань
        # як успішне відновлення, а запасний пошук (наприклад, у RSS)
        # навіть не запускався б.
        head = text[:800]
        if "Target URL returned error" in head or "Warning:" in head[:200] or len(text.strip()) < 200:
            return None
        link_pattern = re.compile(r"\[([^\]]+)\]\((https?://[^\s)]+)\)")
        anchors_html = "".join(
            f'<a href="{m.group(2)}">{m.group(1)}</a>\n' for m in link_pattern.finditer(text)
        )
        clean_text = link_pattern.sub(r"\1", text)
        paragraphs_html = "".join(
            f"<p>{p.strip()}</p>\n" for p in clean_text.split("\n") if len(p.strip()) > 40
        )
        pseudo_html = (f'<html><body><div class="entry-content">'
                        f"{anchors_html}{paragraphs_html}</div></body></html>")
        return BeautifulSoup(pseudo_html, "html.parser")
    except Exception:
        return None


# Пам'ять про недоступні хости в межах одного прогону. Хост, що двічі
# поспіль не віддав сторінку навіть через r.jina.ai, більше не
# завантажується (раніше кожна така сторінка забирала до 4 хвилин на
# таймаути й повтори). Хост, що двічі відбив прямий запит, наступного разу
# йде одразу через r.jina.ai, минаючи таймаути.
_fetch_total_failures = {}
_fetch_direct_failures = {}


def _decode_cf_emails(soup):
    """Cloudflare підміняє email на «[email protected]» + data-cfemail (допис 4652 вийшов з
    літеральним «[email protected]» у контактах). Розкодовуємо назад."""
    try:
        for tag in soup.select("[data-cfemail]"):
            enc = tag.get("data-cfemail") or ""
            key = int(enc[:2], 16)
            mail = "".join(chr(int(enc[i:i + 2], 16) ^ key) for i in range(2, len(enc), 2))
            tag.replace_with(mail)
        for a in soup.select('a[href^="/cdn-cgi/l/email-protection"]'):
            a.replace_with("")
    except Exception:
        pass
    return soup


def fetch_html(url: str, timeout: int = 60, retries: int = 2):
    import warnings
    try:
        from bs4 import XMLParsedAsHTMLWarning
        warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)
    except ImportError:
        pass
    host = urlparse(url).netloc.lower()
    if _fetch_total_failures.get(host, 0) >= 2:
        return None
    if _fetch_direct_failures.get(host, 0) >= 2:
        reader_soup = _fetch_via_reader(url)
        if reader_soup:
            return reader_soup
        _fetch_total_failures[host] = _fetch_total_failures.get(host, 0) + 1
        if _fetch_total_failures[host] == 2:
            print(f"[fetch_html] {host}: сторінки не віддаються — решту запитів до цього хоста в прогоні пропускаю")
        return None
    for attempt in range(retries):
        try:
            resp = requests.get(url, timeout=timeout, headers={
                "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                               "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"),
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9,uk;q=0.8",
            })
            resp.raise_for_status()
            return _decode_cf_emails(BeautifulSoup(resp.text, "html.parser"))
        except Exception as e:
            if attempt < retries - 1:
                print(f"[fetch_html] Retry {attempt+1} for {url}: {e}")
                time.sleep(5)
            else:
                print(f"[fetch_html] ERROR {url}: {e}")
                _fetch_direct_failures[host] = _fetch_direct_failures.get(host, 0) + 1
                reader_soup = _fetch_via_reader(url)
                if reader_soup:
                    print(f"[fetch_html] Відновлено через r.jina.ai: {url}")
                    return reader_soup
                _fetch_total_failures[host] = _fetch_total_failures.get(host, 0) + 1
                return None


DEADLINE_PATTERNS = [
    r"[Дд]едлайн[а-яіїєʼ'\s:]*[:\s]+([^.\n]{3,80})",
    r"[Кк]інцевий термін[а-яіїєʼ'\s]*[:\s]+([^.\n]{3,80})",
    r"[Тт]ермін подачі[а-яіїєʼ'\s]*[:\s]+([^.\n]{3,80})",
    r"[Тт]ермін подання[а-яіїєʼ'\s]*[:\s]+([^.\n]{3,80})",
]

UKRAINIAN_MONTHS = {
    "січня": 1, "лютого": 2, "березня": 3, "квітня": 4,
    "травня": 5, "червня": 6, "липня": 7, "серпня": 8,
    "вересня": 9, "жовтня": 10, "листопада": 11, "грудня": 12,
    "січень": 1, "лютий": 2, "березень": 3, "квітень": 4,
    "травень": 5, "червень": 6, "липень": 7, "серпень": 8,
    "вересень": 9, "жовтень": 10, "листопад": 11, "грудень": 12,
}


def extract_deadline(text: str) -> str:
    for pattern in DEADLINE_PATTERNS:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            captured = match.group(1).strip().rstrip(".,;")
            # Деякі сторінки (напр. ІСАР Єднання) рендерять дату не в
            # тексті поруч зі словом "Дедлайн", а окремим віджетом-
            # іконкою (календар + число) — у текстовому потоці після
            # слова "Дедлайн" тоді лишається лише підпис типу "заявок",
            # без жодної цифри. Публікувати таке як дедлайн — відверто
            # зіпсований результат (бачили на прикладі "Дедлайн: заявок").
            # Справжня дата завжди містить хоча б одну цифру — без неї
            # відкидаємо захоплений текст і йдемо до наступного патерну.
            if re.search(r"\d", captured):
                return captured
    return ""


def is_deadline_passed(deadline_str: str) -> bool:
    from datetime import date
    today = date.today()
    text = deadline_str.strip().lower()
    match = re.search(
        r"(\d{1,2})\s+(" + "|".join(UKRAINIAN_MONTHS.keys()) + r")\s+(\d{4})", text)
    if match:
        try:
            return date(int(match.group(3)),
                        UKRAINIAN_MONTHS[match.group(2)],
                        int(match.group(1))) < today
        except ValueError:
            pass
    match = re.search(r"(\d{1,2})[./\-](\d{1,2})[./\-](\d{4})", text)
    if match:
        try:
            return date(int(match.group(3)),
                        int(match.group(2)),
                        int(match.group(1))) < today
        except ValueError:
            pass
    match = re.search(r"(\d{4})-(\d{2})-(\d{2})", text)
    if match:
        try:
            return date(int(match.group(1)),
                        int(match.group(2)),
                        int(match.group(3))) < today
        except ValueError:
            pass
    return False


def clean_html_description(raw_html: str) -> str:
    soup = BeautifulSoup(raw_html, "html.parser")
    text = soup.get_text(" ", strip=True)
    return re.sub(r"\s+", " ", text).strip()


DIGEST_SPLIT_PATTERN = re.compile(r"\s*>{2,}\s*|\s*›{2,}\s*")


def split_digest_into_items(description: str) -> list:
    parts = DIGEST_SPLIT_PATTERN.split(description)
    items = [p.strip() for p in parts if p.strip()]
    return items if items else [description.strip()]


def make_item_title(item_text: str, fallback_title: str, max_len: int = 90) -> str:
    first_sentence = re.split(r"(?<=[.!?])\s+", item_text.strip())[0].strip()
    if not first_sentence:
        return fallback_title
    return first_sentence[:max_len].rstrip() + ("..." if len(first_sentence) > max_len else "")


def build_simple_message(item_title: str, link: str, description: str,
                         source_label: str) -> str:
    deadline = extract_deadline(description)
    summary = description[:600] + "..." if len(description) > 600 else description
    msg = f"📌 <b>{item_title}</b>\n"
    if deadline:
        msg += f"📅 <b>Дедлайн:</b> {deadline}\n"
    msg += f"\n{summary}\n\n🔗 <a href=\"{link}\">{source_label}</a>\n"
    hashtags = generate_hashtags(item_title, description)
    if hashtags:
        msg += f"\n{hashtags}"
    return msg


# ---------------------------------------------------------------------------
# CHASZMIN
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# CHASZMIN
# ---------------------------------------------------------------------------

# chaszmin у кожній статті додає власний рекламний "хвіст" (курси,
# підручники, каталог фондів) упереміш із реальним текстом — і на
# початку (банер "Ми допомагаємо в оформленні"), і в кінці (список
# курсів/книг). Раніше це фільтрувалось через is_junk() всередині
# ручного regex-парсера; коли той парсер прибрали на користь AI-
# конвеєра, фільтрація зникла — і при збої AI сире рекламне сміття
# почало публікуватись як є. AI зазвичай саме ігнорує такі вставки
# при успішній обробці, але на fallback лишається все без розбору.
CHASZMIN_JUNK_MARKERS = [
    "ПІДРУЧНИК", "ПОСІБНИК", "ПОРАДНИК", "КАТАЛОГ ФОНДІВ",
    "ШКОЛА ГРАНТОЗНАВСТВА", "HOW TO GET A GRANT",
    "Можливо, ви захочете", "Замовити оформлення",
    "Ми допомагаємо в оформленні", "експрес-уроків",
]


def _strip_chaszmin_junk(text: str) -> str:
    sentences = re.split(r"(?<=[.!?])\s+", text)
    kept = [s for s in sentences
            if not any(m.lower() in s.lower() for m in CHASZMIN_JUNK_MARKERS)]
    return " ".join(kept)


def fetch_chaszmin_article(link: str):
    """Завантажує сторінку конкретного посту chaszmin.com.ua і повертає
    (сирий_текст_статті, soup_для_пошуку_посилань). chaszmin — вторинне
    джерело (передруковує гранти з першоджерел, як fundsforngos), тому
    сам текст іде далі через звичайний AI-конвеєр build_and_send, а не
    власний ручний шаблон — так само, як усі інші джерела каналу.

    Раніше тут був окремий сирий requests.get() без ретраїв і перевірки
    статус-коду — на відміну від fetch_html(), яку використовують усі
    інші джерела. Один невдалий/обірваний запит (без жодного логу
    помилки) міг дати майже порожній текст статті, який публікувався
    як є (приклад: стипендія Амеліної — заголовок і посилання пройшли,
    а тіло вийшло практично порожнім). Тепер той самий надійний шлях,
    що й скрізь."""
    soup = fetch_html(link)
    if not soup:
        return "", None
    article = soup.find("article")
    text = article.get_text(" ", strip=True) if article else soup.get_text(" ", strip=True)
    return _strip_chaszmin_junk(text), soup


def run_chaszmin(posted_links: set, posted_titles: set, posted_keywords: list) -> None:
    feed = feedparser.parse(CHASZMIN_RSS)
    if not feed.entries:
        print("[chaszmin] No entries")
        return
    for entry in reversed(feed.entries[:10]):
        title = entry.title.strip()
        link = entry.link
        if link in posted_links:
            continue
        if is_excluded(title):
            print(f"[chaszmin] Skipped: {title}")
            save_posted_link(link)
            posted_links.add(link)
            continue
        print(f"[chaszmin] Processing: {title}")
        try:
            raw_text, soup = fetch_chaszmin_article(link)
            # chaszmin сам вторинне джерело — шукаємо, куди веде далі,
            # так само як для fundsforngos/opportunitiesradar тощо.
            found_url, found_label = (find_original_source_link(soup, extra_skip_domains=("chaszmin",))
                                       if soup else (None, None))
            source_url = found_url or link
            source_label = found_label or "Час Змін — джерело"

            resp = build_and_send("📰", title, source_url, raw_text, source_label,
                                   posted_titles, posted_keywords, posted_links)
            if resp.status_code == 200:
                save_posted_link(link)
                posted_links.add(link)
                if source_url != link:
                    save_posted_link(source_url)
                    posted_links.add(source_url)
        except Exception as e:
            print(f"[chaszmin] ERROR {link}: {e}")
def run_simple_source(rss_url: str, source_label: str, posted_links: set,
                      posted_titles: set, posted_keywords: list,
                      limit: int = 20, analytics_filter: bool = False,
                      strict_fallback: bool = False) -> None:
    feed = feedparser.parse(rss_url)
    if not feed.entries:
        print(f"[{source_label}] No entries")
        return

    for entry in reversed(feed.entries[:limit]):
        post_title = entry.title.strip()
        link = entry.link
        raw_desc = getattr(entry, "description", "") or getattr(entry, "summary", "")
        description = clean_html_description(raw_desc)
        if not description:
            description = post_title

        if is_excluded(post_title):
            item_key = f"{link}#0"
            if item_key not in posted_links:
                print(f"[{source_label}] Skipped by title: {post_title}")
                save_posted_link(item_key)
                posted_links.add(item_key)
            continue

        if analytics_filter and is_getgrant_analytics(post_title, description):
            item_key = f"{link}#0"
            if item_key not in posted_links:
                print(f"[{source_label}] Skipped (аналітика): {post_title[:60]}")
                save_posted_link(item_key)
                posted_links.add(item_key)
            continue

        items = split_digest_into_items(description)

        for idx, item_text in enumerate(items):
            item_key = f"{link}#{idx}"
            if item_key in posted_links:
                continue

            item_title = make_item_title(item_text, post_title)

            if (is_excluded(post_title) or is_excluded(item_title)
                    or is_excluded(item_text) or is_excluded(description)):
                print(f"[{source_label}] Skipped item: {item_title[:60]}")
                save_posted_link(item_key)
                posted_links.add(item_key)
                continue

            print(f"[{source_label}] Processing: {item_title}")
            try:
                resp = build_and_send("📌", item_title, link, item_text, source_label,
                                       posted_titles, posted_keywords, posted_links,
                                       strict_fallback=strict_fallback)
                if resp.status_code == 200:
                    save_posted_link(item_key)
                    posted_links.add(item_key)
            except Exception as e:
                print(f"[{source_label}] ERROR {item_key}: {e}")


# ---------------------------------------------------------------------------
# ІСАР Єднання
# ---------------------------------------------------------------------------

def run_isar(posted_links: set, posted_titles: set, posted_keywords: list) -> None:
    soup = fetch_html(ISAR_URL)
    if not soup:
        return

    links_found = set()
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if "tryvaiut-hrantovi-konkursy/" in href and href != "/tryvaiut-hrantovi-konkursy":
            if href.startswith("/"):
                href = "https://ednannia.ua" + href
            links_found.add((href, a.get_text(strip=True)))

    for link, title in sorted(links_found):
        if not title or len(title) < 5 or link in posted_links:
            continue
        if is_excluded(title):
            print(f"[ІСАР] Skipped: {title}")
            save_posted_link(link)
            posted_links.add(link)
            continue
        try:
            page = fetch_html(link)
            if not page:
                continue
            page_text = page.get_text(" ", strip=True)
            deadline_str = extract_deadline(page_text)
            if deadline_str and is_deadline_passed(deadline_str):
                print(f"[ІСАР] Skipped (дедлайн минув): {title}")
                save_posted_link(link)
                posted_links.add(link)
                continue
            description = ""
            content = page.find("div", class_=re.compile(r"item-page|article|content"))
            description = collect_paragraphs(content if content else page)
            if not description:
                description = title
            print(f"[ІСАР] Processing: {title}")
            resp = build_and_send("📌", title, link, description, "ІСАР Єднання — джерело",
                                   posted_titles, posted_keywords, posted_links, deadline_hint=deadline_str)
            if resp.status_code == 200:
                save_posted_link(link)
                posted_links.add(link)
            time.sleep(2)
        except Exception as e:
            print(f"[ІСАР] ERROR {link}: {e}")


# ---------------------------------------------------------------------------
# МФ «Відродження»
# ---------------------------------------------------------------------------

def run_irf(posted_links: set, posted_titles: set, posted_keywords: list) -> None:
    import xml.etree.ElementTree as ET

    contest_urls = []
    soup = fetch_html("https://www.irf.ua/grants/contests/")
    if soup:
        for a in soup.find_all("a", href=True):
            href = a["href"]
            if "/contest/" in href:
                if href.startswith("/"):
                    href = "https://www.irf.ua" + href
                if href.startswith("https://www.irf.ua/contest/") and href not in contest_urls:
                    contest_urls.append(href)

    if not contest_urls:
        try:
            import warnings
            from bs4 import XMLParsedAsHTMLWarning
            warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)
            r = requests.get("https://www.irf.ua/sitemap.xml", timeout=30,
                             headers={"User-Agent": "Mozilla/5.0 ngo-grants-bot/1.0"})
            if r.status_code == 200:
                root = ET.fromstring(r.content)
                ns = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
                for loc in root.findall(".//sm:loc", ns):
                    url = loc.text.strip() if loc.text else ""
                    if url.startswith("https://www.irf.ua/contest/") and url not in contest_urls:
                        contest_urls.append(url)
        except Exception as e:
            print(f"[МФВ] Sitemap error: {e}")

    if not contest_urls:
        print("[МФВ] Не вдалось знайти конкурси")
        return

    print(f"[МФВ] Знайдено {len(contest_urls)} конкурсів")
    for link in contest_urls:
        if link in posted_links:
            continue
        try:
            page = fetch_html(link)
            if not page:
                continue
            h1 = page.find("h1")
            title = h1.get_text(" ", strip=True) if h1 else link
            page_text = page.get_text(" ", strip=True)
            page_text_lower = page_text.lower()
            if any(x in page_text_lower for x in
                   ["завершення конкурсу", "конкурс завершено", "завершений конкурс"]):
                print(f"[МФВ] Skipped (завершений): {title}")
                save_posted_link(link)
                posted_links.add(link)
                continue
            deadline_str = extract_deadline(page_text)
            if deadline_str and is_deadline_passed(deadline_str):
                print(f"[МФВ] Skipped (дедлайн минув): {title}")
                save_posted_link(link)
                posted_links.add(link)
                continue
            if is_excluded(title) or is_excluded(page_text[:300]):
                print(f"[МФВ] Skipped (фільтр): {title}")
                save_posted_link(link)
                posted_links.add(link)
                continue
            print(f"[МФВ] Processing: {title}")
            description = collect_paragraphs(page, exclude=["завершення конкурсу"])
            if not description:
                description = title
            resp = build_and_send("📌", title, link, description, "МФ «Відродження» — джерело",
                                   posted_titles, posted_keywords, posted_links, deadline_hint=deadline_str)
            if resp.status_code == 200:
                save_posted_link(link)
                posted_links.add(link)
            time.sleep(2)
        except Exception as e:
            print(f"[МФВ] ERROR {link}: {e}")


# ---------------------------------------------------------------------------
# УКФ
# ---------------------------------------------------------------------------

def run_ucf(posted_links: set, posted_titles: set, posted_keywords: list) -> None:
    soup = fetch_html(UCF_URL)
    if not soup:
        print("[УКФ] Не вдалось завантажити")
        return

    contest_links = []
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if "/m_programs/" in href or "/programs/" in href:
            if href.startswith("/"):
                href = "https://ucf.in.ua" + href
            if href not in contest_links and "ucf.in.ua" in href:
                contest_links.append(href)

    if not contest_links:
        print("[УКФ] Жодного конкурсу")
        return

    print(f"[УКФ] Знайдено {len(contest_links)} програм")
    UCF_JUNK = ["ви можете поставити питання", "отримати на нього відповідь",
                "напишіть нам", "підписка на новини"]

    for link in contest_links[:15]:
        if link in posted_links:
            continue
        try:
            page = fetch_html(link)
            if not page:
                continue
            h1 = page.find("h1")
            title = h1.get_text(" ", strip=True) if h1 else ""
            if not title:
                continue
            if is_excluded(title):
                save_posted_link(link)
                posted_links.add(link)
                continue
            page_text = page.get_text(" ", strip=True)
            deadline_str = extract_deadline(page_text)
            if deadline_str and is_deadline_passed(deadline_str):
                save_posted_link(link)
                posted_links.add(link)
                continue
            description = collect_paragraphs(page, min_len=100, exclude=UCF_JUNK)
            if not description:
                for div in page.find_all(["div", "section"]):
                    t = div.get_text(" ", strip=True)
                    if len(t) > 150 and not any(j in t.lower() for j in UCF_JUNK):
                        description = t[:3000]
                        break
            if not description:
                description = title
            print(f"[УКФ] Processing: {title[:60]}")
            resp = build_and_send("🎨", title, link, description, "УКФ — джерело",
                                   posted_titles, posted_keywords, posted_links, deadline_hint=deadline_str)
            if resp.status_code == 200:
                save_posted_link(link)
                posted_links.add(link)
            time.sleep(2)
        except Exception as e:
            print(f"[УКФ] ERROR {link}: {e}")


# ---------------------------------------------------------------------------
# ВЕТЕРАНСЬКИЙ ФОНД
# ---------------------------------------------------------------------------

def run_veteranfund(posted_links: set, posted_titles: set, posted_keywords: list) -> None:
    contest_links = []

    feed = feedparser.parse(VF_RSS)
    if feed.entries:
        print(f"[ВФ] RSS: {len(feed.entries)} записів")
        for entry in reversed(feed.entries[:15]):
            if entry.link not in [l for l, _ in contest_links]:
                contest_links.append((entry.link, entry.title.strip()))
    else:
        soup = fetch_html(VF_COMPETITIONS)
        if soup:
            for a in soup.find_all("a", href=True):
                href = a["href"]
                if "/contests/" not in href:
                    continue
                if not href.startswith("http"):
                    href = "https://veteranfund.com.ua" + href
                if href.rstrip("/") in ["https://veteranfund.com.ua/competitions",
                                        "https://veteranfund.com.ua/contests"]:
                    continue
                text = a.get_text(strip=True)
                if href not in [l for l, _ in contest_links]:
                    contest_links.append((href, text))
            if contest_links:
                print(f"[ВФ] HTML: {len(contest_links)} конкурсів")
        else:
            print("[ВФ] Не вдалось завантажити")
            return

    if not contest_links:
        print("[ВФ] Жодного конкурсу")
        return

    INVALID_TITLES = ["українська", "english", "головна", "конкурси", "новини",
                      "more details", "детальніше", "докладніше", "читати далі"]

    for link, nav_title in contest_links:
        if link in posted_links:
            continue
        try:
            page = fetch_html(link)
            if not page:
                continue
            h1 = page.find("h1")
            title = h1.get_text(" ", strip=True) if h1 else ""
            if not title or len(title) < 10 or title.lower().strip() in INVALID_TITLES:
                for tag in ["h2", "h3"]:
                    h = page.find(tag)
                    if h:
                        c = h.get_text(" ", strip=True)
                        if len(c) >= 10 and c.lower() not in INVALID_TITLES:
                            title = c
                            break
            if not title or len(title) < 10 or title.lower().strip() in INVALID_TITLES:
                print(f"[ВФ] Skipped (нерелевантний заголовок): {link[-50:]}")
                save_posted_link(link)
                posted_links.add(link)
                continue
            if is_excluded(title):
                print(f"[ВФ] Skipped (фільтр): {title[:60]}")
                save_posted_link(link)
                posted_links.add(link)
                continue
            page_text = page.get_text(" ", strip=True)
            deadline_str = extract_deadline(page_text)
            if deadline_str and is_deadline_passed(deadline_str):
                print(f"[ВФ] Skipped (дедлайн минув): {title[:50]}")
                save_posted_link(link)
                posted_links.add(link)
                continue
            description = collect_paragraphs(page, min_len=100)
            if not description:
                description = title
            print(f"[ВФ] Processing: {title[:60]}")
            resp = build_and_send("🎖", title, link, description, "Ветеранський фонд — джерело",
                                   posted_titles, posted_keywords, posted_links, deadline_hint=deadline_str)
            if resp.status_code == 200:
                save_posted_link(link)
                posted_links.add(link)
            time.sleep(2)
        except Exception as e:
            print(f"[ВФ] ERROR {link}: {e}")


# ---------------------------------------------------------------------------
# УМФ
# ---------------------------------------------------------------------------

def run_umf(posted_links: set, posted_titles: set, posted_keywords: list) -> None:
    contest_links = []
    for rss_url in [UMF_RSS, "https://uyf.gov.ua/feed/", "https://uyf.gov.ua/news/feed/"]:
        feed = feedparser.parse(rss_url)
        if feed.entries:
            print(f"[УМФ] RSS: {rss_url}, {len(feed.entries)} записів")
            for entry in feed.entries[:20]:
                if "/programs/" in entry.link and entry.link not in contest_links:
                    contest_links.append(entry.link)
            break
    if not contest_links:
        # Раніше тут був запасний варіант — заходити напряму на
        # https://uyf.gov.ua/news і шукати посилання на конкурси в HTML.
        # Прибрано: цей запит стабільно висів 60с таймаутом у КОЖНОМУ
        # прогоні без жодного винятку (сайт недоступний ззовні чи то
        # через блокування, чи через JS-рендеринг), тобто щогодини
        # додавав чисту втрату часу без жодної користі. RSS-стрічки
        # вище лишаються основним і єдиним способом отримати конкурси
        # УМФ — якщо колись сайт стане доступний знову, можна повернути
        # цей блок (git-історія його не забула).
        pass
    if not contest_links:
        pass  # УМФ недоступний через JS-рендеринг
        return
    print(f"[УМФ] Знайдено {len(contest_links)} конкурсів")
    for link in contest_links[:10]:
        if link in posted_links:
            continue
        try:
            page = fetch_html(link)
            if not page:
                continue
            h1 = page.find("h1")
            title = h1.get_text(" ", strip=True) if h1 else ""
            if not title or is_excluded(title):
                save_posted_link(link)
                posted_links.add(link)
                continue
            page_text = page.get_text(" ", strip=True)
            deadline_str = extract_deadline(page_text)
            if deadline_str and is_deadline_passed(deadline_str):
                save_posted_link(link)
                posted_links.add(link)
                continue
            description = collect_paragraphs(page, min_len=100)
            if not description:
                description = title
            print(f"[УМФ] Processing: {title[:60]}")
            resp = build_and_send("🌱", title, link, description, "УМФ — джерело",
                                   posted_titles, posted_keywords, posted_links, deadline_hint=deadline_str)
            if resp.status_code == 200:
                save_posted_link(link)
                posted_links.add(link)
            time.sleep(2)
        except Exception as e:
            print(f"[УМФ] ERROR {link}: {e}")


# ---------------------------------------------------------------------------
# TELEGRAM КАНАЛИ
# ---------------------------------------------------------------------------

def run_tg_channel(username: str, channel_name: str,
                   posted_links: set, posted_titles: set, posted_keywords: list,
                   strict_fallback: bool = False, resolve_deeper: bool = False) -> None:
    from datetime import datetime, timezone, timedelta
    url = f"https://t.me/s/{username}"
    try:
        resp = requests.get(url, timeout=60, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                          "AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36"})
        resp.raise_for_status()
    except Exception as e:
        print(f"[@{username}] Не вдалось завантажити: {e}")
        return

    soup = BeautifulSoup(resp.text, "html.parser")
    messages = soup.find_all("div", class_="tgme_widget_message_wrap")
    if not messages:
        print(f"[@{username}] Повідомлень не знайдено")
        return

    print(f"[@{username}] Знайдено {len(messages)} повідомлень")
    cutoff = datetime.now(timezone.utc) - timedelta(days=7)

    for msg in reversed(messages):
        msg_link_tag = msg.find("a", class_="tgme_widget_message_date")
        if not msg_link_tag:
            continue
        msg_url = msg_link_tag.get("href", "")
        if not msg_url:
            continue

        item_key = f"tg_{username}_{msg_url.split('/')[-1]}"
        if item_key in posted_links:
            continue

        time_tag = msg_link_tag.find("time")
        if time_tag and time_tag.get("datetime"):
            try:
                msg_dt = datetime.fromisoformat(
                    time_tag["datetime"].replace("Z", "+00:00"))
                if msg_dt < cutoff:
                    save_posted_link(item_key)
                    posted_links.add(item_key)
                    continue
            except ValueError:
                pass

        text_div = msg.find("div", class_="tgme_widget_message_text")
        if not text_div:
            save_posted_link(item_key)
            posted_links.add(item_key)
            continue

        # "\n" як роздільник (а не " ") — зберігає структуру абзаців/
        # буліт-пунктів поста. З " " увесь текст склеювався в суцільне
        # полотно без жодного переносу рядка — це й було причиною
        # "простирадла" при сирій публікації (коли AI недоступний і
        # використовується raw_text як є), а заразом ламало first_line
        # нижче (text.split("\n")[0] завжди повертав увесь текст,
        # бо "\n" у ньому просто не було).
        text = text_div.get_text("\n", strip=True)
        # Рядки без жодної літери/цифри (лише емодзі-розділювачі "🌻", "🌍",
        # порожні дужки "( )") — це декор оригінального поста, а не зміст.
        # Без їх відсіву при сирій публікації (збій AI) пост виглядав як
        # стовпчик самих емодзі, а first_line (=заголовок) міг стати "🌍".
        # Абзаци склеюємо порожнім рядком, щоб структура лишалась читною.
        text = "\n\n".join(l.strip() for l in text.split("\n") if re.search(r"\w", l))
        if len(text) < 30:
            save_posted_link(item_key)
            posted_links.add(item_key)
            continue

        if is_tg_junk(text):
            print(f"[@{username}] Skipped (реклама/тендер): {text[:60]}")
            save_posted_link(item_key)
            posted_links.add(item_key)
            continue

        # Пости деяких каналів (@Mozhlyvosti) починаються з рядка-хештега
        # («#конкурси») — це не заголовок; беремо перший змістовний рядок.
        _lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
        _real = [ln for ln in _lines
                 if not re.fullmatch(r"(?:[#\W]*#\w+[\s,]*)+", ln)
                 and len(re.findall(r"[^\W\d_]", ln)) >= 6]
        first_line = (_real[0] if _real else (text.split("\n")[0].strip() or text[:200]))[:200]

        print(f"[@{username}] Processing: {first_line[:60]}")
        deadline = extract_deadline(text)

        # TG-канал сам не є першоджерелом — він лише репостить. Шукаємо
        # реальне посилання прямо в тексті поста (Telegram сам робить URL
        # клікабельними, тож усі лінки вже є в text_div).
        source_url, source_label = find_original_source_link(text_div)

        # Для каналів-акселераторів (resolve_deeper=True) знайдений лінк —
        # це, найімовірніше, сторінка самого акселератора/посередника
        # (чи university international office), а НЕ сайт донора. Заходимо
        # на цю сторінку і шукаємо справжнє першоджерело ще на один рівень
        # глибше — так само, як для fundsforngos/GrantHub. Якщо глибший
        # лінк не знайдено — лишаємо те, що вже є (краще так, ніж нічого).
        if resolve_deeper and source_url and not is_social_media_url(source_url):
            try:
                own_domain = urlparse(source_url).netloc.lower().replace("www.", "")
                deeper_page = fetch_html(source_url, timeout=30, retries=1)
                if deeper_page:
                    deeper_url, deeper_label = find_original_source_link(
                        deeper_page, extra_skip_domains=(own_domain,))
                    if deeper_url:
                        source_url, source_label = deeper_url, deeper_label
            except Exception as e:
                print(f"[@{username}] Глибший пошук джерела не вдався: {e}")

        # Посилання з поста може вести на блог-статтю агенції/медіа про грант
        # (напр. ye-consulting.agency/blog/…), а не на сторінку програми. Пробуємо
        # знайти оголошення всередині статті; не вдалось — не видаємо статтю за
        # першоджерело, лишаємо пост каналу.
        form_url = None
        if source_url and not is_social_media_url(source_url) and (
                (is_site_root(source_url) and not _host_matches_title(source_url, first_line + " " + text[:300]))
                or is_weak_source_url(source_url)):
            # Допис 4051: «portal.usf.com.ua/» — головна сторінка; 4069/4073 — форма заявки;
            # 4072 — агрегатор; 4070 — стара сторінка 2022 року: не першоджерело.
            print(f"[@{username}] Посилання — головна/форма/агрегатор/стара сторінка, беру пост каналу: {source_url[:100]}")
            if _FORM_HOST_RE.search(urlparse(source_url).hostname or "") or "/forms/" in source_url \
                    or "responsepage" in source_url or "/viewform" in source_url:
                form_url = source_url
            source_url, source_label = None, None
        if source_url and not is_social_media_url(source_url) and looks_like_article_url(source_url):
            replacement = None
            try:
                own_domain = urlparse(source_url).netloc.lower().replace("www.", "")
                art_page = fetch_html(source_url, timeout=30, retries=1)
                if art_page:
                    replacement = find_original_source_link(
                        art_page, extra_skip_domains=(own_domain,), priority_only=True)
            except Exception as e:
                print(f"[@{username}] Пошук джерела в статті не вдався: {e}")
            if replacement and replacement[0] and not looks_like_article_url(replacement[0]):
                source_url, source_label = replacement
            else:
                print(f"[@{username}] Посилання схоже на статтю, а не оголошення — {source_url[:100]}; беру пост каналу")
                source_url, source_label = None, None

        # Посилання з поста ретранслятора теж має відповідати назві (допис 4712: МФВ → responsibility-award.com)
        if source_url and not is_social_media_url(source_url):
            try:
                _pg = fetch_html(source_url, timeout=30, retries=1)
                if _pg is not None and not page_matches_call(_pg, first_line, source_url):
                    print(f"[@{username}] Посилання з поста не відповідає назві конкурсу, відкидаю: {source_url[:100]}")
                    source_url, source_label = None, None
            except Exception as e:
                print(f"[@{username}] Перевірка посилання з поста не вдалась: {e}")

        if not source_url:
            try:
                source_url, source_label = find_validated_source_by_search(first_line, text)
            except Exception as e:
                print(f"[@{username}] TG-пошук першоджерела не вдався: {e}")
                source_url, source_label = None, None
        if not source_url and username != "houseofeurope":
            # Канали-ретранслятори (допис 4427: t.me/grants_here/…) — не першоджерело.
            # Без офіційної сторінки не публікуємо, щоб канал не віддавав читачів агрегаторам.
            print(f"[@{username}] Skipped (не знайдено першоджерело, лишився лише пост каналу-агрегатора): {first_line[:60]}")
            save_posted_link(item_key)
            posted_links.add(item_key)
            continue
        if not source_url:
            source_url, source_label = msg_url, f"{channel_name} — джерело"

        if is_cross_channel_digest_repost(text, source_url):
            # Чужий "грантовий дайджест" з посиланням на папку Google
            # Drive замість сторінки конкретного гранту — бот не вміє
            # надійно розкрити таку папку на окремі пункти, а публікація
            # одним розмитим постом із посиланням на чужу підбірку лише
            # засмічує канал. Пропускаємо одразу, без виклику AI.
            print(f"[@{username}] Skipped (чужий дайджест-репост, не конкретний грант): {first_line[:60]}")
            save_posted_link(item_key)
            posted_links.add(item_key)
            continue

        try:
            response = build_and_send("📌", first_line, source_url, text,
                                       source_label,
                                       posted_titles, posted_keywords, posted_links,
                                       deadline_hint=deadline, strict_fallback=strict_fallback,
                                       form_url=form_url)
            if response.status_code == 200:
                save_posted_link(item_key)
                posted_links.add(item_key)
                # Запам'ятовуємо й РЕЗОЛЬВЛЕНЕ першоджерело, інакше той самий грант із
                # іншого каналу (пости 4091/4092 «Це Крафт» з двох каналів за один
                # прогін) не ловиться перевіркою дублів у build_and_send.
                if source_url and source_url != msg_url and source_url not in posted_links:
                    save_posted_link(source_url)
                    posted_links.add(source_url)
            time.sleep(2)
        except Exception as e:
            print(f"[@{username}] ERROR {item_key}: {e}")


# ---------------------------------------------------------------------------
# GOOGLE ALERTS (міжнародні можливості)
# ---------------------------------------------------------------------------

def extract_real_url(google_url: str) -> str:
    """Google Alerts у посиланні кожного запису фактично дає редірект
    виду google.com/url?...&url=<справжнє посилання>&... — розпаковуємо."""
    try:
        qs = parse_qs(urlparse(google_url).query)
        if "url" in qs and qs["url"]:
            return qs["url"][0]
    except Exception:
        pass
    return google_url


# Соцмережі ніколи не можуть бути кінцевим "першоджерелом" посту —
# використовується і в find_original_source_link, і в run_google_alert.
SOCIAL_MEDIA_DOMAINS = ("facebook.com", "twitter.com", "x.com", "linkedin.com",
                         "instagram.com", "youtube.com", "tiktok.com", "t.me",
                         "whatsapp.com")

# Посилання на "поділитись розмовою" зі ШІ-чатами — це НЕ першоджерело.
# Якщо на них щось указує, вміст поста міг бути ШІ-згенерованим/
# нафантазованим, а не реальною інформацією з сайту організації — тому,
# на відміну від соцмереж, тут не шукаємо інший лінк, а просто НЕ
# публікуємо пост узагалі.
AI_CHAT_SHARE_DOMAINS = ("meta.ai", "chatgpt.com", "chat.openai.com",
                          "gemini.google.com", "claude.ai", "perplexity.ai",
                          "copilot.microsoft.com")


# (Google/Microsoft Forms тут НЕ перелічені навмисно: реєстраційна форма
# — це якраз цільове посилання для заявки; їх колись помилково було
# додано сюди, і через це пости з "Форма реєстрації" втрачали лінк і
# отримували посилання на сам TG-канал.)
# Домени, які НІКОЛИ не бувають першоджерелом можливості: сервіси Google
# (магазин застосунків, карти, політики, документація), стрічки відео/
# картинок, месенджери, форми, відгуки. Це типові посилання з футерів
# і бічних панелей сторінок. Раніше fallback "перше зовнішнє посилання"
# підхоплював їх як "першоджерело", а оскільки такі посилання однакові
# на сотнях різних сторінок, усі наступні записи відсікались як
# "дубль після резолюції першоджерела" — хоча це були різні гранти.
JUNK_SOURCE_DOMAINS = (
    "play.google.com", "maps.google.com", "policies.google.com",
    "developers.google.com", "support.google.com", "accounts.google.com",
    "news.google.com", "scholar.google.com", "translate.goog",
    "apps.apple.com", "itunes.apple.com", "microsoft.com", "ms-windows-store",
    "pinterest.com", "vimeo.com", "soundcloud.com", "substack.com",
    "wa.me", "telegram.me", "telegram.org", "signal.group",
    "trustpilot.com", "support.artsy.net", "userway.org", "e2ma.net",
    "cloudflare.com", "wordpress.org", "wordpress.com", "gravatar.com",
    "fbcdn.net", "twimg.com", "gstatic.com", "googleusercontent.com",
)


def is_junk_source_url(url: str) -> bool:
    parsed = urlparse(url)
    netloc = parsed.netloc.lower()
    # Лише http(s): whatsapp://send?text=…, tg://, viber:// тощо — це кнопки
    # «поділитися», а не першоджерело.
    if parsed.scheme and parsed.scheme.lower() not in ("http", "https"):
        return True
    # Хост без крапки («https://send/…») — не реальний сайт: Telegram не робить
    # з такого посилання гіперпосилання, і в дописі лишався підпис
    # «send — джерело» без жодного посилання (допис 3960).
    if "." not in netloc.split("@")[-1].split(":")[0]:
        return True
    # Прямі файли-вкладення (форма заявки .docx/.xlsx, архів) — не сторінка конкурсу
    # (допис 4028 вів на «Додаток А. Форма пропозиції.docx»).
    if re.search(r"\.(docx?|xlsx?|pptx?|zip|rar)$", parsed.path.lower()):
        return True
    return any(d in netloc for d in JUNK_SOURCE_DOMAINS)


SHORTLINK_DOMAINS = ("bit.ly", "tinyurl.com", "goo.gl", "t.co", "ow.ly",
                      "rebrand.ly", "is.gd", "buff.ly", "lnkd.in", "cutt.ly")


def expand_shortlink(url: str) -> str:
    """Розкриває URL-скорочувач (bit.ly, tinyurl.com тощо) до справжньої
    адреси призначення через HTTP-редирект. Без цього посилання-джерело
    публікації показувало б сам сервіс-скорочувач ("bit.ly — джерело")
    замість реального сайту організації — саме так сталось із постом
    ENGin з каналу @grants_here. Застосовується до вже ОБРАНОГО
    кандидата (не до кожного посилання на сторінці), щоб не плодити
    зайві HTTP-запити під час сканування."""
    netloc = urlparse(url).netloc.lower()
    if not any(s in netloc for s in SHORTLINK_DOMAINS):
        return url
    try:
        resolved = requests.head(url, allow_redirects=True, timeout=10,
                                  headers={"User-Agent": "Mozilla/5.0"})
        if resolved.url:
            return resolved.url
    except Exception:
        pass
    try:
        resolved = requests.get(url, allow_redirects=True, timeout=10,
                                 headers={"User-Agent": "Mozilla/5.0"}, stream=True)
        resolved.close()
        return resolved.url or url
    except Exception:
        return url


def is_social_media_url(url: str) -> bool:
    netloc = urlparse(url).netloc.lower()
    return any(s in netloc for s in SOCIAL_MEDIA_DOMAINS)


def is_ai_chat_share_url(url: str) -> bool:
    netloc = urlparse(url).netloc.lower()
    return any(s in netloc for s in AI_CHAT_SHARE_DOMAINS)


def fetch_tweet_content(tweet_url: str) -> tuple:
    """Читає текст ПУБЛІЧНОГО твіта без логіну й без API-ключа через
    недокументований syndication-endpoint Twitter/X (той самий, яким
    користується офіційний embed-віджет). Це не офіційне API — воно
    ЧЕСНО ненадійне: іноді повертає порожню відповідь навіть на валідний
    твіт (200 OK, пусте тіло). Тому будь-яка невдача тут — це нормально,
    обробляється як "джерело не знайдено", а не як помилка.
    Повертає (текст_твіта, посилання_з_твіта_якщо_є) або (None, None)."""
    m = re.search(r"status(?:es)?/(\d+)", tweet_url)
    if not m:
        return None, None
    tweet_id = m.group(1)
    try:
        resp = requests.get(
            f"https://cdn.syndication.twimg.com/tweet-result?id={tweet_id}&token=0",
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                    "AppleWebKit/537.36 Chrome/125.0 Safari/537.36"},
            timeout=15,
        )
        data = resp.json()
        text = data.get("text")
        if not text:
            return None, None
        link = None
        for u in (data.get("entities") or {}).get("urls", []) or []:
            expanded = u.get("expanded_url")
            if expanded and not is_social_media_url(expanded):
                link = expanded
                break
        return text, link
    except Exception:
        return None, None


# Текст посилання, що майже напевно веде на справжнє першоджерело чи на
# окрему сторінку конкретної можливості ("Apply Now", "Learn more and
# apply here", "подати заявку" тощо). На рівні модуля (не лише всередині
# find_original_source_link), бо той самий патерн потрібен і
# extract_listing_items() нижче — для розпізнавання дайджест-сторінок із
# кількома окремими можливостями (кожна зі своїм "Learn more"-посиланням).
PRIORITY_LINK_PATTERNS = re.compile(
    r"apply|official|more info|full details|visit|website|learn more|read more|"
    r"подати|заявк|офіційн|детальніше|докладніше|джерел|"
    r"реєстр|анкет|register|registration|sign up here",
    re.I)

# Текст посилань, які ТЕЖ часто містять слово з PRIORITY_LINK_PATTERNS
# (наприклад "visit" у "visit our contact form", "website" у "subscribe
# on our website") але насправді ведуть не на сторінку гранту, а на
# форму зв'язку/контакти, підписку чи сторінку "про нас". Причина
# конкретного багу: допис про грант ACC (nac.foundation) отримав
# посиланням форму зворотного зв'язку замість https://www.nac.foundation/grants —
# бо анкор-текст форми теж містив "website"/"visit". Такі посилання
# пропускаємо навіть якщо вони відповідають PRIORITY_LINK_PATTERNS.
NEGATIVE_LINK_PATTERNS = re.compile(
    r"contact|feedback|subscribe|newsletter|donate|donation|privacy|"
    r"terms|about us|sign ?up|log ?in|контакт|зворотн|зв'язк|підписк|"
    r"пожертв|про нас|конфіденційн",
    re.I)


def find_original_source_link(page, extra_skip_domains: tuple = (), priority_only: bool = False) -> tuple:
    """Шукає на вже завантаженій сторінці (fundsforngos.org, opportunitiesradar.com
    тощо) посилання на справжнє першоджерело (сайт донора/фонду) — саме
    так, як це робиться вручну: заходимо на сторінку конкретної можливості
    й дивимось, куди вона веде далі. Ігнорує посилання на сам сайт-джерело
    (fundsforngos + будь-що з extra_skip_domains) і на соцмережі/ШІ-чати.
    Повертає (url, назва_джерела) або (None, None), якщо не знайдено."""
    skip_own = ("fundsforngos",) + extra_skip_domains

    # Власний домен сторінки — з <link rel="canonical"> чи <meta og:url>,
    # якщо є. Без цього fallback на всю сторінку (нижче) міг би підхопити
    # звичайне навігаційне посилання "На головну" й підмінити конкретну
    # статтю просто на домашню сторінку того ж сайту — це не першоджерело,
    # а крок НАЗАД у якості порівняно з уже наявною адресою статті.
    canonical = page.find("link", rel="canonical") or page.find("meta", property="og:url")
    self_url = (canonical.get("href") or canonical.get("content")) if canonical else None
    if self_url:
        self_domain = urlparse(self_url).netloc.lower().replace("www.", "")
        if self_domain:
            skip_own = skip_own + (self_domain,)

    def _resolve(href):
        """Якщо обраний кандидат — скорочувач (bit.ly тощо), розкриває
        його до справжньої адреси й перевіряє skip-правила ще раз (бо
        справжній домен стає відомим лише ПІСЛЯ розкриття). Повертає
        (href, label) або (None, None), якщо після розкриття посилання
        виявилось на себе ж / соцмережу."""
        resolved = expand_shortlink(href)
        netloc = urlparse(resolved).netloc.lower()
        if (not netloc or any(d in netloc for d in skip_own) or is_social_media_url(resolved)
                or is_ai_chat_share_url(resolved) or is_junk_source_url(resolved)
                or is_weak_source_url(resolved)):
            return None, None
        return resolved, netloc.replace("www.", "") + " — джерело"

    def _scan(scope):
        for a in scope.find_all("a", href=True):
            href = a["href"]
            netloc = urlparse(href).netloc.lower()
            path = urlparse(href).path.lower()
            if (not netloc or any(d in netloc for d in skip_own) or is_social_media_url(href)
                    or is_ai_chat_share_url(href) or is_junk_source_url(href)
                    or is_weak_source_url(href)):
                continue
            if path.endswith((".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg")):
                # Пряме посилання на файл картинки — майже завжди це
                # обгортка навколо featured-зображення статті (клік
                # відкриває фото в повний розмір), а не справжнє джерело.
                continue
            resolved_href, resolved_label = _resolve(href)
            if not resolved_href:
                continue
            return resolved_href, resolved_label
        return None, None

    # Текст посилання, що майже напевно веде на справжнє першоджерело
    # (кнопка "Apply Now", рядок "For more information, visit..." тощо).
    # Раніше бралося просто ПЕРШЕ зовнішнє посилання на сторінці — на
    # агрегаторах типу fundsforngos це часто виявлявся сторонній сервіс
    # чи партнерський банер десь угорі, а справжнє посилання на донора
    # лежить нижче, у кінці статті. Тому спершу шукаємо "промовисті"
    # (PRIORITY_LINK_PATTERNS — на рівні модуля, вище).
    def _scan_priority(scope):
        # Збираємо ВСІ підходящі кандидати, а не перший-ліпший: на
        # сторінці часто є і "правильне" посилання на саму сторінку
        # гранту (напр. /grants), і сусіднє посилання з таким самим
        # "промовистим" словом у анкорі, що веде на форму зв'язку чи
        # головну сторінку сайту. Серед кандидатів беремо той, чий шлях
        # НЕ є порожнім/кореневим ("/") — бо гола адреса домену майже
        # завжди означає "головна сторінка", а не конкретна сторінка
        # гранту, навіть якщо текст посилання формально підійшов.
        candidates = []
        for a in scope.find_all("a", href=True):
            href = a["href"]
            anchor_text = a.get_text(" ", strip=True)
            if not anchor_text or not PRIORITY_LINK_PATTERNS.search(anchor_text):
                continue
            if NEGATIVE_LINK_PATTERNS.search(anchor_text):
                continue
            netloc = urlparse(href).netloc.lower()
            path = urlparse(href).path.lower()
            if (not netloc or any(d in netloc for d in skip_own) or is_social_media_url(href)
                    or is_ai_chat_share_url(href) or is_junk_source_url(href)
                    or is_weak_source_url(href)):
                continue
            if path.endswith((".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg")):
                continue
            candidates.append((href, path.strip("/")))
        if not candidates:
            return None, None
        candidates.sort(key=lambda c: c[1] == "")
        for href, _path in candidates:
            resolved_href, resolved_label = _resolve(href)
            if resolved_href:
                return resolved_href, resolved_label
        return None, None

    content = page.find("div", class_=re.compile(r"entry-content|post-content|content", re.I))
    for scope in ([content] if content else []) + [page]:
        found = _scan_priority(scope)
        if found[0]:
            return found

    if priority_only:
        # Лише "промовисті" посилання (Apply/Official/Visit...). Жодного
        # "перше зовнішнє посилання на сторінці": для сторінки, що може
        # САМА бути першоджерелом, воно майже завжди з футера/сайдбара.
        return None, None

    if content:
        found = _scan(content)
        if found[0]:
            return found
        # Регулярний вираз "content" надто широкий — часто ловить дрібну
        # обгортку типу кнопок "Поділитись" (class="share-content") замість
        # справжнього тіла статті, і пошук у ній вичерпується без
        # результату. Не здаємось — пробуємо ще раз по ВСІЙ сторінці,
        # перш ніж визнати, що посилання на першоджерело справді немає.
    return _scan(page)


# Заголовки-пункти, які насправді є шаблонною навігацією/сайдбаром, а не
# назвою окремої можливості — "How to Apply", "News & updates", "Visit"
# тощо. Перша реальна перевірка (на живому прогоні) показала, що звичайні
# одиничні статті (новина про один грант, шкільний календар, сторінка
# держустанови) майже завжди мають 2-5 таких побічних посилань у
# навігації/сайдбарі/футері — без цього фільтра вони хибно розпізнавались
# як "дайджест" із кількома можливостями.
_GENERIC_LISTING_HEADINGS = {
    "visit", "apply", "more", "details", "website", "subscribe",
    "learn more", "read more", "how to apply", "news", "updates",
    "news & updates", "news and updates", "contact", "contact us",
    "visit campus", "visit website", "official website", "apply now",
    "подати заявку", "детальніше", "докладніше", "джерело",
}


def extract_listing_items(page, skip_domains: tuple = ()) -> list:
    """Виявляє, чи сторінка (куди привів Google Alert чи інший агрегатор)
    САМА Є дайджестом кількох РІЗНИХ можливостей (як щомісячні збірки
    Impact Funding тощо), а не однією конкретною статтею — і якщо так,
    розбиває на окремі пункти (назва, короткий опис, посилання).

    Навмисно КОНСЕРВАТИВНО (перша версія хибно ловила звичайні одиничні
    статті через побічні nav/сайдбар-посилання, що теж матчились на
    "apply"/"visit"/"more" тощо):
    - шукає лише в основному контент-блоці статті (entry-content/post-
      content/content) — НЕ в усій сторінці, де сидять nav/сайдбар/футер;
      якщо такого блоку не знайдено, вважає, що це НЕ дайджест (повертає
      [] — сторінка обробляється як одна можливість, як і раніше);
    - вимагає, щоб заголовок пункту був змістовним (≥15 символів) і НЕ
      зі списку шаблонних фраз (_GENERIC_LISTING_HEADINGS);
    - дедуплікує за НОРМАЛІЗОВАНИМ заголовком, а не лише href (однакові
      сайдбар-блоки типу "News & updates" із різними href інакше й далі
      проходили б як "різні" пункти);
    - вимагає мінімум 3 РІЗНИХ таких пункти (не 2) — цей порядок величини
      відповідає реальним дайджестам (Impact Funding: "5 new
      opportunities"), а 2 випадкові CTA на одній статті (кнопка "Apply"
      нагорі + посилання "офіційний сайт" у кінці) — звичайна річ навіть
      для ОДНІЄЇ можливості."""
    content = page.find("div", class_=re.compile(r"entry-content|post-content|content", re.I))
    if not content:
        return []

    seen_hrefs = set()
    seen_headings = set()
    items = []
    for a in content.find_all("a", href=True):
        href = a["href"]
        text = a.get_text(" ", strip=True)
        if not text or not PRIORITY_LINK_PATTERNS.search(text):
            continue
        netloc = urlparse(href).netloc.lower()
        path = urlparse(href).path.lower()
        if not netloc or any(d in netloc for d in skip_domains) or is_social_media_url(href) or is_ai_chat_share_url(href):
            continue
        if path.endswith((".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg")):
            continue
        if href in seen_hrefs:
            continue

        heading = a.find_previous(["h1", "h2", "h3", "h4", "strong", "b"])
        title = heading.get_text(" ", strip=True) if heading else ""
        title_norm = title.strip().lower()
        if len(title) < 15 or title_norm in _GENERIC_LISTING_HEADINGS:
            continue
        if title_norm in seen_headings:
            continue

        container = a.find_parent(["li", "p", "div"]) or a.parent
        snippet = container.get_text(" ", strip=True) if container else text
        if len(snippet) < 100:
            continue

        seen_hrefs.add(href)
        seen_headings.add(title_norm)
        items.append((title.strip(), snippet.strip()[:1500], href))

    if len(items) < 3:
        return []
    return items


ALERT_QUEUE_FILE = "google_alert_queue.json"
ALERT_DRY_RUN = os.getenv("GOOGLE_ALERTS_DRY_RUN") == "1"
ALERT_REPLAY = ALERT_DRY_RUN and os.getenv("GOOGLE_ALERTS_REPLAY") == "1"
# Запис, який не вдалося опублікувати за 14 днів (дедлайн майже напевно
# минув) або 10 разів поспіль не знайшов джерело, зі статусом "expired"
# закривається як опрацьований і більше не навантажує чергу.
ALERT_MAX_AGE_DAYS = 14
# Верхня межа часу на чергу Alerts за один запуск: решта лишається в черзі
# на наступну годину. Без неї запуск може перевищити годину, і наступний
# (поставлений у чергу GitHub) запуск збере застарілу копію репозиторію й
# не зможе закомітити posted_links.txt (non-fast-forward).
ALERT_RUN_BUDGET_SEC = 20 * 60
ALERT_MAX_SOURCE_ATTEMPTS = 10
ALERT_ARCHIVE_ROOT = "https://raw.githubusercontent.com/Prool-bot/ngo-grants-facebook/main/archive/telegram/"
_alert_archive = None


def alert_archive_key(url):
    parsed = urlparse(url)
    host = parsed.netloc.lower().removeprefix("www.")
    query = sorted((key, value) for key, value in parse_qsl(parsed.query, keep_blank_values=True)
                   if not key.lower().startswith("utm_") and key.lower() not in {"fbclid", "gclid"})
    return host, parsed.path.rstrip("/"), urlencode(query)


def load_alert_archive():
    from datetime import date, timedelta

    global _alert_archive
    if _alert_archive is not None:
        return _alert_archive

    def read(relative_path):
        response = requests.get(ALERT_ARCHIVE_ROOT + relative_path, timeout=15)
        response.raise_for_status()
        return response.json()

    cutoff = date.today() - timedelta(days=365)
    urls = {}
    titles = {}
    index = read("index.json")
    if index["channel"] != "ngo_grants" or not index["months"]:
        raise ValueError("Invalid channel archive index")
    for month in index["months"]:
        if month["month"] < cutoff.isoformat()[:7]:
            continue
        for post in read(month["json"]):
            if date.fromisoformat(post["date"][:10]) < cutoff:
                continue
            permalink = post["post_url"]
            for url in post.get("urls", []) + post.get("canonical_urls", []):
                key = alert_archive_key(url)
                if key[1] or key[2]:
                    urls[key] = permalink
            headline = (post.get("text") or "").strip().partition("\n")[0]
            key = alert_archive_title(headline)
            if len(key) >= 30:
                titles[key] = permalink
    _alert_archive = urls, titles
    return _alert_archive


def alert_archive_title(title):
    return " ".join(re.findall(r"\w+", title.casefold()))


def alert_archive_duplicate(link, title=""):
    urls, titles = load_alert_archive()
    return urls.get(alert_archive_key(link)) or titles.get(alert_archive_title(title))



def load_alert_queue():
    try:
        with open(ALERT_QUEUE_FILE, encoding="utf-8") as state:
            return json.load(state)
    except FileNotFoundError:
        return {}


def save_alert_queue(queue):
    if ALERT_DRY_RUN:
        return
    temporary = ALERT_QUEUE_FILE + ".tmp"
    with open(temporary, "w", encoding="utf-8") as state:
        json.dump(queue, state, ensure_ascii=False, indent=2)
    os.replace(temporary, ALERT_QUEUE_FILE)


def collect_google_alert(feed_url, label, posted_links, queue):
    try:
        response = requests.get(feed_url, timeout=20)
        if not response.ok:
            print(f"[{label}] HTTP {response.status_code}")
            return
        feed = feedparser.parse(response.content)
    except requests.RequestException as error:
        print(f"[{label}] Помилка завантаження: {type(error).__name__}")
        return
    if feed.bozo:
        print(f"[{label}] Помилка RSS: {type(feed.bozo_exception).__name__}")
    added = 0
    for entry in reversed(feed.entries):
        url = extract_real_url(getattr(entry, "link", ""))
        if not url or url in posted_links or url in queue:
            continue
        title = clean_html_description(getattr(entry, "title", "") or "")
        snippet = clean_html_description(getattr(entry, "summary", "") or "")
        item = {"title": title, "snippet": snippet, "attempts": 0, "added": date.today().isoformat()}
        if getattr(entry, "content", None):
            item["rss_html"] = entry.content[0].get("value", "")
        item["rss_html"] = item.get("rss_html") or getattr(entry, "summary", "") or ""
        queue[url] = item
        added += 1
    print(f"[{label}] Записів RSS: {len(feed.entries)}, нових у черзі: {added}")


def alert_listing_items(page, url):
    if "fundsforngos.org/listing/" not in url:
        return extract_listing_items(page)
    items = []
    for paragraph in page.find_all("p"):
        for anchor in paragraph.find_all("a", href=True):
            if anchor.get_text(strip=True).lower() in ("more", "read more", "[more]", "more…", "more..."):
                lines = paragraph.get_text("\n", strip=True).splitlines()
                if lines:
                    items.append((lines[0], paragraph.get_text(" ", strip=True), anchor["href"]))
                break
    return items


def alert_official_text(page):
    body = page.find("article") or page.find("main") or page.body or page
    return " ".join(body.stripped_strings)[:6500]


ALERT_EDITORIAL_LINK = re.compile(
    r"\b(?:official (?:website|source|announcement)|original (?:source|announcement)|"
    r"source of (?:this|the) (?:article|announcement))\b|першоджерело|офіційне оголошення",
    re.IGNORECASE,
)
ALERT_EDITORIAL_TEXT = re.compile(
    r"\b(?:we (?:curate|share|collect|list) (?:funding |grant )?opportunities|"
    r"(?:grant|funding|scholarship) aggregator)\b|агрегатор (?:грантів|можливостей)",
    re.IGNORECASE,
)


def alert_page_route(url, page):
    host = urlparse(url).netloc.lower()
    if is_social_media_url(url) or any(domain in host for domain in KNOWN_AGGREGATOR_DOMAINS):
        return "intermediary", None
    if page is None:
        return "unavailable", None
    body = page.find("article") or page.find("main") or page.body or page
    sources = set()
    for anchor in body.find_all("a", href=True):
        if not ALERT_EDITORIAL_LINK.search(anchor.get_text(" ", strip=True)):
            continue
        candidate = urljoin(url, anchor["href"])
        parsed = urlparse(candidate)
        if parsed.scheme in {"http", "https"} and parsed.netloc and parsed.netloc.lower() != host:
            sources.add(candidate)
    if len(sources) > 1:
        return "ambiguous", None
    if sources:
        return "intermediary", next(iter(sources))
    if ALERT_EDITORIAL_TEXT.search(alert_official_text(page)):
        return "intermediary", None
    return "direct", None


VERIFIED_FUNDSFORNGOS_SOURCES = {
    "creative-kids-program-financial-assistance-for-arts-and-cultural": "https://creativekidssask.ca/apply-now/",
    "east-of-england-co-op-community-cares-fund-support-for-community-projects": "https://www.eastofengland.coop/community/community-cares-fund",
    "teach-for-india-2027-fellowship-transforming-education-in-india": "https://www.teachforindia.org/how-to-be-a-fellow",
    "the-frank-knox-memorial-fellowships-for-uk-students-study-at-harvard": "https://www.frankknoxfellowships.org.uk/",
    "advice-and-planning-grants-for-live-music-venues-in-nsw-2026-27": "https://www.nsw.gov.au/grants-and-funding/advice-and-planning-2026/27",
    "nadara-glenkerie-wind-farm-community-fund-supporting-local-projects-in": "https://www.foundationscotland.org.uk/apply-for-funding/funding-available/glenkerie/",
    "rwe-bowbeat-wind-farm-peebles-and-eddleston-community-fund-supporting": "https://www.foundationscotland.org.uk/apply-for-funding/funding-available/rwe-bowbeat-wind-farm-peebles-eddleston-community-fund",
    "annandale-and-nithsdale-community-benefit-company-funding-opportunity": "https://www.foundationscotland.org.uk/apply-for-funding/funding-available/ancbc/",
    "fao-2027-innovation-award-recognizing-ground-breaking-innovations-in": "https://www.fao.org/fao-awards/innovation/about/en",
    "fao-achievement-award-2027-recognizing-excellence-in-food-and-agriculture": "https://www.fao.org/fao-awards/achievement/about/en",
    "fao-2027-champion-award-recognizing-outstanding-contributions-to": "https://www.fao.org/fao-awards/champion/about/en",
    "2027-courage-in-journalism-awards-nomination": "https://www.iwmf.org/awards/courage-in-journalism-awards/",
    "rch-2027-joint-transnational-call-for-climate-resilient-cultural-heritage": "https://www.aka.fi/en/research-funding/apply-for-funding/calls-for-applications/international-calls/european-partnership-for-resilient-cultural-heritage-joint-transnational-call-foundations-for-climate-resilient-cultural-heritage/",
    "nominate-a-candidate-for-the-rafto-prize-for-human-rights": "https://www.rafto.no/en/rafto-prize/nominasjoner",
    "open-call-2026-nordic-environment-and-economy-programme-2025-2027": "https://www.norden.org/is/node/99500",
    "joana-biarnes-fellowship-for-photojournalists-in-spain": "https://www.fundacionpsv.org/beca-joana-biarnes/",
    "2027-atw-media-awards-celebrating-excellence-in-african-travel-media": "https://atwconnect.com/the-2027-atw-media-awards/",
}


ALERT_REVIEW_REASONS = {
    "source_unavailable": "Сторінка недоступна",
    "source_incomplete": "Недостатньо тексту для перевірки умов",
    "source_unresolved": "Не підтверджено сторінку організатора",
    "source_ambiguous": "Знайдено кілька можливих першоджерел",
}
_alert_source_reviews = []

ALERT_OPEN_CALL = re.compile(
    r"\b(?:open call|call for (?:applications|proposals|entries|nominations)|"
    r"applications? (?:are )?open|apply (?:now|by)|submit (?:applications|proposals|entries)|"
    r"application deadline|appel à candidatures)\b|прийом заявок|оголошено конкурс",
    re.I,
)


def alert_is_noise(url, title):
    path = urlparse(url).path.lower().rstrip("/")
    host = (urlparse(url).hostname or "").lower()
    if host == "reddit.com" or host.endswith(".reddit.com"):
        return True
    if path.endswith("/similar-grants") or "/tag/" in path:
        return True
    if ALERT_OPEN_CALL.search(title):
        return False
    return bool(re.search(
        r"\bresearch proposal example\b|\bgraduation ring\b|"
        r"\bstudents receive\b.*\bfellowships\b|\bgewinnen\b.*\bfellowships\b|"
        r"\binterview with\b|\bwins\b.*\bprize\b|"
        r"\braises\s+\$[\d.,]+|\bto represent\b.*\bworldwide\b|"
        r"\btop five art shows\b|\bpursues federal and state funding\b",
        title, re.I,
    ))


def alert_needs_source_review(item, status):
    return status in ALERT_REVIEW_REASONS and bool(
        item.get("verified_source") or
        ALERT_OPEN_CALL.search(item["title"] + " " + item.get("snippet", ""))
    )


def process_alert_candidate(url, item, queue, posted_links, posted_titles, posted_keywords):
    title = item["title"]
    snippet = item["snippet"]
    if alert_is_noise(url, title) or is_excluded(title):
        print(f"[Google Alerts] Попередня ознака шуму, перевіряю джерело: {title[:100]}")

    if not item.get("verified_source") and is_title_country_restricted(title):
        print(f"[Google Alerts] Skipped (країна в заголовку — програма для конкретної країни): {title[:100]}")
        return "filtered"
    if not item.get("verified_source") and looks_like_news_headline(title):
        print(f"[Google Alerts] Skipped (заголовок схожий на новину про переможців/призначення, не на оголошення): {title[:100]}")
        return "filtered"

    social = is_social_media_url(url)
    host = urlparse(url).hostname or ""
    verified_source = item.get("verified_source") or (VERIFIED_FUNDSFORNGOS_SOURCES.get(urlparse(url).path.rstrip("/").split("/")[-1])
                       if host == "fundsforngos.org" or host.endswith(".fundsforngos.org") else None)
    official_url = verified_source or url
    page = fetch_html(official_url)
    if not verified_source and page and not social:
        items = alert_listing_items(page, url)
        if items:
            for child_title, child_snippet, href in items:
                child_url = urljoin(url, href)
                if child_url != url and child_url not in posted_links:
                    queue.setdefault(child_url, {"title": child_title, "snippet": child_snippet, "attempts": 0})
            return "expanded"

    visited = {url, official_url}
    from_search = False
    search_title = title
    for _ in range(3):
        route, linked_source = alert_page_route(official_url, page)
        if route == "direct":
            break
        if route == "unavailable":
            return "source_unavailable"
        if route == "ambiguous":
            return "source_ambiguous"
        if not linked_source and page:
            linked_source, _ = find_original_source_link(
                page, KNOWN_AGGREGATOR_DOMAINS, priority_only=True)
        if not linked_source and official_url == url and item.get("rss_html"):
            linked_source, _ = find_original_source_link(
                BeautifulSoup(item["rss_html"], "html.parser"), KNOWN_AGGREGATOR_DOMAINS,
                priority_only=True)
        if not linked_source and page and (urlparse(official_url).hostname or "").endswith(".fundsforngos.org"):
            article = page.select_one(".entry-content, .post-content, article")
            if article:
                linked_source, _ = find_original_source_link(article, KNOWN_AGGREGATOR_DOMAINS)
        if not linked_source:
            if host == "fundsforngos.org" or host.endswith(".fundsforngos.org"):
                search_title = urlparse(url).path.rstrip("/").split("/")[-1].replace("-", " ")
            cached = item.get("search")
            from_search = True
            if cached and cached.get("url"):
                linked_source = cached["url"]
            elif cached and (date.today() - date.fromisoformat(cached["at"])).days < 7:
                linked_source = None  # вже шукали менше тижня тому — квоту не витрачаємо
            else:
                linked_source, _, _, performed = search_source(search_title)
                if performed:
                    item["search"] = {"at": date.today().isoformat(), "url": linked_source}
                elif not linked_source:
                    return "search_quota"
        if not linked_source or linked_source in visited:
            return "source_unresolved"
        if linked_source in posted_links:
            return "duplicate"
        linked_source = clean_tracking_params(linked_source)
        visited.add(linked_source)
        official_url = linked_source
        page = fetch_html(official_url)
        if from_search and not page_matches_call(page, search_title, official_url):
            print(f"[Google Alerts] Знайдена пошуком сторінка не про цей конкурс, відкидаю: {official_url[:120]}")
            item["search"] = {"at": date.today().isoformat(), "url": None}
            return "source_unresolved"
        from_search = False
    else:
        if alert_page_route(official_url, page)[0] != "direct":
            return "source_unresolved"

    duplicate_url = alert_archive_duplicate(official_url)
    if duplicate_url:
        print(f"[Google Alerts] Дубль в архіві: {duplicate_url}")
        return "duplicate"
    description = alert_official_text(page)
    if len(description) < 80:
        return "source_incomplete"

    label = "Google Alerts: " + urlparse(official_url).netloc.lower()
    result = build_and_send("🌍", title, official_url, description, label,
                            posted_titles, posted_keywords, posted_links, strict_fallback=True)
    if isinstance(result, _PreviewOpportunity):
        return "preview"
    if isinstance(result, _SkippedDuplicate):
        return "duplicate"
    if isinstance(result, _SkippedIrrelevant):
        return "filtered"
    if result.status_code != 200:
        return "retry"
    payload = result.json()
    if not payload.get("ok") or not payload.get("result", {}).get("message_id"):
        return "retry"
    if official_url not in posted_links:
        save_posted_link(official_url)
        posted_links.add(official_url)
    return "published"


def run_google_alerts(posted_links, posted_titles, posted_keywords, unresolved_social):
    queue = {} if ALERT_REPLAY else load_alert_queue()
    if ALERT_REPLAY:
        posted_links, posted_titles, posted_keywords = set(), set(), []
        load_alert_archive()
    batches = []
    for index, feed_url in enumerate([*GOOGLE_ALERT_FEEDS, FUNDSFORNGOS_RSS], 1):
        batch = {}
        label = "FundsforNGOs RSS" if feed_url == FUNDSFORNGOS_RSS else f"Google Alerts #{index}"
        collect_google_alert(feed_url, label, posted_links, batch)
        batches.append(deque(batch.items()))
    while any(batches):
        for batch in batches:
            if batch:
                url, item = batch.popleft()
                queued = queue.setdefault(url, item)
                if item.get("rss_html"):
                    queued["rss_html"] = item["rss_html"]
    if not ALERT_DRY_RUN:
        for slug, source in list(VERIFIED_FUNDSFORNGOS_SOURCES.items())[-3:]:
            recovery_key = "recovery:" + slug
            if recovery_key not in posted_links:
                queue.setdefault(recovery_key, {"title": slug.replace("-", " "), "snippet": "",
                                                "attempts": 0, "verified_source": source})
    if not queue:
        return
    save_alert_queue(queue)
    stats = {}
    published = 0
    pending = deque(queue)
    attempts = 0
    alerts_started = time.monotonic()
    while pending and published < GOOGLE_ALERTS_MAX_PER_RUN:
        if time.monotonic() - alerts_started > ALERT_RUN_BUDGET_SEC:
            print(f"[Google Alerts] Вичерпано {ALERT_RUN_BUDGET_SEC // 60} хв на чергу — "
                  f"решту ({len(pending)}) залишаю на наступний запуск")
            break
        if ALERT_DRY_RUN and attempts >= 30:
            break
        url = pending.popleft()
        attempts += 1
        item = queue[url]
        existing = set(queue) if ALERT_DRY_RUN else None
        item.setdefault("added", date.today().isoformat())
        age_days = (date.today() - date.fromisoformat(item["added"])).days
        try:
            if url in posted_links:
                status = "duplicate"
            elif not item.get("verified_source") and (
                    age_days >= ALERT_MAX_AGE_DAYS
                    or item.get("source_attempts", 0) >= ALERT_MAX_SOURCE_ATTEMPTS):
                status = "expired"
            elif _ai_quota_exhausted_this_run:
                # Денну квоту Groq вичерпано: кожен запис Alerts іде в
                # strict-режимі, тож без AI його однаково не можна
                # опублікувати. Не завантажуємо сторінки й не витрачаємо
                # спроби — запис просто чекає наступного запуску.
                if not stats.get("ai_quota"):
                    print("[Google Alerts] Квота Groq вичерпана — решту черги не обробляю до наступного запуску")
                stats["ai_quota"] = stats.get("ai_quota", 0) + 1
                continue
            else:
                status = process_alert_candidate(url, item, queue, posted_links, posted_titles, posted_keywords)
        except Exception as error:
            print(f"[Google Alerts] {type(error).__name__}: {item['title'][:100]}")
            status = "retry"
        if status == "expanded" and existing is not None:
            pending.extend(child for child in queue if child not in existing)
        stats[status] = stats.get(status, 0) + 1
        if status in {"published", "duplicate", "expanded", "excluded", "filtered", "preview", "expired"}:
            if not ALERT_DRY_RUN and url not in posted_links:
                save_posted_link(url)
                posted_links.add(url)
            del queue[url]
        else:
            item["attempts"] += 1
            item["last_status"] = status
            # Retried entries move behind untouched candidates.
            queue[url] = queue.pop(url)
            if status != item.get("source_status"):
                item["source_status"] = status
                item["source_attempts"] = 0
            if status.startswith("source_"):
                item["source_attempts"] = item.get("source_attempts", 0) + 1
            if (item.get("source_attempts", 0) >= 3 and not item.get("review_notified")
                    and alert_needs_source_review(item, status)):
                _alert_source_reviews.append((item["title"], item.get("verified_source", url),
                                              ALERT_REVIEW_REASONS[status]))
                item["review_notified"] = True
        published += status == "published"
        save_alert_queue(queue)
    print(f"[Google Alerts] Результати: {stats}; у черзі: {len(queue)}")


# ---------------------------------------------------------------------------
# OPPORTUNITIES RADAR (стипендії/стажування/фелоушипи, міжнародні)
# ---------------------------------------------------------------------------

def run_opportunities_radar(posted_links: set, posted_titles: set, posted_keywords: list) -> None:
    feed = feedparser.parse(OPPORTUNITIES_RADAR_RSS)
    if not feed.entries:
        print("[Opportunities Radar] Немає записів")
        return
    print(f"[Opportunities Radar] Знайдено {len(feed.entries)} записів")

    for entry in reversed(feed.entries):
        link = getattr(entry, "link", "")
        if not link or link in posted_links:
            continue

        raw_title = clean_html_description(getattr(entry, "title", "") or "")
        if is_excluded(raw_title):
            save_posted_link(link)
            posted_links.add(link)
            continue

        html = ""
        if getattr(entry, "content", None):
            html = entry.content[0].get("value", "")
        if not html:
            html = getattr(entry, "summary", "") or ""
        soup = BeautifulSoup(html, "html.parser") if html else None

        description = collect_paragraphs(soup, min_len=40) if soup else ""
        if not description:
            description = clean_html_description(html) or raw_title

        source_url, source_label = (find_original_source_link(soup, extra_skip_domains=("opportunitiesradar",))
                                     if soup else (None, None))
        if not source_url:
            source_url, source_label = link, "opportunitiesradar.com — джерело"

        try:
            resp = build_and_send("🌍", raw_title, source_url, description, source_label,
                                   posted_titles, posted_keywords, posted_links, strict_fallback=True)
            if resp.status_code == 200:
                save_posted_link(link)
                posted_links.add(link)
        except Exception as e:
            print(f"[Opportunities Radar] ERROR {link}: {e}")
        time.sleep(2)


# ---------------------------------------------------------------------------
# FUNDSFORNGOS.ORG — пряма стрічка (не тільки через Google Alerts)
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# ПОШУК ПЕРШОДЖЕРЕЛ: лише безкоштовні сервіси з автоматичним перемиканням
# ---------------------------------------------------------------------------
# Порядок = пріоритет. Кожен запуск бота починає з першого сервісу, тож
# коли його безкоштовна квота оновлюється, повернення на нього відбувається
# саме. Якщо сервіс відповідає "ліміт вичерпано" — у цьому прогоні бот
# переходить на наступний. Ключ сервісу, якого немає в Secrets, просто
# пропускається.
#
# Щоб не вигоряла місячна квота, пошук для черги Google Alerts має два
# обмеження: SEARCH_PER_RUN запитів за прогін і SEARCH_PER_DAY за добу
# (лічильник у search_usage.json). Результат пошуку кешується в записі
# черги (див. process_alert_candidate), тож той самий запис не шукається
# щогодини.

SEARCH_PER_RUN = 15
SEARCH_PER_DAY = 40
SEARCH_USAGE_FILE = "search_usage.json"
_search_exhausted = set()
_search_run_calls = 0
_search_usage = None


class _SearchQuotaError(Exception):
    pass


def _search_tavily(query: str, max_results: int = 8):
    key = os.getenv("TAVILY_API_KEY")
    resp = requests.post(
        "https://api.tavily.com/search",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        json={"query": query, "search_depth": "basic", "max_results": max_results},
        timeout=30,
    )
    if resp.status_code in {429, 432, 433}:
        raise _SearchQuotaError(f"HTTP {resp.status_code}")
    resp.raise_for_status()
    return [{"title": (r.get("title") or "").strip(), "url": (r.get("url") or "").strip(),
             "content": r.get("content") or ""} for r in resp.json().get("results", [])]


def _search_exa(query: str, max_results: int = 8):
    key = os.getenv("EXA_API_KEY")
    resp = requests.post(
        "https://api.exa.ai/search",
        headers={"x-api-key": key, "Content-Type": "application/json"},
        json={"query": query, "numResults": max_results,
              "contents": {"text": {"maxCharacters": 500}}},
        timeout=30,
    )
    if resp.status_code in {402, 429}:
        raise _SearchQuotaError(f"HTTP {resp.status_code}")
    resp.raise_for_status()
    return [{"title": (r.get("title") or "").strip(), "url": (r.get("url") or "").strip(),
             "content": r.get("text") or ""} for r in resp.json().get("results", [])]


def _search_tinyfish(query: str, max_results: int = 8):
    """TinyFish Search: безкоштовно до 12 000 запитів на добу (скидання о 00:00
    UTC), 30 запитів на хвилину, без картки. Ключ — у заголовку X-API-Key."""
    key = os.getenv("TINYFISH_API_KEY")
    time.sleep(2.2)  # ліміт 30 запитів/хв
    resp = requests.get(
        "https://api.search.tinyfish.ai",
        headers={"X-API-Key": key},
        params={"query": query},
        timeout=30,
    )
    if resp.status_code in {401, 402, 429}:
        raise _SearchQuotaError(f"HTTP {resp.status_code}")
    resp.raise_for_status()
    return [{"title": (r.get("title") or "").strip(), "url": (r.get("url") or "").strip(),
             "content": r.get("snippet") or ""} for r in resp.json().get("results", [])][:max_results]


# (назва, змінна ключа, функція, запитів за прогін, запитів за добу). Порядок =
# пріоритет: першим іде сервіс із найбільшою безкоштовною квотою; коли він
# вичерпаний чи недоступний — наступний. Бюджети окремі для кожного сервісу.
_SEARCH_PROVIDERS = (
    ("TinyFish", "TINYFISH_API_KEY", _search_tinyfish, 150, 1000),
    ("Tavily", "TAVILY_API_KEY", _search_tavily, SEARCH_PER_RUN, 30),
    ("Exa", "EXA_API_KEY", _search_exa, SEARCH_PER_RUN, SEARCH_PER_DAY),
)
_search_run_by = {}


def search_configured() -> bool:
    return any(os.getenv(p[1]) for p in _SEARCH_PROVIDERS)


def _load_search_usage() -> dict:
    global _search_usage
    if _search_usage is None:
        try:
            with open(SEARCH_USAGE_FILE, encoding="utf-8") as f:
                _search_usage = json.load(f)
        except (FileNotFoundError, ValueError):
            _search_usage = {}
        if _search_usage.get("date") != date.today().isoformat():
            _search_usage = {"date": date.today().isoformat(), "count": 0}
        if "by" not in _search_usage:
            # Старий формат (один спільний лічильник): розрахунок ішов через Exa,
            # бо Tavily вичерпаний, тож не даємо Exa «нові» 40 того ж дня.
            _search_usage["by"] = {"Exa": _search_usage.get("count", 0)} if _search_usage.get("count") else {}
    return _search_usage


def _save_search_usage() -> None:
    if ALERT_DRY_RUN:
        return
    with open(SEARCH_USAGE_FILE, "w", encoding="utf-8") as f:
        json.dump(_search_usage, f)


def web_search(query: str, purpose: str = "alerts", max_results: int = 8):
    """Повертає (results, performed). performed=False — пошук не виконувався
    (немає ключів / усі сервіси вичерпані / вичерпано денний чи прогонний
    бюджет кожного), тож відсутність результату НЕ означає "нічого не
    знайдено". purpose="discovery" не обмежується бюджетом черги Alerts.
    Бюджет (за прогін і за добу) ведеться окремо для кожного сервісу."""
    budgeted = purpose == "alerts"
    usage = _load_search_usage() if budgeted else None
    for name, env, fn, per_run, per_day in _SEARCH_PROVIDERS:
        if name in _search_exhausted or not os.getenv(env):
            continue
        if budgeted and (_search_run_by.get(name, 0) >= per_run
                         or usage["by"].get(name, 0) >= per_day):
            continue
        if budgeted:
            _search_run_by[name] = _search_run_by.get(name, 0) + 1
            usage["by"][name] = usage["by"].get(name, 0) + 1
            usage["count"] += 1
            _save_search_usage()
        try:
            return fn(query, max_results), True
        except _SearchQuotaError as e:
            _search_exhausted.add(name)
            print(f"[{name}] ліміт вичерпано ({e}); перемикаюсь на наступний пошуковий сервіс")
        except Exception as e:
            print(f"[{name}] ERROR '{query[:50]}': {e}")
    return [], False


_TRACKING_PARAMS = {"fbclid", "gclid", "mc_cid", "mc_eid", "ref", "ref_src", "igshid"}
_CALL_WORDS_RE = re.compile(
    r"\b(apply|application|applications|deadline|eligib\w*|submit\w*|call for|guidelines)\b|"
    r"заяв|реєстрац|подач|подання|дедлайн|кінцевий термін|крайній термін|умови участі|критері", re.I)
_GENERIC_TITLE_WORDS = {"grant", "grants", "fund", "funds", "funding", "call", "open", "applications", "application",
                        "program", "programme", "programs", "award", "awards", "fellowship", "launches", "announces",
                        "opportunity", "support", "with", "from", "that", "this", "for", "the", "and", "into"}


_WP_REST_POST_RE = re.compile(r"^(?P<base>.*?)/wp-json/wp/v2/(?:posts|pages|[\w\-]+)/(?P<id>\d+)/?$")


def clean_tracking_params(url: str) -> str:
    """Прибирає utm_*/fbclid/gclid тощо (напр. utm_source=chatgpt.com), щоб у пості
    не було службових міток і щоб одне посилання не рахувалось двічі. Сирий
    WordPress REST-ендпоінт (…/wp-json/wp/v2/posts/ID — пост 4284) перетворює на
    звичайну сторінку …/?p=ID, яка редіректить на нормальну адресу допису."""
    try:
        p = urlparse(url)
        m = _WP_REST_POST_RE.match(url.split("?")[0])
        if m:
            return f"{m.group('base')}/?p={m.group('id')}"
        p = p._replace(path=re.sub(r"/ref/\d+/?$", "/", p.path))  # реферальний хвіст /ref/78/
        url = urlunparse(p)
        if not p.query:
            return url
        q = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
             if not k.lower().startswith("utm_") and k.lower() not in _TRACKING_PARAMS]
        return urlunparse(p._replace(query=urlencode(q)))
    except Exception:
        return url


_ARTICLE_HOST_RE = re.compile(r"(consult|agency|agentur|media|journal|magazine|blog|news|press|times|digest|insight)", re.I)


def looks_like_article_url(url: str) -> bool:
    """Блог-стаття/новина консалтингової агенції чи медіа про грант, а не сторінка
    самого оголошення: у шляху /blog(s)/, /article(s)/, /stati/ або хост схожий на
    агенцію/медіа (consulting, agency, media, news…). Урядові/освітні домени не
    чіпаємо — у них /news/ часто і є офіційне оголошення."""
    p = urlparse(url)
    host = (p.hostname or "").lower()
    if host.endswith((".gov", ".gov.ua", ".edu", ".int", ".europa.eu")) or ".gov." in host:
        return False
    if re.search(r"/(blogs?|articles?|stati|stories|story|magazine|columns?|opinions?|features?|lifestyle|listings?)/", p.path.lower()):
        return True
    return bool(_ARTICLE_HOST_RE.search(host))


_FORM_HOST_RE = re.compile(r"(^|\.)(forms\.gle|typeform\.com|jotform\.com|airtable\.com|forms\.office\.com|forms\.cloud\.microsoft|forms\.microsoft\.com|forms\.fillout\.com|"
                           r"surveymonkey\.com|tally\.so|forms\.zohopublic\.com|kobotoolbox\.org|ee\.kobotoolbox\.org|ee\.humanitarianresponse\.info)$", re.I)


def is_weak_source_url(url: str) -> bool:
    """Посилання, яке не годиться як «першоджерело» допису: форма заявки (forms.gle,
    typeform… — пости 4069, 4073), агрегатор оголошень (wooloo — 4072), або сторінка
    зі старим роком у шляху (/2022/11/…, пост 4070 — минулорічна програма)."""
    p = urlparse(url)
    host = (p.hostname or "").lower()
    if _FORM_HOST_RE.search(host) or (host == "docs.google.com" and "/forms/" in p.path):
        return True
    if any(d in host for d in KNOWN_AGGREGATOR_DOMAINS):
        return True
    # Сторінки пагінації списків (допис 4719: arts.ca.gov/…/international/page/4) — каталог, не оголошення.
    if re.search(r"/page/\d+/?$", p.path.lower()):
        return True
    # Вакансійні/«університетські роботи» розділи (допис 4449: …/vacancies/7824/).
    if re.search(r"/(vacancies|vacancy|university-jobs|jobs?|careers)/", p.path.lower()):
        return True
    # Медіафайл із сервера Telegram-бота (допис 4392: controller.bot/media/files/…).
    if host.endswith("controller.bot") or "/media/files/" in p.path:
        return True
    # Соцмережі (пост 4290: instagram.com/p/…) — не першоджерело.
    if any(host == d or host.endswith("." + d) for d in SOCIAL_MEDIA_DOMAINS + ("threads.net", "threads.com", "youtu.be", "fb.me")):
        return True
    # Сторінка-список (тег/рубрика), а не конкретне оголошення (пост 4289: mon.gov.ua/tag/…),
    # і «сирий» REST-ендпоінт WordPress, який не відкривається як сторінка.
    if re.search(r"/(tags?|category|categories|topic|topics)/", p.path.lower()) or "/wp-json/" in p.path.lower():
        return True
    # Загальне правило для невідомих хостів: адреса сама каже, що це форма заявки
    # (/forms/, /form/, /apply-form, responsepage.aspx, /viewform), а не опис програми.
    path_q = (p.path + "?" + p.query).lower()
    if re.search(r"(/forms?/|/apply[-_]?form|/application[-_]?form|responsepage\.aspx|/viewform|/submit[-_]?form)", path_q):
        return True
    if re.search(r"/(accounts/)?(log-?in|sign-?in)/?$", p.path.lower()) or "kobotoolbox" in host:
        return True
    if re.match(r"forms?\d*\.", host):
        return True
    m = re.search(r"/(20\d\d)/(\d{1,2})/", p.path)
    if not m:
        return False
    if int(m.group(1)) < date.today().year - 1:
        return True
    # Новина/стаття з датою в шляху, старша за ~5 місяців (пост 4180: КПІ,
    # травень 2026) — майже напевно вже не актуальне оголошення.
    try:
        age = (date.today().year - int(m.group(1))) * 12 + date.today().month - int(m.group(2))
    except ValueError:
        return False
    return age >= 5


def _host_matches_title(url: str, title: str) -> bool:
    """Домен збігається з назвою організатора в заголовку (cureparkinsons.org.uk ↔
    «Cure Parkinson's»): ознака офіційного сайту, а не каталогу грантів."""
    host = (urlparse(url).hostname or "").lower().replace("www.", "")
    t = re.sub(r"[^a-zа-яіїєґ0-9]", "", (title or "").lower())
    # будь-яка значуща мітка домену (у т.ч. піддомен: hansenleadershipinstitute.awardsplatform.com)
    return any(len(p) >= 5 and p in t for p in host.split(".")[:-1])


def prefer_official_main(link: str, label: str, extras: list, title: str):
    """Основним посиланням має бути сторінка організатора. Якщо основне — каталог/
    агрегатор/стаття (пост 4075: dementiaresearcher.nihr.ac.uk замість
    cureparkinsons.org.uk), а серед додаткових є офіційніше, міняємо місцями;
    каталог не лишаємо зовсім."""
    extras = [e for e in (extras or []) if e.get("url") and e.get("label") and e["url"] != link]
    def weak(u):
        return is_weak_source_url(u) or looks_like_article_url(u)
    best = next((e for e in extras if _host_matches_title(e["url"], title)), None)
    if best is None and weak(link):
        best = next((e for e in extras if not weak(e["url"])), None)
    if best is not None and not _host_matches_title(link, title):
        rest = [e for e in extras if e is not best and not weak(e["url"])]
        return best["url"], best["label"], rest
    return link, label, extras


_CALL_SUBDOMAIN_RE = re.compile(r"^[a-z0-9-]*(call|apply|application|grants?|fstp|opencall|submission)[a-z0-9-]*\.[a-z0-9-]+\.", re.I)


def is_site_root(url: str) -> bool:
    p = urlparse(url)
    if p.path.strip("/") != "" or p.query:
        return False
    # Окремий піддомен під конкретний конкурс (dstorm-fstp-call1.evalato.com) —
    # це сторінка оголошення, а не головна сайту (допис 4427).
    if _CALL_SUBDOMAIN_RE.match((p.hostname or "").lower()):
        return False
    return True


def page_matches_call(page, title: str, url: str = "") -> bool:
    """Чи справді знайдена сторінка — про цей конкурс: у тексті є ознаки оголошення
    (заявка/дедлайн/умови) і достатня частина «значущих» слів заголовка.
    Захист від випадкових сторінок організації, загальних розділів і головних.
    Враховує: різні апострофи (пʼята/п'ята), різну мову заголовка й сторінки
    (укр. заголовок про DIV Fund ↔ англ. сторінка: порівнюємо латинські слова й
    числа), офіційні домени та домен, що збігається з назвою організатора."""
    if page is None:
        return False
    norm = lambda x: re.sub(r"[\u02bc'’`ʼ]", "", x.lower())
    text = norm(alert_official_text(page))
    t = norm(title)
    calls = {m.group(0).lower() for m in _CALL_WORDS_RE.finditer(text)}
    if len(calls) < 2:
        return False
    words = {w for w in re.findall(r"[a-zа-яіїєґ0-9]{4,}", t)} - _GENERIC_TITLE_WORDS
    if not words:
        return False
    cyr = lambda x: len(re.findall(r"[а-яіїєґ]", x))
    lat = lambda x: len(re.findall(r"[a-z]", x))
    cross_lang = (cyr(t) > lat(t)) != (cyr(text) > lat(text))
    if cross_lang:
        # різні мови: латинські слова (назви фондів/програм) і числа (суми, роки)
        toks = {w for w in re.findall(r"[a-z]{3,}", t)} - _GENERIC_TITLE_WORDS
        toks |= {re.sub(r"\D", "", n) for n in re.findall(r"\d[\d\s.,]*\d", t) if len(re.sub(r"\D", "", n)) >= 3}
        digits_text = re.sub(r"[\s.,]", "", text)
        if toks:
            # «The Invisible Life — Journalismfund Europe» ↔ epsenkaas.be (допис 4641):
            # рідкісні (≥8 літер) слова назви мають бути на сторінці всі.
            if any(len(w) >= 8 and w not in text for w in toks):
                return False
            hit = sum(1 for w in toks if w in text or (w.isdigit() and w in digits_text)) / len(toks)
            return hit >= 0.5
    hit = sum(1 for w in words if w in text) / len(words)
    host = (urlparse(url).hostname or "").lower() if url else ""
    trusted = bool(url) and (_host_matches_title(url, title) or any(
        z in host for z in (".gov", ".edu", ".europa.eu", ".int", ".org.ua", ".fund")))
    # Короткі назви (2–4 значущі слова): сторінка має містити їх усі. Інакше збіг двох
    # слів із трьох видає чужу подію за першоджерело (Winter Omics Hackathon ↔
    # Cambridge «Hackathon AI cancer omics», допис 4502).
    if 2 <= len(words) <= 4:
        return hit >= 1.0
    if any(len(w) >= 10 and re.fullmatch(r"[a-z]+", w) and w not in text for w in words):
        return False
    return hit >= (0.3 if trusted else 0.5)


_TG_MIRROR_HOSTS = ("tgch.nl", "tgstat", "telemetr", "tlgrm", "teleteka", "combot", "telegra.ph", "t.me",
                    "telegram.me", "tgram.io", "tg.i-c-a.su")


def search_source_candidates(title: str, limit: int = 1):
    """Пошук першоджерела по назві: до `limit` результатів не з агрегатора/соцмережі/
    дзеркала Telegram/службових доменів, чия назва помітно збігається зі словами
    заголовка. Повертає ([(url, label, snippet)], performed); performed=False означає,
    що пошук не виконувався (див. web_search)."""
    if not title:
        return [], False
    results, performed = web_search(title, purpose="alerts")
    if not performed:
        return [], False

    def words(t):
        return {w for w in re.findall(r"[a-zа-яіїєґ0-9]{4,}", t.lower())}
    wanted = words(title)
    out = []
    if not wanted:
        return out, True
    for r in results:
        url = r["url"]
        rtitle = r["title"]
        if not url or is_site_root(clean_tracking_params(url)):
            continue
        url = clean_tracking_params(url)
        netloc = urlparse(url).netloc.lower()
        if (any(d in netloc for d in KNOWN_AGGREGATOR_DOMAINS)
                or any(d in netloc for d in _TG_MIRROR_HOSTS)
                or any(d in netloc for d in ("developmentaid", "grantwatch", "devex", "opportunitydesk",
                                              "scholarshipdb", "mastersportal", "youtube.com", "reddit.com"))
                or is_social_media_url(url) or is_junk_source_url(url) or is_ai_chat_share_url(url)
                or is_weak_source_url(url)):
            continue
        overlap = len(wanted & words(rtitle + " " + r["content"][:300])) / len(wanted)
        if overlap >= 0.5:
            out.append((url, netloc.replace("www.", "") + " — джерело", r["content"]))
            if len(out) >= limit:
                break
    return out, True


def search_source(title: str):
    """Перший придатний результат пошуку: (url, label, snippet, performed)."""
    found, performed = search_source_candidates(title, 1)
    if not found:
        return None, None, None, performed
    url, label, snippet = found[0]
    return url, label, snippet, True


TG_SEARCH_MAX_PER_RUN = int(os.environ.get("TG_SEARCH_MAX_PER_RUN", "12"))
_tg_search_used = 0


def find_validated_source_by_search(title: str, text: str = ""):
    """Для поста TG-каналу без придатного першоджерела (лише форма/агрегатор/нічого):
    шукаємо сторінку організатора по заголовку й перевіряємо, що вона справді про цей
    конкурс (page_matches_call). Пробуємо до 3 результатів (дзеркала Telegram,
    агрегатори й форми вже відсіяні). Інакше (None, None) — тоді лишається пост каналу.
    Ліміт TG_SEARCH_MAX_PER_RUN пошуків за прогін, щоб не їсти квоту."""
    global _tg_search_used
    if _tg_search_used >= TG_SEARCH_MAX_PER_RUN or not title:
        return None, None
    if not re.search(r"грант|конкурс|програм|заявк|стипенд|дедлайн|фінансув|тренінг|навчан|семінар|хакатон|"
                     r"воркшоп|вебінар|школ[аиу]|курс|grant|call|apply|deadline|training|workshop|hackathon|seminar",
                     (title + " " + text[:400]).lower()):
        return None, None
    _tg_search_used += 1
    found, _performed = search_source_candidates(title[:200], limit=3)
    for url, label, _snippet in found:
        if is_weak_source_url(url) or re.search(r"chaszmin\.com\.ua|\.edu\.ua/", url):
            print(f"[TG-пошук] Вторинне джерело, пропускаю: {url[:100]}")
            continue
        page = fetch_html(url)
        if page_matches_call(page, title, url):
            print(f"[TG-пошук] Знайдено першоджерело: {url[:100]}")
            return url, label
        print(f"[TG-пошук] Сторінка не підтверджує пост, наступний кандидат: {url[:100]}")
    return None, None


# ---------------------------------------------------------------------------
# COLOSSAL (щомісячна збірка можливостей для митців)
# ---------------------------------------------------------------------------


def process_colossal_digest(digest_url: str, posted_links: set,
                             posted_titles: set, posted_keywords: list) -> None:
    """thisiscolossal.com публікує раз на місяць статтю-збірку можливостей
    для митців. На відміну від fundsforngos.org, тут заголовок кожного
    пункту вже сам є посиланням на офіційний сайт — окремий "стрибок"
    за першоджерелом не потрібен, воно вже є."""
    page = fetch_html(digest_url)
    if not page:
        print(f"[Colossal] Не вдалось завантажити збірку: {digest_url}")
        return

    items_found = 0
    for p in page.find_all(["p", "li"]):
        strong = p.find("strong")
        if not strong:
            continue
        a = strong.find("a", href=True)
        if not a:
            continue

        item_url = a["href"].strip()
        netloc = urlparse(item_url).netloc.lower()
        if not netloc or "thisiscolossal" in netloc or is_social_media_url(item_url):
            continue
        if item_url in posted_links:
            continue

        title = a.get_text(strip=True)
        full_text = p.get_text(" ", strip=True)
        deadline_match = re.search(r"Deadline[:\s]*(.+)", full_text, re.IGNORECASE)
        deadline_hint = deadline_match.group(1).strip().rstrip(".") if deadline_match else ""

        if is_excluded(title) or is_excluded(full_text):
            save_posted_link(item_url)
            posted_links.add(item_url)
            continue

        items_found += 1
        source_label = netloc.replace("www.", "") + " — джерело"
        try:
            resp = build_and_send("🎨", title, item_url, full_text, source_label,
                                   posted_titles, posted_keywords, posted_links,
                                   deadline_hint=deadline_hint, strict_fallback=True)
            if resp.status_code == 200:
                save_posted_link(item_url)
                posted_links.add(item_url)
        except Exception as e:
            print(f"[Colossal] ERROR {item_url}: {e}")
        time.sleep(2)

    print(f"[Colossal] Розібрано нових пунктів зі збірки: {items_found}")


def run_colossal(posted_links: set, posted_titles: set, posted_keywords: list) -> None:
    feed = feedparser.parse(COLOSSAL_RSS)
    if not feed.entries:
        print("[Colossal] Немає записів")
        return

    for entry in feed.entries:
        link = getattr(entry, "link", "")
        if not link or link in posted_links:
            continue
        categories = [t.get("term", "").lower() for t in getattr(entry, "tags", [])]
        if "opportunities" not in categories:
            continue  # це не щомісячна збірка можливостей, а звичайна стаття Colossal
        print(f"[Colossal] Знайдено нову збірку можливостей: {link}")
        process_colossal_digest(link, posted_links, posted_titles, posted_keywords)
        save_posted_link(link)
        posted_links.add(link)


# ---------------------------------------------------------------------------
# HYPERALLERGIC (щомісячна безкоштовна збірка можливостей для митців)
# ---------------------------------------------------------------------------

def process_trailing_link_digest(digest_url: str, own_domain: str, log_label: str,
                                  posted_links: set, posted_titles: set,
                                  posted_keywords: list) -> None:
    """Спільний розбір для дайджестів, де посилання не в заголовку, а
    ОСТАННІМ у абзаці (Hyperallergic, Impact Funding на Substack тощо)."""
    page = fetch_html(digest_url)
    if not page:
        print(f"[{log_label}] Не вдалось завантажити збірку: {digest_url}")
        return

    items_found = 0
    for p in page.find_all(["p", "li"]):
        strong = p.find("strong")
        if not strong:
            continue
        links = p.find_all("a", href=True)
        if not links:
            continue

        item_url = links[-1]["href"].strip()
        # Скорочувачі посилань (bit.ly тощо) розкриваємо до справжнього
        # домену — інакше джерело показує "bit.ly", а не реальний сайт.
        netloc = urlparse(item_url).netloc.lower()
        if any(s in netloc for s in ("bit.ly", "tinyurl.com", "goo.gl", "t.co", "ow.ly")):
            try:
                resolved = requests.head(item_url, allow_redirects=True, timeout=10)
                item_url = resolved.url
                netloc = urlparse(item_url).netloc.lower()
            except Exception:
                pass
        if not netloc or own_domain in netloc or is_social_media_url(item_url):
            continue
        if item_url in posted_links:
            continue

        title = strong.get_text(strip=True)
        full_text = p.get_text(" ", strip=True)
        deadline_match = re.search(r"Deadline[:\s]*([^|]+)", full_text, re.IGNORECASE)
        deadline_hint = deadline_match.group(1).strip().rstrip(".") if deadline_match else ""

        if is_excluded(title) or is_excluded(full_text):
            save_posted_link(item_url)
            posted_links.add(item_url)
            continue

        items_found += 1
        source_label = netloc.replace("www.", "") + " — джерело"
        try:
            resp = build_and_send("🎨", title, item_url, full_text, source_label,
                                   posted_titles, posted_keywords, posted_links,
                                   deadline_hint=deadline_hint, strict_fallback=True)
            if resp.status_code == 200:
                save_posted_link(item_url)
                posted_links.add(item_url)
        except Exception as e:
            print(f"[{log_label}] ERROR {item_url}: {e}")
        time.sleep(2)

    print(f"[{log_label}] Розібрано нових пунктів зі збірки: {items_found}")


def run_hyperallergic(posted_links: set, posted_titles: set, posted_keywords: list) -> None:
    feed = feedparser.parse(HYPERALLERGIC_RSS)
    if not feed.entries:
        print("[Hyperallergic] Немає записів")
        return

    for entry in feed.entries:
        link = getattr(entry, "link", "")
        if not link or link in posted_links:
            continue
        categories = [t.get("term", "").lower() for t in getattr(entry, "tags", [])]
        if "opportunities" not in categories:
            continue
        print(f"[Hyperallergic] Знайдено нову збірку можливостей: {link}")
        process_trailing_link_digest(link, "hyperallergic", "Hyperallergic",
                                      posted_links, posted_titles, posted_keywords)
        save_posted_link(link)
        posted_links.add(link)


# ---------------------------------------------------------------------------
# IMPACT FUNDING (Substack, платний — лише ~4 з 39 позицій доступні
# безкоштовно на кожен випуск, решта за paywall)
# ---------------------------------------------------------------------------

def run_impactfunding(posted_links: set, posted_titles: set, posted_keywords: list) -> None:
    feed = feedparser.parse(IMPACTFUNDING_RSS)
    if not feed.entries:
        print("[Impact Funding] Немає записів")
        return

    for entry in feed.entries:
        link = getattr(entry, "link", "")
        if not link or link in posted_links:
            continue
        print(f"[Impact Funding] Знайдено новий випуск: {link}")
        process_trailing_link_digest(link, "impactfunding.substack.com", "Impact Funding",
                                      posted_links, posted_titles, posted_keywords)
        save_posted_link(link)
        posted_links.add(link)


# ---------------------------------------------------------------------------
# MONITOR WOLYNSKI (польсько-українські гранти/конкурси)
# ---------------------------------------------------------------------------

def run_monitor_wolynski(posted_links: set, posted_titles: set, posted_keywords: list) -> None:
    page = fetch_html(MONITOR_WOLYNSKI_URL)
    if not page:
        print("[Monitor Wolynski] Не вдалось завантажити категорію")
        return

    seen_urls, items = set(), []
    for a in page.find_all("a", href=True):
        href = a["href"]
        if not re.search(r"/uk/news/\d+-", href):
            continue
        full_url = href if href.startswith("http") else "https://monitorwolynski.com" + href
        text = a.get_text(strip=True)
        if not text or full_url in seen_urls:
            continue
        seen_urls.add(full_url)
        items.append((text, full_url))

    print(f"[Monitor Wolynski] Знайдено {len(items)} записів на сторінці")

    already_posted = skipped_by_title = new_processed = 0
    for title, link in items:
        if link in posted_links:
            already_posted += 1
            continue
        if is_excluded(title):
            skipped_by_title += 1
            print(f"[Monitor Wolynski] Skipped by title: {title[:60]}")
            save_posted_link(link)
            posted_links.add(link)
            continue

        new_processed += 1
        article_page = fetch_html(link)
        description = collect_paragraphs(article_page, min_len=40) if article_page else title
        if not description:
            description = title

        source_url, source_label = (find_original_source_link(article_page, extra_skip_domains=("monitorwolynski", "monitor-press"))
                                     if article_page else (None, None))
        # Головна сторінка чужого сайту (monitor-press.info/uk, допис 4516) — не першоджерело
        if source_url and is_site_root(source_url):
            print(f"[Monitor Wolynski] Знайдене «джерело» — головна сторінка, відкидаю: {source_url[:80]}")
            source_url = None
        if not source_url:
            source_url, source_label = find_validated_source_by_search(title, description)
        if not source_url:
            print(f"[Monitor Wolynski] Skipped (не знайдено першоджерело, лише стаття медіа): {title[:60]}")
            save_posted_link(link)
            posted_links.add(link)
            continue

        try:
            resp = build_and_send("🎓", title, source_url, description, source_label,
                                   posted_titles, posted_keywords, posted_links, strict_fallback=True,
                                   require_opportunity_words=True)
            if resp.status_code == 200:
                save_posted_link(link)
                posted_links.add(link)
        except Exception as e:
            print(f"[Monitor Wolynski] ERROR {link}: {e}")

    print(f"[Monitor Wolynski] Підсумок: {new_processed} нових оброблено, "
          f"{already_posted} вже було раніше, {skipped_by_title} відфільтровано за заголовком")


def run_granthub(posted_links: set, posted_titles: set, posted_keywords: list) -> None:
    """granthub.org.ua/granty — український каталог грантів із власною
    редакцією ("Перевірено редакцією"), структурованими полями (сума,
    дедлайн, аудиторія, регіон) і посиланням "Перейти до конкурсу" на
    кожній сторінці гранту. Як і fundsforngos/chaszmin, сам є вторинним
    джерелом: "Перейти до конкурсу" іноді веде не напряму на донора, а
    на пост у Telegram-каналі (напр. @grantovyphishky, який ми й так
    моніторимо) — тому так само шукаємо справжнє першоджерело.
    Список на сайті підвантажується частково через JS ("Підвантажити
    ще") — беремо лише те, що є в початковому HTML (~30 записів)."""
    page = fetch_html(GRANTHUB_LIST_URL)
    if not page:
        print("[GrantHub] Не вдалось завантажити список")
        return

    title_links = page.select("h3 a[href*='/granty/']")
    if not title_links:
        # Запасний варіант, якщо верстка сайту зміниться і заголовки
        # більше не будуть у <h3> — краще ширший пошук, ніж нічого.
        title_links = [a for a in page.find_all("a", href=True) if "/granty/" in a["href"]]

    seen_urls, items = set(), []
    for a in title_links:
        href = a["href"]
        if href.rstrip("/").endswith("/granty"):
            continue  # це саме посилання на список, не на конкретний грант
        full_url = href if href.startswith("http") else "https://granthub.org.ua" + href
        text = a.get_text(strip=True)
        if not text or full_url in seen_urls:
            continue
        seen_urls.add(full_url)
        items.append((text, full_url))

    print(f"[GrantHub] Знайдено {len(items)} записів на сторінці")

    already_posted = skipped_by_title = new_processed = 0
    for title, link in items:
        if link in posted_links:
            already_posted += 1
            continue
        if is_excluded(title):
            skipped_by_title += 1
            print(f"[GrantHub] Skipped by title: {title[:60]}")
            save_posted_link(link)
            posted_links.add(link)
            continue

        new_processed += 1
        detail_page = fetch_html(link)
        description = collect_paragraphs(detail_page, min_len=40) if detail_page else title
        if not description:
            description = title

        source_url, source_label = (find_original_source_link(detail_page, extra_skip_domains=("granthub",))
                                     if detail_page else (None, None))
        if not source_url:
            source_url, source_label = link, "GrantHub — джерело"

        try:
            resp = build_and_send("📋", title, source_url, description, source_label,
                                   posted_titles, posted_keywords, posted_links, strict_fallback=True,
                                   template_fallback=True)
            if resp.status_code == 200:
                save_posted_link(link)
                posted_links.add(link)
                if source_url != link:
                    save_posted_link(source_url)
                    posted_links.add(source_url)
        except Exception as e:
            print(f"[GrantHub] ERROR {link}: {e}")

    print(f"[GrantHub] Підсумок: {new_processed} нових оброблено, "
          f"{already_posted} вже було раніше, {skipped_by_title} відфільтровано за заголовком")


UKR_NGO_LIST_URL = "https://ukr.ngo/grants"
UKR_NGO_PAGES = 2            # найновіше зверху; глибше сенсу немає
UKR_NGO_MAX_PER_RUN = 8      # ліміт нових записів за прогін (квота AI/пошуку)


def run_ukr_ngo(posted_links: set, posted_titles: set, posted_keywords: list) -> None:
    """ukr.ngo/grants — український каталог (агрегатор): усі записи про Україну, з донором і
    дедлайном. Сам не є першоджерелом, а «Перейти до гранту» веде на інший агрегатор
    (granthub) чи лише на головну донора. Тому беремо його як джерело КАНДИДАТІВ:
    офіційну сторінку конкурсу шукаємо пошуком із перевіркою збігу; не знайшли — пропускаємо.
    Посилання на ukr.ngo і granthub у допис не потрапляє."""
    items, seen = [], set()
    for n in range(1, UKR_NGO_PAGES + 1):
        page = fetch_html(UKR_NGO_LIST_URL if n == 1 else f"{UKR_NGO_LIST_URL}?page={n}")
        if not page:
            if n == 1:
                print("[ukr.ngo] Не вдалось завантажити список")
                return
            break
        for a in page.find_all("a", href=True):
            href = a["href"]
            if not re.match(r"^(https://ukr\.ngo)?/grants/[^/?#]+/?$", href):
                continue
            full = href if href.startswith("http") else "https://ukr.ngo" + href
            text = a.get_text(" ", strip=True)
            if len(text) < 12 or full in seen:
                continue
            seen.add(full)
            items.append((text, full))
    print(f"[ukr.ngo] Знайдено {len(items)} записів")

    new_processed = already = excluded = nosrc = 0
    for title, link in items:
        if link in posted_links:
            already += 1
            continue
        if is_excluded(title):
            excluded += 1
            save_posted_link(link)
            posted_links.add(link)
            continue
        if new_processed >= UKR_NGO_MAX_PER_RUN:
            break
        new_processed += 1
        detail = fetch_html(link)
        description = collect_paragraphs(detail, min_len=40) if detail else title
        description = description or title

        # 1) прямі зовнішні посилання зі сторінки (крім агрегаторів і головних сторінок)
        source_url, source_label = (find_original_source_link(
            detail, extra_skip_domains=("ukr.ngo", "granthub")) if detail else (None, None))
        if source_url and (is_site_root(source_url) or is_weak_source_url(source_url)):
            source_url = None
        # 2) інакше — пошук офіційної сторінки з перевіркою збігу
        if not source_url:
            source_url, source_label = find_validated_source_by_search(title, description)
        if not source_url:
            nosrc += 1
            print(f"[ukr.ngo] Skipped (не знайдено першоджерело): {title[:60]}")
            save_posted_link(link)
            posted_links.add(link)
            continue
        try:
            resp = build_and_send("📋", title, source_url, description, source_label or "ukr.ngo — джерело",
                                   posted_titles, posted_keywords, posted_links, strict_fallback=False,
                                   template_fallback=True)
            if resp.status_code == 200:
                save_posted_link(link)
                posted_links.add(link)
                if source_url != link:
                    save_posted_link(source_url)
                    posted_links.add(source_url)
        except Exception as e:
            print(f"[ukr.ngo] ERROR {link}: {e}")
    print(f"[ukr.ngo] Підсумок: {new_processed} нових оброблено, {already} вже було, "
          f"{excluded} відфільтровано за заголовком, {nosrc} без першоджерела")


EAP_FELLOW_URL = "https://eapcivilsociety.eu/news/fellowships-news"
EAP_FELLOW_MAX_PER_RUN = 3
_EAP_CALL_RE = re.compile(r"\b(call for|open call|apply|applications?|deadline|now open|fellowship 20\d\d)\b", re.I)
_EAP_NOT_CALL_RE = re.compile(r"\b(recording|info session|webinar|story|stories|meet |interview|alumni|reflections?|highlights?)\b", re.I)


def run_eap_fellowships(posted_links: set, posted_titles: set, posted_keywords: list) -> None:
    """eapcivilsociety.eu/news/fellowships-news — новини стипендійної програми ЄС для країн
    Східного партнерства (вкл. Україну). Більшість матеріалів — історії стипендіатів, тому
    беремо лише записи, схожі на відкритий конкурс. Першоджерело: зовнішнє посилання зі
    сторінки, інакше сама сторінка оператора програми (вона перша сторона), якщо там є дедлайн."""
    page = fetch_html(EAP_FELLOW_URL)
    if not page:
        print("[EAP fellowships] Не вдалось завантажити список")
        return
    best = {}
    for a in page.find_all("a", href=True):
        h = a["href"]
        if "/news/fellowships-news/" not in h or not h.endswith(".html"):
            continue
        full = h if h.startswith("http") else "https://eapcivilsociety.eu" + h
        t = a.get_text(" ", strip=True)
        if len(t) > len(best.get(full, "")):
            best[full] = t
    print(f"[EAP fellowships] Знайдено {len(best)} записів")
    done = 0
    for link, title in best.items():
        if link in posted_links:
            continue
        if done >= EAP_FELLOW_MAX_PER_RUN:
            break
        if len(title) < 15 or _EAP_NOT_CALL_RE.search(title) or is_excluded(title):
            save_posted_link(link)
            posted_links.add(link)
            continue
        detail = fetch_html(link)
        description = collect_paragraphs(detail, min_len=40) if detail else ""
        if not _EAP_CALL_RE.search(f"{title} {description}"):
            save_posted_link(link)
            posted_links.add(link)
            continue
        done += 1
        source_url, source_label = (find_original_source_link(
            detail, extra_skip_domains=("eapcivilsociety.eu",)) if detail else (None, None))
        if source_url and (is_site_root(source_url) or is_weak_source_url(source_url)):
            source_url = None
        if not source_url:
            if not re.search(r"deadline|apply by|application", description, re.I):
                print(f"[EAP fellowships] Skipped (без дедлайну/джерела): {title[:60]}")
                save_posted_link(link)
                posted_links.add(link)
                continue
            source_url, source_label = link, "EaP Civil Society Facility"
        try:
            resp = build_and_send("🎓", title, source_url, description or title,
                                   source_label or "EaP Civil Society Facility",
                                   posted_titles, posted_keywords, posted_links,
                                   strict_fallback=False, template_fallback=True)
            if resp.status_code == 200:
                save_posted_link(link)
                posted_links.add(link)
                if source_url != link:
                    save_posted_link(source_url)
                    posted_links.add(source_url)
        except Exception as e:
            print(f"[EAP fellowships] ERROR {link}: {e}")
    print(f"[EAP fellowships] Підсумок: {done} оброблено")


def run_cascade_funding(posted_links: set, posted_titles: set, posted_keywords: list) -> None:
    """cascadefunding.eu — агрегатор відкритих конкурсів каскадного
    (sub-grant) фінансування в ЄС. Сторінка конкурсу /open-call/<slug>/ має
    повний текст (сума, дедлайн, хто може подаватись, посилання на подачу).
    Список на /open-calls/ у початковому HTML показує лише вибрані, решту
    підвантажує JS, тому додатково читаємо sitemap WordPress. Усі знайдені
    URL логуються — за першим запуском видно, що саме віддає сайт."""
    urls = []

    def collect(page):
        if not page:
            return
        for a in page.find_all("a", href=True):
            h = a["href"]
            if "/open-call/" in h and "/open-calls" not in h:
                urls.append(h if h.startswith("http") else CASCADE_BASE + h)
        for loc in page.find_all("loc"):
            h = loc.get_text(strip=True)
            if "/open-call/" in h and "/open-calls" not in h:
                urls.append(h)

    list_page = fetch_html(CASCADE_LIST_URL)
    collect(list_page)
    # Повний список (~50 конкурсів) підвантажується скриптом сторінки, а в
    # початковому HTML лише 2 вибрані. 1) Логуємо ajax/REST-адреси зі сторінки —
    # за ними видно, звідки сайт бере список. 2) Пробуємо стандартний
    # WordPress REST для типу запису open-call.
    if list_page is not None:
        html = str(list_page)
        hints = sorted(set(re.findall(r"https?:[\\/]+[^\"'\s<>]*?(?:admin-ajax\.php|wp-json[^\"'\s<>]*)", html)))[:8]
        acts = sorted(set(re.findall(r"[\"']action[\"']\s*:\s*[\"']([\w\-]+)[\"']", html)))[:8]
        print(f"[Cascade Funding] ajax/REST-підказки зі сторінки: {hints}; action: {acts}")
    # Сайт має власний REST-простір wcc/v1 — читаємо його маршрути й пробуємо
    # ті, що схожі на список конкурсів (без параметрів у шляху).
    try:
        rr = requests.get(f"{CASCADE_BASE}/wp-json/wcc/v1", timeout=30, headers={"User-Agent": "Mozilla/5.0"})
        routes = list((rr.json().get("routes") or {}).keys()) if rr.status_code == 200 else []
        print(f"[Cascade Funding] wcc/v1 маршрути (HTTP {rr.status_code}): {routes[:15]}")
        for route in routes:
            if "(?P" in route or not re.search(r"call|open|grant|list|search", route):
                continue
            rg = requests.get(CASCADE_BASE + "/wp-json" + route, params={"per_page": 100},
                              timeout=30, headers={"User-Agent": "Mozilla/5.0"})
            found = re.findall(r"https?:\\?/\\?/cascadefunding\.eu\\?/open-call\\?/[\w\-]+\\?/?", rg.text)
            found = [f.replace("\\/", "/") for f in found]
            print(f"[Cascade Funding] {route}: HTTP {rg.status_code}, посилань на конкурси: {len(set(found))}")
            urls.extend(found)
    except Exception as e:
        print(f"[Cascade Funding] wcc/v1: {type(e).__name__}")
    for rest in ("open-call", "open_call", "open-calls", "calls"):
        try:
            r = requests.get(f"{CASCADE_BASE}/wp-json/wp/v2/{rest}", params={"per_page": 100, "_fields": "link"},
                             timeout=30, headers={"User-Agent": "Mozilla/5.0"})
            if r.status_code == 200 and isinstance(r.json(), list):
                got = [x.get("link") for x in r.json() if isinstance(x, dict) and x.get("link")]
                print(f"[Cascade Funding] REST wp/v2/{rest}: {len(got)} записів")
                urls.extend(got)
                if got:
                    break
            else:
                print(f"[Cascade Funding] REST wp/v2/{rest}: HTTP {r.status_code}")
        except Exception as e:
            print(f"[Cascade Funding] REST wp/v2/{rest}: {type(e).__name__}")
    for sm in (CASCADE_BASE + "/wp-sitemap.xml", CASCADE_BASE + "/sitemap_index.xml", CASCADE_BASE + "/sitemap.xml"):
        idx = fetch_html(sm)
        if not idx:
            continue
        subs = [l.get_text(strip=True) for l in idx.find_all("loc")]
        if not subs:
            continue
        found_before = len(urls)
        collect(idx)
        for sub in subs:
            if sub.endswith(".xml") and "open-call" in sub:
                collect(fetch_html(sub))
        if len(urls) > found_before:
            break

    # Ручні посилання: сторінки конкурсів, яких бот сам не бачить (список на
    # сайті підвантажується скриптом). Додавайте URL по одному в рядок.
    try:
        with open("cascade_seed_urls.txt", encoding="utf-8") as f:
            urls.extend(l.strip() for l in f if l.strip().startswith("http"))
    except FileNotFoundError:
        pass

    seen, items = set(), []
    for u in urls:
        u = u.split("#")[0].rstrip("/") + "/"
        if u not in seen and u.rstrip("/").split("/")[-1] != "open-call":
            seen.add(u)
            items.append(u)
    print(f"[Cascade Funding] Знайдено {len(items)} сторінок конкурсів")

    already = processed = 0
    for link in items:
        if link in posted_links:
            already += 1
            continue
        if processed >= CASCADE_MAX_PER_RUN:
            break
        detail = fetch_html(link)
        if not detail:
            continue
        h1 = detail.find("h1")
        title = h1.get_text(" ", strip=True) if h1 else link.rstrip("/").split("/")[-1].replace("-", " ")
        if is_excluded(title):
            save_posted_link(link)
            posted_links.add(link)
            continue
        description = collect_paragraphs(detail, min_len=40) or title
        # Дедлайн і сума стоять у «картці» (поле Closes, Max funding), а не в
        # абзацах — без них допис виходив без дедлайну. Формат дати dd/mm/yyyy.
        page_text = detail.get_text(" ", strip=True)
        facts = []
        mc = re.search(r"Closes\s*:?\s*(\d{1,2})/(\d{1,2})/(\d{4})", page_text)
        if mc:
            facts.append(f"Дедлайн подання: {int(mc.group(1)):02d}.{int(mc.group(2)):02d}.{mc.group(3)}.")
        mm = re.search(r"Max funding per project\s*:?\s*([\d.,\s]+€)", page_text, re.IGNORECASE)
        if mm:
            facts.append(f"Максимальне фінансування на проєкт: {mm.group(1).strip()}.")
        if facts:
            description = " ".join(facts) + "\n\n" + description
        # Посилання на подачу (кнопка Apply / платформа) важливіше за сайт організатора.
        source_url = source_label = None
        for a in detail.find_all("a", href=True):
            href = a["href"]
            if (re.search(r"apply|submit|application", a.get_text(" ", strip=True), re.IGNORECASE)
                    and href.startswith("http") and "cascadefunding" not in href
                    and not is_social_media_url(href) and not is_junk_source_url(href)):
                source_url = href
                source_label = urlparse(href).netloc.replace("www.", "") + " — подача заявки"
                break
        if not source_url:
            source_url, source_label = find_original_source_link(detail, extra_skip_domains=("cascadefunding",))
        if not source_url:
            source_url, source_label = link, "Cascade Funding Hub — джерело"
        processed += 1
        try:
            resp = build_and_send("🇪🇺", title, source_url, description, source_label,
                                   posted_titles, posted_keywords, posted_links, strict_fallback=True)
            if resp.status_code == 200:
                save_posted_link(link)
                posted_links.add(link)
                if source_url != link:
                    save_posted_link(source_url)
                    posted_links.add(source_url)
        except Exception as e:
            print(f"[Cascade Funding] ERROR {link}: {e}")
    print(f"[Cascade Funding] Підсумок: {processed} оброблено, {already} вже було раніше")


def _should_run_ai_discovery() -> bool:
    """Раз на добу за UTC-датою. Стан зберігається у файлі, який
    комітиться в репозиторій разом із posted_links.txt — так само, як
    дедуп-списки, він переживає між прогонами GitHub Actions."""
    from datetime import datetime, timezone
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    try:
        with open(AI_DISCOVERY_STATE_FILE, encoding="utf-8") as f:
            last_run = f.read().strip()
    except FileNotFoundError:
        last_run = ""
    return last_run != today


def _mark_ai_discovery_ran() -> None:
    from datetime import datetime, timezone
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    with open(AI_DISCOVERY_STATE_FILE, "w", encoding="utf-8") as f:
        f.write(today)


# ── EU Funding & Tenders Portal (SEDIA) + моніторинг сторінок донорів ──────
EU_PORTAL_SEARCH_URL = "https://api.tech.ec.europa.eu/search-api/prod/rest/search"
EU_PORTAL_TOPIC_URL = ("https://ec.europa.eu/info/funding-tenders/opportunities/"
                       "portal/screen/opportunities/topic-details/")
EU_PORTAL_MAX_PER_RUN = 8
# Програми, релевантні для НУО/культури/освіти/молоді (префікс identifier).
# Лише програми, де заявниками реально бувають НУО/митці/молодь/школи.
# DIGITAL, Horizon-кластери, AMIF, UCPM — переважно консорціуми університетів
# і компаній зі складними умовами: розпливчастий допис з них шкодить.
EU_PORTAL_PROGRAMMES = ("ERASMUS", "CREA", "CERV", "LIFE", "MSCA", "ESC", "EUROPE-CREATIVE")
DONOR_MAX_PER_RUN = 10
DONOR_MAX_PER_DONOR = 3
DONOR_PAGES = [
    # (назва, сторінка зі списком, мітка, маска URL деталі (regex))
    ("Український інститут", "https://ui.org.ua/en/", r"open-call"),
    ("Вишеградський фонд", "https://www.visegradfund.org/apply/grants/", r"/apply/grants/[\w\-]+|/apply/"),
    ("EEA & Norway Grants", "https://eeagrants.org/archive?type=open-call", r"/open-call|/archive/"),
    ("NED", "https://www.ned.org/apply-for-grant/", r"grant|apply|funding"),
    ("UNDEF", "https://www.un.org/democracyfund/en/apply-for-funding", r"apply|funding|call"),
    ("EU Neighbours East", "https://euneighbourseast.eu/opportunities/", r"/opportunit|/news/|call|grant"),
    ("British Council Ukraine", "https://www.britishcouncil.org.ua/en/programmes/", r"programme|grant|call|fund"),
    ("UN Women (Європа і Центральна Азія)", "https://eca.unwomen.org/en/programme-implementation", r"/programme-implementation/\d{4}/"),
    ("UN Women Ukraine", "https://ukraine.unwomen.org/en/stories/oholoshennya", r"/stories/(oholoshennya|novyny)/"),
    ("IOM Ukraine", "https://ukraine.iom.int/", r"call|apply|grant|partner|invites|application"),
    ("Рада Європи — Київ", "https://www.coe.int/uk/web/kyiv/-/call-for-proposals-grants", None),
    # pattern=None: сама сторінка є оголошенням/програмою з постійним прийомом
    ("Вишеградський фонд — Visegrad Grants", "https://www.visegradfund.org/visegrad-grants-apply", None),
    ("Вишеградський фонд — Visegrad+ Grants", "https://www.visegradfund.org/visegrad-plus-grants-apply", None),
    ("Вишеградський фонд — Strategic Grants", "https://www.visegradfund.org/strategic-grants-apply", None),
    ("Фонд польської науки — FOR UKRAINE", "https://bip.fnp.org.pl/component/fnp_programs/program/for-ukraine", None),
]
# Топіки порталу, адресовані іншим регіонам світу: для України не підходять.
_EU_NON_UA_REGION_RE = re.compile(
    r"africa|mediterranean|maghreb|middle east|gulf|asia|pacific|caribbean|latin america|"
    r"western balkans|sub-saharan|indo-pacific|\bacp\b|south[- ]east|central america|andean", re.IGNORECASE)
# Не конкурси для НУО: хартії, акредитації, експерти, закупівлі.
_EU_NOT_CALL_RE = re.compile(
    r"charter|accreditation|quality label|expert|evaluator|procurement|tender|"
    r"films on the move|mini-slate|label\b", re.IGNORECASE)
# Програми, до яких Україна асоційована (її організації подаються нарівні з ЄС):
# Creative Europe, MSCA (Horizon Europe), CERV. В інших (LIFE, ESC, Erasmus+ поза
# capacity building) публікуємо лише коли Україна прямо названа в тексті топіка.
_EU_UA_ASSOCIATED_PREFIXES = ("CREA", "EUROPE-CREATIVE", "MSCA", "CERV")


def _eu_portal_ukraine_ok(ident: str, text: str) -> bool:
    up = ident.upper()
    if up.startswith(_EU_UA_ASSOCIATED_PREFIXES):
        return True
    if re.search(r"ukrain", text, re.IGNORECASE):
        return True
    return up.startswith("ERASMUS") and "-CB-" in up  # capacity building: відкрито для країн-партнерів


_EU_UA_OK_RE = re.compile(r"ukrain|eastern partnership|neighbourhood east|eastern neighbour", re.IGNORECASE)
_DONOR_ANCHOR_RE = re.compile(
    r"call for|open call|grant|funding|apply|application|proposal|fellowship|scholarship|"
    r"конкурс|грант|заявк|стипенд|фінансув|підтримк", re.IGNORECASE)


def _eu_portal_value(meta: dict, key: str) -> str:
    """Поля SEDIA повертає як списки рядків — беремо перше непорожнє."""
    v = (meta or {}).get(key)
    if isinstance(v, list):
        v = next((x for x in v if x), "")
    return str(v or "").strip()


def run_eu_funding_portal(posted_links: set, posted_titles: set, posted_keywords: list) -> None:
    """EU Funding & Tenders Portal — публічний пошуковий API (без ключа).
    Беремо відкриті/майбутні топіки програм ЄС 2021–2027. Формат запиту й
    відповіді не перевірений з пісочниці: парсимо обережно і логуємо ключі
    відповіді, щоб після першого прогону підправити."""
    query = {"bool": {"must": [
        {"terms": {"type": ["1", "2", "8"]}},
        {"terms": {"status": ["31094502"]}},  # лише Open: Forthcoming ще не приймає заявки
        {"term": {"programmePeriod": "2021 - 2027"}},
    ]}}
    results = []
    for page in range(1, 7):
        try:
            r = requests.post(
                EU_PORTAL_SEARCH_URL,
                params={"apiKey": "SEDIA", "text": "***", "pageSize": 100, "pageNumber": page},
                files={"query": (None, json.dumps(query), "application/json"),
                       "sort": (None, json.dumps({"order": "ASC", "field": "deadlineDate"}), "application/json"),
                       "languages": (None, json.dumps(["en"]), "application/json")},
                timeout=60, headers={"User-Agent": "Mozilla/5.0"})
            if r.status_code != 200:
                print(f"[EU Portal] HTTP {r.status_code}: {r.text[:200]}")
                break
            data = r.json()
            if page == 1:
                print(f"[EU Portal] ключі відповіді: {list(data.keys())[:10]}, всього: {data.get('totalResults')}")
            got = data.get("results") or []
            results.extend(got)
            if len(got) < 100:
                break
        except Exception as e:
            print(f"[EU Portal] помилка запиту: {type(e).__name__}: {e}")
            break
    if results:
        print(f"[EU Portal] ключі metadata першого запису: {list((results[0].get('metadata') or {}).keys())[:25]}")
    print(f"[EU Portal] Отримано {len(results)} топіків")

    processed = already = 0
    for res in results:
        meta = res.get("metadata") or {}
        ident = _eu_portal_value(meta, "identifier") or _eu_portal_value(meta, "reference")
        if not ident or not ident.upper().startswith(EU_PORTAL_PROGRAMMES):
            continue
        link = EU_PORTAL_TOPIC_URL + ident
        if link in posted_links or link.lower() in posted_links:
            already += 1
            continue
        if processed >= EU_PORTAL_MAX_PER_RUN:
            break
        title = (_eu_portal_value(meta, "title") or res.get("title") or res.get("summary") or ident)
        title = re.sub(r"<[^>]+>", "", str(title)).strip()
        dl_pre = _eu_portal_value(meta, "deadlineDate")
        if _EU_NOT_CALL_RE.search(title) or (dl_pre and is_deadline_passed(dl_pre[:10])):
            save_posted_link(link)
            posted_links.add(link)
            continue
        if is_excluded(title) or (_EU_NON_UA_REGION_RE.search(title) and not _EU_UA_OK_RE.search(title)):
            print(f"[EU Portal] пропущено (регіон не для України): {title[:90]}")
            save_posted_link(link)
            posted_links.add(link)
            continue
        desc_raw = (_eu_portal_value(meta, "descriptionByte") or _eu_portal_value(meta, "description")
                    or _eu_portal_value(meta, "destinationDescription") or res.get("content") or "")
        desc = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html.unescape(str(desc_raw)))).strip()[:2500]
        if not _eu_portal_ukraine_ok(ident, title + " " + desc):
            print(f"[EU Portal] пропущено (участь України не підтверджена): {ident} — {title[:80]}")
            save_posted_link(link)
            posted_links.add(link)
            continue
        if len(desc) < 40 and len(title) < 40:
            # Без змісту (хто може подаватись, що фінансується) допис вийде
            # розпливчастим — пропускаємо, як і заголовок без опису.
            print(f"[EU Portal] пропущено (опис закороткий, {len(desc)} симв.): {title[:90]}")
            save_posted_link(link)
            posted_links.add(link)
            continue
        facts = [f"Ідентифікатор топіка: {ident}."]
        dl = _eu_portal_value(meta, "deadlineDate")
        if dl:
            facts.append(f"Дедлайн подання: {dl[:10]}.")
        st = _eu_portal_value(meta, "startDate")
        if st:
            facts.append(f"Старт прийому заявок: {st[:10]}.")
        budget = _eu_portal_value(meta, "budgetOverview")
        if budget:
            facts.append("Загальний бюджет УСЬОГО конкурсу (НЕ розмір одного гранту і не сума для заявника; "
                         "не вказуй його як «грант на X €»): "
                         + re.sub(r"<[^>]+>", " ", budget)[:300] + ".")
        facts.append("Географія: країни ЄС і країни, асоційовані з програмою (НЕ «весь світ»); точний перелік — у правилах порталу.")
        facts.append("Пиши весь допис українською, без англійських пунктів-перекладів.")
        facts.append("Увага: не стверджуй, що Україна має право на участь, якщо цього прямо немає в тексті нижче.")
        description = " ".join(facts) + "\n\n" + (desc or title)
        processed += 1
        try:
            resp = build_and_send("🇪🇺", title, link, description,
                                   "EU Funding & Tenders Portal — офіційний топік",
                                   posted_titles, posted_keywords, posted_links, strict_fallback=True)
            if resp.status_code == 200:
                save_posted_link(link)
                posted_links.add(link)
        except Exception as e:
            print(f"[EU Portal] ERROR {ident}: {e}")
    print(f"[EU Portal] Підсумок: {processed} оброблено, {already} вже було раніше")


def run_donor_pages(posted_links: set, posted_titles: set, posted_keywords: list) -> None:
    """Моніторинг офіційних сторінок донорів: беремо з головної сторінки
    списку посилання, схожі на оголошення про конкурс, і публікуємо ті, чия
    сторінка справді схожа на оголошення (page_matches_call). Структури
    сайтів не перевірені з пісочниці — логуємо HTTP-статус і кількість
    кандидатів по кожному донору, щоб виправити URL після першого прогону."""
    processed = 0
    for donor, list_url, pattern in DONOR_PAGES:
        if processed >= DONOR_MAX_PER_RUN:
            break
        cands, seen = [], set()
        if pattern is None:
            cands = [(donor, clean_tracking_params(list_url))]
            page = None
        else:
            page = fetch_html(list_url)
            if not page:
                print(f"[Donors] {donor}: сторінку не отримано ({list_url})")
                continue
        host = urlparse(list_url).netloc.replace("www.", "")
        for a in (page.find_all("a", href=True) if page else []):
            text = a.get_text(" ", strip=True)
            href = urljoin(list_url, a["href"]).split("#")[0]
            if href in seen or not href.startswith("http") or href.rstrip("/") == list_url.rstrip("/"):
                continue
            if urlparse(href).netloc.replace("www.", "") != host:
                continue
            if len(text) < 12 or not _DONOR_ANCHOR_RE.search(text):
                continue
            if not re.search(pattern, href, re.IGNORECASE):
                continue
            seen.add(href)
            cands.append((text, clean_tracking_params(href)))
        new = [c for c in cands if c[1] not in posted_links]
        print(f"[Donors] {donor}: кандидатів {len(cands)}, нових {len(new)}")
        per_donor = 0
        for text, link in new:
            if per_donor >= DONOR_MAX_PER_DONOR or processed >= DONOR_MAX_PER_RUN:
                break
            detail = fetch_html(link)
            if not detail:
                continue
            h1 = detail.find("h1")
            title = h1.get_text(" ", strip=True) if h1 else text
            if is_excluded(title) or is_excluded(text):
                save_posted_link(link)
                posted_links.add(link)
                continue
            if not page_matches_call(detail, title, link):
                print(f"[Donors] {donor}: не схоже на оголошення — {link}")
                save_posted_link(link)
                posted_links.add(link)
                continue
            description = collect_paragraphs(detail, min_len=40) or title
            deadline = extract_deadline(detail.get_text(" ", strip=True))
            if deadline:
                description = f"Дедлайн подання: {deadline}.\n\n" + description
            per_donor += 1
            processed += 1
            try:
                resp = build_and_send("🌍", title, link, description, f"{donor} — офіційна сторінка",
                                       posted_titles, posted_keywords, posted_links, strict_fallback=True)
                if resp.status_code == 200:
                    save_posted_link(link)
                    posted_links.add(link)
            except Exception as e:
                print(f"[Donors] ERROR {link}: {e}")
    print(f"[Donors] Підсумок: {processed} оброблено")


def run_ai_discovery(posted_links: set, posted_titles: set, posted_keywords: list) -> None:
    """Раз на день Tavily (окремий пошуковий API, 1000 безкоштовних
    запитів/міс, без картки) шукає нові грантові можливості, які могли
    пропустити всі фіксовані джерела й Google Alerts — це ЛИШЕ джерело
    ідей-кандидатів. Кожен знайдений URL іде через ЗВИЧАЙНИЙ конвеєр
    (build_and_send) — перевіряється на релевантність і дублікати,
    форматується тим самим gpt-oss-120b, як і все інше.

    Раніше тут був groq/compound (агентна модель з вбудованим пошуком) —
    прибрано після тижня стабільного 429 і офіційного листа від Groq
    про списання compound-mini 21.09.2026. Tavily — звичайний пошуковий
    API (без "розумної" обробки результатів на своєму боці), тому
    результати обробляє наш вже перевірений AI-конвеєр нижче, а не
    Groq — розділення "пошук" і "аналіз" на дві незалежні системи
    означає, що збій чи списання однієї не ламає повністю всю фічу."""
    if _ai_quota_exhausted_this_run:
        print("[AI-пошук] Квота Groq вичерпана — пропускаємо до наступного запуску")
        return
    if not _should_run_ai_discovery():
        print("[AI-пошук] Вже запускався сьогодні — пропускаємо")
        return
    if not search_configured():
        print("[AI-пошук] Немає жодного ключа пошукового API — пропускаємо")
        return

    queries = [
        "нові гранти для громадських організацій 2026",
        "грант для бізнесу малого підприємства 2026",
        "стипендія дослідники науковці грант 2026",
        "open call artists grant exhibition 2026",
        "журналістика медіа грант fellowship 2026",
        "молодь студенти стипендія грант 2026",
        "Horizon Europe Erasmus grant call Ukraine associated country",
        "довкілля клімат екологія environmental grant program 2026",
        "соціальне підприємництво інновації грант 2026",
        "права людини гендер грант funding 2026",
        # Розширення охоплення: Україна-специфічні теми, події/навчання,
        # стипендії, донорські програми. Пошуковий ліміт (TinyFish 12 000/добу)
        # використовується на ~1%, тож запитів можна значно більше.
        "відкритий конкурс грантів для українських ГО подати заявку до 2027",
        "грант для ветеранів та ветеранських організацій конкурс 2027",
        "грант для ВПО та громад відновлення конкурс заявок 2027",
        "грант освітні проєкти вчителі школи Україна конкурс 2027",
        "грант культурні проєкти Україна відкритий конкурс заявок 2027",
        "міжнародна стипендія для українців подати заявку 2027",
        "конкурс для українських журналістів медіа програма 2027",
        "гранти для жінок підприємниць Україна 2027",
        "мікрогранти для ініціатив громад Україна 2027",
        "грант аграрії фермери мале підприємство Україна 2027",
        "цифрові інновації стартапи грант акселератор Україна 2027",
        "безкоштовний тренінг навчальна програма для українців подати заявку 2027",
        "хакатон конкурс для українців міжнародний 2027",
        "резиденція для митців з України open call 2027",
        "fellowship for Ukrainian researchers scholars apply 2027",
        "call for proposals Ukraine civil society organisations 2027",
        "grant for Ukrainian NGOs apply deadline 2027",
        "funding for Ukrainian artists cultural workers open call 2027",
        "scholarship for Ukrainian students apply 2027",
        "Erasmus+ Creative Europe CERV call organisations Ukraine 2027",
        "Visegrad Fund Norway Grants Nordic open call Ukraine 2027",
        "open call NGOs eligible all countries Ukraine 2027",
        "психосоціальна підтримка ментальне здоров'я грант НУО Україна 2027",
        "інклюзія люди з інвалідністю грант проєкт Україна 2027",
        "спорт молодіжні ініціативи грант Україна 2027",
    ]

    per_query = []
    any_search_ok = False
    for q in queries:
        results, performed = web_search(q, purpose="discovery")
        if not performed:
            print("[AI-пошук] Жоден безкоштовний пошуковий сервіс зараз недоступний; решту запитів відкладено")
            break
        any_search_ok = True
        per_query.append([{"title": r["title"], "url": r["url"]}
                          for r in results if r["title"] and r["url"]])
    # Round-robin між запитами + дедуп за URL: ліміт на обробку нижче не
    # віддає перевагу перших запитів списку.
    items, seen_urls = [], set()
    for rank in range(max((len(x) for x in per_query), default=0)):
        for res in per_query:
            if rank < len(res) and res[rank]["url"] not in seen_urls:
                seen_urls.add(res[rank]["url"])
                items.append(res[rank])

    print(f"[AI-пошук] Пошук повернув {len(items)} кандидатів по {len(queries)} запитах")
    if any_search_ok:
        _mark_ai_discovery_ran()

    processed_discovery = 0
    for item in items:
        if _ai_quota_exhausted_this_run:
            print("[AI-пошук] Квота Groq вичерпана — решту кандидатів не обробляю")
            break
        if processed_discovery >= AI_DISCOVERY_MAX_PER_RUN:
            print(f"[AI-пошук] Ліміт {AI_DISCOVERY_MAX_PER_RUN} кандидатів за прогін — решта наступного дня")
            break
        title = (item.get("title") or "").strip()
        link = (item.get("url") or "").strip()
        if not title or not link or link in posted_links:
            continue
        if is_excluded(title):
            continue
        processed_discovery += 1
        print(f"[AI-пошук] Processing: {title[:60]}")
        try:
            page = fetch_html(link)
            description = collect_paragraphs(page, min_len=40) if page else title
            if not description:
                description = title
            source_url, source_label = (find_original_source_link(page)
                                         if page else (None, None))
            if source_url and source_url != link:
                # Перше зовнішнє посилання зі статті часто веде на випадковий сайт,
                # згаданий у тексті (допис 4032: головна сторінка школи замість
                # програми «Контінентал»). Публікуємо лише якщо сторінка справді
                # про цей конкурс; інакше пропускаємо кандидата.
                src_page = fetch_html(source_url)
                if is_site_root(source_url) or not page_matches_call(src_page, title, source_url):
                    print(f"[AI-пошук] Посилання зі статті не підтверджує конкурс, пропускаю: {source_url[:100]}")
                    continue
            if not source_url:
                if looks_like_article_url(link):
                    print(f"[AI-пошук] Лише стаття без першоджерела, пропускаю: {link[:100]}")
                    continue
                source_url, source_label = link, "AI-пошук — джерело"
            if is_weak_source_url(source_url):
                # Допис 4452: instagram.com/reel/… як «джерело». Соцмережа/агрегатор/форма — не першоджерело.
                print(f"[AI-пошук] Skipped (джерело — соцмережа/агрегатор/форма): {source_url[:100]}")
                save_posted_link(link)
                posted_links.add(link)
                continue
            resp2 = build_and_send("🔎", title, source_url, description, source_label,
                                    posted_titles, posted_keywords, posted_links,
                                    strict_fallback=True)
            if resp2.status_code == 200:
                save_posted_link(link)
                posted_links.add(link)
                if source_url != link:
                    save_posted_link(source_url)
                    posted_links.add(source_url)
        except Exception as e:
            print(f"[AI-пошук] ERROR {link}: {e}")
        time.sleep(2)


# ---------------------------------------------------------------------------
# UNDP UKRAINE (офіційна стрічка новин ПРООН в Україні)
# ---------------------------------------------------------------------------

UNDP_UKRAINE_NEWS_URL = "https://www.undp.org/uk/ukraine/news-centre"

def run_undp_ukraine(posted_links: set, posted_titles: set, posted_keywords: list) -> None:
    """UNDP публікує багато новин, не лише гранти/набори — фільтр
    is_relevant всередині build_and_send уже відсіює загальні
    прес-релізи, тож можна сміливо брати всі записи зі стрічки."""
    page = fetch_html(UNDP_UKRAINE_NEWS_URL)
    if not page:
        print("[UNDP Ukraine] Не вдалось завантажити стрічку новин")
        return

    seen_urls, items = set(), []
    for a in page.find_all("a", href=True):
        href = a["href"]
        if not re.search(r"/uk/ukraine/news/[a-z0-9-]+", href):
            continue
        full_url = href if href.startswith("http") else "https://www.undp.org" + href
        text = a.get_text(strip=True)
        if not text or full_url in seen_urls:
            continue
        seen_urls.add(full_url)
        items.append((text, full_url))

    print(f"[UNDP Ukraine] Знайдено {len(items)} записів на сторінці")

    for title, link in items:
        if link in posted_links:
            continue
        if is_excluded(title):
            save_posted_link(link)
            posted_links.add(link)
            continue

        article_page = fetch_html(link)
        description = collect_paragraphs(article_page, min_len=40) if article_page else ""
        if not description:
            description = title

        try:
            resp = build_and_send("🇺🇳", title, link, description, "UNDP Ukraine — джерело",
                                   posted_titles, posted_keywords, posted_links, strict_fallback=True)
            if resp.status_code == 200:
                save_posted_link(link)
                posted_links.add(link)
        except Exception as e:
            print(f"[UNDP Ukraine] ERROR {link}: {e}")
        time.sleep(2)


# ---------------------------------------------------------------------------
# MAIN
# ---------------------------------------------------------------------------

def main():
    posted_links = load_posted_links()
    posted_titles = load_posted_titles()
    posted_keywords = load_posted_keywords()

    if ALERT_DRY_RUN:
        run_google_alerts(posted_links, posted_titles, posted_keywords, [])
        return

    run_chaszmin(posted_links, posted_titles, posted_keywords)
    run_simple_source(GURT_RSS,     "ГУРТ — джерело",                posted_links,
                      posted_titles, posted_keywords)
    run_simple_source(GETGRANT_RSS,  "GetGrant — джерело",           posted_links,
                      posted_titles, posted_keywords, analytics_filter=True)
    run_isar(posted_links, posted_titles, posted_keywords)
    run_irf(posted_links, posted_titles, posted_keywords)
    run_ucf(posted_links, posted_titles, posted_keywords)
    run_veteranfund(posted_links, posted_titles, posted_keywords)
    run_umf(posted_links, posted_titles, posted_keywords)
    for username, channel_name, strict, resolve_deeper in TG_CHANNELS:
        run_tg_channel(username, channel_name, posted_links, posted_titles, posted_keywords,
                        strict_fallback=strict, resolve_deeper=resolve_deeper)
    unresolved_social = []
    run_google_alerts(posted_links, posted_titles, posted_keywords, unresolved_social)

    run_opportunities_radar(posted_links, posted_titles, posted_keywords)
    run_colossal(posted_links, posted_titles, posted_keywords)
    run_hyperallergic(posted_links, posted_titles, posted_keywords)
    run_impactfunding(posted_links, posted_titles, posted_keywords)
    run_monitor_wolynski(posted_links, posted_titles, posted_keywords)
    # Громадський Простір навмисно в самому кінці черги: переважно тендери
    # й закупівлі, дуже низька віддача (майже завжди Skipped), але
    # споживає AI-квоту на кожен запис. Раніше стояв на початку й
    # "з'їдав" квоту, якої потім бракувало пріоритетнішим джерелам
    # (fundsforngos, Monitor Wolynski, GrantHub) — тепер вони йдуть
    # першими, а ГП отримує лише те, що лишилось.
    run_simple_source(PROSTIR_RSS,  "Громадський Простір — джерело", posted_links,
                      posted_titles, posted_keywords, strict_fallback=True)
    run_granthub(posted_links, posted_titles, posted_keywords)
    run_ukr_ngo(posted_links, posted_titles, posted_keywords)
    run_eap_fellowships(posted_links, posted_titles, posted_keywords)
    run_cascade_funding(posted_links, posted_titles, posted_keywords)
    run_eu_funding_portal(posted_links, posted_titles, posted_keywords)
    run_donor_pages(posted_links, posted_titles, posted_keywords)
    run_ai_discovery(posted_links, posted_titles, posted_keywords)
    # run_undp_ukraine() вимкнено: undp.org захищений WAF (Cloudflare/Akamai),
    # що блокує запити з хмарних IP GitHub Actions незалежно від заголовків —
    # кожен прогін лише витрачав час на 403 і засмічував лог. Функція лишається
    # в коді нижче — можна повернути одним рядком, якщо колись з'явиться
    # робочий обхід (headless-браузер, RSS, зміна політики WAF тощо).
    # run_undp_ukraine(posted_links, posted_titles, posted_keywords)

    if unresolved_social:
        lines = [f"- {title}\n  {url}" for title, url in unresolved_social]
        body = ("Ці Instagram/Facebook пости бот не зміг прочитати сам "
                "(першоджерело не знайдено) — обробіть вручну:\n\n" + "\n\n".join(lines))
        send_notification_email(
            f"NGO Grants Bot: {len(unresolved_social)} нерозпізнаних постів із соцмереж",
            body,
        )

    if _empty_content_items:
        lines = [f"- {title}\n  {url}" for title, url in _empty_content_items]
        body = ("Ці пости бот пропустив, бо після обробки не лишилось жодного "
                "змісту (найімовірніше, сайт-джерело не віддає текст без "
                "виконання JavaScript) — перевірте вручну, можливо там є "
                "щось цінне:\n\n" + "\n\n".join(lines))
        send_notification_email(
            f"NGO Grants Bot: {len(_empty_content_items)} постів із порожнім вмістом",
            body,
        )

    if _alert_source_reviews:
        lines = [f"- {title}\n  {reason}\n  {url}"
                 for title, url, reason in _alert_source_reviews]
        send_notification_email(
            f"NGO Grants Bot: {len(lines)} потенційних конкурсів для перевірки джерела",
            "Записи залишаються в черзі.\n\n" + "\n\n".join(lines),
        )



if __name__ == "__main__":
    main()
