"""
Единый Хаб Заведения (PlaceHub) для HHtap:
Пользователь пишет название места -> получает карточку с 4 кнопками:
[ ⭐️ Гугл ] [ 📸 Инстаграм ] [ 🟡 Яндекс ] [ 🟢 2ГИС ]
Нажатие на любую карту открывает сообщение со ссылками СРАЗУ на 5 звёзд / отзывы по ВСЕМ филиалам,
а под ним — инлайн-кнопка «🔗 Ссылки на карточки» (ссылки на сами карточки бизнеса в картах, без формы 5 звёзд).
"""
import html
import re
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from services.google_places import PlaceInfo, build_review_url
from services.instagram_service import (
    IG_URL_REGEX,
    _cyr_to_latin,
    _format_followers_badge,
    build_instagram_card_data,
    validate_ig_username,
)
from services.maps_nfc_service import ExternalMapPlace, build_2gis_place

TELEGRAM_MAX_LEN = 3900


@dataclass
class PlaceHub:
    hub_id: str
    query: str
    display_name: str
    google_places: List[PlaceInfo] = field(default_factory=list)
    yandex_places: Optional[List[ExternalMapPlace]] = None
    twogis_places: Optional[List[ExternalMapPlace]] = None
    insta_profiles: Optional[List[Dict[str, Any]]] = None
    short_id: Optional[str] = None


def _brand_tokens(text: str) -> List[str]:
    """Извлекает ключевые слова бренда (и на латинице, и в транслите) для отсева посторонних точек."""
    stop = {
        "ташкент", "tashkent", "toshkent", "улица", "кафе", "ресторан", "пиццерия",
        "пицца", "бар", "кофейня", "салон", "барбершоп", "шаурма", "таомлар", "taomlar",
        "restaurant", "cafe", "coffee", "pizza", "lounge", "bar", "shop", "uz", "ц1", "c1",
    }
    raw = re.findall(r"[a-zа-яё0-9]{3,}", (text or "").lower())
    out: List[str] = []
    for w in raw:
        if w in stop:
            continue
        out.append(w)
        lat = _cyr_to_latin(w)
        if lat and lat != w:
            out.append(lat)
    return list(dict.fromkeys(out))


def filter_relevant_branches(items: List[Any], query: str, name_getter) -> List[Any]:
    """
    Оставляет все реальные филиалы бренда (отсекая посторонние похожие заведения в хвосте выдачи).
    Если ни один не совпал строго, возвращает исходный список (до 6 элементов).
    """
    if not items:
        return []
    tokens = _brand_tokens(query)
    if not tokens:
        return items[:8]
    primary_toks = tokens[:2]  # первое слово бренда (оригинал + транслит)
    matched: List[Any] = []
    for item in items:
        n_low = (name_getter(item) or "").lower()
        n_lat = _cyr_to_latin(n_low)
        if any(tok in n_low or tok in n_lat for tok in primary_toks):
            matched.append(item)
    return matched[:8] if matched else items[:6]


def _short_addr(addr: str) -> str:
    if not addr:
        return "Ташкент"
    parts = [p.strip() for p in addr.split(",") if p.strip()]
    clean: List[str] = []
    for p in parts:
        c = re.sub(
            r"\b(?:Ташкент|Tashkent|Toshkent|Тоshkent|UZ|Узбекистан|Oʻzbekiston|\d{6})\b",
            "",
            p,
            flags=re.IGNORECASE,
        ).strip(" ,.-")
        if c and c.lower() not in [x.lower() for x in clean]:
            clean.append(c)
        if len(clean) >= 2:
            break
    return (", ".join(clean) or "Ташкент")[:65]


def build_google_card_url(place: PlaceInfo) -> str:
    """Возвращает ссылку на саму КАРТОЧКУ бизнеса в Google Картах (без формы 5 звёзд)."""
    if place.place_id:
        return f"https://www.google.com/maps/place/?q=place_id:{place.place_id}"
    raw = (place.google_maps_url or "").replace("!9m1!1b1", "")
    return raw or "https://www.google.com/maps"


