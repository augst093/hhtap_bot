"""
Сервис мгновенного поиска заведений и генерации NFC-ссылок для Яндекс Карт и 2ГИС (Ташкент / Узбекистан).

Поддерживает:
- Извлечение названия бизнеса с любой вариацией приписки Яндекс
  ('яндекс', 'Яндекс', 'yandex', 'Yandex', 'tandex', 'Tandex', 'ядекс', 'янд', 'я.карты', 'яндекс карты', 'yandex maps')
- Извлечение названия бизнеса с любой вариацией приписки 2ГИС
  ('2гис', '2ГИС', '2 гис', '2 ГИС', '2gis', '2GIS', '2 gis', 'дубльгис', 'дубль гис', 'тугис', 'ту гис', 'гис', 'gis', '2гмс')
- Разбор прямых ссылок yandex.uz/ru/com/maps/org/... и 2gis.uz/ru/.../firm/... (включая короткие ссылки ya.cc / go.2gis.com)
- Прямой поиск карточек в Яндекс Картах и 2ГИС с рейтингом, числом отзывов и адресом
- Генерацию готовых ссылок для записи на NFC-карты (сразу на отзывы + карточка)
"""
import asyncio
import html
import logging
import re
import time
import urllib.parse
from dataclasses import dataclass
from typing import List, Optional

import httpx

logger = logging.getLogger("hhtap_bot.maps_nfc")

# Негативный кэш, если сервер 2gis.uz недоступен с IP VPS (чтобы не терять 2+ сек на каждом запросе)
_2GIS_DIRECT_BLOCKED_UNTIL: float = 0.0

MOBILE_SAFARI_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Mobile/15E148 Safari/604.1"
    ),
    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
}

TELEGRAM_BOT_HEADERS = {
    "User-Agent": "TelegramBot (like TwitterBot)",
    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
}

DESKTOP_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
}

# Триггерные слова для Яндекс Карт (включая частые опечатки типа tandex / ядекс)
YANDEX_TRIGGER_WORDS = (
    r"(?:яндекс[\s.\-]*карты|yandex[\s.\-]*maps|я\.?\s*карты|яндекс|ядекс|янд|yandex|tandex|yand)"
)

# Триггерные слова для 2ГИС (включая частые опечатки типа 2гмс / тугис / дубльгис)
TWOGIS_TRIGGER_WORDS = (
    r"(?:2[\s.\-]*гис|2[\s.\-]*gis|2[\s.\-]*гмс|дубль[\s.\-]*гис|ту[\s.\-]*гис|гис|gis)"
)

YANDEX_ORG_URL_REGEX = re.compile(
    r"https?://(?:www\.)?yandex\.(?:uz|ru|com|by|kz)/maps(?:/[^/\s?#]+)?/org/([^/\s?#]+)/(\d+)",
    re.IGNORECASE,
)
YANDEX_ANY_URL_REGEX = re.compile(
    r"https?://(?:(?:www\.|m\.)?yandex\.(?:uz|ru|com|by|kz)/maps[^\s]*|ya\.cc/[^\s]+)",
    re.IGNORECASE,
)

TWOGIS_FIRM_URL_REGEX = re.compile(
    r"https?://(?:www\.)?2gis\.(?:uz|ru|kz|kg)/([a-z0-9_-]+)/firm/(\d+)",
    re.IGNORECASE,
)
TWOGIS_ANY_URL_REGEX = re.compile(
    r"https?://(?:(?:www\.|m\.)?2gis\.(?:uz|ru|kz|kg)/[^\s]*|go\.2gis\.com/[^\s]+)",
    re.IGNORECASE,
)


@dataclass
class ExternalMapPlace:
    platform: str  # "yandex" | "2gis"
    item_id: str
    name: str
    address: str
    rating: Optional[float]
    reviews_count: Optional[int]
    primary_nfc_url: str
    secondary_nfc_url: str
    card_url: str
    slug: str = ""
    city: str = "tashkent"


