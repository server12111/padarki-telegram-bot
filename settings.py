import os
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PRICES = (15, 25, 50, 100)
SERVICES = {"botohub": "BotoHub", "tgrass": "Tgrass"}
SPONSOR_LIMITS = {"botohub": (30, 50), "tgrass": (10, 10)}
LOCAL_SPONSORS = "telegram"
COLORS = {"default", "primary", "success", "danger"}
GIFT_EMOJIS = {
    "🚀": "5283080528818360566", "💝": "5283228279988309088",
    "💐": "5280774333243873175", "🎂": "5280659198055572187",
    "🌹": "5280947338821524402", "🏆": "5280769763398671636",
    "💍": "5280651583078556009", "💎": "5280922999241859582",
    "🍾": "5370900768796711127", "🎁": "5199749070830197566",
    "🧸": "5307849128473051235",
}
BUTTON_ICONS = {
    "gift": (GIFT_EMOJIS["🎁"], "🎁"), "admin": ("5467406098367521267", "⚙"),
    "orders": ("5334882760735598374", "📝"), "check": ("5427009714745517609", "✅"),
    "cancel": ("5465665476971471368", "❌"), "mail": ("5469903029144657419", "📣"),
    "next": ("5471978009449731768", "›"), "back": ("5469735272017043817", "‹"),
    "link": ("5375129357373165375", "🔗"),
}

# Название, цвет, custom emoji из файла пользователя, обычный эмодзи для отката.
BUTTONS = {
    "bear": ("Новый мишка", "success", "53979155559037785261", "🧸"),
    "ny": ("Новогодний мишка", "danger", GIFT_EMOJIS["🧸"], "🧸"),
    "gifts": ("Подарки", "primary", "5199749070830197566", "🎁"),
    "refs": ("Приглашения", "default", "5372926953978341366", "👥"),
    "sponsors": ("Спонсоры", "primary", BUTTON_ICONS["link"][0], "🔗"),
    "share": ("Поделиться ссылкой", "primary", "5375129357373165375", "🔗"),
    "check": ("Проверить подписку", "success", "5427009714745517609", "✅"),
    "self": ("Себе", "success", "5373012449597335010", "👤"),
    "friend": ("Другу", "primary", "5372926953978341366", "👥"),
    "claim": ("Получить мишку", "success", "53979155559037785261", "🧸"),
    "claim_ny": ("Получить новогоднего мишку", "success", GIFT_EMOJIS["🧸"], "🧸"),
    "keep_saving": ("Продолжить копить", "primary", "5372926953978341366", "👥"),
    "withdraw": ("Вывести", "success", BUTTON_ICONS["gift"][0], "🎁"),
    "confirm": ("Подтвердить заявку", "success", BUTTON_ICONS["check"][0], "✅"),
    "back": ("Назад", "default", BUTTON_ICONS["back"][0], "‹"),
    "cancel": ("Отмена", "danger", BUTTON_ICONS["cancel"][0], "❌"),
}
HIDDEN_BUTTONS = {"bear", "claim"}

DEFAULTS = {
    "bear_id": "", "ny_id": "", "cost_b": 5, "cost_ny": 5, "cost_15": 2, "cost_25": 3,
    "cost_50": 5, "cost_100": 10, "live": False,
    "daily_cap": 0, "premium": True, "enabled_prices": list(PRICES),
    "welcome": "Выбери подарок и приглашай друзей по своей ссылке.",
    "sponsor_text": "Выполни задания спонсоров и нажми «Проверить подписку».",
    "gift_note": "", "excluded_gifts": [],
    "admin_channel_id": None, "payments_channel_id": None, "payments_channel_link": "",
    "reserve_channels": [], "reserve_payments": True,
    **{f"min_{kind}": 1 for kind in ("general", "b", "ny", *PRICES)},
}
for service in SERVICES:
    DEFAULTS[f"on_{service}"] = False
    DEFAULTS[f"key_{service}"] = ""
    DEFAULTS[f"limit_{service}"] = SPONSOR_LIMITS[service][0]
for key, (label, color, icon, _) in BUTTONS.items():
    DEFAULTS.update({f"label_{key}": label, f"color_{key}": color, f"emoji_{key}": icon})

FIELDS = {
    "bear_id": ("ID нового мишки", "Введи ID из каталога или «-», чтобы очистить."),
    "ny_id": ("ID новогоднего мишки", "Введи ID другого подарка из каталога или «-», чтобы очистить."),
    "cost_b": ("Приглашений за мишку", "Введи число от 1 до 100000."),
    "cost_ny": ("Приглашений за новогоднего мишку", "Введи число от 1 до 100000."),
    **{f"cost_{n}": (f"Приглашений за подарок {n} ⭐", "Введи число от 1 до 100000.") for n in PRICES},
    "enabled_prices": ("Активные цены", "Введи цены через пробел, например 15 25 50 100. «-» скрывает все."),
    "excluded_gifts": ("Скрытые подарки", "Введи ID через пробел. «-» очищает список."),
    "daily_cap": ("Дневной лимит ⭐", "Введи число звёзд. 0 снимает лимит. День считается по UTC."),
    "welcome": ("Приветствие", "Введи текст главного меню. «-» вернёт исходный текст."),
    "sponsor_text": ("Текст подписки", "Введи текст экрана спонсоров. «-» вернёт исходный текст."),
    "gift_note": ("Подпись к подарку", "Введи до 128 символов. «-» убирает подпись."),
    "admin_channel_id": ("Канал для админов", "Введи ID канала или @username. «-» отключает канал."),
    "payments_channel_id": ("Канал для пользователей", "Введи ID канала или @username. «-» отключает канал."),
    "payments_channel_link": ("Ссылка на канал для пользователей", "Введи ссылку https://t.me/… или «-»."),
    "reserve_channels": (
        "Резервные спонсоры",
        "Пришли до десяти публичных каналов или групп по одному @username на строке. "
        "Бот должен быть администратором в каждом. «-» очистит список.",
    ),
}
for kind, label in {"general": "общей ссылки", "b": "нового мишки", "ny": "новогоднего мишки",
                    **{str(n): f"подарков за {n} ⭐" for n in PRICES}}.items():
    FIELDS[f"min_{kind}"] = (f"Минимум подписок для {label}", "Введи число от 1 до 30.")