def build_2gis_fallback_branches(hub: PlaceHub) -> List[ExternalMapPlace]:
    """Строит точные ссылки 2ГИС (с координатами и адресами) для каждого известного филиала из Google/Яндекс Карт."""
    base_name = (hub.display_name or hub.query).split("|")[0].split("—")[0].strip()

    if hub.google_places:
        out: List[ExternalMapPlace] = []
        for p in hub.google_places[:8]:
            addr_s = _short_addr(p.address)
            clean_p_name = p.name.split("|")[0].split("—")[0].strip()
            q_full = f"{clean_p_name} {addr_s.split(',')[0].strip()}".strip()
            coord_q = (
                f"?m={p.longitude:.6f}%2C{p.latitude:.6f}%2F17"
                if p.latitude is not None and p.longitude is not None
                else ""
            )
            search_u = f"https://2gis.uz/tashkent/search/{urllib.parse.quote(q_full)}{coord_q}"
            out.append(
                ExternalMapPlace(
                    platform="2gis",
                    item_id="search",
                    name=p.name,
                    address=addr_s,
                    rating=None,
                    reviews_count=None,
                    primary_nfc_url=search_u,
                    secondary_nfc_url=search_u,
                    card_url=search_u,
                )
            )
        return out

    if hub.yandex_places:
        out_ya: List[ExternalMapPlace] = []
        for yp in hub.yandex_places[:8]:
            addr_s = _short_addr(yp.address)
            q_full = f"{yp.name} {addr_s.split(',')[0].strip()}".strip()
            search_u = f"https://2gis.uz/tashkent/search/{urllib.parse.quote(q_full)}"
            out_ya.append(
                ExternalMapPlace(
                    platform="2gis",
                    item_id="search",
                    name=yp.name,
                    address=addr_s,
                    rating=None,
                    reviews_count=None,
                    primary_nfc_url=search_u,
                    secondary_nfc_url=search_u,
                    card_url=search_u,
                )
            )
        return out_ya

    search_u = f"https://2gis.uz/tashkent/search/{urllib.parse.quote(base_name)}"
    return [
        ExternalMapPlace(
            platform="2gis",
            item_id="search",
            name=base_name,
            address="Ташкент",
            rating=None,
            reviews_count=None,
            primary_nfc_url=search_u,
            secondary_nfc_url=search_u,
            card_url=search_u,
        )
    ]


def extract_insta_handles_from_places(places: List[PlaceInfo]) -> List[str]:
    """Собирает прямые Instagram-ники, если они указаны в карточках Google Maps (website)."""
    found: List[str] = []
    for p in places:
        w = (p.website or "").strip()
        if not w:
            continue
        m = IG_URL_REGEX.search(w)
        if m:
            u = validate_ig_username(m.group(1))
            if u and u.lower() not in found:
                found.append(u.lower())
    return found


def format_hub_summary(hub: PlaceHub) -> str:
    """Форматирует главное сообщение-хаб после ввода названия места."""
    title = html.escape(hub.display_name or hub.query)
    if hub.google_places:
        first = hub.google_places[0]
        addr = html.escape(_short_addr(first.address))
        r_str = f"{first.rating:.1f}⭐️" if first.rating is not None else "Рейтинг не указан"
        rev_str = f" ({first.user_ratings_total} отз.)" if first.user_ratings_total else ""
        branches_cnt = len(hub.google_places)
        branches_line = f"  •  🏢 <b>Филиалов:</b> {branches_cnt}" if branches_cnt > 1 else ""
        return (
            f"🏢 <b>{title}</b>\n"
            f"📍 <i>{addr}</i>\n"
            f"⭐️ {r_str}{rev_str}{branches_line}\n\n"
            "👇 <b>Выберите платформу — выдам ссылки СРАЗУ на 5⭐️ / отзывы по всем филиалам:</b>"
        )
    return (
        f"🔎 <b>Запрос: «{title}»</b>\n\n"
        "👇 <b>Выберите платформу для поиска и получения NFC-ссылок:</b>"
    )