def _extract_triggered_query(text: str, trigger_pattern: str) -> Optional[str]:
    """
    Универсальный парсер запроса с припиской платформы в конце или в начале:
    - 'Kamolon Osh яндекс'
    - 'Kamolon Osh, Яндекс'
    - 'Kamolon Osh - Tandex'
    - 'яндекс Kamolon Osh'
    """
    if not text:
        return None
    stripped = text.strip()
    low = stripped.lower()

    # Прямые ссылки не обрабатываем как текстовый запрос с припиской
    if any(
        d in low
        for d in (
            "http://",
            "https://",
            "instagram.com/",
            "instagr.am/",
            "google.com/maps",
            "goo.gl/",
            "yandex.",
            "2gis.",
        )
    ):
        return None

    biz_part: Optional[str] = None

    # 1. Приписка в КОНЦЕ (с пробелом, запятой, дефисом, точкой или слэшем)
    suffix_m = re.match(
        rf"^(.+?)\s*[\s,.\-–—:/]+\s*{trigger_pattern}[.!?\s]*$",
        stripped,
        re.IGNORECASE,
    )
    if suffix_m:
        biz_part = suffix_m.group(1).strip(" ,.-–—:/\"'«»")

    # 2. Приписка в НАЧАЛЕ
    if not biz_part:
        prefix_m = re.match(
            rf"^{trigger_pattern}\s*[\s:,\-–—/]+\s*(.+?)[.!?\s]*$",
            stripped,
            re.IGNORECASE,
        )
        if prefix_m:
            biz_part = prefix_m.group(1).strip(" ,.-–—:/\"'«»")

    if not biz_part or len(biz_part) < 2:
        return None
    return biz_part


def extract_yandex_search_query(text: str) -> Optional[str]:
    """Извлекает название бизнеса, если пользователь указал вариацию Яндекс/Yandex/Tandex."""
    return _extract_triggered_query(text, YANDEX_TRIGGER_WORDS)


def extract_2gis_search_query(text: str) -> Optional[str]:
    """Извлекает название бизнеса, если пользователь указал вариацию 2ГИС/2gis."""
    return _extract_triggered_query(text, TWOGIS_TRIGGER_WORDS)


def build_yandex_place(
    org_id: str,
    slug: str,
    name: str,
    address: str = "",
    rating: Optional[float] = None,
    reviews_count: Optional[int] = None,
) -> ExternalMapPlace:
    clean_slug = (slug or "org").strip("/")
    base = f"https://yandex.uz/maps/org/{clean_slug}/{org_id}"
    return ExternalMapPlace(
        platform="yandex",
        item_id=org_id,
        slug=clean_slug,
        name=name or clean_slug.replace("_", " ").title(),
        address=address or "Ташкент",
        rating=rating,
        reviews_count=reviews_count,
        primary_nfc_url=f"{base}/reviews/?add-review=true",
        secondary_nfc_url=f"{base}/reviews/",
        card_url=f"{base}/",
    )


def build_2gis_place(
    firm_id: str,
    name: str,
    address: str = "",
    rating: Optional[float] = None,
    reviews_count: Optional[int] = None,
    city: str = "tashkent",
) -> ExternalMapPlace:
    clean_city = (city or "tashkent").strip("/")
    base = f"https://2gis.uz/{clean_city}/firm/{firm_id}"
    return ExternalMapPlace(
        platform="2gis",
        item_id=firm_id,
        city=clean_city,
        name=name or f"Организация {firm_id}",
        address=address or "Ташкент",
        rating=rating,
        reviews_count=reviews_count,
        primary_nfc_url=f"{base}/tab/reviews",
        secondary_nfc_url=base,
        card_url=base,
    )


def _with_tashkent(query: str) -> str:
    low = query.lower()
    if any(c in low for c in ("ташкент", "tashkent", "toshkent", "самарканд", "бухара")):
        return query
    return f"{query} Ташкент"


