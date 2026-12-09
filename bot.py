import asyncio
import hashlib
import html
import logging
import re
import sys
import urllib.parse
import uuid
from dataclasses import dataclass
from typing import Dict, List, Optional

from aiogram import Bot, Dispatcher, F, Router, types
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatAction, ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    CallbackQuery,
    ForceReply,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)
from aiogram.utils.chat_action import ChatActionSender

from config import config
from services.ai_sales import AISalesError, ai_sales_service
from services.google_places import (
    GooglePlacesError,
    LinkExpansionError,
    PlaceInfo,
    QuotaExceededError,
    RequestDeniedError,
    ZeroResultsError,
    build_fast_reviews_app_url,
    build_review_url,
    google_places_service,
)
from services.keyless_places import keyless_places_service
from services.instagram_service import (
    InstagramCardData,
    InstagramParseError,
    build_instagram_card_data,
    extract_insta_search_query,
    format_instagram_card,
    is_instagram_input,
    resolve_business_instagram,
)
from services.lead_hunter import (
    CRM_STATUSES,
    HUNT_DISTRICTS,
    HUNT_NICHES,
    ScoredLead,
    build_insta_search_url,
    lead_hunter_service,
    parse_uz_phone,
)
from services.high_chance_parser import (
    ALL_PRESET_LOCATIONS,
    EXTRA_LOCATIONS,
    POPULAR_LOCATIONS,
    HighChanceGoogleLead,
    HighChanceInstaLead,
    HighChanceLocationPack,
    collect_all_location_places,
    collect_all_nearby_places,
    rank_google_reviews_leads,
    rank_instagram_low_followers_leads,
)
from services.c1_route import (
    C1_LEADS,
    format_c1_route_page,
    make_c1_route_keyboard,
    make_c1_sectors_keyboard,
)
from services.maps_nfc_service import (
    TWOGIS_ANY_URL_REGEX,
    YANDEX_ANY_URL_REGEX,
    ExternalMapPlace,
    extract_2gis_search_query,
    extract_yandex_search_query,
    format_external_map_card,
    resolve_direct_2gis_url,
    resolve_direct_yandex_url,
    search_2gis_places,
    search_yandex_places,
)
from services.place_hub import (
    PlaceHub,
    build_2gis_fallback_branches,
    extract_insta_handles_from_places,
    filter_relevant_branches,
    format_hub_insta_message,
    format_hub_map_platform_message,
    format_hub_summary,
    make_hub_main_keyboard,
    make_hub_platform_keyboard,
)

# Настройка логирования
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
    ],
)
logger = logging.getLogger("hhtap_bot")

# Инициализация роутера
router = Router()

# Регулярное выражение для поиска ссылок Google Maps в тексте
MAPS_URL_REGEX = re.compile(
    r"https?://(?:maps\.app\.goo\.gl|goo\.gl/maps|maps\.google\.com|www\.google\.com/maps)[^\s]+",
    re.IGNORECASE,
)

# Словарь названий возражений для передачи в промпт
OBJECTION_TITLES = {
    "obj_qr": "У нас уже есть QR-код",
    "obj_price": "Дорого / Не актуально",
    "obj_think": "Скиньте КП, мы подумаем",
}

# Тексты кнопок выбора режима и нижнего меню
BTN_HIGH_CHANCE = "🎯 Парсер высоких шансов продаж"
BTN_MODE_GOOGLE = "⭐️ Google Reviews NFC"
BTN_MODE_INSTA = "📸 Instagram NFC"
BTN_MODE_YANDEX = "🟡 Яндекс Карты NFC"
BTN_MODE_2GIS = "🟢 2ГИС NFC"
BTN_HUNT_MENU = "🎯 Автопоиск ТОП-лидов"
BTN_QUICK_RAID = "🔥 Быстрый рейд (Топ-5)"
BTN_CRM = "📋 Мои сделки (CRM)"
BTN_STATS = "📊 База и критерии"
BTN_RESET_SEEN = "🔄 Сбросить просмотренные"

# Текущий выбранный режим пользователя: "google" (по умолчанию), "insta", "yandex" или "2gis"
user_modes: Dict[int, str] = {}
# Кэш найденных карточек Яндекс Карт и 2ГИС для переключения между филиалами
extmap_cache: Dict[str, List[ExternalMapPlace]] = {}
# Кэш единых хабов заведений (Гугл / Инстаграм / Яндекс / 2ГИС)
place_hub_cache: Dict[str, PlaceHub] = {}
# Ожидание ввода локации для Парсера высоких шансов продаж: user_id -> "google" | "insta" | "choose"
user_hc_pending_mode: Dict[int, str] = {}
# Последняя введённая пользователем локация для быстрого переключения в 1 клик
user_last_hc_location: Dict[int, str] = {}
# Кэш собранных локаций Парсера высоких шансов продаж (пачки по 5 бизнесов)
hc_pack_cache: Dict[str, HighChanceLocationPack] = {}
# Кэш уже отсканированных списков мест по названию локации: location_lower -> List[PlaceInfo]
hc_places_cache: Dict[str, List[PlaceInfo]] = {}
# Кэш уже верифицированных Instagram-лидов по локации: location_lower -> List[HighChanceInstaLead]
hc_insta_leads_cache: Dict[str, List[HighChanceInstaLead]] = {}


# ==============================================================================
# In-memory кэш найденных заведений и каруселей ТОП-5
# ==============================================================================
@dataclass
class CachedPlace:
    place_id: str
    name: str
    address: str
    rating: Optional[float]
    reviews_count: Optional[int]
    review_link: str
    google_maps_url: Optional[str] = None
    phone: Optional[str] = None
    website: Optional[str] = None
    score: int = 85
    tier_badge: str = "📌 В работе"
    why_hot: str = ""
    batch_id: Optional[str] = None
    slide_idx: Optional[int] = None


@dataclass
class HuntCarouselBatch:
    batch_id: str
    niche_key: str
    district_key: str
    scanned_total: int
    leads: List[ScoredLead]


place_cache: Dict[str, CachedPlace] = {}
carousel_cache: Dict[str, HuntCarouselBatch] = {}


def cache_place(
    place: PlaceInfo,
    batch_id: Optional[str] = None,
    slide_idx: Optional[int] = None,
    score: int = 85,
    tier_badge: str = "📌 В работе",
    why_hot: str = "",
) -> str:
    """Сохраняет данные заведения в кэш и возвращает короткий 8-символьный хэш."""
    raw = f"{place.place_id}:{place.name}"
    short_id = hashlib.md5(raw.encode("utf-8")).hexdigest()[:8]
    existing = place_cache.get(short_id)
    direct_review_url = place.review_url or (existing.review_link if existing else "") or build_review_url(place.place_id)
    place_cache[short_id] = CachedPlace(
        place_id=place.place_id,
        name=place.name,
        address=place.address,
        rating=place.rating,
        reviews_count=place.user_ratings_total,
        review_link=direct_review_url,
        google_maps_url=place.google_maps_url or (existing.google_maps_url if existing else None),
        phone=place.phone or (existing.phone if existing else None),
        website=place.website or (existing.website if existing else None),
        score=score or (existing.score if existing else 85),
        tier_badge=tier_badge or (existing.tier_badge if existing else "📌 В работе"),
        why_hot=why_hot or (existing.why_hot if existing else ""),
        batch_id=batch_id if batch_id is not None else (existing.batch_id if existing else None),
        slide_idx=slide_idx if slide_idx is not None else (existing.slide_idx if existing else None),
    )
    if len(place_cache) > 2000:
        oldest_key = next(iter(place_cache))
        del place_cache[oldest_key]
    return short_id


def cache_carousel_batch(
    niche_key: str,
    district_key: str,
    scanned_total: int,
    leads: List[ScoredLead],
) -> str:
    """Сохраняет пачку лидов для перелистывания в одном сообщении."""
    batch_id = uuid.uuid4().hex[:8]
    carousel_cache[batch_id] = HuntCarouselBatch(
        batch_id=batch_id,
        niche_key=niche_key,
        district_key=district_key,
        scanned_total=scanned_total,
        leads=leads,
    )
    if len(carousel_cache) > 500:
        oldest = next(iter(carousel_cache))
        del carousel_cache[oldest]
    return batch_id


# ==============================================================================
# Клавиатуры и карточки
# ==============================================================================
def make_main_reply_keyboard() -> ReplyKeyboardMarkup:
    """Постоянное нижнее меню с Парсером высоких шансов продаж, режимами (Google / Instagram / Яндекс / 2ГИС) и Автопоиском."""
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(text=BTN_HIGH_CHANCE, style="primary"),
            ],
            [
                KeyboardButton(text=BTN_MODE_GOOGLE, style="primary"),
                KeyboardButton(text=BTN_MODE_INSTA),
            ],
            [
                KeyboardButton(text=BTN_MODE_YANDEX, style="danger"),
                KeyboardButton(text=BTN_MODE_2GIS, style="success"),
            ],
            [
                KeyboardButton(text=BTN_HUNT_MENU),
                KeyboardButton(text=BTN_QUICK_RAID),
            ],
            [
                KeyboardButton(text=BTN_CRM),
                KeyboardButton(text=BTN_STATS),
            ],
            [
                KeyboardButton(text=BTN_RESET_SEEN, style="danger"),
            ],
        ],
        resize_keyboard=True,
    )


def make_start_mode_inline_keyboard() -> InlineKeyboardMarkup:
    """Стартовое Inline-меню выбора режима работы бота."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🎯 Парсер высоких шансов продаж",
                    callback_data="hc:menu",
                )
            ],
            [
                InlineKeyboardButton(
                    text="⭐️ Google Reviews NFC",
                    callback_data="mode:google",
                ),
                InlineKeyboardButton(
                    text="📸 Instagram NFC",
                    callback_data="mode:insta",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🟡 Яндекс Карты NFC",
                    callback_data="mode:yandex",
                ),
                InlineKeyboardButton(
                    text="🟢 2ГИС NFC",
                    callback_data="mode:2gis",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🎯 Запустить Автопоиск ТОП-лидов",
                    callback_data="hunt:menu",
                )
            ],
        ]
    )


def make_instagram_card_keyboard(
    clean_username: str,
    alternatives: Optional[List[str]] = None,
) -> InlineKeyboardMarkup:
    """
    Inline-меню под результатом Instagram NFC-карты:
    Row 1: [🔍 Проверить аккаунт] (URL -> https://instagram.com/{clean_username})
    Row 1b (опционально): кнопки быстрого переключения на альтернативные найденные профили
    Row 2: [🎯 Питч для клиента (Текст)] | [🗣 Скрипт для живого разговора]
    Row 3: [💥 Комбо-оффер (Google + Insta)]
    Row 4: [⬅️ В главное меню]
    """
    rows: List[List[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text=f"🔍 Проверить аккаунт (@{clean_username})",
                url=f"https://instagram.com/{clean_username}",
            )
        ]
    ]

    if alternatives:
        alt_btns = []
        for alt in alternatives[:2]:
            if alt and alt.lower() != clean_username.lower() and len(alt) <= 30:
                alt_btns.append(
                    InlineKeyboardButton(
                        text=f"🔄 @{alt}",
                        callback_data=f"ig:card:{alt}",
                    )
                )
        if alt_btns:
            rows.append(alt_btns)

    rows.extend(
        [
            [
                InlineKeyboardButton(
                    text="🎯 Питч для клиента (Текст)",
                    callback_data=f"ig:ig_pitch:{clean_username}",
                ),
                InlineKeyboardButton(
                    text="🗣 Скрипт для живого разговора",
                    callback_data=f"ig:ig_live:{clean_username}",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="💥 Комбо-оффер (Google + Insta)",
                    callback_data=f"ig:ig_combo:{clean_username}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="⬅️ В главное меню",
                    callback_data="mode:main",
                )
            ],
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def make_instagram_ai_response_keyboard(clean_username: str, action: str) -> InlineKeyboardMarkup:
    """Кнопки под сгенерированным ИИ текстом для Instagram NFC."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🔄 Перегенерировать",
                    callback_data=f"ig:r:{action}:{clean_username}",
                ),
                InlineKeyboardButton(
                    text="⬅️ К карточке Instagram",
                    callback_data="ig:hide",
                ),
            ]
        ]
    )


def make_hunt_niche_keyboard() -> InlineKeyboardMarkup:
    """Шаг 1 Автопоиска: выбор ниши."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🍽 Рестораны и Гастробары", callback_data="hunt:niche:rest"),
                InlineKeyboardButton(text="🍸 Бары и Лаунжи", callback_data="hunt:niche:bar"),
            ],
            [
                InlineKeyboardButton(text="☕️ Кофейни и Пекарни", callback_data="hunt:niche:coffee"),
                InlineKeyboardButton(text="🦷 Клиники и Стоматологии", callback_data="hunt:niche:clinic"),
            ],
            [
                InlineKeyboardButton(text="💈 Барбершопы и Салоны", callback_data="hunt:niche:beauty"),
            ],
            [
                InlineKeyboardButton(
                    text="🔥 Все топовые ниши сразу (Авто-микс)",
                    callback_data="hunt:niche:all",
                )
            ],
        ]
    )


def make_hunt_district_keyboard(niche_key: str) -> InlineKeyboardMarkup:
    """Шаг 2 Автопоиска: выбор района / денежных улиц Ташкента."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🚀 Весь Ташкент (Самые денежные улицы)",
                    callback_data=f"hunt:run:{niche_key}:auto",
                )
            ],
            [
                InlineKeyboardButton(
                    text="🏙 Мирабад (Т. Шевченко / Ойбек / Шахрисабз)",
                    callback_data=f"hunt:run:{niche_key}:mirabad",
                )
            ],
            [
                InlineKeyboardButton(
                    text="🏛 Яккасарай (Ш. Руставели / Бабура / Seoul Mun)",
                    callback_data=f"hunt:run:{niche_key}:yakkasaray",
                )
            ],
            [
                InlineKeyboardButton(
                    text="🌳 Юнусабад (Ц-4 / Ц-5 / Амир Темур)",
                    callback_data=f"hunt:run:{niche_key}:yunusabad",
                )
            ],
            [
                InlineKeyboardButton(
                    text="✨ Мирзо-Улугбек (Ц-1 / Паркентская / Дархан)",
                    callback_data=f"hunt:run:{niche_key}:mirzo",
                )
            ],
            [
                InlineKeyboardButton(
                    text="🎡 Tashkent City / Центр / Чиланзар",
                    callback_data=f"hunt:run:{niche_key}:center",
                )
            ],
            [
                InlineKeyboardButton(
                    text="⬅️ Назад к выбору ниши",
                    callback_data="hunt:menu",
                )
            ],
        ]
    )


def format_contacts_and_crm_block(place: PlaceInfo) -> str:
    """
    Формирует блок прямых контактов (телефон, мобильный/ТГ, сайт/Instagram)
    и текущего статуса сделки в Мини-CRM прямо внутри карточки.
    """
    lines: List[str] = []
    p_info = parse_uz_phone(place.phone)
    if p_info["raw"]:
        if p_info["is_mobile"]:
            lines.append(f"📱 <b>Мобильный (ТГ / Звонок):</b> <code>{html.escape(p_info['raw'])}</code>")
        else:
            lines.append(f"☎️ <b>Телефон (городской):</b> <code>{html.escape(p_info['raw'])}</code>")

    if place.website:
        w_clean = html.escape(place.website)
        if "instagram.com" in place.website.lower():
            lines.append(f"📸 <b>Instagram:</b> <a href=\"{w_clean}\">Открыть профиль</a>")
        elif "t.me/" in place.website.lower():
            lines.append(f"✈️ <b>Telegram:</b> <a href=\"{w_clean}\">Открыть канал/чат</a>")
        else:
            lines.append(f"🌐 <b>Сайт / Соцсети:</b> <a href=\"{w_clean}\">Перейти на сайт</a>")

    crm_entry = lead_hunter_service.get_crm_entry(place.place_id)
    if crm_entry:
        st_label = crm_entry.get("status_label", "📌 В CRM")
        upd = crm_entry.get("updated_at", "")
        upd_part = f" <i>({html.escape(upd)})</i>" if upd else ""
        lines.append(f"📌 <b>Статус в CRM:</b> <b>{html.escape(st_label)}</b>{upd_part}")

    if not lines:
        return ""
    return "\n" + "\n".join(lines) + "\n"