DEFAULTS["photo_menu"] = ""
FIELDS["photo_menu"] = ("Фото главного меню", "Пришли фото или «-», чтобы убрать.")
for service, name in SERVICES.items():
    FIELDS[f"key_{service}"] = (f"Ключ {name}", "Вставь ключ сервиса. «-» убирает ключ из админки.")
    FIELDS[f"limit_{service}"] = (
        f"Число заданий {name}", f"Введи число от 1 до {SPONSOR_LIMITS[service][1]}.",
    )
for key, (label, _, _, _) in BUTTONS.items():
    FIELDS[f"label_{key}"] = (f"Текст «{label}»", "Введи до 48 символов. «-» вернёт исходный текст.")
    FIELDS[f"color_{key}"] = (f"Цвет «{label}»", "default — стандартный, primary — синий, success — зелёный, danger — красный.")
    FIELDS[f"emoji_{key}"] = (f"Эмодзи «{label}»", "Пришли премиум-эмодзи, его числовой ID или «-» для обычного эмодзи.")
    DEFAULTS.update({f"photo_{key}": "", f"text_{key}": ""})
    FIELDS[f"text_{key}"] = (f"Текст экрана «{label}»", "Введи свой текст или «-», чтобы убрать.")
    FIELDS[f"photo_{key}"] = (f"Фото экрана «{label}»", "Пришли фото или «-», чтобы убрать.")


def load_env(file):
    if file.exists():
        for line in file.read_text(encoding="utf-8-sig").splitlines():
            key, sep, value = line.strip().partition("=")
            if sep and re.fullmatch(r"[A-Z_]+", key):
                os.environ.setdefault(key, value.strip().strip('"').strip("'"))


def data_directory():
    return Path(os.getenv("DATA_DIR") or "/app/data").resolve()


def default_setting(key):
    if key.startswith("on_") and key[3:] in SERVICES:
        return bool(os.getenv(f"{key[3:].upper()}_KEY", "").strip())
    return DEFAULTS[key]


def valid_id(value):
    return bool(re.fullmatch(r"[0-9]{1,24}", value))


def parse_field(key, value):
    if key.startswith("key_") and value != "-" and (
        not value.isascii() or any(ord(char) < 33 or ord(char) >= 127 for char in value)
    ):
        raise ValueError("Введи API-ключ без пробелов и переносов строк.")
    if key.startswith(("cost_", "limit_", "min_")) or key == "daily_cap":
        if key.startswith("limit_"):
            maximum = SPONSOR_LIMITS[key[6:]][1]
        else:
            maximum = 30 if key.startswith("min_") else 1000000 if key == "daily_cap" else 100000
        minimum = 0 if key == "daily_cap" else 1
        if not value.isascii() or not value.isdecimal() or len(value) > 7 or not minimum <= int(value) <= maximum:
            raise ValueError(f"Нужно число от {minimum} до {maximum}.")
        return int(value)
    if key.startswith("color_"):
        if value not in COLORS:
            raise ValueError("Укажи default, primary, success или danger.")
        return value
    if key.startswith("emoji_") or key in {"bear_id", "ny_id"}:
        if key.startswith("emoji_"):
            supplied = re.search(r'emoji-id\s*=\s*\\?["\']([0-9]{1,24})', value)
            if supplied:
                value = supplied.group(1)
        if value != "-" and not valid_id(value):
            raise ValueError("Нужен числовой ID.")
        return "" if value == "-" else value
    if key == "enabled_prices":
        items = value.split() if value != "-" else []
        if any(item not in map(str, PRICES) for item in items):
            raise ValueError("Доступные цены: 15, 25, 50, 100.")
        return [price for price in PRICES if str(price) in items]
    if key == "excluded_gifts":
        items = value.split() if value != "-" else []
        if len(items) > 100 or not all(map(valid_id, items)):
            raise ValueError("Укажи до 100 числовых ID.")
        return list(dict.fromkeys(items))
    if key in {"admin_channel_id", "payments_channel_id"}:
        if value == "-":
            return None
        if re.fullmatch(r"-[1-9][0-9]{1,15}", value):
            return int(value)
        if not re.fullmatch(r"@[A-Za-z0-9_]{4,32}", value):
            raise ValueError("Введи отрицательный ID канала или @username.")
        return value
    if key == "payments_channel_link":
        if value == "-":
            return ""
        if not re.fullmatch(r"https://t\.me/(?:joinchat/)?[+A-Za-z0-9_-]{1,200}/?", value):
            raise ValueError("Введи ссылку на канал в формате https://t.me/…")
        return value
    maximum = 1024
    if key == "gift_note":
        maximum = 128
    elif key.startswith("label_"):
        maximum = 48
    if not 1 <= len(value) <= maximum:
        raise ValueError(f"Допустимо от 1 до {maximum} символов.")
    return DEFAULTS[key] if value == "-" else value