def _sanitize_map_query(query: str) -> str:
    cleaned = re.sub(r"[!?\"'«»()]+", " ", query or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned or (query or "").strip()


def _parse_yandex_search_html(
    raw_html: str,
    final_url: str,
    fallback_query: str,
    max_results: int,
) -> List[ExternalMapPlace]:
    results: List[ExternalMapPlace] = []
    seen_ids: set[str] = set()

    # Если Яндекс сразу открыл карточку конкретной организации (URL или canonical)
    m_direct = YANDEX_ORG_URL_REGEX.search(final_url)
    if not m_direct:
        canon_m = re.search(
            r'<link[^>]+rel="canonical"[^>]+href="([^"]*?/maps/org/[^"]+)"',
            raw_html,
            re.IGNORECASE,
        )
        if canon_m:
            m_direct = YANDEX_ORG_URL_REGEX.search(canon_m.group(1))
    if m_direct:
        slug, org_id = m_direct.group(1), m_direct.group(2)
        t_m = re.search(r"<title>([^<]+)</title>", raw_html)
        raw_title = (
            html.unescape(t_m.group(1)).split("—")[0].split(",")[0].strip()
            if t_m
            else fallback_query
        )
        if "яндекс" in raw_title.lower() or "yandex" in raw_title.lower():
            raw_title = slug.replace("_", " ").title()
        r_val: Optional[float] = None
        rev_val: Optional[int] = None
        r_m = re.search(
            r'"ratingValue"\s*:\s*"?(\d+[.,]\d+)"?|Рейтинг\s*(\d+[.,]\d+)',
            raw_html,
        )
        if r_m:
            try:
                r_val = float((r_m.group(1) or r_m.group(2)).replace(",", "."))
            except ValueError:
                pass
        rev_m = re.search(
            r'"reviewCount"\s*:\s*"?(\d+)"?|(\d+)\s*(?:отзыв|оцен)',
            raw_html,
        )
        if rev_m:
            try:
                rev_val = int(rev_m.group(1) or rev_m.group(2))
            except ValueError:
                pass
        results.append(
            build_yandex_place(
                org_id=org_id,
                slug=slug,
                name=raw_title,
                rating=r_val,
                reviews_count=rev_val,
            )
        )
        seen_ids.add(org_id)

    # Разбор карточек из списка поисковой выдачи
    item_iter = list(
        re.finditer(r'data-object="search-list-item"\s+data-id="(\d+)"', raw_html)
    )
    for idx, m in enumerate(item_iter):
        org_id = m.group(1)
        if org_id in seen_ids:
            continue
        start_pos = m.start()
        end_pos = (
            item_iter[idx + 1].start()
            if idx + 1 < len(item_iter)
            else min(len(raw_html), start_pos + 4500)
        )
        chunk = raw_html[start_pos : min(end_pos, start_pos + 4500)]

        href_m = re.search(
            rf'href="[^"]*?/maps/org/([^/"]+)/{org_id}/?"',
            chunk,
        )
        if not href_m:
            continue
        slug = href_m.group(1)

        aria_m = re.search(r'aria-label="([^"]+)"', chunk)
        name = html.unescape(aria_m.group(1)).strip() if aria_m else slug.replace("_", " ").title()

        plain = re.sub(r"<[^>]+>", " | ", chunk)
        plain = html.unescape(re.sub(r"(\s*\|\s*)+", " | ", plain))

        rating: Optional[float] = None
        reviews_count: Optional[int] = None
        r_m = re.search(r"Рейтинг\s*\|\s*(\d+[.,]\d+)", plain)
        if r_m:
            try:
                rating = float(r_m.group(1).replace(",", "."))
            except ValueError:
                pass
        rev_m = re.search(r"(\d+)\s*(?:оцен\w+|отзыв\w*)", plain)
        if rev_m:
            try:
                reviews_count = int(rev_m.group(1))
            except ValueError:
                pass

        addr = ""
        addr_m = re.search(
            r'class="search-business-snippet-view__address"[^>]*>([^<]+)<',
            chunk,
        )
        if addr_m:
            addr = html.unescape(addr_m.group(1)).strip()
        else:
            for part in plain.split(" | "):
                p_clean = part.strip()
                if (
                    any(
                        tok in p_clean.lower()
                        for tok in ("ул.", "улица", "просп", "массив", "квартал", "кўчаси", "шоҳ", "дом ", "ташкент")
                    )
                    and len(p_clean) < 90
                ):
                    addr = p_clean
                    break

        seen_ids.add(org_id)
        results.append(
            build_yandex_place(
                org_id=org_id,
                slug=slug,
                name=name,
                address=addr,
                rating=rating,
                reviews_count=reviews_count,
            )
        )
        if len(results) >= max_results:
            break

    return results


async def _search_yandex_via_yahoo(query: str, max_results: int = 5) -> List[ExternalMapPlace]:
    """Резервный поиск организаций Яндекс Карт через Yahoo (если прямой IP VPS заблокирован Яндексом)."""
    clean_q = _sanitize_map_query(query)
    results: List[ExternalMapPlace] = []
    seen_ids: set[str] = set()
    async with httpx.AsyncClient(headers=DESKTOP_BROWSER_HEADERS, follow_redirects=True, timeout=7.0) as c:
        for site in ("yandex.uz/maps/org", "yandex.ru/maps/org"):
            try:
                p_q = urllib.parse.quote(f"site:{site} {_with_tashkent(clean_q)}")
                r = await c.get(f"https://search.yahoo.com/search?p={p_q}")
                if r.status_code != 200:
                    continue
                unq = urllib.parse.unquote(r.text)
                for m in re.finditer(r"yandex\.(?:uz|ru|com)/maps/org/([A-Za-z0-9_.-]+)/(\d+)", unq):
                    slug, org_id = m.group(1), m.group(2)
                    if org_id in seen_ids:
                        continue
                    seen_ids.add(org_id)
                    results.append(
                        build_yandex_place(
                            org_id=org_id,
                            slug=slug,
                            name=slug.replace("_", " ").title(),
                        )
                    )
                    if len(results) >= max_results:
                        return results
            except Exception:
                continue
    return results


async def search_yandex_places(query: str, max_results: int = 5) -> List[ExternalMapPlace]:
    """
    Ищет заведения в Яндекс Картах:
    1) Прямая мобильная выдача yandex.uz/maps/?text=... (и зеркало yandex.ru/maps/?text=...)
    2) Если короткое имя (типа 'Bon!') вернуло пусто — уточнённый запрос с 'кафе'
    3) Резервный поиск через Yahoo Search (на случай блокировки VPS IP)
    """
    clean_q = _sanitize_map_query(query)
    search_candidates = [_with_tashkent(clean_q)]
    if len(clean_q) <= 6 or len(clean_q.split()) == 1:
        search_candidates.append(f"{clean_q} кафе Ташкент")

    async with httpx.AsyncClient(
        headers=MOBILE_SAFARI_HEADERS,
        follow_redirects=True,
        timeout=8.0,
    ) as client:
        for domain in ("yandex.uz", "yandex.ru"):
            for cand_q in search_candidates:
                url = f"https://{domain}/maps/?text={urllib.parse.quote(cand_q)}"
                try:
                    r = await client.get(url)
                except Exception as e:
                    logger.warning("Ошибка запроса %s для '%s': %s", domain, cand_q, e)
                    continue
                if r.status_code != 200:
                    logger.warning("%s вернул статус %s для '%s'", domain, r.status_code, cand_q)
                    break
                if "showcaptcha" in str(r.url).lower() or "smartcaptcha" in r.text.lower():
                    logger.warning("%s выдал капчу для '%s'", domain, cand_q)
                    break
                parsed = _parse_yandex_search_html(r.text, str(r.url), clean_q, max_results)
                if parsed:
                    return parsed

    # Фоллбэк для датацентровых IP VPS
    return await _search_yandex_via_yahoo(clean_q, max_results=max_results)


async def _search_2gis_via_ddg(query: str, max_results: int = 5) -> List[ExternalMapPlace]:
    """Быстрый резервный поиск фирм 2ГИС через DuckDuckGo HTML (работает с VPS IP за ~0.5с)."""
    clean_q = _sanitize_map_query(query)
    places: List[ExternalMapPlace] = []
    seen_ids: set[str] = set()
    async with httpx.AsyncClient(headers=DESKTOP_BROWSER_HEADERS, follow_redirects=True, timeout=6.0) as c:
        try:
            url = "https://html.duckduckgo.com/html/?q=" + urllib.parse.quote(f"2gis.uz/tashkent/firm {clean_q}")
            r = await c.get(url)
            if r.status_code != 200:
                return []
            unq = urllib.parse.unquote(r.text)
            # Сопоставляем блоки результатов DDG
            for m in re.finditer(
                r'<a[^>]+class="result__a"[^>]+href="[^"]*?2gis\.uz/([a-z0-9_-]+)/firm/(\d+)[^"]*"[^>]*>(.*?)</a>',
                unq,
                re.S,
            ):
                city, firm_id, title_html = m.group(1), m.group(2), m.group(3)
                if firm_id in seen_ids:
                    continue
                seen_ids.add(firm_id)
                raw_title = html.unescape(re.sub(r"<[^>]+>", "", title_html)).strip()
                clean_name = raw_title.split(",")[0].split("—")[0].strip() or clean_q
                places.append(build_2gis_place(firm_id=firm_id, name=clean_name, city=city))
                if len(places) >= max_results:
                    return places

            # Фоллбэк, если href не совпал с result__a, но firm_id есть в тексте страницы
            if not places:
                for fid in dict.fromkeys(re.findall(r"2gis\.uz/tashkent/firm/(\d+)", unq)):
                    if fid in seen_ids:
                        continue
                    seen_ids.add(fid)
                    places.append(build_2gis_place(firm_id=fid, name=clean_q))
                    if len(places) >= max_results:
                        break
        except Exception:
            pass
    return places


async def _search_2gis_via_yahoo(query: str, max_results: int = 5) -> List[ExternalMapPlace]:
    """Резервный поиск фирм 2ГИС через Yahoo."""
    clean_q = _sanitize_map_query(query)
    firm_ids: List[str] = []
    async with httpx.AsyncClient(headers=DESKTOP_BROWSER_HEADERS, follow_redirects=True, timeout=6.0) as c:
        try:
            p_q = urllib.parse.quote(f"site:2gis.uz/tashkent/firm {clean_q}")
            r = await c.get(f"https://search.yahoo.com/search?p={p_q}")
            if r.status_code == 200:
                unq = urllib.parse.unquote(r.text)
                firm_ids = list(dict.fromkeys(re.findall(r"2gis\.uz/tashkent/firm/(\d+)", unq)))[:max_results]
        except Exception:
            pass

    if not firm_ids:
        return []

    return [build_2gis_place(firm_id=fid, name=clean_q) for fid in firm_ids]


async def search_2gis_places(query: str, max_results: int = 5) -> List[ExternalMapPlace]:
    """
    Ищет заведения в 2ГИС через SSR-выдачу 2gis.uz/tashkent/search/{query}
    (с быстрым connect-таймаутом и негативным кэшем при блокировке VPS IP).
    """
    global _2GIS_DIRECT_BLOCKED_UNTIL
    clean_q = _sanitize_map_query(query)
    if time.time() < _2GIS_DIRECT_BLOCKED_UNTIL:
        return []

    url = f"https://2gis.uz/tashkent/search/{urllib.parse.quote(clean_q)}"
    fast_timeout = httpx.Timeout(4.0, connect=1.3)

    for ua_headers in (TELEGRAM_BOT_HEADERS, {"User-Agent": "WhatsApp/2.23.20.0", "Accept-Language": "ru-RU,ru;q=0.9"}):
        async with httpx.AsyncClient(
            headers=ua_headers,
            follow_redirects=True,
            timeout=fast_timeout,
        ) as client:
            try:
                r = await client.get(url)
            except Exception as e:
                logger.warning("Ошибка 2GIS для '%s': %s", clean_q, e)
                _2GIS_DIRECT_BLOCKED_UNTIL = time.time() + 600.0
                return []
            if r.status_code != 200:
                logger.warning("2GIS вернул статус %s для '%s'", r.status_code, clean_q)
                continue

            raw_html = r.text
            firm_matches = list(
                re.finditer(
                    r'<a[^>]+href="/([a-z0-9_-]+)/firm/(\d+)[^"]*"[^>]*>(.*?)</a>',
                    raw_html,
                    re.S,
                )
            )
            if not firm_matches:
                continue

            results: List[ExternalMapPlace] = []
            seen_ids: set[str] = set()

            for idx, m in enumerate(firm_matches):
                city, firm_id, inner_html = m.group(1), m.group(2), m.group(3)
                if firm_id in seen_ids:
                    continue

                name_txt = re.sub(r"<[^>]+>", " ", inner_html)
                name_txt = html.unescape(re.sub(r"\s+", " ", name_txt)).strip()
                if not name_txt:
                    continue

                start_pos = m.end()
                end_pos = (
                    firm_matches[idx + 1].start()
                    if idx + 1 < len(firm_matches)
                    else min(len(raw_html), start_pos + 3500)
                )
                chunk = raw_html[start_pos : min(end_pos, start_pos + 3500)]
                plain = re.sub(r"<[^>]+>", " | ", chunk)
                plain = html.unescape(re.sub(r"(\s*\|\s*)+", " | ", plain))

                rating: Optional[float] = None
                reviews_count: Optional[int] = None
                r_m = re.search(r"\|\s*(\d[.,]\d)\s*\|\s*(\d+)\s*оцен", plain)
                if r_m:
                    try:
                        rating = float(r_m.group(1).replace(",", "."))
                        reviews_count = int(r_m.group(2))
                    except ValueError:
                        pass

                addr = ""
                for part in plain.split(" | "):
                    p_clean = part.replace("\u200b", "").strip()
                    if (
                        any(
                            tok in p_clean.lower()
                            for tok in ("улица", "проспект", "массив", "квартал", "кўчаси", "ташкент", "тумани", "район")
                        )
                        and 5 < len(p_clean) < 100
                        and "оцен" not in p_clean.lower()
                    ):
                        addr = p_clean
                        break

                seen_ids.add(firm_id)
                results.append(
                    build_2gis_place(
                        firm_id=firm_id,
                        name=name_txt,
                        address=addr,
                        rating=rating,
                        reviews_count=reviews_count,
                        city=city,
                    )
                )
                if len(results) >= max_results:
                    break

            if results:
                return results

    ddg_places, yahoo_places = await asyncio.gather(
        _search_2gis_via_ddg(clean_q, max_results=max_results),
        _search_2gis_via_yahoo(clean_q, max_results=max_results),
    )
    return yahoo_places or ddg_places


async def resolve_direct_yandex_url(raw_url: str) -> Optional[ExternalMapPlace]:
    """Разбирает прямую ссылку yandex.uz/ru/maps/org/... или ya.cc/... в карточку."""
    target = raw_url.strip()
    m = YANDEX_ORG_URL_REGEX.search(target)
    if not m and "ya.cc/" in target.lower():
        try:
            async with httpx.AsyncClient(headers=MOBILE_SAFARI_HEADERS, follow_redirects=True, timeout=6.0) as c:
                r = await c.get(target)
                m = YANDEX_ORG_URL_REGEX.search(str(r.url))
        except Exception:
            pass
    if not m:
        return None
    slug, org_id = m.group(1), m.group(2)
    return build_yandex_place(org_id=org_id, slug=slug, name=slug.replace("_", " ").title())


async def resolve_direct_2gis_url(raw_url: str) -> Optional[ExternalMapPlace]:
    """Разбирает прямую ссылку 2gis.uz/.../firm/... или go.2gis.com/... и подтягивает название/рейтинг."""
    target = raw_url.strip()
    m = TWOGIS_FIRM_URL_REGEX.search(target)
    if not m and "go.2gis.com/" in target.lower():
        try:
            async with httpx.AsyncClient(headers=TELEGRAM_BOT_HEADERS, follow_redirects=True, timeout=6.0) as c:
                r = await c.get(target)
                m = TWOGIS_FIRM_URL_REGEX.search(str(r.url))
        except Exception:
            pass
    if not m:
        return None
    city, firm_id = m.group(1), m.group(2)
    name = f"Организация {firm_id}"
    rating: Optional[float] = None
    reviews_count: Optional[int] = None

    if time.time() >= _2GIS_DIRECT_BLOCKED_UNTIL:
        try:
            async with httpx.AsyncClient(
                headers=TELEGRAM_BOT_HEADERS,
                follow_redirects=True,
                timeout=httpx.Timeout(4.0, connect=1.3),
            ) as c:
                r = await c.get(f"https://2gis.uz/{city}/firm/{firm_id}")
                if r.status_code == 200:
                    og_t = re.search(r'property="og:title"\s+content="([^"]+)"', r.text)
                    if og_t:
                        name = html.unescape(og_t.group(1)).split(",")[0].strip()
                    og_d = re.search(r'property="og:description"\s+content="([^"]+)"', r.text)
                    if og_d:
                        desc = html.unescape(og_d.group(1))
                        rm = re.search(r"Оценка\s+(\d[.,]\d)", desc)
                        if rm:
                            rating = float(rm.group(1).replace(",", "."))
                        revm = re.search(r"(\d+)\s+отзыв", desc)
                        if revm:
                            reviews_count = int(revm.group(1))
        except Exception:
            pass

    return build_2gis_place(
        firm_id=firm_id,
        name=name,
        rating=rating,
        reviews_count=reviews_count,
        city=city,
    )


def format_external_map_card(place: ExternalMapPlace, searched_query: Optional[str] = None) -> str:
    """Форматирует карточку Яндекс Карт NFC или 2ГИС NFC со ссылками в один тап."""
    is_yandex = place.platform == "yandex"
    badge = "🟡 <b>Яндекс Карты NFC</b>" if is_yandex else "🟢 <b>2ГИС NFC</b>"
    open_label = "Открыть в Яндекс Картах ↗️" if is_yandex else "Открыть в 2ГИС ↗️"

    rating_parts: List[str] = []
    if place.rating is not None:
        rating_parts.append(f"{place.rating:.1f}⭐️")
    if place.reviews_count is not None:
        rating_parts.append(f"{place.reviews_count} отз.")
    rating_line = f"⭐️ <b>Рейтинг:</b> {' • '.join(rating_parts)}\n" if rating_parts else ""

    q_line = f"🔎 <i>По запросу: «{html.escape(searched_query)}»</i>\n" if searched_query else ""
    addr_line = f"📍 <i>{html.escape(place.address)}</i>\n" if place.address else ""

    link1_title = (
        "⭐️ <b>Ссылка №1 — Сразу на отзывы (Яндекс Карты):</b>"
        if is_yandex
        else "⭐️ <b>Ссылка №1 — Сразу на отзывы (2ГИС):</b>"
    )
    link2_title = (
        "⚡️ <b>Ссылка №2 — Вкладка отзывов (Альтернатива):</b>"
        if is_yandex
        else "⚡️ <b>Ссылка №2 — Карточка заведения в 2ГИС:</b>"
    )

    return (
        f"{badge}: <b>{html.escape(place.name)}</b>\n"
        f"{q_line}"
        f"{addr_line}"
        f"{rating_line}"
        f"🔗 <a href=\"{html.escape(place.card_url)}\">{open_label}</a>\n\n"
        f"{link1_title}\n"
        f"<code>{html.escape(place.primary_nfc_url)}</code>\n\n"
        f"{link2_title}\n"
        f"<code>{html.escape(place.secondary_nfc_url)}</code>"
    )