def format_nfc_links_block(place: PlaceInfo) -> str:
    """
    Формирует блок из ОБЕИХ рабочих ссылок для NFC Tools (обе всегда присутствуют в карточке)
    + автоматически добавляет готовую Instagram NFC-ссылку, если у точки в Гугле указан Instagram:
    1) ⚡️ Ссылка №1 — Быстрые отзывы в приложении Google Maps (0.5 сек, флаг !9m1!1b1):
       https://www.google.com/maps/place//data=!4m4!3m3!1s0x...:0x...!9m1!1b1
    2) ⭐️ Ссылка №2 — Прямое окно оценки 5 звёзд (Универсальная: работает везде, с приложением и без):
       https://search.google.com/local/writereview?placeid=ChIJ...
    3) 📸 Ссылка №3 (если найден Instagram точки) — Готовая ссылка для записи Instagram NFC-карты!
    """
    fast_reviews_url = build_fast_reviews_app_url(place.place_id, place.google_maps_url)
    direct_5star_url = place.review_url or build_review_url(place.place_id)

    base_block = (
        f"⚡️ <b>Ссылка №1 — Быстрые отзывы (Google Maps App):</b>\n"
        f"<code>{html.escape(fast_reviews_url)}</code>\n\n"
        f"⭐️ <b>Ссылка №2 — Прямое окно 5 звёзд (Универсальная • Любое устройство):</b>\n"
        f"<code>{html.escape(direct_5star_url)}</code>"
    )

    if place.website and ("instagram.com" in place.website.lower() or "instagr.am" in place.website.lower()):
        try:
            ig_card = build_instagram_card_data(place.website)
            base_block += (
                f"\n\n📸 <b>Ссылка №3 — Готовая Instagram NFC (@{html.escape(ig_card.clean_username)}):</b>\n"
                f"<code>{html.escape(ig_card.primary_nfc_url)}</code>"
            )
        except Exception:
            pass

    return base_block


def format_place_card(place: PlaceInfo) -> str:
    """Форматирует стандартную карточку заведения (для ручного поиска) с контактами и CRM."""
    rating_part = ""
    if place.rating is not None:
        rating_part = f"⭐️ {place.rating:.1f}"
        if place.user_ratings_total is not None:
            rating_part += f" | {place.user_ratings_total} отзывов"
    else:
        rating_part = "⭐️ Точка найдена"

    contacts_block = format_contacts_and_crm_block(place)
    links_block = format_nfc_links_block(place)

    card = (
        f"🏢 <b>{html.escape(place.name)}</b> ({rating_part})\n"
        f"📍 <i>{html.escape(place.address)}</i>\n"
        f"{contacts_block}\n"
        f"{links_block}"
    )
    return card


def format_carousel_slide(batch: HuntCarouselBatch, idx: int) -> str:
    """
    Форматирует один слайд карусели ТОП-лидов (или карусели сделок CRM) в едином сообщении.
    """
    total = len(batch.leads)
    lead = batch.leads[idx]
    place = lead.place

    if batch.niche_key == "crm":
        filter_titles = {
            "all": "Все активные сделки",
            "contacted": "⏳ Написали (Ждём ответ)",
            "meeting": "🤝 Заехать на 2-мин показ",
            "won": "💰 Купили карту",
        }
        f_title = filter_titles.get(batch.district_key, "Все сделки")
        header_line = f"📋 <b>Мини-CRM HHtap • {html.escape(f_title)}</b>"
    else:
        niche_info = HUNT_NICHES.get(batch.niche_key, HUNT_NICHES["all"])
        district_info = HUNT_DISTRICTS.get(batch.district_key, HUNT_DISTRICTS["auto"])
        header_line = (
            f"🎯 <b>{html.escape(niche_info['short'])} • {html.escape(district_info['short'])}</b> "
            f"<i>(просканировано: {batch.scanned_total})</i>"
        )

    if place.rating is not None:
        rating_part = f"⭐️ {place.rating:.1f}"
        if place.user_ratings_total is not None:
            rating_part += f" | {place.user_ratings_total} отзывов"
    else:
        rating_part = "⭐️ Мало оценок"

    contacts_block = format_contacts_and_crm_block(place)
    links_block = format_nfc_links_block(place)

    return (
        f"{header_line}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🏆 <b>ТОП-{idx + 1} из {total} | Оценка лида: {lead.score}/100</b>\n"
        f"🏷 <b>Категория:</b> {html.escape(lead.tier_badge)}\n\n"
        f"🏢 <b>{html.escape(place.name)}</b> ({rating_part})\n"
        f"📍 <i>{html.escape(place.address)}</i>\n"
        f"{contacts_block}\n"
        f"💡 <b>Почему купят:</b>\n{html.escape(lead.why_hot)}\n\n"
        f"{links_block}"
    )


def make_carousel_keyboard(batch: HuntCarouselBatch, idx: int) -> InlineKeyboardMarkup:
    """
    Минималистичная и эстетичная клавиатура слайда карусели:
    Ряд 1: [ ✉️ Написать ] | [ 📞 Контакты и CRM ] | [ 🔗 5⭐️ ]
    Ряд 2: [ ⬅️ ] | [ 📍 1 / 5 ] | [ ➡️ ]
    Ряд 3: [ ⚡️ Поиск и локации ] (или фильтры CRM, если открыта CRM)
    """
    total = len(batch.leads)
    lead = batch.leads[idx]
    short_id = cache_place(
        lead.place,
        batch_id=batch.batch_id,
        slide_idx=idx,
        score=lead.score,
        tier_badge=lead.tier_badge,
        why_hot=lead.why_hot,
    )

    crm_entry = lead_hunter_service.get_crm_entry(lead.place.place_id)
    crm_btn_text = "✅ Контакты и CRM" if crm_entry else "📞 Контакты и CRM"

    nav_row: List[InlineKeyboardButton] = []
    if idx > 0:
        nav_row.append(
            InlineKeyboardButton(
                text="⬅️",
                callback_data=f"hunt:page:{batch.batch_id}:{idx - 1}",
            )
        )
    nav_row.append(
        InlineKeyboardButton(
            text=f"📍 {idx + 1} / {total}",
            callback_data="hunt:noop",
        )
    )
    if idx < total - 1:
        nav_row.append(
            InlineKeyboardButton(
                text="➡️",
                callback_data=f"hunt:page:{batch.batch_id}:{idx + 1}",
            )
        )

    bottom_row: List[InlineKeyboardButton] = []
    if batch.niche_key == "crm":
        bottom_row.append(
            InlineKeyboardButton(
                text="🗂 Фильтр сделок CRM",
                callback_data="crm:overview",
            )
        )
    else:
        bottom_row.append(
            InlineKeyboardButton(
                text="⚡️ Поиск и локации",
                callback_data=f"hunt:ctrl:{batch.batch_id}:{idx}",
            )
        )

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✉️ Написать",
                    callback_data=f"ai:{short_id}:msg_menu",
                ),
                InlineKeyboardButton(
                    text=crm_btn_text,
                    callback_data=f"crm:{short_id}:menu",
                ),
                InlineKeyboardButton(
                    text="🔗 5⭐️",
                    url=lead.place.review_url or build_review_url(lead.place.place_id),
                ),
            ],
            nav_row,
            bottom_row,
        ]
    )


