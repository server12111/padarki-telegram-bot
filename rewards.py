from settings import PRICES

SPECIAL = {
    "b": ("bear_id", "Новый мишка", "bear"),
    "ny": ("ny_id", "Новогодний мишка", "ny"),
}
TIERS = frozenset(map(str, PRICES))
MANUAL_HOLIDAY = "manual-ny"


def target_for(kind, gift_id=""):
    return f"{kind}_{gift_id}" if kind in TIERS and gift_id else kind


def target_parts(target):
    kind, _, gift_id = target.partition("_")
    return kind, gift_id


def gift_setting(config, gift_id, field, default=None):
    return config.get(f"gift_{gift_id}_{field}", default)


def terms(config, target):
    kind, gift_id = target_parts(target)
    if kind not in SPECIAL and kind not in TIERS:
        return 0, max(1, config["min_general"])
    cost = config[f"cost_{kind}"]
    minimum = config[f"min_{kind}"]
    if gift_id:
        cost = gift_setting(config, gift_id, "cost", cost)
        minimum = gift_setting(config, gift_id, "minimum", minimum)
    return cost, max(1, minimum)


def title(config, target):
    kind, gift_id = target_parts(target)
    if kind in SPECIAL:
        return SPECIAL[kind][1]
    if kind in TIERS:
        return gift_setting(config, gift_id, "label") or f"Подарок за {kind} ⭐"
    return "Общая ссылка"