def make_hub_main_keyboard(hub: PlaceHub) -> InlineKeyboardMarkup:
    """4 кнопки выбора платформы (стандартный цвет) + нижняя акцентная кнопка CRM и ИИ-питчей."""
    rows: List[List[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(text="⭐️ Гугл", callback_data=f"hub:google:{hub.hub_id}:reviews"),
            InlineKeyboardButton(text="📸 Инстаграм", callback_data=f"hub:insta:{hub.hub_id}:main"),
        ],
        [
            InlineKeyboardButton(text="🟡 Яндекс", callback_data=f"hub:yandex:{hub.hub_id}:reviews"),
            InlineKeyboardButton(text="🟢 2ГИС", callback_data=f"hub:2gis:{hub.hub_id}:reviews"),
        ],
    ]
    if hub.google_places:
        rows.append(
            [
                InlineKeyboardButton(
                    text="🤖 ИИ-питчи / 📞 Контакты и CRM",
                    callback_data=f"hub:crm:{hub.hub_id}:main",
                    style="primary",
                )
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def format_hub_map_platform_message(
    hub: PlaceHub,
    platform: str,
    view: str = "reviews",
) -> str:
    """
    Форматирует сообщение для выбранной картографической платформы (google / yandex / 2gis):
    - view == 'reviews': ссылки СРАЗУ на форму 5 звёзд / отзывов для ВСЕХ филиалов.
    - view == 'cards': ссылки на КАРТОЧКУ бизнеса в картах (без формы 5 звёзд) для ВСЕХ филиалов.
    """
    is_reviews = view == "reviews"
    title_escaped = html.escape(hub.display_name or hub.query)

    if platform == "google":
        header = (
            f"⭐️ <b>Google Карты • Ссылки СРАЗУ на 5⭐️ ({title_escaped})</b>"
            if is_reviews
            else f"🏢 <b>Google Карты • Ссылки на КАРТОЧКИ ({title_escaped})</b>"
        )
        items = hub.google_places
        if not items:
            return f"{header}\n\n🔍 Филиалы в Google Картах не найдены."
        lines = [header, "────────────────────"]
        for idx, p in enumerate(items[:8], 1):
            r_part = f"{p.rating:.1f}⭐️" if p.rating is not None else "Без оценки"
            rev_part = f" ({p.user_ratings_total} отз.)" if p.user_ratings_total else ""
            addr = html.escape(_short_addr(p.address))
            link = (
                (p.review_url or build_review_url(p.place_id))
                if is_reviews
                else build_google_card_url(p)
            )
            block = (
                f"\n<b>{idx}. {html.escape(p.name)}</b> — {r_part}{rev_part}\n"
                f"📍 {addr}\n"
                f"🔗 <code>{html.escape(link)}</code>"
            )
            if sum(len(x) for x in lines) + len(block) > TELEGRAM_MAX_LEN - 140:
                break
            lines.append(block)
        lines.append(
            "\n💡 <i>Тапните на ссылку выше, чтобы скопировать. Ниже можно открыть ссылки на карточки / другие платформы.</i>"
            if is_reviews
            else "\n💡 <i>Ссылки ведут прямо на карточку заведения в Google Картах (не на форму отзыва).</i>"
        )
        return "\n".join(lines)

    # Yandex или 2GIS
    is_ya = platform == "yandex"
    emoji = "🟡" if is_ya else "🟢"
    plat_name = "Яндекс Карты" if is_ya else "2ГИС"
    ext_items = (hub.yandex_places if is_ya else hub.twogis_places) or []

    header = (
        f"{emoji} <b>{plat_name} • Ссылки СРАЗУ на отзывы ({title_escaped})</b>"
        if is_reviews
        else f"{emoji} <b>{plat_name} • Ссылки на КАРТОЧКИ ({title_escaped})</b>"
    )
    if not ext_items:
        return f"{header}\n\n🔍 Заведение на {plat_name} не найдено."

    has_search_only = any(p.item_id == "search" for p in ext_items)
    lines = [header, "────────────────────"]
    for idx, p in enumerate(ext_items[:8], 1):
        r_bits = []
        if p.rating is not None:
            r_bits.append(f"{p.rating:.1f}⭐️")
        if p.reviews_count is not None:
            r_bits.append(f"{p.reviews_count} отз.")
        r_str = f" — {' • '.join(r_bits)}" if r_bits else ""
        addr = html.escape(_short_addr(p.address))
        link = p.primary_nfc_url if is_reviews else p.card_url
        block = (
            f"\n<b>{idx}. {html.escape(p.name)}</b>{r_str}\n"
            f"📍 {addr}\n"
            f"🔗 <code>{html.escape(link)}</code>"
        )
        if sum(len(x) for x in lines) + len(block) > TELEGRAM_MAX_LEN - 160:
            break
        lines.append(block)

    if has_search_only and not is_ya:
        lines.append(
            "\n💡 <i>Ссылки ведут прямо на нужный филиал в 2ГИС по точному адресу и координатам.</i>\n"
            "📲 <i>Если нужна прямая ссылка именно на вкладку отзывов: откройте филиал в 2ГИС ➔ «Поделиться» и скиньте ссылку сюда.</i>"
        )
    else:
        lines.append(
            "\n💡 <i>Тапните на ссылку выше, чтобы скопировать в NFC Tools.</i>"
            if is_reviews
            else f"\n💡 <i>Ссылки ведут прямо на карточку заведения в {plat_name} (без формы отзыва).</i>"
        )
    return "\n".join(lines)


def format_hub_insta_message(hub: PlaceHub) -> str:
    """Форматирует сообщение Instagram NFC по найденному заведению и всем профилям."""
    title_escaped = html.escape(hub.display_name or hub.query)
    profiles = hub.insta_profiles or []
    if not profiles:
        q_url = f"https://www.google.com/search?q={urllib.parse.quote(f'{hub.display_name or hub.query} Ташкент instagram')}"
        return (
            f"📸 <b>Instagram NFC • {title_escaped}</b>\n\n"
            "🔍 Точный профиль не найден автоматически.\n"
            f"🔎 <a href=\"{html.escape(q_url)}\">Найти аккаунт в Google ↗️</a>\n\n"
            "💡 <i>Или просто отправьте @username в чат — сразу выдам NFC-ссылки!</i>"
        )

    lines = [
        f"📸 <b>Instagram NFC • {title_escaped}</b>",
        "────────────────────",
    ]
    for idx, prof in enumerate(profiles[:4], 1):
        u = prof["username"]
        card = build_instagram_card_data(
            raw_input=u,
            profile_title=prof.get("title"),
            followers_count=prof.get("followers"),
        )
        flw_str = _format_followers_badge(card.followers_count)
        guess_note = "возможный ник" if prof.get("is_guess") else ""
        meta_parts = [p for p in (html.escape(card.profile_title or ""), flw_str, guess_note) if p]
        meta_line = f" ({' • '.join(meta_parts)})" if meta_parts else ""
        block = (
            f"\n<b>{idx}. @{html.escape(card.clean_username)}</b>{meta_line} — "
            f"<a href=\"{html.escape(card.profile_url)}\">Открыть профиль ↗️</a>\n"
            f"🔗 NFC: <code>{html.escape(card.primary_nfc_url)}</code>\n"
            f"⚡️ App: <code>{html.escape(card.deep_link_url)}</code>"
        )
        if sum(len(x) for x in lines) + len(block) > TELEGRAM_MAX_LEN - 100:
            break
        lines.append(block)

    lines.append("\n💡 <i>Тапните на код-ссылку для копирования в NFC Tools.</i>")
    return "\n".join(lines)


def make_hub_platform_keyboard(
    hub: PlaceHub,
    platform: str,
    view: str = "reviews",
) -> InlineKeyboardMarkup:
    """
    Клавиатура под открытой платформой:
    - Если открыта карта (google/yandex/2gis): кнопка «🔗 Ссылки на карточки» (или «⭐️ Ссылки на 5⭐️ / отзывы»)
    - Кнопки переключения на остальные платформы
    - Кнопка «⬅️ Назад к месту»
    """
    rows: List[List[InlineKeyboardButton]] = []

    if platform in ("google", "yandex", "2gis"):
        if view == "reviews":
            rows.append(
                [
                    InlineKeyboardButton(
                        text="🔗 Ссылки на карточки (без формы 5⭐️)",
                        callback_data=f"hub:{platform}:{hub.hub_id}:cards",
                    )
                ]
            )
        else:
            rev_label = "⭐️ Ссылки СРАЗУ на 5⭐️" if platform == "google" else "⭐️ Ссылки СРАЗУ на отзывы"
            rows.append(
                [
                    InlineKeyboardButton(
                        text=rev_label,
                        callback_data=f"hub:{platform}:{hub.hub_id}:reviews",
                    )
                ]
            )
    elif platform == "insta" and hub.insta_profiles:
        top_u = hub.insta_profiles[0]["username"]
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"📸 Проверить @{top_u} в Instagram ↗️",
                    url=f"https://www.instagram.com/{top_u}/",
                )
            ]
        )

    other_btns: List[InlineKeyboardButton] = []
    if platform != "google":
        other_btns.append(InlineKeyboardButton(text="⭐️ Гугл", callback_data=f"hub:google:{hub.hub_id}:reviews"))
    if platform != "insta":
        other_btns.append(InlineKeyboardButton(text="📸 Инстаграм", callback_data=f"hub:insta:{hub.hub_id}:main"))
    if platform != "yandex":
        other_btns.append(InlineKeyboardButton(text="🟡 Яндекс", callback_data=f"hub:yandex:{hub.hub_id}:reviews"))
    if platform != "2gis":
        other_btns.append(InlineKeyboardButton(text="🟢 2ГИС", callback_data=f"hub:2gis:{hub.hub_id}:reviews"))
    if other_btns:
        rows.append(other_btns)

    rows.append(
        [
            InlineKeyboardButton(text="⬅️ К выбору платформы", callback_data=f"hub:summary:{hub.hub_id}:main"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)
