import html
import json
import os
from typing import Any, Dict, List, Optional
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

C1_JSON_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "c1_corridor_leads.json")

def load_c1_leads() -> List[Dict[str, Any]]:
    if not os.path.exists(C1_JSON_PATH):
        return []
    with open(C1_JSON_PATH, "r", encoding="utf-8") as f:
        return json.load(f)

C1_LEADS = load_c1_leads()
C1_PAGE_SIZE = 5

SECTOR_STARTS = [
    ("🏢 1. Хамид Олимжон (Банк)", 0),
    ("🏘 2. Буюк Ипак Йули (Ц-1)", 2),
    ("🌳 3. Экопарк & Тараккиёт", 5),
    ("🍕 4. Узбекистон Овози", 6),
    ("☕️ 5. Садыка Азимова", 8),
    ("💈 6. Яхъё Гулямова", 11),
    ("🏙 7. Шахрисабз & Истикбол", 12),
]


def format_c1_route_page(page_idx: int) -> str:
    total = len(C1_LEADS)
    if total == 0:
        return "⚠️ База заведений Ц-1 формируется..."

    total_pages = max(1, (total + C1_PAGE_SIZE - 1) // C1_PAGE_SIZE)
    page_idx = max(0, min(page_idx, total_pages - 1))
    start = page_idx * C1_PAGE_SIZE
    end = min(start + C1_PAGE_SIZE, total)
    slice_items = C1_LEADS[start:end]

    current_block = slice_items[0].get("block", "Ц-1") if slice_items else "Ц-1"

    lines = [
        "🗺 <b>БАЗА ЛИДОВ: ВЕСЬ Ц-1 (ТАШКЕНТ)</b>",
        f"📍 <b>Сектор:</b> <u>{html.escape(current_block)}</u>",
        f"🧭 <b>Все точки строго по порядку домов</b>  •  Стр. <b>{page_idx + 1}/{total_pages}</b> (Всего: <b>{total} мест</b>)",
        "────────────────────",
    ]

    for idx, item in enumerate(slice_items, start=start + 1):
        name = html.escape(item["name"])
        r_val = item.get("rating")
        rev_val = item.get("reviews") or 0
        r_str = f"{r_val:.1f}⭐️" if r_val is not None else "Без оценки"
        rev_str = f"{rev_val} отз."
        
        ig_user = (item.get("ig_user") or "").strip()
        ig_flw = item.get("ig_flw") or 0
        flw_str = f"{ig_flw:,}".replace(",", " ") + " подп." if ig_flw else "Профиль"
        
        addr = html.escape(item.get("address", "").split(",")[0].strip())
        g_url = html.escape(item.get("g_url") or "")
        fast_app = html.escape(item.get("fast_app") or g_url)
        ig_nfc = html.escape(item.get("ig_nfc") or "")
        
        # Индивидуальный убойный питч
        if r_val is not None and r_val <= 3.9:
            pain = f"🔥 <b>Критическая боль:</b> низкий рейтинг {r_str}! Срочно закрывать картой 5⭐️"
        elif ig_flw and ig_flw <= 2000:
            pain = f"🔥 <b>Слабая Инста:</b> всего {flw_str}! Идеален под Instagram NFC"
        elif r_val is not None and rev_val < 35:
            pain = f"🔥 <b>Мало отзывов ({rev_str}):</b> легко поднять до 4.9⭐️ за пару смен"
        else:
            pain = "💡 <b>Комбо-клиент:</b> предложить Google 5⭐️ + Instagram сразу"

        ig_links_row = ""
        if ig_user:
            u_clean = html.escape(ig_user)
            ig_links_row = f"  •  <a href=\"https://www.instagram.com/{u_clean}/\">Инстаграм (@{u_clean}) ↗️</a>"

        lines.append(
            f"\n<b>{idx}. {name}</b> — <b>{r_str}</b> ({rev_str})\n"
            f"📍 {addr}  •  <a href=\"{fast_app}\">В Картах ↗️</a>{ig_links_row}\n"
            f"{pain}\n"
            f"⭐️ <b>Google 5⭐️:</b> <code>{g_url}</code>\n"
            f"📸 <b>Instagram NFC:</b> <code>{ig_nfc if ig_nfc else 'https://instagram.com/'}</code>"
        )

    lines.append(
        "\n💡 <i>Тапните на код-ссылку для мгновенного копирования в NFC Tools! Перелистывайте пачки стрелками ниже.</i>"
    )
    return "\n".join(lines)


def make_c1_route_keyboard(page_idx: int) -> InlineKeyboardMarkup:
    total = len(C1_LEADS)
    total_pages = max(1, (total + C1_PAGE_SIZE - 1) // C1_PAGE_SIZE)
    page_idx = max(0, min(page_idx, total_pages - 1))

    rows: List[List[InlineKeyboardButton]] = []
    
    # Ряд 1: Навигация стрелками
    nav_row: List[InlineKeyboardButton] = []
    if page_idx > 0:
        nav_row.append(
            InlineKeyboardButton(
                text="⬅️ Назад",
                callback_data=f"c1_route:{page_idx - 1}",
            )
        )
    nav_row.append(
        InlineKeyboardButton(
            text=f"📄 {page_idx + 1} / {total_pages}",
            callback_data="c1_noop",
        )
    )
    if page_idx + 1 < total_pages:
        nav_row.append(
            InlineKeyboardButton(
                text="Дальше (Ещё 5) ➡️",
                callback_data=f"c1_route:{page_idx + 1}",
            )
        )
    rows.append(nav_row)

    # Ряд 2: Быстрый выбор сектора Ц-1
    rows.append(
        [
            InlineKeyboardButton(
                text="🗺 Выбрать сектор Ц-1 ⤵️",
                callback_data="c1_sectors",
            ),
            InlineKeyboardButton(
                text="🎯 Другие улицы",
                callback_data="hc:menu",
            ),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def make_c1_sectors_keyboard() -> InlineKeyboardMarkup:
    """Клавиатура быстрого перехода к любому сектору Ц-1 в 1 клик."""
    rows: List[List[InlineKeyboardButton]] = []
    for title, p_idx in SECTOR_STARTS:
        rows.append(
            [
                InlineKeyboardButton(
                    text=title,
                    callback_data=f"c1_route:{p_idx}",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                text="⬅️ К началу маршрута",
                callback_data="c1_route:0",
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)