def make_hunt_ctrl_keyboard(batch: HuntCarouselBatch, idx: int) -> InlineKeyboardMarkup:
    """Раскрывающееся подменю управления поиском под каруселью."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🔥 Ещё 5 новых лидов в этом секторе",
                    callback_data=f"hunt:run:{batch.niche_key}:{batch.district_key}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="🧭 Сменить нишу или район",
                    callback_data="hunt:menu",
                )
            ],
            [
                InlineKeyboardButton(
                    text="⬅️ Назад к карточке",
                    callback_data=f"hunt:page:{batch.batch_id}:{idx}",
                )
            ],
        ]
    )


def make_place_keyboard(place: PlaceInfo) -> InlineKeyboardMarkup:
    """Минималистичное меню под одиночной карточкой заведения (при ручном поиске)."""
    short_id = cache_place(place)
    crm_entry = lead_hunter_service.get_crm_entry(place.place_id)
    crm_btn_text = "✅ Контакты и CRM" if crm_entry else "📞 Контакты и CRM"
    rows: List[List[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text="✉️ Написать",
                callback_data=f"ai:{short_id}:msg_menu",
            ),
            InlineKeyboardButton(
                text=crm_btn_text,
                callback_data=f"crm:{short_id}:menu",
            ),
            InlineKeyboardButton(
                text="🔗 5⭐️",
                url=place.review_url or build_review_url(place.place_id),
            ),
        ]
    ]
    if place.website and ("instagram.com" in place.website.lower() or "instagr.am" in place.website.lower()):
        try:
            clean_ig = build_instagram_card_data(place.website).clean_username
            if clean_ig and len(clean_ig) <= 30:
                rows.append(
                    [
                        InlineKeyboardButton(
                            text=f"📸 Открыть карточку Instagram NFC (@{clean_ig})",
                            callback_data=f"ig:card:{clean_ig}",
                        )
                    ]
                )
        except Exception:
            pass
    return InlineKeyboardMarkup(inline_keyboard=rows)


def make_contacts_crm_drawer_keyboard(short_id: str) -> InlineKeyboardMarkup:
    """
    Раскрывающееся меню «📞 Контакты и CRM» (Фича 1 + Фича 2):
    - Прямые кнопки 1-клик в Telegram (+998...), WhatsApp и поиск Instagram/Сайта
    - Кнопки Мини-CRM в 1 клик: [ ⏳ Написали ] | [ 🤝 На показ ] | [ 💰 Купили ]
    """
    cached = place_cache.get(short_id)
    rows: List[List[InlineKeyboardButton]] = []

    if cached:
        p_info = parse_uz_phone(cached.phone)
        # Если мобильный номер — даём прямые кнопки 1-клик в Telegram и WhatsApp
        if p_info["is_mobile"] and p_info["tg_url"]:
            messenger_row = [
                InlineKeyboardButton(
                    text=f"✈️ Открыть Telegram ({p_info['e164']})",
                    url=p_info["tg_url"],
                ),
            ]
            if p_info["wa_url"]:
                messenger_row.append(
                    InlineKeyboardButton(
                        text="💬 WhatsApp",
                        url=p_info["wa_url"],
                    )
                )
            rows.append(messenger_row)

        # Кнопка мгновенного перехода или поиска Instagram точки + Сайт
        insta_label, insta_url = build_insta_search_url(cached.name, cached.website)
        social_row = [
            InlineKeyboardButton(
                text=insta_label,
                url=insta_url,
            )
        ]
        if cached.website and "instagram.com" not in cached.website.lower():
            social_row.append(
                InlineKeyboardButton(
                    text="🌐 Сайт точки",
                    url=cached.website,
                )
            )
        rows.append(social_row)

        # Если у точки в Google Maps уже привязан Instagram — даём кнопку 1-клик для генерации Instagram NFC-карты,
        # а если нет — кнопку мгновенного автопоиска Instagram NFC по названию точки!
        ig_btn_added = False
        if cached.website and "instagram.com" in cached.website.lower():
            try:
                clean_ig = build_instagram_card_data(cached.website).clean_username
                if clean_ig and len(clean_ig) <= 30:
                    rows.append(
                        [
                            InlineKeyboardButton(
                                text=f"📸 Сделать Instagram NFC (@{clean_ig})",
                                callback_data=f"ig:card:{clean_ig}",
                            )
                        ]
                    )
                    ig_btn_added = True
            except Exception:
                pass
        if not ig_btn_added:
            rows.append(
                [
                    InlineKeyboardButton(
                        text="📸 Автопоиск Instagram NFC в 1 клик",
                        callback_data=f"ig:find:{short_id}",
                    )
                ]
            )

        # Кнопки статусов Мини-CRM (с галочкой на текущем статусе)
        crm_entry = lead_hunter_service.get_crm_entry(cached.place_id)
        cur_status = crm_entry.get("status") if crm_entry else None

        btn_contacted = "✅ ⏳ Написали" if cur_status == "contacted" else "⏳ Написали"
        btn_meeting = "✅ 🤝 На показ" if cur_status == "meeting" else "🤝 На показ"
        btn_won = "✅ 💰 Купили" if cur_status == "won" else "💰 Купили"

        rows.append(
            [
                InlineKeyboardButton(
                    text=btn_contacted,
                    callback_data=f"crm:{short_id}:set:contacted",
                ),
                InlineKeyboardButton(
                    text=btn_meeting,
                    callback_data=f"crm:{short_id}:set:meeting",
                ),
                InlineKeyboardButton(
                    text=btn_won,
                    callback_data=f"crm:{short_id}:set:won",
                ),
            ]
        )

        if crm_entry:
            rows.append(
                [
                    InlineKeyboardButton(
                        text="🗑 Убрать из CRM",
                        callback_data=f"crm:{short_id}:del",
                    )
                ]
            )

    rows.append(
        [
            InlineKeyboardButton(
                text="⬅️ Свернуть меню",
                callback_data=f"ai:{short_id}:back_main",
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def make_messages_drawer_keyboard(short_id: str) -> InlineKeyboardMarkup:
    """
    Раскрывающееся меню выбора формата сообщения (открывается по нажатию «✉️ Написать»):
    [ 📸 Инста Direct ] | [ ✈️ Телеграм (видео) ]
    [ 🎤 Текст для ГС ] | [ 🔔 Дожим (Молчат) ]
    [ 🛡 Отработать возражение ]
    [ ⬅️ Свернуть меню ]
    """
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="📸 Инста Direct",
                    callback_data=f"ai:{short_id}:insta",
                ),
                InlineKeyboardButton(
                    text="✈️ Телеграм (видео)",
                    callback_data=f"ai:{short_id}:tg",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🎤 Текст для ГС",
                    callback_data=f"ai:{short_id}:voice",
                ),
                InlineKeyboardButton(
                    text="🔔 Дожим (Молчат)",
                    callback_data=f"ai:{short_id}:followup",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🛡 Отработать возражение",
                    callback_data=f"ai:{short_id}:obj_menu",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="⬅️ Свернуть меню",
                    callback_data=f"ai:{short_id}:back_main",
                )
            ],
        ]
    )


def make_objections_keyboard(short_id: str) -> InlineKeyboardMarkup:
    """
    Подменю отработки возражений:
    [📱 У нас уже есть QR-код]
    [💸 Дорого / Не актуально]
    [📄 Скиньте КП, мы подумаем]
    [⬅️ Назад к сообщениям]
    """
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="📱 У нас уже есть QR-код",
                    callback_data=f"ai:{short_id}:obj_qr",
                )
            ],
            [
                InlineKeyboardButton(
                    text="💸 Дорого / Не актуально",
                    callback_data=f"ai:{short_id}:obj_price",
                )
            ],
            [
                InlineKeyboardButton(
                    text="📄 Скиньте КП, мы подумаем",
                    callback_data=f"ai:{short_id}:obj_think",
                )
            ],
            [
                InlineKeyboardButton(
                    text="⬅️ Назад к сообщениям",
                    callback_data=f"ai:{short_id}:msg_menu",
                )
            ],
        ]
    )
    return keyboard


def make_ai_response_keyboard(short_id: str, action: str) -> InlineKeyboardMarkup:
    """
    Кнопки под сгенерированным ИИ сообщением:
    [🔄 Перегенерировать] | [⬅️ Скрыть сообщение]
    """
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🔄 Перегенерировать",
                    callback_data=f"ai:{short_id}:regen:{action}",
                ),
                InlineKeyboardButton(
                    text="⬅️ К меню заведения",
                    callback_data=f"ai:{short_id}:to_card",
                ),
            ]
        ]
    )
    return keyboard


# ==============================================================================
# Универсальные функции поиска (Официальный API или Автономный режим)
# ==============================================================================
async def resolve_search_text(query: str, max_results: int = 3) -> List[PlaceInfo]:
    """Выполняет поиск через официальный API или автономный бесплатный сервис."""
    if config.has_google_api_key():
        return await google_places_service.search_text(query, max_results=max_results)
    return await keyless_places_service.search_text(query, max_results=max_results)


async def resolve_search_by_url(url: str) -> List[PlaceInfo]:
    """Разворачивает ссылку через официальный API или автономный сервис."""
    if config.has_google_api_key():
        return await google_places_service.search_by_url(url)
    return await keyless_places_service.search_by_url(url)


async def resolve_search_nearby(
    lat: float, lng: float, radius: int = 200, keyword: Optional[str] = None
) -> List[PlaceInfo]:
    """Поиск ближайших заведений по координатам (для живого обхода по геопозиции)."""
    if config.has_google_api_key():
        return await google_places_service.search_nearby(
            lat=lat, lng=lng, radius=radius, keyword=keyword
        )
    return await keyless_places_service.search_nearby(
        lat=lat, lng=lng, radius=radius, keyword=keyword
    )


# ==============================================================================
# Middleware / Проверка доступа (Белый список)
# ==============================================================================
@router.message.outer_middleware()
async def admin_whitelist_message_middleware(handler, event: Message, data):
    """Проверяет, входит ли пользователь в белый список ADMIN_IDS (если он задан)."""
    user_id = event.from_user.id if event.from_user else 0
    if not config.is_admin(user_id):
        logger.warning(
            "Отклонен неавторизованный запрос от user_id=%s (@%s)",
            user_id,
            event.from_user.username if event.from_user else "unknown",
        )
        await event.answer(
            f"⛔️ <b>Доступ ограничен</b>\n\n"
            f"Этот бот предназначен исключительно для команды <b>HHtap</b>.\n"
            f"Ваш Telegram ID: <code>{user_id}</code>\n\n"
            f"Передайте этот ID администратору для добавления в белый список.",
            parse_mode=ParseMode.HTML,
        )
        return
    return await handler(event, data)


@router.callback_query.outer_middleware()
async def admin_whitelist_callback_middleware(handler, event: CallbackQuery, data):
    """Проверяет права доступа на нажатие inline-кнопок."""
    user_id = event.from_user.id if event.from_user else 0
    if not config.is_admin(user_id):
        await event.answer("⛔️ Доступ ограничен для команды HHtap.", show_alert=True)
        return
    return await handler(event, data)


# ==============================================================================
# Команды бота и Автопоиск ТОП-лидов
# ==============================================================================
def format_main_welcome_text() -> str:
    mode_desc = (
        "🟢 <b>Режим парсера:</b> Google Places API"
        if config.has_google_api_key()
        else "🟢 <b>Режим парсера:</b> Автономный SDK-парсер (с рейтингами и отзывами, без ключей)"
    )
    ai_desc = (
        f"🤖 <b>ИИ-ассистент:</b> Подключен ({config.anymodel_model})"
        if config.has_anymodel_key()
        else "🤖 <b>ИИ-ассистент:</b> Встроенный Smart-генератор HHtap"
    )
    return (
        "👋 <b>Добро пожаловать в комбайн лидогенерации HHtap!</b>\n\n"
        f"{mode_desc}\n"
        f"{ai_desc}\n\n"
        "🧭 <b>РАБОЧИЕ МОДУЛИ БОТА:</b>\n"
        "1️⃣ <b>🎯 Парсер высоких шансов продаж (ПО ЛОКАЦИИ):</b> собирает ВСЕ бизнесы на выбранной улице и выдаёт пачками по <b>5 ЛУЧШИХ</b> в двух режимах: <b>⭐️ Google Reviews</b> и <b>📸 Instagram</b>!\n"
        "2️⃣ <b>⭐️ Google Reviews NFC:</b> точечный поиск заведений, 2 прямые ссылки для NFC Tools, контакты и ИИ-питчи.\n"
        "3️⃣ <b>📸 Instagram NFC:</b> поиск по названию с припиской <code>инста</code>/<code>insta</code> (<code>Kamolon Osh insta</code>), либо по <code>@username</code> / ссылке.\n"
        "4️⃣ <b>🟡 Яндекс Карты NFC:</b> поиск с припиской <code>яндекс</code>/<code>yandex</code>/<code>tandex</code> (например: <code>Kamolon Osh яндекс</code> или <code>Roni, Яндекс</code>) или через кнопку режима!\n"
        "5️⃣ <b>🟢 2ГИС NFC:</b> поиск с припиской <code>2гис</code>/<code>2gis</code> (например: <code>Roni 2гис</code> или <code>Чайкоф, 2ГИС</code>) или через кнопку режима!"
    )


def format_insta_mode_prompt() -> str:
    return (
        "📸 <b>Режим: Instagram NFC</b>\n\n"
        "Отправьте название бизнеса с припиской <code>insta</code> / <code>инста</code> или готовый никнейм:\n"
        "• По названию бизнеса (бот сам найдёт ник!): <code>Kamolon Osh insta</code> или <code>Камолон Ош инста</code>\n"
        "• Чистый никнейм: <code>phoenix_math_school</code> или <code>@phoenix_math_school</code>\n"
        "• Полную ссылку: <code>https://www.instagram.com/phoenix_math_school/</code>\n\n"
        "⚡️ Бот мгновенно выдаст <b>2 готовые ссылки для записи в NFC Tools</b> "
        "(основную с <code>igsh</code> для iOS/Android и прямой Deep Link) + кнопки генерации ИИ-питчей и Комбо-оффера!"
    )


def format_yandex_mode_prompt() -> str:
    return (
        "🟡 <b>Включён режим: Яндекс Карты NFC</b>\n\n"
        "Отправьте <b>название любого заведения</b> (или прямую ссылку на Яндекс Карты) — "
        "бот сразу найдёт организацию и выдаст готовые ссылки для отзывов в NFC Tools!\n\n"
        "💡 <i>Лайфхак: из любого другого режима просто допишите <code>яндекс</code> / <code>yandex</code> / <code>tandex</code> в конце:</i>\n"
        "• <code>Kamolon Osh яндекс</code>\n"
        "• <code>Roni Pizza, Яндекс</code>\n"
        "• <code>Soul Bakery Паркент yandex</code>"
    )


def format_2gis_mode_prompt() -> str:
    return (
        "🟢 <b>Включён режим: 2ГИС NFC</b>\n\n"
        "Отправьте <b>название любого заведения</b> (или прямую ссылку на 2ГИС) — "
        "бот сразу найдёт фирму, рейтинг и выдаст готовые ссылки на отзывы для NFC Tools!\n\n"
        "💡 <i>Лайфхак: из любого другого режима просто допишите <code>2гис</code> / <code>2gis</code> в конце:</i>\n"
        "• <code>Roni Pizza 2гис</code>\n"
        "• <code>Чайкоф Ц1, 2ГИС</code>\n"
        "• <code>Kamolon Osh 2gis</code>"
    )


@router.message(CommandStart())
async def cmd_start(message: Message):
    """Приветственное сообщение, нижняя клавиатура и стартовое меню выбора режима."""
    if message.from_user:
        user_modes[message.from_user.id] = "google"
        user_hc_pending_mode.pop(message.from_user.id, None)

    await message.answer(
        format_main_welcome_text(),
        parse_mode=ParseMode.HTML,
        reply_markup=make_main_reply_keyboard(),
    )
    await message.answer(
        "👇 <b>Выберите режим работы или нажмите «🎯 Парсер высоких шансов продаж»:</b>",
        parse_mode=ParseMode.HTML,
        reply_markup=make_start_mode_inline_keyboard(),
    )


@router.message(Command("emoji"))
async def cmd_test_custom_emoji(message: Message):
    """
    Тестер премиум-эмодзи:
    Отправь `/emoji ` + любой премиум-эмодзи (или сделай reply с `/emoji` на сообщение с эмодзи),
    и бот проверит его ID и возможность отправки в тексте и на кнопке.
    """
    custom_ids: List[str] = []
    for src in (message, message.reply_to_message):
        if src and src.entities:
            for ent in src.entities:
                if ent.type == "custom_emoji" and ent.custom_emoji_id:
                    custom_ids.append(ent.custom_emoji_id)

    if not custom_ids:
        await message.reply(
            "✨ <b>Проверка премиум-эмодзи для бота:</b>\n\n"
            "Напиши <code>/emoji </code> и вставь рядом любой премиум-эмодзи (или ответь командой <code>/emoji</code> на сообщение с эмодзи).\n"
            "Я достану его <code>emoji_id</code> и проверю, пропускает ли Telegram его на кнопках и в тексте!",
            parse_mode=ParseMode.HTML,
        )
        return

    eid = custom_ids[0]
    try:
        test_kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="Тестовая кнопка с иконкой",
                        callback_data="hc:noop",
                        icon_custom_emoji_id=eid,
                        style="primary",
                    )
                ]
            ]
        )
        await message.reply(
            f"✅ <b>ID:</b> <code>{eid}</code>\n"
            f'В тексте: <tg-emoji emoji-id="{eid}">⭐️</tg-emoji>\n'
            "И на кнопке ниже 👇",
            parse_mode=ParseMode.HTML,
            reply_markup=test_kb,
        )
    except Exception as e:
        await message.reply(
            f"ℹ️ <b>ID найден:</b> <code>{eid}</code>\n"
            f"⚠️ Но Telegram пока не разрешает этому боту отправлять премиум-эмодзи без статуса Fragment:\n<code>{html.escape(str(e))}</code>",
            parse_mode=ParseMode.HTML,
        )


# ==============================================================================
# 🎯 ПАРСЕР ВЫСОКИХ ШАНСОВ ПРОДАЖ ПО ЛОКАЦИИ (Пачки по 5 лучших бизнесов)
# ==============================================================================
HC_PAGE_SIZE = 5


def make_hc_main_inline_keyboard(last_loc: Optional[str] = None) -> InlineKeyboardMarkup:
    """
    Главные ИНЛАЙН-КНОПКИ внутри Парсера высоких шансов продаж:
    1) 🗺 Экспресс-Рейд: Ц-1 (Ипак Йули ➔ Экопарк)
    2) ⭐️ Google Reviews (плохие отзывы и их малое количество)
    3) 📸 Instagram (мало подписчиков и слабый поток из инсты)
    4) ✍️ Ввести СВОЮ улицу / любую локацию вручную
    """
    rows: List[List[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text="🗺 Экспресс-Рейд: Ц-1 (Ипак Йули ➔ Экопарк)",
                callback_data="c1_route:0",
            )
        ],
        [
            InlineKeyboardButton(
                text="⭐️ Google Reviews (Плохие отзывы / мало оценок)",
                callback_data="hc:mode:google",
            )
        ],
        [
            InlineKeyboardButton(
                text="📸 Instagram (Мало подписчиков / слабый поток)",
                callback_data="hc:mode:insta",
            )
        ],
        [
            InlineKeyboardButton(
                text="✍️ Ввести СВОЮ улицу / любую локацию",
                callback_data="hc:custom:choose",
            )
        ],
    ]
    if last_loc:
        short_loc = last_loc[:22]
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"⚡ Google: {short_loc}",
                    callback_data="hc:run_last:google",
                ),
                InlineKeyboardButton(
                    text=f"⚡ Insta: {short_loc}",
                    callback_data="hc:run_last:insta",
                ),
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def make_hc_location_keyboard(
    mode: str,
    last_loc: Optional[str] = None,
    page: int = 1,
) -> InlineKeyboardMarkup:
    """
    Инлайн-клавиатура выбора локации:
    - На самом верху: крупная кнопка «✍️ Ввести СВОЮ улицу / любую локацию вручную»
    - Ниже: 18 популярных улиц Ташкента (на 2 страницах) для быстрого старта в 1 клик.
    """
    rows: List[List[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text="✍️ Ввести СВОЮ улицу / любую локацию вручную",
                callback_data=f"hc:custom:{mode}",
            )
        ]
    ]
    if last_loc:
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"🚀 Пробить выбранную: «{last_loc[:24]}»",
                    callback_data=f"hc:run_last:{mode}",
                )
            ]
        )

    source_dict = POPULAR_LOCATIONS if page == 1 else EXTRA_LOCATIONS
    loc_items = list(source_dict.items())
    for i in range(0, len(loc_items), 2):
        pair = loc_items[i : i + 2]
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"📍 {title}",
                    callback_data=f"hc:loc:{mode}:{key}",
                )
                for key, title in pair
            ]
        )

    if page == 1:
        rows.append(
            [
                InlineKeyboardButton(
                    text="🗺 Ещё 10 улиц Ташкента (Бабура, Нукусская, Лабзак...) ➡️",
                    callback_data=f"hc:more_locs:{mode}:2",
                )
            ]
        )
    else:
        rows.append(
            [
                InlineKeyboardButton(
                    text="⬅️ Основные улицы (Шевченко, Паркентская, Руставели...)",
                    callback_data=f"hc:more_locs:{mode}:1",
                )
            ]
        )

    other_mode = "insta" if mode == "google" else "google"
    other_label = "📸 Режим: Instagram" if other_mode == "insta" else "⭐️ Режим: Google Карты"
    rows.append(
        [
            InlineKeyboardButton(text=other_label, callback_data=f"hc:mode:{other_mode}"),
            InlineKeyboardButton(text="⬅️ Назад", callback_data="hc:menu"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _clean_short_biz_name(name: str) -> str:
    """Убирает лишний SEO-мусор после '|' или '—' из длинных названий заведений для чистоты UI."""
    if not name:
        return "Заведение"
    short = name.split("|")[0].split(" - ")[0].split(" — ")[0].strip()
    return short[:38] if short else name[:38]


def _clean_short_address(address: str) -> str:
    """Форматирует лаконичный адрес с улицей и номером дома без дублей 'Ташкент UZ Tashkent'."""
    if not address:
        return "Ташкент"
    raw_parts = [p.strip() for p in address.split(",") if p.strip()]
    clean_parts: List[str] = []
    for part in raw_parts:
        p_clean = re.sub(
            r"\b(?:Ташкент|Tashkent|Toshkent|Тоshkent|UZ|Узбекистан|Oʻzbekiston|\d{6})\b",
            "",
            part,
            flags=re.IGNORECASE,
        ).strip(" ,.-")
        if p_clean and p_clean.lower() not in [cp.lower() for cp in clean_parts]:
            clean_parts.append(p_clean)
        if len(clean_parts) >= 2:
            break
    joined = ", ".join(clean_parts)
    return joined[:42] if joined else "Ташкент"


def format_hc_menu_text(last_loc: Optional[str] = None) -> str:
    loc_hint = (
        f"\n📍 Активная локация: <b>{html.escape(last_loc)}</b>\n"
        if last_loc
        else ""
    )
    return (
        "🎯 <b>Парсер высоких шансов продаж</b>\n\n"
        "Бот собирает реальные бизнесы на <b>ЛЮБОЙ улице Ташкента</b>, проверяет их и выдаёт <b>пачками по 5 ЛУЧШИХ</b>:\n\n"
        "⭐️ <b>Google Reviews</b> — точки с плохим рейтингом и малым числом отзывов.\n"
        "📸 <b>Instagram</b> — 100% проверенные бизнесы Ташкента, у которых <b>мало подписчиков</b> и слабый поток.\n\n"
        "🛣 <b>Как выбрать ЛЮБУЮ улицу:</b>\n"
        "• Нажмите кнопку <b>«✍️ Ввести СВОЮ улицу / любую локацию»</b> (или просто напишите название улицы прямо в чат!)\n"
        "• Или отправьте свою <b>Геопозицию (📎 ➔ Геопозиция)</b>, чтобы пробить улицу, на которой вы стоите!\n"
        f"{loc_hint}\n"
        "👇 <b>Выберите режим или введите свою улицу:</b>"
    )


def format_hc_pack_page(
    pack: HighChanceLocationPack,
    mode: str,
    page_idx: int,
) -> str:
    """Форматирует чистую, удобную для чтения пачку из 5 ЛУЧШИХ бизнесов с синими кликабельными ссылками."""
    items = pack.google_leads if mode == "google" else pack.insta_leads
    total = len(items)
    if total == 0:
        mode_title = "Google Reviews" if mode == "google" else "Instagram"
        return (
            f"🔍 <b>На улице «{html.escape(pack.location_query)}» подходящих точек ({mode_title}) не найдено.</b>\n\n"
            "Попробуйте указать соседнюю улицу или более широкую локацию."
        )

    total_pages = max(1, (total + HC_PAGE_SIZE - 1) // HC_PAGE_SIZE)
    page_idx = max(0, min(page_idx, total_pages - 1))
    start = page_idx * HC_PAGE_SIZE
    end = min(start + HC_PAGE_SIZE, total)
    page_slice = items[start:end]

    if mode == "google":
        lines = [
            f"⭐️ <b>GOOGLE КАРТЫ • Плохие отзывы / Мало оценок</b>",
            f"📍 <b>{html.escape(pack.location_query)}</b>  •  Стр. <b>{page_idx + 1}/{total_pages}</b> (Всего: {total})",
            "────────────────────",
        ]
        for idx, lead in enumerate(page_slice, start=start + 1):
            p = lead.place
            short_name = html.escape(_clean_short_biz_name(p.name))
            r_str = f"{p.rating:.1f}⭐️" if p.rating is not None else "Без оценки"
            rev_str = f"{p.user_ratings_total or 0} отз."
            phone_info = parse_uz_phone(p.phone)
            phone_val = (phone_info.get("raw") or phone_info.get("e164") or p.phone or "").strip()
            phone_str = f"  •  📞 <code>{html.escape(phone_val)}</code>" if phone_val else ""
            addr_short = html.escape(_clean_short_address(p.address))
            maps_open_url = html.escape(p.google_maps_url or lead.fast_app_url)
            lines.append(
                f"\n<b>{idx}. {short_name}</b> — <b>{r_str}</b> ({rev_str})\n"
                f"🎯 Нужно <b>+{lead.needed_5stars} оценок 5⭐️</b> до {lead.target_rating:.1f}⭐️  •  <a href=\"{maps_open_url}\">Открыть в Картах ↗️</a>\n"
                f"📍 {addr_short}{phone_str}\n"
                f"⚡️ App: <code>{html.escape(lead.fast_app_url)}</code>\n"
                f"⭐️ 5⭐️: <code>{html.escape(lead.direct_5star_url)}</code>"
            )
        lines.append(
            "\n💡 <i>Тапните на код-ссылку для копирования в NFC Tools или нажмите 1️⃣–5️⃣ для карточки и ИИ-питча.</i>"
        )
        return "\n".join(lines)

    # Режим: Instagram (Мало подписчиков / слабый поток) — ЧИСТЫЙ UI + СИНЯЯ ССЫЛКА "Перейти на аккаунт ↗️"
    lines = [
        f"📸 <b>ИНСТАГРАМ • Мало подписчиков</b>",
        f"📍 <b>{html.escape(pack.location_query)}</b>  •  Стр. <b>{page_idx + 1}/{total_pages}</b> (Проверено: {total} бизнесов)",
        "────────────────────",
    ]
    for idx, lead in enumerate(page_slice, start=start + 1):
        p = lead.place
        short_name = html.escape(_clean_short_biz_name(p.name))
        phone_info = parse_uz_phone(p.phone)
        phone_val = (phone_info.get("raw") or phone_info.get("e164") or p.phone or "").strip()
        phone_str = f"  •  📞 <code>{html.escape(phone_val)}</code>" if phone_val else ""
        addr_short = html.escape(_clean_short_address(p.address))
        u_esc = html.escape(lead.ig_username)
        web_url = f"https://www.instagram.com/{u_esc}/"
        flw_str = f"{lead.followers:,}".replace(",", " ") + " подп."
        posts_str = f" ({lead.posts} публ.)" if getattr(lead, "posts", 0) else ""
        lines.append(
            f"\n<b>{idx}. {short_name}</b>  •  🔥 <b>{flw_str}</b>{posts_str}\n"
            f"👤 <b>@{u_esc}</b> — <a href=\"{web_url}\">Перейти на аккаунт ↗️</a>\n"
            f"📍 {addr_short}{phone_str}\n"
            f"🏷 NFC: <code>{html.escape(lead.primary_nfc_url)}</code>"
        )
    lines.append(
        "\n💡 <i>Нажмите синюю кнопку «Перейти на аккаунт ↗️» для проверки профиля, или тапните NFC-ссылку для копирования!</i>"
    )
    return "\n".join(lines)


def make_hc_pack_keyboard(
    pack: HighChanceLocationPack,
    mode: str,
    page_idx: int,
) -> InlineKeyboardMarkup:
    """
    Компактная и понятная инлайн-клавиатура под пачкой из 5 лучших бизнесов:
    - Ряд 1: [ ⬅️ Назад ] | [ 1 / 4 ] | [ Дальше (Ещё 5) ➡️ ]
    - Ряд 2: [ 1️⃣ ] [ 2️⃣ ] [ 3️⃣ ] [ 4️⃣ ] [ 5️⃣ ] (открыть карточку и ИИ-скрипты)
    - Ряд 3: [ 🔄 Переключить на Google Карты / Instagram ] | [ 📍 Другая улица ]
    """
    items = pack.google_leads if mode == "google" else pack.insta_leads
    total = len(items)
    total_pages = max(1, (total + HC_PAGE_SIZE - 1) // HC_PAGE_SIZE)
    page_idx = max(0, min(page_idx, total_pages - 1))
    start = page_idx * HC_PAGE_SIZE
    end = min(start + HC_PAGE_SIZE, total)

    rows: List[List[InlineKeyboardButton]] = []

    # Ряд 1: Стрелки навигации по пачкам из 5 бизнесов
    nav_row: List[InlineKeyboardButton] = []
    if page_idx > 0:
        nav_row.append(
            InlineKeyboardButton(
                text="⬅️ Назад",
                callback_data=f"hc:page:{pack.pack_id}:{mode}:{page_idx - 1}",
            )
        )
    nav_row.append(
        InlineKeyboardButton(
            text=f"📄 {page_idx + 1} / {total_pages}",
            callback_data="hc:noop",
        )
    )
    if page_idx + 1 < total_pages:
        nav_row.append(
            InlineKeyboardButton(
                text="Дальше (Ещё 5) ➡️",
                callback_data=f"hc:page:{pack.pack_id}:{mode}:{page_idx + 1}",
            )
        )
    rows.append(nav_row)

    # Ряд 2: Кнопки 1️⃣..5️⃣ для открытия полной карточки и ИИ-питчей любого из 5 бизнесов
    num_emojis = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣"]
    item_btns: List[InlineKeyboardButton] = []
    for local_i, abs_i in enumerate(range(start, end)):
        item_btns.append(
            InlineKeyboardButton(
                text=num_emojis[local_i],
                callback_data=f"hc:item:{pack.pack_id}:{mode}:{abs_i}",
            )
        )
    if item_btns:
        rows.append(item_btns)

    # Ряд 3: Переключение режима на этой же улице + выбор/ввод любой другой улицы + обновление
    other_mode = "insta" if mode == "google" else "google"
    other_btn_text = "📸 Режим: Instagram" if other_mode == "insta" else "⭐️ Режим: Google Карты"
    rows.append(
        [
            InlineKeyboardButton(
                text=other_btn_text,
                callback_data=f"hc:switch:{pack.pack_id}:{other_mode}",
            ),
            InlineKeyboardButton(
                text="✍️ Своя / Другая улица",
                callback_data=f"hc:mode:{mode}",
            ),
            InlineKeyboardButton(
                text="🔄",
                callback_data=f"hc:refresh:{pack.pack_id}:{mode}",
            ),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def execute_high_chance_scan(
    target_message: Message,
    location_query: str,
    mode: str,
    user_id: int = 0,
    edit_existing: bool = False,
    force_refresh: bool = False,
):
    """
    Автономно собирает ВСЕ бизнесы на заданной локации (любой улице/ориентире Ташкента),
    ранжирует их по выбранному критерию (Google Reviews или Instagram с малым числом подписчиков)
    и выводит первую пачку из 5 ЛУЧШИХ!
    """
    loc_clean = location_query.strip()
    if user_id:
        user_last_hc_location[user_id] = loc_clean
        user_hc_pending_mode.pop(user_id, None)

    mode_label = (
        "⭐️ Google Карты (плохие отзывы и мало оценок)"
        if mode == "google"
        else "📸 Instagram (мало подписчиков и слабый поток)"
    )
    status_text = (
        f"🛰 <b>Шаг 1/2: Собираю все бизнесы на улице «{html.escape(loc_clean)}»...</b>\n"
        f"🧭 Режим: <b>{mode_label}</b>"
    )

    if edit_existing:
        status_msg = target_message
        try:
            await status_msg.edit_text(status_text, parse_mode=ParseMode.HTML)
        except Exception:
            status_msg = await target_message.answer(status_text, parse_mode=ParseMode.HTML)
    else:
        status_msg = await target_message.answer(status_text, parse_mode=ParseMode.HTML)

    async with ChatActionSender.typing(bot=target_message.bot, chat_id=target_message.chat.id):
        try:
            loc_key = loc_clean.lower()
            if not force_refresh and loc_key in hc_places_cache and hc_places_cache[loc_key]:
                places = hc_places_cache[loc_key]
            else:
                places = await collect_all_location_places(loc_clean)
                if places:
                    hc_places_cache[loc_key] = places
                    if len(hc_places_cache) > 100:
                        oldest_k = next(iter(hc_places_cache))
                        del hc_places_cache[oldest_k]

            if not places:
                await status_msg.edit_text(
                    f"🔍 <b>На локации «{html.escape(loc_clean)}» заведений не найдено.</b>\n\n"
                    "Попробуйте ввести название улицы иначе (например: <code>улица Бабура</code>, <code>Нукусская</code>, <code>Тараса Шевченко</code>):",
                    parse_mode=ParseMode.HTML,
                    reply_markup=make_hc_location_keyboard(mode),
                )
                return

            google_leads = rank_google_reviews_leads(places)
            insta_leads: List[HighChanceInstaLead] = []
            if mode == "insta":
                if not force_refresh and loc_key in hc_insta_leads_cache and hc_insta_leads_cache[loc_key]:
                    insta_leads = hc_insta_leads_cache[loc_key]
                else:
                    try:
                        await status_msg.edit_text(
                            f"🔎 <b>Шаг 2/2: Нашёл {len(places)} заведений на «{html.escape(loc_clean)}»!</b>\n"
                            "<i>Проверяю подлинность их Instagram-аккаунтов (телефоны, биографии, Ташкент) и считаю подписчиков...</i>",
                            parse_mode=ParseMode.HTML,
                        )
                    except Exception:
                        pass
                    insta_leads = await rank_instagram_low_followers_leads(places)
                    if insta_leads:
                        hc_insta_leads_cache[loc_key] = insta_leads
                        if len(hc_insta_leads_cache) > 100:
                            oldest_ig_k = next(iter(hc_insta_leads_cache))
                            del hc_insta_leads_cache[oldest_ig_k]
            elif loc_key in hc_insta_leads_cache:
                insta_leads = hc_insta_leads_cache[loc_key]

            pack_id = uuid.uuid4().hex[:8]
            pack = HighChanceLocationPack(
                pack_id=pack_id,
                location_query=loc_clean,
                mode=mode,
                total_scanned=len(places),
                google_leads=google_leads,
                insta_leads=insta_leads,
            )
            hc_pack_cache[pack_id] = pack
            if len(hc_pack_cache) > 300:
                oldest_pack = next(iter(hc_pack_cache))
                del hc_pack_cache[oldest_pack]

            page_text = format_hc_pack_page(pack, mode=mode, page_idx=0)
            page_kb = make_hc_pack_keyboard(pack, mode=mode, page_idx=0)
            await status_msg.edit_text(
                page_text,
                parse_mode=ParseMode.HTML,
                reply_markup=page_kb,
                disable_web_page_preview=True,
            )
        except Exception as e:
            logger.exception("Ошибка Парсера высоких шансов продаж на '%s': %s", loc_clean, e)
            await status_msg.edit_text(
                f"⚠️ <b>Ошибка при сканировании локации «{html.escape(loc_clean)}»:</b>\n<code>{html.escape(str(e))}</code>",
                parse_mode=ParseMode.HTML,
                reply_markup=make_hc_main_inline_keyboard(loc_clean),
            )


async def execute_high_chance_gps_scan(
    target_message: Message,
    lat: float,
    lng: float,
    mode: str,
    user_id: int = 0,
    edit_existing: bool = False,
):
    """
    Сканирует ВСЕ бизнесы вокруг точной GPS-геопозиции пользователя и выдаёт пачками по 5 ЛУЧШИХ
    (⭐️ Google Reviews или 📸 Instagram с малым числом подписчиков).
    """
    if user_id:
        user_hc_pending_mode.pop(user_id, None)

    loc_label = f"Моё местоположение ({lat:.4f}, {lng:.4f})"
    loc_key = f"gps:{lat:.3f}:{lng:.3f}"
    mode_label = (
        "⭐️ Google Карты (плохие отзывы и мало оценок)"
        if mode == "google"
        else "📸 Instagram (мало подписчиков и слабый поток)"
    )
    status_text = (
        f"🛰 <b>Шаг 1/2: Сканирую все бизнесы вокруг вашей геопозиции...</b>\n"
        f"🧭 Режим: <b>{mode_label}</b>"
    )
    if edit_existing:
        status_msg = target_message
        try:
            await status_msg.edit_text(status_text, parse_mode=ParseMode.HTML)
        except Exception:
            status_msg = await target_message.answer(status_text, parse_mode=ParseMode.HTML)
    else:
        status_msg = await target_message.answer(status_text, parse_mode=ParseMode.HTML)

    async with ChatActionSender.typing(bot=target_message.bot, chat_id=target_message.chat.id):
        try:
            if loc_key in hc_places_cache and hc_places_cache[loc_key]:
                places = hc_places_cache[loc_key]
            else:
                places = await collect_all_nearby_places(lat, lng, radius_km=1.3)
                if places:
                    hc_places_cache[loc_key] = places

            if not places:
                await status_msg.edit_text(
                    "🔍 <b>Рядом с вашей геопозицией заведений не обнаружено.</b>\n"
                    "Напишите название улицы текстом:",
                    parse_mode=ParseMode.HTML,
                    reply_markup=make_hc_location_keyboard(mode),
                )
                return

            google_leads = rank_google_reviews_leads(places)
            insta_leads: List[HighChanceInstaLead] = []
            if mode == "insta":
                if loc_key in hc_insta_leads_cache and hc_insta_leads_cache[loc_key]:
                    insta_leads = hc_insta_leads_cache[loc_key]
                else:
                    try:
                        await status_msg.edit_text(
                            f"🔎 <b>Шаг 2/2: Нашёл {len(places)} заведений вокруг вас!</b>\n"
                            "<i>Проверяю подлинность их Instagram-аккаунтов и считаю подписчиков...</i>",
                            parse_mode=ParseMode.HTML,
                        )
                    except Exception:
                        pass
                    insta_leads = await rank_instagram_low_followers_leads(places)
                    if insta_leads:
                        hc_insta_leads_cache[loc_key] = insta_leads

            pack_id = uuid.uuid4().hex[:8]
            pack = HighChanceLocationPack(
                pack_id=pack_id,
                location_query=loc_label,
                mode=mode,
                total_scanned=len(places),
                google_leads=google_leads,
                insta_leads=insta_leads,
            )
            hc_pack_cache[pack_id] = pack
            page_text = format_hc_pack_page(pack, mode=mode, page_idx=0)
            page_kb = make_hc_pack_keyboard(pack, mode=mode, page_idx=0)
            await status_msg.edit_text(
                page_text,
                parse_mode=ParseMode.HTML,
                reply_markup=page_kb,
                disable_web_page_preview=True,
            )
        except Exception as e:
            logger.exception("Ошибка GPS-сканирования Парсера шансов: %s", e)
            await status_msg.edit_text(
                f"⚠️ <b>Ошибка при сканировании геопозиции:</b>\n<code>{html.escape(str(e))}</code>",
                parse_mode=ParseMode.HTML,
                reply_markup=make_hc_main_inline_keyboard(),
            )


@router.message(Command("c1"))
@router.message(Command("raid_c1"))
async def handle_cmd_c1_route(message: Message):
    """Мгновенное открытие пешего маршрута Ц-1 (Ипак Йули -> Экопарк)."""
    text = format_c1_route_page(0)
    kb = make_c1_route_keyboard(0)
    await message.answer(text, parse_mode=ParseMode.HTML, reply_markup=kb, disable_web_page_preview=True)


@router.callback_query(F.data.startswith("c1_route:"))
async def handle_c1_route_callback(callback: CallbackQuery):
    parts = callback.data.split(":")
    page_idx = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
    text = format_c1_route_page(page_idx)
    kb = make_c1_route_keyboard(page_idx)
    try:
        await callback.message.edit_text(
            text,
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
            disable_web_page_preview=True,
        )
    except Exception:
        pass
    await callback.answer(f"📦 Ц-1 • Стр. {page_idx + 1}")


@router.callback_query(F.data == "c1_sectors")
async def handle_c1_sectors_callback(callback: CallbackQuery):
    """Открывает меню выбора сектора Ц-1 в 1 клик."""
    kb = make_c1_sectors_keyboard()
    try:
        await callback.message.edit_text(
            "🗺 <b>Выберите сектор Ц-1 для мгновенного перехода:</b>\n\n"
            "• <b>🏢 1. Хамид Олимжон (Банк Ипак Йули)</b> — 12 мест\n"
            "• <b>🏘 2. Массив Буюк Ипак Йули (дома 26-31)</b> — 17 мест\n"
            "• <b>🌳 3. Экопарк & Тараккиёт</b> — 5 мест\n"
            "• <b>🍕 4. Улица Узбекистон Овози</b> — 9 мест\n"
            "• <b>☕️ 5. Улица Садыка Азимова</b> — 12 мест\n"
            "• <b>💈 6. Улица Яхъё Гулямова</b> — 8 мест\n"
            "• <b>🏙 7. Улица Шахрисабз & Истикбол</b> — 55 мест\n\n"
            "👇 <i>Нажмите сектор, где вы сейчас находитесь:</i>",
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
        )
    except Exception:
        pass
    await callback.answer("Секторы Ц-1")


@router.callback_query(F.data == "c1_noop")
async def handle_c1_noop(callback: CallbackQuery):
    await callback.answer("Используйте стрелки ⬅️ Назад и Дальше (Ещё 5) ➡️ для листания маршрута")


@router.message(Command("parser"))
@router.message(F.text == BTN_HIGH_CHANCE)
async def handle_high_chance_menu_btn(message: Message):
    """Открывает Парсер высоких шансов продаж с двумя инлайн-кнопками (Google Reviews / Instagram)."""
    user_id = message.from_user.id if message.from_user else 0
    user_hc_pending_mode[user_id] = "choose"
    last_loc = user_last_hc_location.get(user_id)
    await message.answer(
        format_hc_menu_text(last_loc),
        parse_mode=ParseMode.HTML,
        reply_markup=make_hc_main_inline_keyboard(last_loc),
    )


@router.callback_query(F.data.startswith("hc:"))
async def handle_high_chance_callbacks(callback: CallbackQuery):
    """
    Обработчик всех инлайн-кнопок Парсера высоких шансов продаж:
    - hc:menu — главное меню с 2 инлайн-кнопками (⭐️ Google Reviews | 📸 Instagram) + кнопка ввода своей улицы
    - hc:mode:{google|insta} — выбор режима и запрос локации
    - hc:custom:{mode} — ручной ввод ЛЮБОЙ своей улицы/локации (открывает клавиатуру ввода с подсказкой)
    - hc:more_locs:{mode}:{page} — переключение страниц готовых улиц Ташкента (18 улиц)
    - hc:loc:{mode}:{loc_key} — запуск по пресету популярной улицы
    - hc:gps:{mode}:{lat}:{lng} — запуск по живой GPS-геопозиции
    - hc:run_last:{mode} — запуск по последней введённой пользователем локации
    - hc:page:{pack_id}:{mode}:{page_idx} — перелистывание пачек по 5 бизнесов (⬅️ Назад / Дальше (Ещё 5) ➡️)
    - hc:switch:{pack_id}:{mode} — переключение Google Reviews <-> Instagram на той же локации
    - hc:item:{pack_id}:{mode}:{abs_idx} — открытие детальной карточки выбранного бизнеса (1️⃣..5️⃣)
    """
    parts = callback.data.split(":")
    action = parts[1] if len(parts) > 1 else "menu"
    user_id = callback.from_user.id if callback.from_user else 0

    if action == "noop":
        await callback.answer("Используйте стрелки ⬅️ Назад и Дальше (Ещё 5) ➡️ для листания пачек")
        return

    if action == "menu":
        user_hc_pending_mode[user_id] = "choose"
        last_loc = user_last_hc_location.get(user_id)
        try:
            await callback.message.edit_text(
                format_hc_menu_text(last_loc),
                parse_mode=ParseMode.HTML,
                reply_markup=make_hc_main_inline_keyboard(last_loc),
            )
        except Exception:
            await callback.message.answer(
                format_hc_menu_text(last_loc),
                parse_mode=ParseMode.HTML,
                reply_markup=make_hc_main_inline_keyboard(last_loc),
            )
        await callback.answer("🎯 Парсер высоких шансов продаж")
        return

    if action == "custom" and len(parts) >= 3:
        mode = parts[2]  # "google" | "insta" | "choose"
        user_hc_pending_mode[user_id] = mode
        mode_badge = (
            "⭐️ Google Reviews (плохие отзывы / мало оценок)"
            if mode == "google"
            else (
                "📸 Instagram (мало подписчиков / слабый поток)"
                if mode == "insta"
                else "⭐️ Google Карты / 📸 Instagram"
            )
        )
        await callback.answer("✍️ Напишите любую улицу в чат!")
        await callback.message.answer(
            f"✍️ <b>Ввод СВОЕЙ улицы / локации</b>\n"
            f"🧭 Режим: <b>{mode_badge}</b>\n\n"
            "👇 <b>Напишите название ЛЮБОЙ улицы, квартала или ориентира в чат прямо сейчас:</b>\n"
            "• <code>улица Бабура</code>\n"
            "• <code>Нукусская</code>\n"
            "• <code>Садыка Азимова</code>\n"
            "• <code>Махтумкули</code>\n"
            "• <code>Лабзак</code> / <code>ЦУМ</code> / <code>Чиланзар 9 квартал</code> и т.д.\n\n"
            "📍 <i>Или отправьте свою <b>Геопозицию (📎 ➔ Геопозиция)</b>, чтобы бот собрал все бизнесы прямо вокруг вас!</i>",
            parse_mode=ParseMode.HTML,
            reply_markup=ForceReply(
                selective=True,
                input_field_placeholder="Напишите любую улицу (Бабура, Нукусская, Лабзак)...",
            ),
        )
        return

    if action == "more_locs" and len(parts) >= 4:
        mode = parts[2]
        try:
            loc_page = int(parts[3])
        except ValueError:
            loc_page = 1
        user_hc_pending_mode[user_id] = mode
        last_loc = user_last_hc_location.get(user_id)
        try:
            await callback.message.edit_reply_markup(
                reply_markup=make_hc_location_keyboard(mode, last_loc, page=loc_page)
            )
        except Exception:
            pass
        await callback.answer(f"📍 Список улиц (стр. {loc_page}/2)")
        return

    if action == "mode" and len(parts) >= 3:
        mode = parts[2]
        user_hc_pending_mode[user_id] = mode
        last_loc = user_last_hc_location.get(user_id)
        if mode == "google":
            prompt_text = (
                "⭐️ <b>Режим парсера: Google Reviews (Плохие отзывы / мало оценок)</b>\n\n"
                "✍️ <b>Как выбрать ЛЮБУЮ улицу:</b>\n"
                "• Нажмите кнопку <b>«✍️ Ввести СВОЮ улицу / любую локацию вручную»</b> (или просто напишите любую улицу прямо в чат: <code>Бабура</code>, <code>Нукусская</code>, <code>Лабзак</code> и т.д.)\n"
                "• Или отправьте <b>Геопозицию (📎 ➔ Геопозиция)</b>\n"
                "• Или нажмите на одну из готовых улиц ниже:"
            )
        else:
            prompt_text = (
                "📸 <b>Режим парсера: Instagram (Мало подписчиков / слабый поток)</b>\n\n"
                "✍️ <b>Как выбрать ЛЮБУЮ улицу:</b>\n"
                "• Нажмите кнопку <b>«✍️ Ввести СВОЮ улицу / любую локацию вручную»</b> (или просто напишите любую улицу прямо в чат: <code>Бабура</code>, <code>Нукусская</code>, <code>Лабзак</code> и т.д.)\n"
                "• Или отправьте <b>Геопозицию (📎 ➔ Геопозиция)</b>\n"
                "• Или нажмите на одну из готовых улиц ниже:"
            )
        try:
            await callback.message.edit_text(
                prompt_text,
                parse_mode=ParseMode.HTML,
                reply_markup=make_hc_location_keyboard(mode, last_loc, page=1),
            )
        except Exception:
            await callback.message.answer(
                prompt_text,
                parse_mode=ParseMode.HTML,
                reply_markup=make_hc_location_keyboard(mode, last_loc, page=1),
            )
        await callback.answer("📍 Введите свою улицу или выберите из списка")
        return

    if action == "loc" and len(parts) >= 4:
        mode = parts[2]
        loc_key = parts[3]
        loc_title = ALL_PRESET_LOCATIONS.get(loc_key, loc_key)
        await callback.answer(f"🚀 Собираю бизнесы на «{loc_title}»...")
        await execute_high_chance_scan(
            callback.message,
            location_query=loc_title,
            mode=mode,
            user_id=user_id,
            edit_existing=True,
        )
        return

    if action == "gps" and len(parts) >= 5:
        mode = parts[2]
        try:
            lat = float(parts[3])
            lng = float(parts[4])
        except ValueError:
            await callback.answer("Ошибка координат", show_alert=True)
            return
        await callback.answer("🛰 Сканирую бизнесы вокруг вашей геопозиции...")
        await execute_high_chance_gps_scan(
            callback.message,
            lat=lat,
            lng=lng,
            mode=mode,
            user_id=user_id,
            edit_existing=True,
        )
        return

    if action == "run_last" and len(parts) >= 3:
        mode = parts[2]
        last_loc = user_last_hc_location.get(user_id)
        if not last_loc:
            user_hc_pending_mode[user_id] = mode
            await callback.answer("Сначала напишите улицу или выберите из списка!", show_alert=True)
            return
        await callback.answer(f"🚀 Сканирую «{last_loc}»...")
        await execute_high_chance_scan(
            callback.message,
            location_query=last_loc,
            mode=mode,
            user_id=user_id,
            edit_existing=True,
        )
        return

    if action == "page" and len(parts) >= 5:
        pack_id = parts[2]
        mode = parts[3]
        try:
            page_idx = int(parts[4])
        except ValueError:
            page_idx = 0
        pack = hc_pack_cache.get(pack_id)
        if not pack:
            await callback.answer("⚠️ Сессия устарела. Запустите парсер локации заново.", show_alert=True)
            return
        page_text = format_hc_pack_page(pack, mode=mode, page_idx=page_idx)
        page_kb = make_hc_pack_keyboard(pack, mode=mode, page_idx=page_idx)
        try:
            await callback.message.edit_text(
                page_text,
                parse_mode=ParseMode.HTML,
                reply_markup=page_kb,
                disable_web_page_preview=True,
            )
        except Exception:
            pass
        await callback.answer(f"📦 Пачка #{page_idx + 1}")
        return

    if action == "refresh" and len(parts) >= 4:
        pack_id = parts[2]
        mode = parts[3]
        pack = hc_pack_cache.get(pack_id)
        if not pack:
            await callback.answer("⚠️ Сессия устарела. Запустите парсер локации заново.", show_alert=True)
            return
        await callback.answer(f"🔄 Обновляю «{pack.location_query}»...")
        await execute_high_chance_scan(
            callback.message,
            location_query=pack.location_query,
            mode=mode,
            user_id=user_id,
            edit_existing=True,
            force_refresh=True,
        )
        return

    if action == "switch" and len(parts) >= 4:
        pack_id = parts[2]
        target_mode = parts[3]
        pack = hc_pack_cache.get(pack_id)
        if not pack:
            await callback.answer("⚠️ Сессия устарела. Запустите парсер локации заново.", show_alert=True)
            return
        loc_key = pack.location_query.lower()
        if target_mode == "insta" and not pack.insta_leads:
            if loc_key in hc_insta_leads_cache and hc_insta_leads_cache[loc_key]:
                pack.insta_leads = hc_insta_leads_cache[loc_key]
            else:
                await callback.answer("📸 Проверяю подписчиков Instagram по всем точкам улицы...")
                try:
                    await callback.message.edit_text(
                        f"📸 <b>Проверяю Instagram-аккаунты и подписчиков на «{html.escape(pack.location_query)}»...</b>\n"
                        "<i>Отбираю 100% реальные бизнесы Ташкента с малым числом подписчиков...</i>",
                        parse_mode=ParseMode.HTML,
                    )
                except Exception:
                    pass
                places = hc_places_cache.get(loc_key) or await collect_all_location_places(pack.location_query)
                pack.insta_leads = await rank_instagram_low_followers_leads(places)
                if pack.insta_leads:
                    hc_insta_leads_cache[loc_key] = pack.insta_leads
        pack.mode = target_mode
        page_text = format_hc_pack_page(pack, mode=target_mode, page_idx=0)
        page_kb = make_hc_pack_keyboard(pack, mode=target_mode, page_idx=0)
        try:
            await callback.message.edit_text(
                page_text,
                parse_mode=ParseMode.HTML,
                reply_markup=page_kb,
                disable_web_page_preview=True,
            )
        except Exception:
            pass
        await callback.answer("🔄 Режим переключён!")
        return

    if action == "item" and len(parts) >= 5:
        pack_id = parts[2]
        mode = parts[3]
        try:
            abs_idx = int(parts[4])
        except ValueError:
            abs_idx = 0
        pack = hc_pack_cache.get(pack_id)
        if not pack:
            await callback.answer("⚠️ Сессия устарела. Запустите парсер заново.", show_alert=True)
            return

        if mode == "google":
            if abs_idx < 0 or abs_idx >= len(pack.google_leads):
                await callback.answer("Заведение не найдено", show_alert=True)
                return
            g_lead = pack.google_leads[abs_idx]
            card_text = format_place_card(
                g_lead.place,
                score=g_lead.score,
                tier_badge=g_lead.tier_badge,
                why_hot=g_lead.pain_text,
            )
            kb = make_place_keyboard(
                g_lead.place,
                score=g_lead.score,
                tier_badge=g_lead.tier_badge,
                why_hot=g_lead.pain_text,
            )
            await callback.message.reply(
                card_text,
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
                disable_web_page_preview=True,
            )
            await callback.answer(f"⭐️ Карточка «{g_lead.place.name[:20]}»")
            return
        else:
            if abs_idx < 0 or abs_idx >= len(pack.insta_leads):
                await callback.answer("Заведение не найдено", show_alert=True)
                return
            ig_lead = pack.insta_leads[abs_idx]
            if ig_lead.ig_username:
                card_data = build_instagram_card_data(
                    raw_input=ig_lead.ig_username,
                    profile_title=ig_lead.ig_title,
                    followers_count=ig_lead.followers,
                )
                card_html = format_instagram_card(card_data, searched_query=ig_lead.place.name)
                kb = make_instagram_card_keyboard(card_data.clean_username)
                await callback.message.reply(
                    card_html,
                    parse_mode=ParseMode.HTML,
                    reply_markup=kb,
                    disable_web_page_preview=True,
                )
                await callback.answer(f"📸 @{ig_lead.ig_username}")
            else:
                await callback.answer(f"🔎 Ищу точный Instagram для «{ig_lead.place.name[:18]}»...")
                await process_business_instagram_search(callback.message, ig_lead.place.name)
            return


@router.message(F.text == BTN_MODE_GOOGLE)
async def handle_mode_google_btn(message: Message):
    """Переключение в режим Google Reviews NFC."""
    if message.from_user:
        user_modes[message.from_user.id] = "google"
        user_hc_pending_mode.pop(message.from_user.id, None)

    text = (
        "⭐️ <b>Включён режим: Google Reviews NFC</b>\n\n"
        "• Нажмите <b>«🎯 Парсер высоких шансов продаж»</b> или <b>«🎯 Автопоиск ТОП-лидов»</b> внизу экрана\n"
        "• Или отправьте название заведения и улицу (<i>Жигули Бар Ташкент</i>)\n"
        "• Или ссылку из Google Maps (<code>https://maps.app.goo.gl/...</code>)"
    )
    await message.answer(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=make_main_reply_keyboard(),
    )


@router.message(Command("insta"))
@router.message(F.text == BTN_MODE_INSTA)
async def handle_mode_insta_btn(message: Message):
    """Переключение в режим Instagram NFC."""
    if message.from_user:
        user_modes[message.from_user.id] = "insta"
        user_hc_pending_mode.pop(message.from_user.id, None)

    await message.answer(
        format_insta_mode_prompt(),
        parse_mode=ParseMode.HTML,
        reply_markup=make_main_reply_keyboard(),
    )


@router.message(Command("yandex"))
@router.message(F.text == BTN_MODE_YANDEX)
async def handle_mode_yandex_btn(message: Message):
    """Переключение в режим Яндекс Карты NFC."""
    if message.from_user:
        user_modes[message.from_user.id] = "yandex"
        user_hc_pending_mode.pop(message.from_user.id, None)

    await message.answer(
        format_yandex_mode_prompt(),
        parse_mode=ParseMode.HTML,
        reply_markup=make_main_reply_keyboard(),
    )


@router.message(Command("2gis"))
@router.message(F.text == BTN_MODE_2GIS)
async def handle_mode_2gis_btn(message: Message):
    """Переключение в режим 2ГИС NFC."""
    if message.from_user:
        user_modes[message.from_user.id] = "2gis"
        user_hc_pending_mode.pop(message.from_user.id, None)

    await message.answer(
        format_2gis_mode_prompt(),
        parse_mode=ParseMode.HTML,
        reply_markup=make_main_reply_keyboard(),
    )


@router.callback_query(F.data.startswith("mode:"))
async def handle_mode_callbacks(callback: CallbackQuery):
    """Обработка Inline-кнопок переключения режима (mode:google, mode:insta, mode:yandex, mode:2gis, mode:main)."""
    parts = callback.data.split(":")
    target = parts[1] if len(parts) > 1 else "main"
    user_id = callback.from_user.id if callback.from_user else 0

    if target == "insta":
        user_modes[user_id] = "insta"
        user_hc_pending_mode.pop(user_id, None)
        await callback.message.answer(
            format_insta_mode_prompt(),
            parse_mode=ParseMode.HTML,
            reply_markup=make_main_reply_keyboard(),
        )
        await callback.answer("📸 Режим Instagram NFC включён")
        return

    if target == "yandex":
        user_modes[user_id] = "yandex"
        user_hc_pending_mode.pop(user_id, None)
        await callback.message.answer(
            format_yandex_mode_prompt(),
            parse_mode=ParseMode.HTML,
            reply_markup=make_main_reply_keyboard(),
        )
        await callback.answer("🟡 Режим Яндекс Карты NFC включён")
        return

    if target == "2gis":
        user_modes[user_id] = "2gis"
        user_hc_pending_mode.pop(user_id, None)
        await callback.message.answer(
            format_2gis_mode_prompt(),
            parse_mode=ParseMode.HTML,
            reply_markup=make_main_reply_keyboard(),
        )
        await callback.answer("🟢 Режим 2ГИС NFC включён")
        return

    if target == "google":
        user_modes[user_id] = "google"
        user_hc_pending_mode.pop(user_id, None)
        text = (
            "⭐️ <b>Включён режим: Google Reviews NFC</b>\n\n"
            "Отправьте название заведения и улицу, ссылку Google Maps или выберите нишу для Автопоиска ТОП-5:"
        )
        await callback.message.answer(
            text,
            parse_mode=ParseMode.HTML,
            reply_markup=make_hunt_niche_keyboard(),
        )
        await callback.answer("⭐️ Режим Google Reviews NFC")
        return

    # mode:main — возврат в главное меню
    user_modes[user_id] = "google"
    user_hc_pending_mode.pop(user_id, None)
    await callback.message.answer(
        format_main_welcome_text(),
        parse_mode=ParseMode.HTML,
        reply_markup=make_start_mode_inline_keyboard(),
    )
    await callback.answer("Главное меню")


def make_external_map_card_keyboard(
    places: List[ExternalMapPlace],
    selected_idx: int = 0,
    batch_id: Optional[str] = None,
) -> InlineKeyboardMarkup:
    """Клавиатура под карточкой Яндекс Карт / 2ГИС с кнопкой открытия и переключением филиалов."""
    place = places[selected_idx]
    open_text = "🟡 Открыть в Яндекс Картах ↗️" if place.platform == "yandex" else "🟢 Открыть в 2ГИС ↗️"
    rows: List[List[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text=open_text, url=place.card_url)]
    ]

    if len(places) > 1 and batch_id:
        for i, p in enumerate(places[:4]):
            if i == selected_idx:
                continue
            short_addr = (p.address or f"Филиал {i + 1}").split(",")[0].strip()
            btn_label = f"📍 {p.name[:16]} ({short_addr[:18]})" if short_addr else f"🔄 Вариант #{i + 1}: {p.name[:22]}"
            rows.append(
                [
                    InlineKeyboardButton(
                        text=btn_label,
                        callback_data=f"extmap:{batch_id}:{i}",
                    )
                ]
            )

    rows.append(
        [
            InlineKeyboardButton(text="⬅️ В главное меню", callback_data="mode:main"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def process_external_map_search(message: Message, platform: str, biz_query: str):
    """Мгновенно ищет бизнес в Яндекс Картах или 2ГИС и отправляет карточку с NFC-ссылками."""
    logger.info("Поиск в %s для запроса: '%s'", platform, biz_query)
    async with ChatActionSender.typing(bot=message.bot, chat_id=message.chat.id):
        try:
            places = (
                await search_yandex_places(biz_query, max_results=4)
                if platform == "yandex"
                else await search_2gis_places(biz_query, max_results=4)
            )
            if not places and platform == "2gis":
                # Строим точные карточки филиалов 2ГИС через Google/Яндекс Карты (с адресом и координатами)
                try:
                    g_places = await resolve_search_text(query=biz_query, max_results=5)
                except Exception:
                    g_places = []
                if g_places:
                    tmp_hub = PlaceHub(
                        hub_id="tmp",
                        query=biz_query,
                        display_name=g_places[0].name or biz_query,
                        google_places=g_places,
                    )
                    places = build_2gis_fallback_branches(tmp_hub)
                else:
                    try:
                        y_places = await search_yandex_places(biz_query, max_results=5)
                    except Exception:
                        y_places = []
                    if y_places:
                        tmp_hub = PlaceHub(
                            hub_id="tmp",
                            query=biz_query,
                            display_name=y_places[0].name or biz_query,
                            yandex_places=y_places,
                        )
                        places = build_2gis_fallback_branches(tmp_hub)

            if not places:
                # Резервный поиск точного названия/адреса через Google Maps, чтобы выдать готовую ссылку даже при блоке VPS IP
                resolved_name = biz_query
                resolved_addr = ""
                try:
                    g_places = await resolve_search_text(query=biz_query, max_results=1)
                    if g_places:
                        resolved_name = g_places[0].name or biz_query
                        resolved_addr = g_places[0].address or ""
                except Exception:
                    pass

                clean_search_q = resolved_name.split("|")[0].split("—")[0].strip()
                if platform == "yandex":
                    fallback_url = f"https://yandex.uz/maps/10335/tashkent/search/{urllib.parse.quote(clean_search_q)}/"
                    btn_text = f"🟡 Открыть «{clean_search_q[:22]}» в Яндекс Картах ↗️"
                    badge = "🟡 <b>Яндекс Карты NFC</b>"
                    hint = "Откройте карточку кнопкой ниже ➔ «Поделиться» и скиньте ссылку сюда для прямой ссылки на отзывы."
                else:
                    fallback_url = f"https://2gis.uz/tashkent/search/{urllib.parse.quote(clean_search_q)}"
                    btn_text = f"🟢 Открыть «{clean_search_q[:22]}» в 2ГИС ↗️"
                    badge = "🟢 <b>2ГИС NFC</b>"
                    hint = "Откройте карточку кнопкой ниже ➔ «Поделиться» и скиньте ссылку сюда, если нужна прямая ссылка именно на вкладку отзывов."

                addr_line = f"📍 <i>{html.escape(resolved_addr)}</i>\n" if resolved_addr else ""
                kb = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [InlineKeyboardButton(text=btn_text, url=fallback_url)],
                        [InlineKeyboardButton(text="⬅️ В главное меню", callback_data="mode:main")],
                    ]
                )
                await message.reply(
                    f"{badge}: <b>{html.escape(clean_search_q)}</b>\n"
                    f"{addr_line}\n"
                    f"🔗 <b>Ссылка для NFC Tools (поиск в приложении):</b>\n"
                    f"<code>{html.escape(fallback_url)}</code>\n\n"
                    f"💡 <i>{hint}</i>",
                    parse_mode=ParseMode.HTML,
                    reply_markup=kb,
                    disable_web_page_preview=True,
                )
                return

            batch_id = uuid.uuid4().hex[:8]
            extmap_cache[batch_id] = places
            if len(extmap_cache) > 400:
                oldest_k = next(iter(extmap_cache))
                del extmap_cache[oldest_k]

            card_html = format_external_map_card(places[0], searched_query=biz_query)
            kb = make_external_map_card_keyboard(places, selected_idx=0, batch_id=batch_id)
            await message.reply(
                card_html,
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
                disable_web_page_preview=True,
            )
        except Exception as e:
            logger.exception("Ошибка поиска в %s для '%s': %s", platform, biz_query, e)
            await message.reply(
                f"⚠️ <b>Ошибка при поиске:</b>\n<code>{html.escape(str(e))}</code>",
                parse_mode=ParseMode.HTML,
            )


async def process_external_map_url(message: Message, platform: str, raw_url: str):
    """Разбирает прямую ссылку Яндекс Карт или 2ГИС и отправляет карточку с NFC-ссылками."""
    async with ChatActionSender.typing(bot=message.bot, chat_id=message.chat.id):
        place = (
            await resolve_direct_yandex_url(raw_url)
            if platform == "yandex"
            else await resolve_direct_2gis_url(raw_url)
        )
        if not place:
            await message.reply(
                "⚠️ <b>Не удалось распознать карточку организации по этой ссылке.</b>\n"
                "Отправьте название заведения с припиской <code>яндекс</code> или <code>2гис</code>.",
                parse_mode=ParseMode.HTML,
            )
            return
        card_html = format_external_map_card(place)
        kb = make_external_map_card_keyboard([place], selected_idx=0)
        await message.reply(
            card_html,
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
            disable_web_page_preview=True,
        )


@router.callback_query(F.data.startswith("extmap:"))
async def handle_extmap_switch_callback(callback: CallbackQuery):
    """Переключает филиал в карточке Яндекс Карт / 2ГИС."""
    parts = callback.data.split(":")
    if len(parts) < 3:
        await callback.answer()
        return
    batch_id = parts[1]
    try:
        idx = int(parts[2])
    except ValueError:
        idx = 0

    places = extmap_cache.get(batch_id)
    if not places or idx < 0 or idx >= len(places):
        await callback.answer("⚠️ Список филиалов устарел. Повторите поиск.", show_alert=True)
        return

    card_html = format_external_map_card(places[idx])
    kb = make_external_map_card_keyboard(places, selected_idx=idx, batch_id=batch_id)
    try:
        await callback.message.edit_text(
            card_html,
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
            disable_web_page_preview=True,
        )
    except Exception:
        pass
    await callback.answer(f"📍 Выбран: {places[idx].name[:24]}")


@router.callback_query(F.data.startswith("hub:"))
async def handle_place_hub_callback(callback: CallbackQuery):
    """
    Единый обработчик инлайн-кнопок Хаба Заведения:
    - hub:google:{hub_id}:reviews|cards
    - hub:yandex:{hub_id}:reviews|cards
    - hub:2gis:{hub_id}:reviews|cards
    - hub:insta:{hub_id}:main
    - hub:summary:{hub_id}:main
    - hub:crm:{hub_id}:main
    """
    parts = callback.data.split(":")
    if len(parts) < 4:
        await callback.answer()
        return
    platform, hub_id, view = parts[1], parts[2], parts[3]
    hub = place_hub_cache.get(hub_id)
    if not hub:
        await callback.answer("⚠️ Карточка устарела. Отправьте название места заново.", show_alert=True)
        return

    async def _send_fresh_replacing_old(msg_text: str, kb: InlineKeyboardMarkup):
        try:
            await callback.message.delete()
        except Exception:
            pass
        await callback.message.answer(
            msg_text,
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
            disable_web_page_preview=True,
        )

    if platform == "summary":
        await callback.answer("Выбор платформы")
        await _send_fresh_replacing_old(format_hub_summary(hub), make_hub_main_keyboard(hub))
        return

    if platform == "crm":
        if not hub.google_places:
            await callback.answer("Нет данных Google Карт для CRM", show_alert=True)
            return
        first = hub.google_places[0]
        await callback.answer("Карточка и ИИ-питчи")
        await _send_fresh_replacing_old(format_place_card(first), make_place_keyboard(first))
        return

    search_q = hub.display_name or hub.query

    if platform == "insta":
        if hub.insta_profiles is None:
            await callback.answer("📸 Ищу Instagram-аккаунт...")
            async with ChatActionSender.typing(bot=callback.bot, chat_id=callback.message.chat.id):
                direct_handles = extract_insta_handles_from_places(hub.google_places)
                resolved_profiles = await resolve_business_instagram(search_q)
                merged: List[Dict] = []
                seen_u: set[str] = set()
                for u in direct_handles:
                    if u not in seen_u:
                        seen_u.add(u)
                        merged.append({"username": u, "title": hub.display_name, "followers": 0})
                for rp in resolved_profiles:
                    u = (rp.get("username") or "").lower()
                    if u and u not in seen_u:
                        seen_u.add(u)
                        merged.append(rp)
                hub.insta_profiles = merged
        else:
            await callback.answer("📸 Instagram NFC")

        msg_text = format_hub_insta_message(hub)
        kb = make_hub_platform_keyboard(hub, "insta", "main")
        await _send_fresh_replacing_old(msg_text, kb)
        return

    if platform == "yandex":
        if hub.yandex_places is None:
            await callback.answer("🟡 Ищу все филиалы в Яндекс Картах...")
            async with ChatActionSender.typing(bot=callback.bot, chat_id=callback.message.chat.id):
                raw_ya = await search_yandex_places(search_q, max_results=10)
                if not raw_ya and hub.query != search_q:
                    raw_ya = await search_yandex_places(hub.query, max_results=10)
                hub.yandex_places = filter_relevant_branches(raw_ya, search_q, lambda p: p.name)
        else:
            await callback.answer("🟡 Яндекс Карты")

    elif platform == "2gis":
        if hub.twogis_places is None:
            await callback.answer("🟢 Ищу все филиалы в 2ГИС...")
            async with ChatActionSender.typing(bot=callback.bot, chat_id=callback.message.chat.id):
                raw_dg = await search_2gis_places(search_q, max_results=10)
                if not raw_dg and hub.query != search_q:
                    raw_dg = await search_2gis_places(hub.query, max_results=10)
                filtered_dg = filter_relevant_branches(raw_dg, search_q, lambda p: p.name)
                if not filtered_dg and not hub.google_places and hub.yandex_places is None:
                    raw_ya = await search_yandex_places(search_q, max_results=10)
                    hub.yandex_places = filter_relevant_branches(raw_ya, search_q, lambda p: p.name)
                hub.twogis_places = filtered_dg if filtered_dg else build_2gis_fallback_branches(hub)
        else:
            await callback.answer("🟢 2ГИС")
    else:
        await callback.answer("⭐️ Google Карты")

    msg_text = format_hub_map_platform_message(hub, platform, view=view)
    kb = make_hub_platform_keyboard(hub, platform, view=view)
    await _send_fresh_replacing_old(msg_text, kb)


@router.callback_query(F.data.startswith("ig:"))
async def handle_instagram_callbacks(callback: CallbackQuery):
    """
    Обработка кнопок под карточкой Instagram NFC:
    - ig:ig_pitch:{username} — 🎯 Питч для клиента (Текст)
    - ig:ig_live:{username}  — 🗣 Скрипт для живого разговора
    - ig:ig_combo:{username} — 💥 Комбо-оффер (Google + Insta)
    - ig:r:{action}:{username} — 🔄 Перегенерировать
    - ig:hide — ⬅️ К карточке Instagram
    """
    parts = callback.data.split(":")
    if len(parts) < 2:
        await callback.answer()
        return

    if parts[1] == "hide":
        try:
            await callback.message.delete()
        except Exception:
            pass
        await callback.answer("Вернулись к карточке")
        return

    if parts[1] == "card" and len(parts) >= 3:
        clean_username = parts[2]
        try:
            card_data: InstagramCardData = build_instagram_card_data(clean_username)
            card_html = format_instagram_card(card_data)
            kb = make_instagram_card_keyboard(card_data.clean_username)
            await callback.message.reply(
                card_html,
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
                disable_web_page_preview=True,
            )
            await callback.answer(f"📸 NFC-карта для @{clean_username} готова!")
        except Exception as e:
            await callback.answer(f"Ошибка: {e}", show_alert=True)
        return

    if parts[1] == "find" and len(parts) >= 3:
        short_id = parts[2]
        cached = place_cache.get(short_id)
        if not cached:
            await callback.answer("⚠️ Карточка устарела. Напишите название с припиской 'инста'.", show_alert=True)
            return
        await callback.answer(f"🔎 Ищу Instagram для «{cached.name}»...")
        await process_business_instagram_search(callback.message, cached.name)
        return

    is_regen = False
    if parts[1] == "r" and len(parts) >= 4:
        is_regen = True
        action = parts[2]
        clean_username = parts[3]
    elif len(parts) >= 3:
        action = parts[1]
        clean_username = parts[2]
    else:
        await callback.answer()
        return

    await callback.answer("⏳ Генерирую скрипт для Instagram NFC...")

    async with ChatActionSender.typing(bot=callback.bot, chat_id=callback.message.chat.id):
        try:
            generated_text = await ai_sales_service.generate_instagram_message(
                action=action,
                username=clean_username,
            )
            escaped_text = html.escape(generated_text.strip())
            output_text = f"<code>{escaped_text}</code>"
            reply_kb = make_instagram_ai_response_keyboard(clean_username, action)

            if is_regen:
                await callback.message.edit_text(
                    output_text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=reply_kb,
                )
            else:
                await callback.message.reply(
                    output_text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=reply_kb,
                )
        except Exception as e:
            logger.exception("Ошибка генерации текста Instagram NFC: %s", e)
            await callback.message.answer(
                f"❌ <b>Ошибка генерации:</b>\n<code>{html.escape(str(e))}</code>",
                parse_mode=ParseMode.HTML,
            )


async def process_instagram_request(message: Message, raw_text: str):
    """Обрабатывает ввод аккаунта/ссылки Instagram и отправляет карточку с NFC-ссылками и кнопками ИИ."""
    try:
        card_data: InstagramCardData = build_instagram_card_data(raw_text)
        card_html = format_instagram_card(card_data)
        kb = make_instagram_card_keyboard(card_data.clean_username)
        await message.reply(
            card_html,
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
            disable_web_page_preview=True,
        )
    except InstagramParseError as e:
        await message.reply(
            f"⚠️ <b>Ошибка разбора аккаунта Instagram</b>\n\n{e.message}",
            parse_mode=ParseMode.HTML,
        )


async def process_business_instagram_search(message: Message, biz_query: str):
    """
    Мгновенно ищет официальный Instagram-аккаунт любого бизнеса по его названию
    (например: 'Kamolon Osh insta' -> biz_query='Kamolon Osh' -> @kamolonosh)
    и сразу отправляет готовую карточку Instagram NFC со ссылками!
    """
    logger.info("Автопоиск Instagram по названию бизнеса: '%s'", biz_query)
    async with ChatActionSender.typing(bot=message.bot, chat_id=message.chat.id):
        try:
            profiles = await resolve_business_instagram(biz_query)
            if profiles:
                top = profiles[0]
                alts = [p["username"] for p in profiles[1:3] if p.get("username")]
                card_data = build_instagram_card_data(
                    raw_input=top["username"],
                    profile_title=top.get("title"),
                    followers_count=top.get("followers"),
                    alternative_usernames=alts,
                )
                card_html = format_instagram_card(card_data, searched_query=biz_query)
                kb = make_instagram_card_keyboard(card_data.clean_username, alternatives=alts)
                await message.reply(
                    card_html,
                    parse_mode=ParseMode.HTML,
                    reply_markup=kb,
                    disable_web_page_preview=True,
                )
                return

            # Если точный профиль автоматически не подтверждён — даём кнопку быстрого поиска в Google
            _, search_url = build_insta_search_url(biz_query, None)
            kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text=f"🔎 Открыть Instagram «{biz_query[:22]}» в Google",
                            url=search_url,
                        )
                    ]
                ]
            )
            await message.reply(
                f"🔍 <b>Точный Instagram-аккаунт для «{html.escape(biz_query)}» не найден автоматически</b>\n\n"
                "Нажмите кнопку ниже, чтобы открыть профиль в 1 клик, или отправьте точный <code>@username</code>:",
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
            )
        except Exception as e:
            logger.exception("Ошибка при автопоиске Instagram для '%s': %s", biz_query, e)
            await message.reply(
                f"⚠️ <b>Ошибка при поиске Instagram:</b>\n<code>{html.escape(str(e))}</code>",
                parse_mode=ParseMode.HTML,
            )


@router.message(Command("hunt"))
@router.message(F.text == BTN_HUNT_MENU)
async def cmd_hunt_menu(message: Message):
    """Открывает интерактивное меню выбора ниши для Автопоиска ТОП-лидов."""
    seen = lead_hunter_service.seen_count()
    text = (
        "🎯 <b>Автопоиск самых горячих лидов HHtap</b>\n\n"
        "Бот просканирует улицы Ташкента, отсеет уже показанные точки "
        f"(в памяти сейчас: <b>{seen}</b> уникальных заведений) и выдаст <b>ТОП-5 клиентов по приоритету</b>:\n"
        "• 🔥 <b>Приоритет №1: оценка 3.5–4.3⭐️ и мало отзывов</b> (острая боль + исправляется за 1–3 смены!)\n"
        "• ⚡️ <b>Приоритет №2: просаженный рейтинг и уязвимые карточки</b>\n\n"
        "👇 <b>Выберите нишу заведений:</b>"
    )
    await message.answer(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=make_hunt_niche_keyboard(),
    )


@router.message(F.text == BTN_QUICK_RAID)
async def handle_quick_raid(message: Message):
    """Мгновенный запуск поиска ТОП-5 лидов по всем денежным улицам Ташкента в 1 клик."""
    await execute_lead_hunt(message, niche_key="all", district_key="auto", edit_existing=False)


def make_crm_overview_keyboard() -> InlineKeyboardMarkup:
    """Клавиатура фильтрации сделок в Мини-CRM."""
    counts = lead_hunter_service.crm_counts()
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"📋 Все сделки ({counts['all']})",
                    callback_data="crm:filter:all",
                )
            ],
            [
                InlineKeyboardButton(
                    text=f"⏳ Написали • Ждём ответ ({counts['contacted']})",
                    callback_data="crm:filter:contacted",
                )
            ],
            [
                InlineKeyboardButton(
                    text=f"🤝 Заехать на 2-мин показ ({counts['meeting']})",
                    callback_data="crm:filter:meeting",
                )
            ],
            [
                InlineKeyboardButton(
                    text=f"💰 Купили карту ({counts['won']})",
                    callback_data="crm:filter:won",
                )
            ],
        ]
    )


def format_crm_overview_text() -> str:
    counts = lead_hunter_service.crm_counts()
    return (
        "📋 <b>Мини-CRM команды HHtap (Воронка сделок)</b>\n\n"
        f"• ⏳ <b>Написали (Ждём ответ):</b> <code>{counts['contacted']}</code>\n"
        f"• 🤝 <b>Заехать на 2-мин показ:</b> <code>{counts['meeting']}</code>\n"
        f"• 💰 <b>Купили карту:</b> <code>{counts['won']}</code>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🗂 <b>Всего точек в работе:</b> <code>{counts['all']}</code>\n\n"
        "💡 <i>Чтобы добавить заведение в CRM или написать ему в 1 клик, нажмите кнопку "
        "<b>«📞 Контакты и CRM»</b> под любой карточкой.</i>\n\n"
        "👇 <b>Выберите список для просмотра каруселью:</b>"
    )


@router.message(Command("crm"))
@router.message(F.text == BTN_CRM)
async def cmd_crm_menu(message: Message):
    """Открывает панель Мини-CRM со сводкой и фильтрами по статусам сделок."""
    await message.answer(
        format_crm_overview_text(),
        parse_mode=ParseMode.HTML,
        reply_markup=make_crm_overview_keyboard(),
    )


@router.callback_query(F.data.startswith("crm:"))
async def handle_crm_callbacks(callback: CallbackQuery):
    """Обработчик Мини-CRM и меню прямых контактов в 1 клик."""
    parts = callback.data.split(":")
    if len(parts) < 2:
        await callback.answer()
        return

    # 1. Сводка Мини-CRM
    if parts[1] == "overview":
        await callback.message.edit_text(
            format_crm_overview_text(),
            parse_mode=ParseMode.HTML,
            reply_markup=make_crm_overview_keyboard(),
        )
        await callback.answer()
        return

    # 2. Открытие карусели сделок по фильтру (all / contacted / meeting / won)
    if parts[1] == "filter" and len(parts) >= 3:
        status_filter = parts[2]
        leads = lead_hunter_service.list_crm_leads(status_filter=status_filter)
        if not leads:
            await callback.answer(
                "В этой категории пока нет сохранённых точек. Отметьте статус под любой карточкой в «📞 Контакты и CRM»!",
                show_alert=True,
            )
            return

        batch_id = cache_carousel_batch(
            niche_key="crm",
            district_key=status_filter,
            scanned_total=len(leads),
            leads=leads,
        )
        batch = carousel_cache[batch_id]
        slide_html = format_carousel_slide(batch, idx=0)
        kb = make_carousel_keyboard(batch, idx=0)
        await callback.message.edit_text(
            slide_html,
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
            disable_web_page_preview=True,
        )
        await callback.answer(f"Открыто сделок: {len(leads)}")
        return

    # 3. Действия с конкретной точкой: crm:{short_id}:menu | set:{status} | del
    short_id = parts[1]
    sub_action = parts[2] if len(parts) >= 3 else "menu"
    cached = place_cache.get(short_id)

    if not cached:
        await callback.answer(
            "⚠️ Карточка устарела. Откройте поиск или CRM заново.",
            show_alert=True,
        )
        return

    if sub_action == "menu":
        await callback.message.edit_reply_markup(
            reply_markup=make_contacts_crm_drawer_keyboard(short_id)
        )
        await callback.answer()
        return

    if sub_action == "set" and len(parts) >= 4:
        new_status = parts[3]
        place_obj = PlaceInfo(
            place_id=cached.place_id,
            name=cached.name,
            address=cached.address,
            rating=cached.rating,
            user_ratings_total=cached.reviews_count,
            review_url=cached.review_link or build_review_url(cached.place_id),
            google_maps_url=cached.google_maps_url,
            phone=cached.phone,
            website=cached.website,
        )
        lead_hunter_service.set_crm_status(
            place=place_obj,
            status=new_status,
            score=cached.score,
            tier_badge=cached.tier_badge,
            why_hot=cached.why_hot,
        )
        # Обновляем текст карточки (чтобы сразу появился бейдж CRM) и галочку на кнопке
        try:
            if cached.batch_id and cached.slide_idx is not None and cached.batch_id in carousel_cache:
                batch = carousel_cache[cached.batch_id]
                new_html = format_carousel_slide(batch, cached.slide_idx)
            else:
                new_html = format_place_card(place_obj)
            await callback.message.edit_text(
                new_html,
                parse_mode=ParseMode.HTML,
                reply_markup=make_contacts_crm_drawer_keyboard(short_id),
                disable_web_page_preview=True,
            )
        except Exception:
            await callback.message.edit_reply_markup(
                reply_markup=make_contacts_crm_drawer_keyboard(short_id)
            )
        label = CRM_STATUSES.get(new_status, new_status)
        await callback.answer(f"✅ Сохранено в CRM: {label}")
        return

    if sub_action == "del":
        lead_hunter_service.remove_crm_lead(cached.place_id)
        place_obj = PlaceInfo(
            place_id=cached.place_id,
            name=cached.name,
            address=cached.address,
            rating=cached.rating,
            user_ratings_total=cached.reviews_count,
            review_url=cached.review_link or build_review_url(cached.place_id),
            google_maps_url=cached.google_maps_url,
            phone=cached.phone,
            website=cached.website,
        )
        try:
            if cached.batch_id and cached.slide_idx is not None and cached.batch_id in carousel_cache:
                batch = carousel_cache[cached.batch_id]
                new_html = format_carousel_slide(batch, cached.slide_idx)
            else:
                new_html = format_place_card(place_obj)
            await callback.message.edit_text(
                new_html,
                parse_mode=ParseMode.HTML,
                reply_markup=make_contacts_crm_drawer_keyboard(short_id),
                disable_web_page_preview=True,
            )
        except Exception:
            await callback.message.edit_reply_markup(
                reply_markup=make_contacts_crm_drawer_keyboard(short_id)
            )
        await callback.answer("🗑 Точка удалена из CRM")
        return


@router.message(F.text == BTN_STATS)
async def handle_stats_info(message: Message):
    """Показывает статистику базы и логику скоринга."""
    seen = lead_hunter_service.seen_count()
    text = (
        "📊 <b>Память бота и многофакторный алгоритм оценки (0–98 баллов)</b>\n\n"
        f"🗂 <b>В анти-дубль памяти (уже просмотрено):</b> <code>{seen}</code> заведений.\n"
        "<i>Бот запоминает каждое показанное заведение по Place ID и названию, поэтому даже после 10–15 нажатий подряд в одном районе он углубляется по десяткам улиц и не присылает дубли.</i>\n\n"
        "🧠 <b>Главный приоритет отбора (почему купят сразу):</b>\n"
        "1️⃣ <b>🔥 Золотой сегмент (88–98 баллов — всегда в ТОП-1):</b>\n"
        "   • Оценка <code>3.5–4.3⭐️</code> <b>И мало отзывов</b> (<code>3–65</code> отз.)\n"
        "   • У владельца горит рейтинг, а из-за малого числа оценок ему нужно всего <code>10–30</code> пятёрок, чтобы взлететь до <code>4.5⭐️</code> за 1–3 смены!\n"
        "2️⃣ <b>⚡️ Острая боль (79–87 баллов):</b>\n"
        "   • Просаженный рейтинг <code>3.5–4.4⭐️</code> при среднем числе отзывов.\n"
        "3️⃣ <b>🚫 Жёсткий отсев:</b>\n"
        "   • Заведения с высокой оценкой (<code>4.8–5.0⭐️</code>) и большим числом отзывов (<code>>130</code>) полностью отсекаются, чтобы вы не тратили время на тех, у кого нет боли."
    )
    await message.answer(text, parse_mode=ParseMode.HTML, reply_markup=make_main_reply_keyboard())


@router.message(F.text == BTN_RESET_SEEN)
async def handle_reset_seen(message: Message):
    """Очищает базу просмотренных заведений."""
    cleared = lead_hunter_service.reset_seen()
    await message.answer(
        f"🔄 <b>Память просмотренных заведений очищена!</b>\n"
        f"Удалено записей из анти-дубль фильтра: <code>{cleared}</code>.\n"
        f"Теперь все локации снова доступны с чистого листа.",
        parse_mode=ParseMode.HTML,
        reply_markup=make_main_reply_keyboard(),
    )


@router.callback_query(F.data.startswith("hunt:"))
async def handle_hunt_callbacks(callback: CallbackQuery):
    """Обрабатывает перелистывание карусели (⬅️ ➡️), выбор ниши/района и запуск охоты."""
    parts = callback.data.split(":")
    action = parts[1] if len(parts) > 1 else "menu"

    if action == "noop":
        await callback.answer("Используйте стрелки ⬅️ и ➡️ для перелистывания ТОП-5")
        return

    # Перелистывание слайдов ТОП-1 .. ТОП-5 внутри одного сообщения
    if action == "page" and len(parts) >= 4:
        batch_id = parts[2]
        try:
            slide_idx = int(parts[3])
        except ValueError:
            await callback.answer()
            return

        batch = carousel_cache.get(batch_id)
        if not batch or not (0 <= slide_idx < len(batch.leads)):
            await callback.answer(
                "⚠️ Эта подборка устарела. Нажмите «🔥 Ещё 5 новых лидов».",
                show_alert=True,
            )
            return

        slide_html = format_carousel_slide(batch, slide_idx)
        kb = make_carousel_keyboard(batch, slide_idx)
        try:
            await callback.message.edit_text(
                slide_html,
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
                disable_web_page_preview=True,
            )
        except Exception:
            pass
        await callback.answer(f"ТОП-{slide_idx + 1} из {len(batch.leads)}")
        return

    # Открытие подменю «⚡️ Поиск и локации» под слайдом карусели
    if action == "ctrl" and len(parts) >= 4:
        batch_id = parts[2]
        try:
            slide_idx = int(parts[3])
        except ValueError:
            await callback.answer()
            return

        batch = carousel_cache.get(batch_id)
        if not batch or not (0 <= slide_idx < len(batch.leads)):
            await callback.answer("⚠️ Эта подборка устарела.", show_alert=True)
            return

        await callback.message.edit_reply_markup(
            reply_markup=make_hunt_ctrl_keyboard(batch, slide_idx)
        )
        await callback.answer()
        return

    if action == "menu":
        seen = lead_hunter_service.seen_count()
        text = (
            "🎯 <b>Автопоиск самых горячих лидов HHtap</b>\n"
            f"<i>В анти-дубль памяти: {seen} точек</i>\n\n"
            "👇 <b>Выберите нишу заведений:</b>"
        )
        await callback.message.edit_text(
            text,
            parse_mode=ParseMode.HTML,
            reply_markup=make_hunt_niche_keyboard(),
        )
        await callback.answer()
        return

    if action == "niche" and len(parts) >= 3:
        niche_key = parts[2]
        niche_info = HUNT_NICHES.get(niche_key, HUNT_NICHES["all"])
        text = (
            f"🎯 <b>Выбрана ниша:</b> {niche_info['title']}\n\n"
            "👇 <b>Выберите район или денежную зону Ташкента:</b>"
        )
        await callback.message.edit_text(
            text,
            parse_mode=ParseMode.HTML,
            reply_markup=make_hunt_district_keyboard(niche_key),
        )
        await callback.answer()
        return

    if action == "run" and len(parts) >= 4:
        niche_key = parts[2]
        district_key = parts[3]
        await callback.answer("🕵️‍♂️ Ищу 5 новых горячих лидов без повторов...")
        await execute_lead_hunt(
            callback.message,
            niche_key=niche_key,
            district_key=district_key,
            edit_existing=True,
        )
        return


async def execute_lead_hunt(
    message: Message,
    niche_key: str = "all",
    district_key: str = "auto",
    edit_existing: bool = False,
):
    """
    Запускает парсер + многофакторный скоринг и выводит ТОП-5 лидов
    В ОДНОМ сообщении с инлайн-кнопками перелистывания (⬅️ ➡️).
    """
    niche_info = HUNT_NICHES.get(niche_key, HUNT_NICHES["all"])
    district_info = HUNT_DISTRICTS.get(district_key, HUNT_DISTRICTS["auto"])
    seen_before = lead_hunter_service.seen_count()

    loading_text = (
        f"🕵️‍♂️ <b>Сканирую улицы и отбираю свежие ТОП-5 лидов...</b>\n"
        f"• <b>Ниша:</b> {niche_info['title']}\n"
        f"• <b>Локация:</b> {district_info['title']}\n"
        f"• <b>Уже в памяти (исключены из повторов):</b> {seen_before} точек\n\n"
        f"⏳ <i>Считаю математику 5⭐️ отзывов и проверяю карточки...</i>"
    )

    if edit_existing:
        try:
            await message.edit_text(loading_text, parse_mode=ParseMode.HTML)
            status_msg = message
        except Exception:
            status_msg = await message.answer(loading_text, parse_mode=ParseMode.HTML)
    else:
        status_msg = await message.answer(loading_text, parse_mode=ParseMode.HTML)

    async with ChatActionSender.typing(bot=message.bot, chat_id=message.chat.id):
        try:
            leads, scanned_total = await lead_hunter_service.hunt_best_leads(
                niche_key=niche_key,
                district_key=district_key,
                top_n=5,
            )
        except Exception as e:
            logger.exception("Ошибка при Автопоиске лидов: %s", e)
            await status_msg.edit_text(
                f"❌ <b>Ошибка при сканировании:</b>\n<code>{html.escape(str(e))}</code>",
                parse_mode=ParseMode.HTML,
            )
            return

    if not leads:
        await status_msg.edit_text(
            "🔍 <b>Все подходящие заведения по этим улицам уже были показаны ранее!</b>\n\n"
            "Выберите другой район/нишу или нажмите <b>«🔄 Сбросить просмотренные»</b> внизу экрана.",
            parse_mode=ParseMode.HTML,
            reply_markup=make_hunt_niche_keyboard(),
        )
        return

    batch_id = cache_carousel_batch(
        niche_key=niche_key,
        district_key=district_key,
        scanned_total=scanned_total,
        leads=leads,
    )
    batch = carousel_cache[batch_id]

    first_slide_html = format_carousel_slide(batch, idx=0)
    first_slide_kb = make_carousel_keyboard(batch, idx=0)

    await status_msg.edit_text(
        first_slide_html,
        parse_mode=ParseMode.HTML,
        reply_markup=first_slide_kb,
        disable_web_page_preview=True,
    )


@router.message(Command("help"))
async def cmd_help(message: Message):
    """Справка и инструкция по записи NFC Tools."""
    text = (
        "📖 <b>Инструкция для команды HHtap</b>\n\n"
        "<b>1. Автопоиск горячих лидов (в одном окне):</b>\n"
        "• Нажмите <b>«🎯 Автопоиск ТОП-лидов»</b> или <b>«🔥 Быстрый рейд»</b>.\n"
        "• Листайте найденные 5 заведений кнопками <b>⬅️ Предыдущий / Следующий ➡️</b> прямо в одном сообщении.\n"
        "• Все показанные точки автоматически запоминаются и не повторяются.\n\n"
        "<b>2. Запись чипа в NFC Tools:</b>\n"
        "• Нажмите <b>«🔍 Проверить ссылку»</b>, чтобы убедиться, что открывается окно с 5 звёздами.\n"
        "• Тапните по ссылке в сообщении — она скопируется в буфер.\n"
        "• В приложении <b>NFC Tools</b> (Write ➔ Add a record ➔ Custom URL) вставьте ссылку и запишите на чип.\n\n"
        "<b>3. ИИ-ассистент по продажам:</b>\n"
        "• <b>📸 Инста Direct:</b> плотное 3-абзацное сообщение с локальной привязкой и расчётом выгоды.\n"
        "• <b>✈️ Телеграм:</b> сопроводительный текст под 8-секундное демо-видео работы карты.\n"
        "• <b>🎤 Текст для ГС:</b> готовый текст на 20–25 секунд уверенной речи для голосового или кружка.\n"
        "• <b>🛡 Отработать возражение:</b> аргументированные ответы («Есть QR», «Дорого», «Скиньте КП»).\n\n"
        "🆔 Узнать свой ID: /id"
    )
    await message.answer(text, parse_mode=ParseMode.HTML, reply_markup=make_main_reply_keyboard())


@router.message(Command("id"))
async def cmd_id(message: Message):
    """Возвращает Telegram ID пользователя."""
    user_id = message.from_user.id if message.from_user else 0
    await message.answer(
        f"Ваш Telegram User ID: <code>{user_id}</code>",
        parse_mode=ParseMode.HTML,
    )


# ==============================================================================
# Обработка Inline-кнопок ИИ-ассистента
# ==============================================================================
@router.callback_query(F.data.startswith("ai:"))
async def handle_ai_callbacks(callback: CallbackQuery):
    """Обработка всех нажатий кнопок генератора продаж и возражений."""
    parts = callback.data.split(":")
    if len(parts) < 3:
        await callback.answer()
        return

    short_id = parts[1]
    action = parts[2]

    # 0. Открытие меню выбора сообщений («✉️ Написать»)
    if action == "msg_menu":
        await callback.message.edit_reply_markup(
            reply_markup=make_messages_drawer_keyboard(short_id)
        )
        await callback.answer()
        return

    # 1. Открытие подменю возражений («🛡 Возражения»)
    if action == "obj_menu":
        await callback.message.edit_reply_markup(
            reply_markup=make_objections_keyboard(short_id)
        )
        await callback.answer()
        return

    # 2. Возврат в главное меню карточки заведения (с сохранением карусели, если это слайд ТОП-5)
    if action == "back_main":
        cached = place_cache.get(short_id)
        if cached:
            if cached.batch_id and cached.slide_idx is not None and cached.batch_id in carousel_cache:
                batch = carousel_cache[cached.batch_id]
                await callback.message.edit_reply_markup(
                    reply_markup=make_carousel_keyboard(batch, cached.slide_idx)
                )
            else:
                dummy = PlaceInfo(
                    place_id=cached.place_id,
                    name=cached.name,
                    address=cached.address,
                    rating=cached.rating,
                    user_ratings_total=cached.reviews_count,
                    review_url=cached.review_link or build_review_url(cached.place_id),
                    google_maps_url=cached.google_maps_url,
                    phone=cached.phone,
                    website=cached.website,
                )
                await callback.message.edit_reply_markup(
                    reply_markup=make_place_keyboard(dummy)
                )
        await callback.answer()
        return

    # 3. Кнопка «К меню заведения» под сгенерированным ИИ-сообщением
    if action == "to_card":
        try:
            await callback.message.delete()
        except Exception:
            pass
        await callback.answer("Вернулись к карточке")
        return

    # 4. Проверка регенерации
    is_regen = False
    if action == "regen" and len(parts) >= 4:
        is_regen = True
        action = parts[3]

    # Достаем данные точки из кэша
    cached = place_cache.get(short_id)
    if not cached:
        await callback.answer(
            "⚠️ Данные точки устарели. Пожалуйста, запустите поиск заново.",
            show_alert=True,
        )
        return

    objection_type = OBJECTION_TITLES.get(action)

    await callback.answer("⏳ Сочиняю сообщение...")

    async with ChatActionSender.typing(bot=callback.bot, chat_id=callback.message.chat.id):
        try:
            generated_text = await ai_sales_service.generate_message(
                action=action,
                name=cached.name,
                address=cached.address,
                rating=cached.rating,
                reviews_count=cached.reviews_count,
                objection_type=objection_type,
            )

            # Экранируем HTML для безопасности и оборачиваем в <code> для мгновенного копирования
            escaped_text = html.escape(generated_text.strip())
            output_text = f"<code>{escaped_text}</code>"
            reply_kb = make_ai_response_keyboard(short_id, action)

            if is_regen:
                await callback.message.edit_text(
                    output_text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=reply_kb,
                )
            else:
                await callback.message.reply(
                    output_text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=reply_kb,
                )

        except AISalesError as e:
            logger.error("Ошибка ИИ-продаж: %s", e)
            await callback.message.answer(
                f"⚠️ <b>Ошибка ИИ-генератора:</b>\n{html.escape(str(e))}",
                parse_mode=ParseMode.HTML,
            )
        except Exception as e:
            logger.exception("Непредвиденная ошибка при вызове ИИ: %s", e)
            await callback.message.answer(
                f"❌ <b>Ошибка генерации:</b>\n<code>{html.escape(str(e))}</code>",
                parse_mode=ParseMode.HTML,
            )


# ==============================================================================
# Обработка геолокации
# ==============================================================================
@router.message(F.location)
async def handle_location(message: Message):
    """Поиск заведений рядом с переданной геопозицией (включая Парсер высоких шансов продаж)."""
    loc = message.location
    lat, lng = loc.latitude, loc.longitude
    caption = (message.caption or "").strip()
    user_id = message.from_user.id if message.from_user else 0

    logger.info("Поиск по геолокации: lat=%s, lng=%s, caption='%s'", lat, lng, caption)

    pending_hc = user_hc_pending_mode.get(user_id)
    if pending_hc in ("google", "insta"):
        await execute_high_chance_gps_scan(
            message,
            lat=lat,
            lng=lng,
            mode=pending_hc,
            user_id=user_id,
            edit_existing=False,
        )
        return
    if pending_hc == "choose":
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="⭐️ Google Reviews вокруг меня (Пачки по 5)",
                        callback_data=f"hc:gps:google:{lat:.5f}:{lng:.5f}",
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="📸 Instagram (Мало подп.) вокруг меня (Пачки по 5)",
                        callback_data=f"hc:gps:insta:{lat:.5f}:{lng:.5f}",
                    )
                ],
            ]
        )
        await message.reply(
            f"📍 <b>Геопозиция принята ({lat:.4f}, {lng:.4f})!</b>\n\n"
            "👇 <b>Выберите, каких клиентов собрать вокруг вашей точки (пачками по 5 ЛУЧШИХ):</b>",
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
        )
        return

    async with ChatActionSender.find_location(bot=message.bot, chat_id=message.chat.id):
        try:
            places = await resolve_search_nearby(
                lat=lat,
                lng=lng,
                radius=200,
                keyword=caption if caption else None,
            )

            if not places:
                await message.reply(
                    "📍 <b>Поблизости заведений не найдено</b>\n\n"
                    "В радиусе от указанной точки заведения Google Maps не обнаружены. "
                    "Попробуйте отправить текстовое название заведения.",
                    parse_mode=ParseMode.HTML,
                )
                return

            await send_places_results(message, places, header="📍 <b>Ближайшие заведения:</b>")

            gps_hc_kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text="🎯 Парсер шансов вокруг меня (⭐️ Google)",
                            callback_data=f"hc:gps:google:{lat:.5f}:{lng:.5f}",
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            text="🎯 Парсер шансов вокруг меня (📸 Instagram)",
                            callback_data=f"hc:gps:insta:{lat:.5f}:{lng:.5f}",
                        )
                    ],
                ]
            )
            await message.answer(
                "💡 <i>Хотите собрать ВСЕ бизнесы вокруг вашей геопозиции пачками по 5 лучших? Нажмите:</i>",
                parse_mode=ParseMode.HTML,
                reply_markup=gps_hc_kb,
            )

        except Exception as e:
            logger.exception("Ошибка при поиске по локации: %s", e)
            await message.reply(
                f"❌ <b>Произошла ошибка при поиске по локации:</b>\n<code>{e}</code>",
                parse_mode=ParseMode.HTML,
            )


# ==============================================================================
# Обработка текстовых запросов и ссылок
# ==============================================================================
@router.message(F.text)
async def handle_text_message(message: Message):
    """
    Оба парсера (Google Maps и Instagram NFC) работают ОДНОВРЕМЕННО:
    - Если обнаружена ссылка Google Maps -> парсер Google Maps.
    - Если обнаружена ссылка instagram.com, @username, ник с '_' или одиночный латинский ник -> модуль Instagram NFC.
    - Любой поисковый запрос заведения (с кириллицей или из нескольких слов) -> всегда идёт в парсер Google Maps,
      даже если до этого нажималась кнопка Instagram NFC!
    """
    text = message.text.strip()
    if not text:
        return

    user_id = message.from_user.id if message.from_user else 0
    current_mode = user_modes.get(user_id, "google")
    url_match = MAPS_URL_REGEX.search(text)

    # 0. Мгновенный вызов готового пешего маршрута Ц-1 (Ипак Йули -> Экопарк)
    if not url_match and text.lower() in ("ц1", "ц-1", "/c1", "рейд ц1", "рейд ц-1", "маршрут ц1", "маршрут ц-1", "экопарк"):
        await handle_cmd_c1_route(message)
        return

    # 1. Приписка Яндекс / Yandex / Tandex (работает из ЛЮБОГО режима!)
    if not url_match:
        yandex_biz_query = extract_yandex_search_query(text)
        if yandex_biz_query:
            await process_external_map_search(message, "yandex", yandex_biz_query)
            return

    # 2. Приписка 2ГИС / 2gis (работает из ЛЮБОГО режима!)
    if not url_match:
        twogis_biz_query = extract_2gis_search_query(text)
        if twogis_biz_query:
            await process_external_map_search(message, "2gis", twogis_biz_query)
            return

    # 3. Если пользователь написал название бизнеса с припиской 'insta' / 'инста'
    #    (например: 'Kamolon Osh insta', 'Камолон Ош инста', 'Roni инста') —
    #    мгновенно находим Instagram этого бизнеса и выдаём готовую Instagram NFC карту!
    if not url_match:
        insta_biz_query = extract_insta_search_query(text)
        if insta_biz_query:
            await process_business_instagram_search(message, insta_biz_query)
            return

    # 4. Прямые ссылки на Яндекс Карты или 2ГИС
    if not url_match:
        ya_url_match = YANDEX_ANY_URL_REGEX.search(text)
        if ya_url_match:
            await process_external_map_url(message, "yandex", ya_url_match.group(0))
            return
        dg_url_match = TWOGIS_ANY_URL_REGEX.search(text)
        if dg_url_match:
            await process_external_map_url(message, "2gis", dg_url_match.group(0))
            return

    # 5. Если это прямой Instagram-аккаунт (@username, ссылка instagram.com или одиночный ник)
    if not url_match and is_instagram_input(text, mode_hint=current_mode):
        await process_instagram_request(message, text)
        return

    # 6. Если пользователь открыл «🎯 Парсер высоких шансов продаж» и написал локацию в чат
    pending_hc = user_hc_pending_mode.get(user_id)
    if not url_match and pending_hc:
        if pending_hc in ("google", "insta"):
            await execute_high_chance_scan(
                message,
                location_query=text,
                mode=pending_hc,
                user_id=user_id,
                edit_existing=False,
            )
            return
        elif pending_hc == "choose":
            user_last_hc_location[user_id] = text
            kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text=f"⭐️ Google Reviews на «{text[:22]}»",
                            callback_data="hc:run_last:google",
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            text=f"📸 Instagram (Мало подп.) на «{text[:20]}»",
                            callback_data="hc:run_last:insta",
                        )
                    ],
                ]
            )
            await message.reply(
                f"📍 <b>Локация принята: «{html.escape(text)}»</b>\n\n"
                "👇 <b>Выберите, каких клиентов собрать со всей этой локации (пачками по 5 ЛУЧШИХ):</b>",
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
            )
            return

    # 7. Если включён режим «🟡 Яндекс Карты NFC» или «🟢 2ГИС NFC» — ищем любой текст сразу там!
    if not url_match and current_mode in ("yandex", "2gis"):
        await process_external_map_search(message, current_mode, text)
        return

    async with ChatActionSender.typing(bot=message.bot, chat_id=message.chat.id):
        try:
            if url_match:
                found_url = url_match.group(0).strip()
                logger.info("Обрабатываем ссылку Google Maps: %s", found_url)

                places = await resolve_search_by_url(found_url)
                if not places:
                    await message.reply(
                        "🔍 <b>Заведение не найдено</b>\n\n"
                        "Не удалось извлечь точный Place ID по этой ссылке. "
                        "Попробуйте отправить текстовое название заведения и улицу/город.",
                        parse_mode=ParseMode.HTML,
                    )
                    return

                await send_places_results(
                    message,
                    places,
                    header="🎯 <b>Результат по ссылке Google Maps:</b>",
                )

            else:
                logger.info("Текстовый поиск (Единый Хаб): '%s'", text)
                raw_places = await resolve_search_text(query=text, max_results=10)
                branches = filter_relevant_branches(raw_places, text, lambda p: p.name) if raw_places else []
                hub_id = uuid.uuid4().hex[:8]
                display_name = branches[0].name if branches else text
                hub = PlaceHub(
                    hub_id=hub_id,
                    query=text,
                    display_name=display_name,
                    google_places=branches,
                )
                place_hub_cache[hub_id] = hub
                if len(place_hub_cache) > 400:
                    oldest_hub = next(iter(place_hub_cache))
                    del place_hub_cache[oldest_hub]

                await message.reply(
                    format_hub_summary(hub),
                    parse_mode=ParseMode.HTML,
                    reply_markup=make_hub_main_keyboard(hub),
                    disable_web_page_preview=True,
                )

        except LinkExpansionError as e:
            logger.warning("Ошибка разбора ссылки: %s", e)
            await message.reply(
                f"⚠️ <b>Ошибка при разборе ссылки</b>\n\n"
                f"{e.message}\n\n"
                f"Убедитесь, что ссылка скопирована из карточки конкретного заведения в Google Maps "
                f"(кнопка «Поделиться» ➔ «Скопировать ссылку»).",
                parse_mode=ParseMode.HTML,
            )
        except RequestDeniedError as e:
            logger.error("REQUEST_DENIED от Google Places API: %s", e)
            await message.reply(
                f"⚠️ <b>Ошибка доступа Google Places API</b>\n\n"
                f"Google API отклонил запрос (<code>REQUEST_DENIED</code>).\n\n"
                f"<i>Сообщение от Google: {e.message}</i>",
                parse_mode=ParseMode.HTML,
            )
        except QuotaExceededError:
            await message.reply(
                "⚠️ <b>Превышен лимит запросов</b>\n\n"
                "Повторите попытку через пару минут.",
                parse_mode=ParseMode.HTML,
            )
        except GooglePlacesError as e:
            logger.error("Ошибка GooglePlacesError: %s", e)
            await message.reply(
                f"⚠️ <b>Ошибка сервиса:</b>\n<code>{e.message}</code>",
                parse_mode=ParseMode.HTML,
            )
        except Exception as e:
            logger.exception("Непредвиденная ошибка при обработке сообщения: %s", e)
            await message.reply(
                f"❌ <b>Произошла ошибка:</b>\n<code>{e}</code>",
                parse_mode=ParseMode.HTML,
            )


async def send_places_results(
    message: Message,
    places: List[PlaceInfo],
    header: Optional[str] = None,
):
    """Отправляет пользователю карточки найденных точек (до 3 заведений)."""
    if header and len(places) > 1:
        await message.answer(header, parse_mode=ParseMode.HTML)

    for place in places:
        card_text = format_place_card(place)
        keyboard = make_place_keyboard(place)
        await message.answer(
            card_text,
            reply_markup=keyboard,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )


# ==============================================================================
# Точка входа
# ==============================================================================
async def main():
    config.validate()

    if not config.telegram_bot_token or config.telegram_bot_token == "your_telegram_bot_token_here":
        logger.critical(
            "ОШИБКА: Задайте корректный TELEGRAM_BOT_TOKEN в файле .env перед запуском бота!"
        )
        return

    logger.info("Запуск бота HHtap...")
    if config.admin_ids:
        logger.info("Включен белый список. Разрешенные ID: %s", config.admin_ids)
    else:
        logger.info("Белый список пуст. Бот доступен всем пользователям.")

    if config.has_google_api_key():
        logger.info("Режим парсера: Официальный Google Places API.")
    else:
        logger.info("Режим парсера: Автономный БЕСПЛАТНЫЙ режим (с рейтингами и отзывами, без ключей).")

    if config.has_anymodel_key():
        logger.info("ИИ-ассистент: Активен (модель %s, URL: %s)", config.anymodel_model, config.anymodel_base_url)
    else:
        logger.info("ИИ-ассистент: ANYMODEL_API_KEY не задан (кнопки ИИ попросят указать ключ).")

    bot = Bot(
        token=config.telegram_bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher()
    dp.include_router(router)

    try:
        await bot.delete_webhook(drop_pending_updates=True)
        logger.info("Бот успешно запущен и готов к работе в Telegram!")
        await dp.start_polling(bot)
    except asyncio.CancelledError:
        logger.info("Остановка бота по сигналу...")
    finally:
        await keyless_places_service.close()
        await bot.session.close()
        logger.info("Все сессии и ресурсы закрыты.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Бот остановлен пользователем.")
