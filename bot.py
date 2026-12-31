import logging
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from getpass import getpass
from secrets import randbelow
from threading import Event, Thread
from urllib.parse import urlencode

from admin import Admin, STATUS, button
from api import (
    ApiError, Telegram, confirm_telegram_memberships, distinct_sponsor_count, inspect_sponsors, offer,
    sponsor_alias, sponsor_report, tgrass_accessible,
)
from broadcast import run_mailings
from settings import BUTTONS, BUTTON_ICONS, GIFT_EMOJIS, LOCAL_SPONSORS, ROOT, SERVICES, data_directory, load_env, valid_id
from rewards import MANUAL_HOLIDAY, SPECIAL, TIERS, gift_setting, target_for, target_parts, terms, title
from storage import Store

LOG = logging.getLogger("padarki")
USERNAME = re.compile(r"@?([a-zA-Z0-9_]{4,32})")
ORDER = re.compile(r"[0-9a-f]{20}")
REF_LINK = re.compile(r"r_([0-9]{1,16})(?:_(b|ny|(?:15|25|50|100)_[0-9]{1,24}))?")
PAGE_SIZE = 40
TGRASS_CHECK_INTERVAL = 300
GIFT_NAMES = {
    "💝": "Сердце", "🎁": "Подарок", "🌹": "Роза", "🎂": "Торт",
    "💐": "Букет", "🚀": "Ракета", "🏆": "Кубок", "💍": "Кольцо",
    "💎": "Алмаз", "🍾": "Шампанское", "🧸": "Мишка",
}


class GiftBot:
    def __init__(self, telegram, store, admins, username):
        self.tg = telegram
        self.store = store
        self.admins = admins
        self.username = username
        self.cfg = store.settings()
        self.admin = Admin(self)
        self.gifts = {}
        self.catalog_until = 0
        self.tgrass_key = ""
        self.tgrass_ready = None
        self.tgrass_probe_after = 0
        self.tgrass_probe = None

    def quiet(self, method, **data):
        try:
            return self.tg.call(method, **data)
        except ApiError:
            return None

    def nav(self, key, callback=None, **action):
        fallback = BUTTONS[key][3]
        icon = self.cfg[f"emoji_{key}"]
        label = self.cfg[f"label_{key}"]
        data = {"text": f"{fallback} {label}" if fallback and not icon else label, **action}
        if callback:
            data["callback_data"] = callback
        if icon:
            data["icon_custom_emoji_id"] = icon
            data["_fallback"] = fallback
        style = self.cfg[f"color_{key}"]
        if style != "default":
            data["style"] = style
        return data

    @staticmethod
    def display_button(button, premium):
        clean = {k: v for k, v in button.items() if k != "_fallback"}
        if not premium and clean.pop("icon_custom_emoji_id", None) and button.get("_fallback"):
            clean["text"] = f"{button['_fallback']} {clean['text']}"
        return clean

    def send(self, uid, text, rows=None, *, users_keyboard=False, remove=False, photo="",
             edit_message_id=None, edit_caption=False):
        method = "sendMessage"
        payload = {"chat_id": uid, "text": text or "Меню", "link_preview_options": {"is_disabled": True}}
        if edit_message_id is not None and not photo and not users_keyboard:
            method = "editMessageCaption" if edit_caption else "editMessageText"
            payload["message_id"] = edit_message_id
            if edit_caption:
                payload["caption"] = payload.pop("text")
                payload.pop("link_preview_options")
        if photo and len(text.encode("utf-16-le")) <= 2048:
            method = "sendPhoto"
            payload = {"chat_id": uid, "photo": photo, "caption": text}
        elif photo:
            self.quiet("sendPhoto", chat_id=uid, photo=photo)
        if remove:
            payload["reply_markup"] = {"remove_keyboard": True}
        if rows is None:
            try:
                return self.tg.call(method, **payload)
            except ApiError as error:
                if method == "sendPhoto" and error.code == 400:
                    return self.send(uid, text, remove=remove)
                raise
        key = "keyboard" if users_keyboard else "inline_keyboard"
        markup = {key: [[self.display_button(b, self.cfg["premium"]) for b in row] for row in rows]}
        if users_keyboard:
            markup.update(resize_keyboard=True, one_time_keyboard=True)
        payload["reply_markup"] = markup
        uses_icons = any("icon_custom_emoji_id" in b for row in markup[key] for b in row)
        try:
            return self.tg.call(method, **payload)
        except ApiError as error:
            if edit_message_id is not None and error.code == 400:
                diagnostic = error.description.casefold()
                if "not modified" in diagnostic:
                    return True
                if "link_preview" in diagnostic and payload.pop("link_preview_options", None):
                    try:
                        return self.tg.call(method, **payload)
                    except ApiError as retry_error:
                        error = retry_error
                        if error.code == 400 and "not modified" in error.description.casefold():
                            return True
            diagnostic = error.description.lower()
            if not (uses_icons and error.code == 400 and any(
                part in diagnostic for part in ("emoji", "icon", "premium", "button_type_invalid")
            )):
                if method == "sendPhoto" and error.code == 400:
                    return self.send(uid, text, rows, users_keyboard=users_keyboard, remove=remove)
                raise error
        # Telegram restricts custom emoji in buttons based on the bot owner's account.
        markup[key] = [[self.display_button(b, False) for b in row] for row in rows]
        try:
            return self.tg.call(method, **payload)
        except ApiError as error:
            if edit_message_id is not None and error.code == 400 and "not modified" in error.description.casefold():
                return True
            if method == "sendPhoto" and error.code == 400:
                return self.send(uid, text, rows, users_keyboard=users_keyboard, remove=remove)
            raise

    def screen(self, uid, key, text, rows=None, *, gift_id="", **options):
        header = gift_setting(self.cfg, gift_id, "text", "") or self.cfg.get(f"text_{key}", "")
        photo = gift_setting(self.cfg, gift_id, "photo", "") or self.cfg.get(f"photo_{key}", "")
        if header:
            text = f"{header}\n\n{text}" if text else header
        return self.send(uid, text, rows, photo=photo, **options)

    def close_sponsor_screen(self, uid, legacy_message_id=None):
        current = self.store.sponsor_screen(uid)
        if current:
            self.store.clear_sponsor_screen(uid)
        message_id = current["message_id"] if current else legacy_message_id
        if message_id:
            self.quiet("editMessageReplyMarkup", chat_id=uid, message_id=message_id,
                       reply_markup={"inline_keyboard": []})

    def show_sponsor_screen(self, uid, text, rows, legacy_message_id=None, *, screen="check"):
        header, photo = self.cfg[f"text_{screen}"], self.cfg[f"photo_{screen}"]
        if header:
            text = f"{header}\n\n{text}"
        current = self.store.sponsor_screen(uid)
        caption = bool(current and current["has_caption"])
        if current and (current["photo"] != photo or caption and len(text.encode("utf-16-le")) > 2048):
            self.close_sponsor_screen(uid)
            message_id = None
            caption = False
        else:
            message_id = current["message_id"] if current else legacy_message_id if not photo else None
        if message_id is not None:
            try:
                result = self.send(uid, text, rows, edit_message_id=message_id, edit_caption=caption)
            except ApiError as error:
                if error.code != 400 or not any(fragment in error.description.casefold() for fragment in (
                    "not found", "can't be edited", "cannot be edited", "there is no text",
                )):
                    raise
                self.close_sponsor_screen(uid, message_id)
            else:
                if not current:
                    self.store.set_sponsor_screen(uid, message_id, photo, has_caption=caption)
                return result
        result = self.send(uid, text, rows, photo=photo)
        if isinstance(result, dict) and result.get("message_id"):
            self.store.set_sponsor_screen(uid, result["message_id"], photo, has_caption=bool(result.get("photo")))
        return result

    def custom_action(self, uid, key):
        if self.cfg.get(f"text_{key}") or self.cfg.get(f"photo_{key}"):
            self.screen(uid, key, "")

    def back(self, action="menu"):
        return [self.nav("back", f"back:{action}")]

    def menu(self, uid):
        self.close_sponsor_screen(uid)
        self.store.activate(uid)
        self.store.set_state(uid)
        self.store.cancel(uid)
        rows = [[self.nav("ny", "ny")],
                [self.nav("gifts", "gifts"), self.nav("refs", "refs")],
                [self.nav("sponsors", "sponsors")]]
        if uid in self.admins:
            rows[-1].append(button("Админка", "a:home"))
        self.screen(uid, "menu", self.cfg["welcome"], rows)

    def link(self, uid, target="general"):
        suffix = "" if target == "general" else f"_{target}"
        return f"https://t.me/{self.username}?start=r_{uid}{suffix}"

    def share(self, uid, target="general", direct=False):
        if not direct and (self.cfg["text_share"] or self.cfg["photo_share"]):
            return [self.nav("share", f"share:{target}")]
        query = urlencode({"url": self.link(uid, target), "text": "Открой бота по моей ссылке 🎁"})
        return [self.nav("share", url=f"https://t.me/share/url?{query}")]

    def refs(self, uid):
        total, available = self.store.balance(uid)
        rows = [self.share(uid)]
        if self.store.pending_referral(uid):
            rows.append([self.nav("check", "go:ref_entry")])
        self.screen(uid, "refs", f"Зачтено приглашений: {total}\nДоступно: {available}\n\n"
                  f"Общая ссылка\n{self.link(uid)}\n\n"
                  "У каждого подарка есть своя ссылка и условия. Проверь их в карточке подарка.",
                  [*rows, self.back()])

    def watch_rules(self, owner):
        return {target: terms(self.cfg, target) for target in self.store.watched(owner)}

    def service_key(self, service):
        return self.cfg[f"key_{service}"] or os.environ.get(f"{service.upper()}_KEY", "")

    def tgrass_active(self):
        return self.cfg["on_tgrass"] and self.tgrass_ready and self.tgrass_key == self.service_key("tgrass")

    def check_tgrass_access(self, worker):
        key = self.service_key("tgrass") if self.cfg["on_tgrass"] else ""
        if key != self.tgrass_key:
            self.tgrass_key = key
            self.tgrass_ready = None
            self.tgrass_probe_after = 0
        if self.tgrass_probe:
            checked_key, future = self.tgrass_probe
            if not future.done():
                return
            self.tgrass_probe = None
            if checked_key == key:
                ready = future.result()
                if ready is None and not self.tgrass_ready:
                    self.tgrass_probe_after = min(self.tgrass_probe_after, time.monotonic() + 30)
                elif ready is not None and ready != self.tgrass_ready:
                    LOG.info("Tgrass %s", "подключён" if ready else "временно недоступен")
                    self.tgrass_ready = ready
        now = time.monotonic()
        if key and self.admins and now >= self.tgrass_probe_after:
            self.tgrass_probe = (key, worker.submit(tgrass_accessible, min(self.admins), key))
            self.tgrass_probe_after = now + TGRASS_CHECK_INTERVAL

    def sponsors(self, user, services):
        return inspect_sponsors(user, {
            name: (self.service_key(name), self.cfg[f"limit_{name}"]) for name in services
        })

    def sponsor_services(self):
        return {name: (self.service_key(name), self.cfg[f"limit_{name}"])
                for name in SERVICES if self.cfg[f"on_{name}"]}

    def live_sponsor_report(self, user, enabled, tracked=()):
        setup = {name: config for name, config in enabled.items() if name != "tgrass" or self.tgrass_active()}
        report = sponsor_report(user, setup, tracked, optional={"tgrass"})
        if "tgrass" in report.unavailable and self.tgrass_ready:
            LOG.info("Tgrass временно недоступен")
            self.tgrass_ready = False
        return report

    def reserve_sponsor_offers(self):
        channels = {entry["id"]: (entry["url"], entry["name"]) for entry in self.cfg["reserve_channels"]}
        payments_id, payments_link = self.cfg["payments_channel_id"], self.cfg["payments_channel_link"]
        if self.cfg["reserve_payments"] and payments_id and sponsor_alias(payments_link).startswith("tg:"):
            channels.setdefault(payments_id, (payments_link, "Канал выдач"))
        return [offer(LOCAL_SPONSORS, url, key=str(chat_id), resource=chat_id, name=name, needs_action=True)
                for chat_id, (url, name) in channels.items() if chat_id != self.cfg["admin_channel_id"]]

    @staticmethod
    def sponsor_rows(offers):
        icon, fallback = BUTTON_ICONS["link"]
        buttons = [{"text": item.label, "url": item.url, "icon_custom_emoji_id": icon, "_fallback": fallback}
                   for item in offers]
        return [buttons[i:i + 2] for i in range(0, len(buttons), 2)]

    def show_sponsors(self, user, *, checked=False, edit_message_id=None):
        uid = user["id"]
        if self.store.pending_referral(uid):
            self.check_referral(user, checked=checked, edit_message_id=edit_message_id)
            return
        report = self.live_sponsor_report(user, self.sponsor_services())
        pending = report.pending_offers(additional=self.reserve_sponsor_offers())
        if pending:
            description = "Выбери канал для подписки или задание спонсора."
        elif report.errors:
            description = "Список спонсоров временно недоступен. Попробуй обновить его позже."
        else:
            description = "Для твоего аккаунта сейчас нет доступных спонсоров."
        rows = self.sponsor_rows(pending)
        refresh = self.nav("check", "go:sponsors")
        refresh["text"] = "Обновить задания"
        rows.extend([[refresh], self.back()])
        self.show_sponsor_screen(uid, f"Спонсоры\n\n{description}", rows, edit_message_id, screen="sponsors")

    @staticmethod
    def user_label(user):
        return f"@{user['username']}" if user.get("username") else user.get("first_name", "Пользователь")[:80]

    def check_referral(self, user, *, checked=False, edit_message_id=None):
        uid = user["id"]
        referral = self.store.pending_referral(uid)
        if not referral:
            self.close_sponsor_screen(uid, edit_message_id)
            self.menu(uid)
            return
        enabled = self.sponsor_services()
        reserve = self.reserve_sponsor_offers()
        reserve_keys = {item.key for item in reserve}
        tracked = [row for row in self.store.referral_offers(uid) if row["provider"] in enabled
                   or (row["provider"] == LOCAL_SPONSORS and row["offer"] in reserve_keys)]
        report = self.live_sponsor_report(user, enabled, tracked if checked else ())
        blocked = {name for name, label in SERVICES.items() if label in report.restricted}
        tracked = [row for row in tracked if row["provider"] not in blocked]
        tracked_keys = {(row["provider"], row["offer"]) for row in tracked}
        confirmed = tracked_keys.intersection(report.confirmed)
        if checked:
            missing = [row for row in tracked if (row["provider"], row["offer"]) not in confirmed]
            missing.sort(key=lambda row: row["provider"] != LOCAL_SPONSORS)
            confirmed.update(confirm_telegram_memberships(self.tg, uid, missing))
        verified = self.store.record_referral_offers(uid, (), confirmed, excluded_providers=blocked)
        verified_rows = [row for row in self.store.referral_offers(uid, confirmed=True) if row["provider"] not in blocked]
        pending = report.pending_offers(verified=verified_rows)
        errors = report.errors
        restricted = report.restricted
        deferred = bool(errors or restricted)
        target = referral["target"]
        cost, minimum = terms(self.cfg, target)
        name = self.user_label(user)
        if verified >= minimum and (checked or not pending and not deferred):
            self.store.credit_referral(uid, name, title(self.cfg, target), cost, minimum,
                                       self.watch_rules(referral["owner"]))
            self.close_sponsor_screen(uid, edit_message_id)
            if checked:
                self.custom_action(uid, "check")
            self.menu(uid)
            return
        additional = ()
        if verified + distinct_sponsor_count((item.resource, item.url) for item in pending) < minimum:
            additional = reserve
            pending = report.pending_offers(verified=verified_rows, additional=additional)
        progress = f"\n\nДля зачёта приглашения подтверждено подписок: {verified}/{minimum}."
        if minimum > verified and checked and not deferred:
            self.store.queue_ref_event(
                uid, f"short:{verified}:{minimum}", referral["owner"],
                f"Реферал {name} пока не засчитан. Подтверждено подписок: {verified}/{minimum}.", target,
            )
        if restricted and not pending and not errors:
            names = ", ".join(restricted)
            self.show_sponsor_screen(uid, f"{names} не выдал задания для этого аккаунта. "
                                     "Приглашение пока не засчитано." + progress,
                                     [self.back()], legacy_message_id=edit_message_id)
            return
        rows = self.sponsor_rows(pending)
        rows.append([self.nav("check", "go:ref_entry")])
        message = self.cfg["sponsor_text"] if pending else "Проверка подписки временно недоступна." if errors else (
            "Сейчас нет доступных спонсоров. Приглашение пока не засчитано. "
            "Нажми «Проверить подписку» позже.")
        if pending and deferred:
            message += "\n\nЧасть спонсоров сейчас недоступна."
        rows.append(self.back())
        shown = self.show_sponsor_screen(uid, message + progress, rows, legacy_message_id=edit_message_id)
        if shown:
            shown_links = {item.url for item in pending}
            offered = [(item.provider, item.key, item.resource, item.url) for item in (*report.offers, *additional)
                       if item.needs_action and item.url in shown_links and item.key and item.resource]
            if offered:
                self.store.record_referral_offers(uid, offered, (), excluded_providers=blocked)

    @staticmethod
    def gift_icon(gift):
        return (gift.get("sticker", {}).get("emoji") or "🎁").replace("\ufe0f", "")

    def gift_name(self, gift):
        return gift_setting(self.cfg, gift["id"], "label") or GIFT_NAMES.get(self.gift_icon(gift), "Подарок")

    def gift_button(self, gift, text, callback, style="primary"):
        fallback = self.gift_icon(gift)
        icon = gift_setting(self.cfg, gift["id"], "emoji") or GIFT_EMOJIS.get(fallback, GIFT_EMOJIS["🎁"])
        return button(text, callback, style, icon=icon, fallback=fallback)

    def preview_gift(self, uid, gift):
        file_id = gift.get("sticker", {}).get("file_id")
        if file_id:
            self.quiet("sendSticker", chat_id=uid, sticker=file_id)

    def catalog(self, refresh=False):
        if refresh or time.monotonic() >= self.catalog_until:
            gifts = self.tg.call("getAvailableGifts")["gifts"]
            self.gifts = {gift["id"]: gift for gift in gifts if
                          gift.get("remaining_count", 1) > 0 and gift.get("personal_remaining_count", 1) > 0}
            self.catalog_until = time.monotonic() + 45
        return self.gifts

    def allowed_gift(self, kind, gift_id, refresh=False):
        if kind == "b" or not gift_id:
            return None
        if kind == "ny":
            selected = self.cfg["ny_id"] or MANUAL_HOLIDAY
            if gift_id == selected:
                return {"id": selected, "star_count": 0, "sticker": {"emoji": "🧸"}}
            return None
        gift = self.catalog(refresh=refresh).get(gift_id)
        if not gift:
            return None
        if kind not in TIERS or int(kind) not in self.cfg["enabled_prices"]:
            return None
        if (gift_id in {self.cfg[key] for key, _, _ in SPECIAL.values()} or gift_id in self.cfg["excluded_gifts"]
                or gift["star_count"] != int(kind) or self.gift_icon(gift) == "🧸"):
            return None
        return gift

    def need_refs(self, uid, kind, gift=None):
        gift_id = gift["id"] if gift else ""
        target = target_for(kind, gift_id)
        cost, minimum = terms(self.cfg, target)
        total, available = self.store.balance(uid, minimum)
        if available >= cost:
            return False
        self.store.watch(uid, target)
        special = SPECIAL.get(kind)
        rows = [self.share(uid, target), self.back()] if special else [self.back("gifts")]
        heading = special[1] if special else f"{self.gift_icon(gift)} {title(self.cfg, target)}"
        self.screen(uid, special[2] if special else "gift",
                    f"{heading}\n\nПриглашения: {available}/{cost} · осталось {cost - available}\n"
                    f"Подписок от каждого друга: {minimum}\n\nСсылка для этого подарка\n{self.link(uid, target)}",
                    rows, gift_id=gift_id)
        return True

    def holiday(self, uid):
        gift_id = self.cfg["ny_id"] or MANUAL_HOLIDAY
        gift = self.allowed_gift("ny", gift_id)
        if self.need_refs(uid, "ny", gift):
            return
        cost, minimum = terms(self.cfg, "ny")
        self.screen(uid, "ny", f"Новогодний мишка доступен\n\nНужно приглашений: {cost}\n"
                    f"Подписок от каждого друга: {minimum}", [
                        self.saving_choices("ny"), self.back(),
                    ], gift_id=gift_id)

    def gift_list(self, uid, page=0):
        disabled = {*self.cfg["excluded_gifts"], *(self.cfg[key] for key, _, _ in SPECIAL.values())}
        prices = self.cfg["enabled_prices"]
        options = sorted(
            (gift for gift in self.catalog().values()
             if gift["star_count"] in prices and gift["id"] not in disabled and self.gift_icon(gift) != "🧸"),
            key=lambda gift: gift["star_count"],
        )
        page = min(page, max(0, (len(options) - 1) // PAGE_SIZE))
        block = options[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
        buttons = []
        for gift in block:
            stars = gift["star_count"]
            label = f"{self.gift_name(gift)} · {stars} зв."
            buttons.append(self.gift_button(gift, label, f"gift:{stars}:{gift['id']}"))
        rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
        pages = []
        if page:
            icon, fallback = BUTTON_ICONS["back"]
            pages.append(button("Назад", f"gifts:{page - 1}", icon=icon, fallback=fallback))
        if (page + 1) * PAGE_SIZE < len(options):
            icon, fallback = BUTTON_ICONS["next"]
            pages.append(button("Дальше", f"gifts:{page + 1}", icon=icon, fallback=fallback))
        if pages:
            rows.append(pages)
        self.screen(uid, "gifts", "Выбери подарок." if block else "Подарки пока недоступны.", [*rows, self.back()])

    def gift_choice(self, uid, kind, gift_id):
        gift = self.allowed_gift(kind, gift_id)
        if not gift:
            self.send(uid, "Этот подарок сейчас недоступен.", [self.back("gifts")])
            return
        if self.need_refs(uid, kind, gift):
            return
        if not gift_setting(self.cfg, gift_id, "photo"):
            self.preview_gift(uid, gift)
        target = target_for(kind, gift_id)
        cost, minimum = terms(self.cfg, target)
        self.screen(uid, "gift", f"{self.gift_icon(gift)} {title(self.cfg, target)} доступен\n\n"
                  f"Нужно приглашений: {cost} · подписок от каждого: {minimum}\n\n"
                  f"Ссылка для этого подарка\n{self.link(uid, target)}", [
            self.saving_choices(target),
            self.back("gifts"),
        ], gift_id=gift_id)

    def saving_choices(self, target):
        kind, gift_id = target_parts(target)
        action = "gifts"
        if kind == "ny" or kind in TIERS and valid_id(gift_id):
            action = f"withdraw:{target}"
        return [self.nav("keep_saving", f"keep:{target}"), self.nav("withdraw", action)]

    def keep_saving(self, uid, target):
        kind, gift_id = target_parts(target)
        if kind != "ny" and (kind not in TIERS or not valid_id(gift_id)):
            target = "general"
        _, minimum = terms(self.cfg, target)
        _, available = self.store.balance(uid, minimum)
        self.screen(uid, "keep_saving", f"Можешь продолжить копить. Доступно приглашений: {available}.\n\n"
                    f"Твоя ссылка\n{self.link(uid, target)}",
                    [self.share(uid, target), [self.nav("gifts", "gifts")], self.back()])

    def withdraw_gift(self, uid, target):
        kind, gift_id = target_parts(target)
        if kind == "ny":
            self.make_order(uid, uid, "Себе", "ny", self.cfg["ny_id"] or MANUAL_HOLIDAY)
            return
        if kind not in TIERS or not valid_id(gift_id):
            return
        gift = self.allowed_gift(kind, gift_id)
        if not gift:
            self.send(uid, "Этот подарок сейчас недоступен.", [self.back("gifts")])
            return
        if self.need_refs(uid, kind, gift):
            return
        self.screen(uid, "withdraw", f"{self.gift_name(gift)} · {gift['star_count']} зв.\n\nКому отправить подарок?", [
            [self.nav("self", f"self:{kind}:{gift_id}"), self.nav("friend", f"friend:{kind}:{gift_id}")],
            self.back(f"gift:{kind}:{gift_id}"),
        ])

    def pick_friend(self, uid, kind, gift_id):
        gift = self.allowed_gift(kind, gift_id)
        if not gift:
            self.send(uid, "Этот подарок сейчас недоступен.", [self.back("gifts")])
            return
        if self.need_refs(uid, kind, gift):
            return
        request_id = randbelow(2**31 - 1) + 1
        self.store.set_state(uid, {
            "type": "friend", "kind": kind, "gift": gift_id, "request_id": request_id,
        })
        self.screen(uid, "friend", "Введи @username друга, если он уже открывал бота, или выбери его через Telegram.\n"
                  "Чтобы выйти, отправь /cancel.", [[self.nav("friend", request_users={
                      "request_id": request_id, "user_is_bot": False, "max_quantity": 1,
                      "request_name": True, "request_username": True,
                  })]], users_keyboard=True)

    def friend_input(self, msg, state):
        uid = msg["from"]["id"]
        shared = msg.get("users_shared")
        if shared and shared["request_id"] == state["request_id"] and len(shared["users"]) == 1:
            user = shared["users"][0]
            recipient = user["user_id"]
            label = f"@{user['username']}" if user.get("username") else user.get("first_name") or str(recipient)
        else:
            match = USERNAME.fullmatch(msg.get("text", "").strip())
            user = self.store.person(match.group(1)) if match else None
            recipient = user["id"] if user else None
            chat = self.quiet("getChat", chat_id=recipient) if recipient else None
            if not chat or (chat.get("username") or "").casefold() != match.group(1).casefold():
                self.send(uid, "Юзернейм не удалось подтвердить. Выбери друга через кнопку под полем ввода "
                          "или попроси его открыть этого бота.")
                return
            label = f"@{chat['username']}"
        if recipient == uid:
            self.send(uid, "Ты выбрал себя. Выбери другого получателя или отправь /cancel.")
            return
        self.store.set_state(uid)
        self.send(uid, f"Получатель: {label[:80]}.", remove=True)
        self.make_order(uid, recipient, label, state["kind"], state["gift"])

    def make_order(self, uid, recipient, label, kind, gift_id):
        gift = self.allowed_gift(kind, gift_id)
        if not gift:
            self.send(uid, "Этот подарок сейчас недоступен.", [self.back()])
            return
        if self.need_refs(uid, kind, gift):
            return
        target = target_for(kind, gift_id)
        cost, minimum = terms(self.cfg, target)
        heading = "Новогодний мишка" if kind == "ny" else f"{self.gift_name(gift)} · {gift['star_count']} зв."
        recipient_name = self.store.user_label(uid) if recipient == uid else label[:80]
        order = self.store.draft(uid, recipient, recipient_name, kind, gift_id, gift["star_count"], cost, minimum, heading)
        screen = "claim_ny" if kind == "ny" else "self" if uid == recipient else "friend"
        public_note = ("\nВ канале выдач будут видны ник и Telegram ID получателя." if self.cfg["payments_channel_id"]
                       else "\nЕсли подключён канал выдач, там будут видны ник и Telegram ID получателя.")
        self.screen(uid, screen, f"{self.gift_icon(gift)} {heading}\nПолучатель: {label[:80]}\n"
                  f"Приглашений для заявки: {cost}.\n\nПодарок выдаст администратор вручную.{public_note}", [
                      [self.nav("confirm", f"send:{order}")],
                      [self.nav("cancel", f"cancel:{order}")],
                  ])

    def request_gift(self, uid, order_id):
        order = self.store.order(order_id, uid)
        if order and order["status"] in STATUS:
            self.send(uid, STATUS[order["status"]] + ".", [self.back()])
            return
        if not order or order["created"] < time.time() - 1200:
            self.send(uid, "Срок подтверждения истёк. Выбери подарок заново.", [self.back()])
            return
        kind, gift_id = order["kind"], order["gift"]
        target = target_for(kind, gift_id)
        if terms(self.cfg, target) != (order["cost"], order["min_sponsors"]) or not self.allowed_gift(
            kind, gift_id, refresh=True
        ):
            self.store.cancel(uid, order_id)
            self.send(uid, "Условия или наличие подарка изменились. Выбери подарок заново.", [self.back()])
            return
        label = order["gift_name"] or title(self.cfg, target)
        channels = (("admin", self.cfg["admin_channel_id"]), ("public", self.cfg["payments_channel_id"]))
        reserved = self.store.submit_manual(uid, order_id, label, self.admins, channels)
        if reserved != "manual":
            messages = {"balance": "Доступных приглашений стало меньше. Проверь баланс.",
                        "expired": "Заявка уже обработана или устарела.",
                        "duplicate": "Уже есть заявка на этот подарок для этого получателя."}
            self.send(uid, messages[reserved], [self.back()])
            return
        rows = []
        if self.cfg["payments_channel_id"] and self.cfg["payments_channel_link"]:
            icon, fallback = BUTTON_ICONS["link"]
            rows.append([{"text": "Канал выдач", "url": self.cfg["payments_channel_link"],
                          "icon_custom_emoji_id": icon, "_fallback": fallback}])
        self.screen(uid, "confirm", f"Заявка передана администраторам.\nПодарок: {label}\n"
                    f"Получатель: {order['recipient_label']}", [*rows, self.back()])

    def gift_action(self, target):
        kind, gift_id = target_parts(target)
        if kind in SPECIAL:
            return self.nav("ny", "ny")
        if kind in TIERS and gift_id:
            icon, fallback = BUTTON_ICONS["gift"]
            return button("Открыть подарок", f"gift:{kind}:{gift_id}", "primary", icon=icon, fallback=fallback)
        return self.nav("gifts", "gifts")

    def publish_order_channels(self):
        for post in self.store.channel_posts():
            oid, audience, chat_id = post["order_id"], post["audience"], post["chat_id"]
            if post["status"] == "manual":
                status = "В работе" if post["assignee"] else "На рассмотрении"
            else:
                status = "Выдан" if post["status"] == "sent" else "Заявка закрыта"
            text = (f"Заявка #{oid[:8]}\n\nПодарок: {post['gift_label']}\n"
                    f"Получатель: {post['recipient_label']}\nTelegram ID: {post['recipient']}\n"
                    f"Статус: {status}")
            rows = []
            if audience == "admin":
                text += (f"\nЗаказал: {post['owner_label']}\nПриглашения: {post['cost']}"
                         f" · подписок от каждого: {post['min_sponsors']}")
                if post["status"] == "manual":
                    rows = [[button("Открыть заявку", f"a:order:{oid}")]]
                    if post["assignee"] is None:
                        rows[0].insert(0, button("Взять в работу", f"a:take_order:{oid}", "primary"))
            try:
                sent = self.send(chat_id, text, rows, edit_message_id=post["message_id"])
            except ApiError as error:
                if post["message_id"] and error.code == 400 and "message to edit not found" in error.description.casefold():
                    self.store.forget_channel_message(oid, audience)
                    continue
                delay = 0
                if error.code == 429:
                    delay = error.retry_after or 30
                elif error.uncertain and post["message_id"]:
                    delay = 60
                LOG.warning("Канал заявки %s (%s): %s", oid[:8], audience, error)
                self.store.settle_channel_post(oid, audience, retry_after=delay)
            else:
                message_id = sent.get("message_id") if isinstance(sent, dict) else None
                self.store.settle_channel_post(oid, audience, message_id)

    def notices(self):
        for event in self.store.order_notices():
            order_id, chat_id, kind = event["order_id"], event["chat_id"], event["event"]
            rows = None
            if kind == "request":
                if event["status"] != "manual":
                    self.store.settle_order_notice(order_id, chat_id, kind)
                    continue
                text = (f"Заявка на подарок\n\nПодарок: {event['gift_label']}\n"
                        f"Получатель: {event['recipient_label']}\nTelegram ID: {event['recipient']}\n"
                        f"Заказал: {event['owner_label']}\nПриглашения: {event['cost']} · "
                        f"подписок от каждого: {event['min_sponsors']}")
                rows = [[button("Открыть заявку", f"a:order:{order_id}", "primary")]]
            elif kind == "sent":
                text = f"Администратор выдал подарок «{event['gift_label']}».\nПолучатель: {event['recipient_label']}"
            elif kind == "sponsor_hold":
                text = (f"Заявка на «{event['gift_label']}» приостановлена. "
                        "Приглашённые пока не подтвердили подписки. После подтверждения можно оформить заявку снова.")
            elif kind == "sponsor_hold_admin":
                text = (f"Заявка #{order_id[:8]} на «{event['gift_label']}» приостановлена. "
                        "Подписки приглашённых ещё не подтверждены.")
            else:
                text = f"Заявка на «{event['gift_label']}» закрыта. Приглашения вернулись на баланс."
            delay = 0
            try:
                self.send(chat_id, text, rows)
            except ApiError as error:
                if error.code == 429:
                    delay = error.retry_after if isinstance(error.retry_after, int) and error.retry_after > 0 else 30
                elif error.uncertain:
                    delay = 60
            self.store.settle_order_notice(order_id, chat_id, kind, retry_after=delay)
        for event in self.store.referral_events():
            rows = [[self.gift_action(event["target"])]] if event["event"] == "credited" else None
            try:
                self.send(event["owner"], event["text"], rows)
            except ApiError as error:
                self.store.settle_ref_event(event["guest"], event["event"],
                                            retry=error.uncertain or error.code == 429)
            else:
                self.store.settle_ref_event(event["guest"], event["event"])
        for row in self.store.notices():
            uid, target = row["owner"], row["kind"]
            if target == "b":
                self.store.settle_notice(uid, target)
                continue
            cost, minimum = terms(self.cfg, target)
            if not cost or self.store.balance(uid, minimum)[1] < cost:
                self.store.settle_notice(uid, target, reset=True)
                continue
            message = f"🎉 Приглашений достаточно для подарка «{title(self.cfg, target)}» · {cost}/{cost}."
            try:
                self.send(uid, message, [self.saving_choices(target)])
            except ApiError as error:
                self.store.settle_notice(uid, target, retry=error.uncertain or error.code == 429)
            else:
                self.store.settle_notice(uid, target)
        self.publish_order_channels()

    def dispatch(self, user, action):
        uid = user["id"]
        cmd, _, args = action.partition(":")
        if cmd == "menu":
            self.menu(uid)
        elif cmd == "refs":
            self.refs(uid)
        elif cmd in {"bear", "bearclaim", "ny"} or cmd == "claim" and args == "b":
            self.holiday(uid)
        elif cmd == "claim" and args == "ny":
            self.holiday(uid)
        elif cmd == "keep":
            self.keep_saving(uid, args)
        elif cmd == "withdraw":
            self.withdraw_gift(uid, args)
        elif cmd == "share":
            self.screen(uid, "share", self.link(uid, args or "general"), [
                self.share(uid, args or "general", direct=True), self.back(),
            ])
        elif cmd in {"tiers", "tier"}:
            self.gift_list(uid)
        elif cmd == "gifts":
            if not args or (args.isdecimal() and len(args) <= 3):
                self.gift_list(uid, int(args or 0))
        elif cmd in {"gift", "self", "friend"}:
            kind, _, gift_id = args.partition(":")
            if kind not in TIERS or not valid_id(gift_id):
                return
            if cmd == "gift":
                self.gift_choice(uid, kind, gift_id)
            elif cmd == "self":
                self.make_order(uid, uid, "Себе", kind, gift_id)
            else:
                self.pick_friend(uid, kind, gift_id)
        elif cmd == "send" and ORDER.fullmatch(args):
            self.request_gift(uid, args)
        elif cmd == "cancel" and ORDER.fullmatch(args):
            if self.store.cancel(uid, args):
                self.screen(uid, "cancel", "Заявка отменена.", [self.back()])
            else:
                order = self.store.order(args, uid)
                message = STATUS.get(order["status"], "Заявка уже закрыта") if order else "Черновик больше недоступен"
                self.send(uid, f"{message}.", [self.back()])

    def mailing_preference(self, uid, disabled):
        self.store.set_mail_opt_out(uid, disabled)
        message = ("Рассылка отключена. Включить снова можно командой /mailon." if disabled
                   else "Рассылка включена. Отключить её можно командой /mailoff.")
        self.send(uid, message)

    def update(self, update):
        self.cfg = self.store.settings()
        message = update.get("message")
        callback = update.get("callback_query")
        payload = message or callback
        if not payload:
            return
        user = payload.get("from", {})
        chat = (message or callback.get("message", {})).get("chat", {})
        if callback and chat.get("type") == "channel" and chat.get("id") == self.cfg["admin_channel_id"]:
            action = callback.get("data", "")
            uid = user.get("id")
            if uid in self.admins and re.fullmatch(r"a:(?:order|take_order):[0-9a-f]{20}", action):
                self.quiet("answerCallbackQuery", callback_query_id=callback["id"], text="Проверь личку с ботом.")
                self.store.register(user)
                self.admin.callback(user, action[2:])
            else:
                self.quiet("answerCallbackQuery", callback_query_id=callback["id"], text="Действие доступно админам.")
            return
        if chat.get("type") != "private" or not user or user.get("is_bot") or chat.get("id") != user["id"]:
            return
        uid = user["id"]
        if callback:
            self.quiet("answerCallbackQuery", callback_query_id=callback["id"])
            action = callback.get("data", "")
            self.store.register(user)
            if action in {"bear", "bearclaim", "claim:b"} and callback.get("message", {}).get("message_id"):
                self.quiet("editMessageReplyMarkup", chat_id=uid, message_id=callback["message"]["message_id"],
                           reply_markup={"inline_keyboard": []})
            if action == "mail:off":
                self.mailing_preference(uid, True)
                return
            if action.startswith("a:"):
                if uid in self.admins:
                    self.admin.callback(user, action[2:])
                return
            redo = action.startswith("go:")
            if redo:
                action = action[3:]
            back = action.startswith("back:")
            if back:
                action = action[5:]
            if action in {"bear", "bearclaim", "claim:b"}:
                action = "ny"
            message_id = (callback.get("message") or {}).get("message_id") if redo else None
            if action == "sponsors":
                self.show_sponsors(user, checked=redo, edit_message_id=message_id)
                return
            if action == "ref_entry" or (redo and self.store.pending_referral(uid)):
                self.check_referral(user, checked=True, edit_message_id=message_id)
                return
            if redo:
                self.close_sponsor_screen(uid, message_id)
            if back:
                self.custom_action(uid, "back")
            self.dispatch(user, action)
            return

        text = message.get("text", "").strip()
        command, _, arg = text.partition(" ")
        command = command.split("@", 1)[0]
        invited = REF_LINK.fullmatch(arg) if command == "/start" else None
        inviter = int(invited[1]) if invited else None
        target = (invited[2] or "general") if invited else "general"
        if target == "b":
            target = "ny"
        _, minimum = terms(self.cfg, target)
        arrival = (f"{self.user_label(user)} перешёл по ссылке. "
                   f"Ему нужно подписаться на спонсоров: {minimum}.\n{title(self.cfg, target)}") if invited else ""
        self.store.register(user, inviter, target, arrival)
        state = self.store.state(uid)
        if command in {"/mailoff", "/mailon"}:
            self.mailing_preference(uid, command == "/mailoff")
        elif command == "/admin" and uid in self.admins:
            if state.get("type") == "friend":
                self.send(uid, "Выбор получателя закрыт.", remove=True)
            self.admin.home(uid)
        elif command in {"/start", "/menu", "/cancel"}:
            self.store.set_state(uid)
            self.store.cancel(uid)
            if state.get("type") == "friend":
                self.send(uid, "Выбор получателя закрыт.", remove=True)
            referral = self.store.pending_referral(uid) if invited else None
            if referral and referral["owner"] == inviter:
                self.check_referral(user)
            else:
                self.menu(uid)
        elif state.get("type") == "admin" and uid in self.admins:
            self.admin.receive(message, state)
        elif state.get("type") == "admin_mailing" and uid in self.admins:
            self.admin.mailing_input(message)
        elif state.get("type") == "gift_admin" and uid in self.admins:
            self.admin.gift_input(message, state)
        elif state.get("type") == "friend":
            self.friend_input(message, state)
        else:
            self.menu(uid)


@contextmanager
def instance_lock(file):
    with file.open("a+b") as handle:
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise RuntimeError("Бот уже запущен из этой папки.") from None
        yield


def run(tg, store, admins, database):
    profile = tg.call("getMe")
    hook = tg.call("getWebhookInfo")
    if hook.get("url"):
        raise RuntimeError("У бота активен webhook. Для этого проекта нужен токен бота без активного webhook.")
    bot = GiftBot(tg, store, admins, profile["username"])
    store.recover()
    bot.quiet("setMyCommands", commands=[
        {"command": "start", "description": "Главное меню"},
        {"command": "menu", "description": "Открыть меню"},
        {"command": "cancel", "description": "Отменить выбор"},
    ])
    LOG.info("Бот @%s запущен", profile["username"])
    stop = Event()
    worker = Thread(target=run_mailings, args=(database, tg, stop), name="broadcast", daemon=True)
    worker.start()
    try:
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="tgrass") as sponsor_worker:
            poll_updates(bot, sponsor_worker)
    finally:
        stop.set()
        worker.join(timeout=15)


def poll_updates(bot, sponsor_worker):
    tg = bot.tg
    offset = None
    connected = False
    delay = 2
    while True:
        bot.cfg = bot.store.settings()
        bot.check_tgrass_access(sponsor_worker)
        try:
            updates = tg.call("getUpdates", offset=offset, timeout=15, limit=30,
                              allowed_updates=["message", "callback_query"])
            if not isinstance(updates, list):
                raise ApiError("getUpdates")
        except ApiError as error:
            if error.code in {401, 404, 409}:
                raise RuntimeError(f"Telegram вернул {error.code} при получении сообщений.") from None
            LOG.warning("%s", error)
            connected = False
            time.sleep(max(delay, error.retry_after))
            delay = min(15, delay * 2)
            continue
        if not connected:
            LOG.info("Получение обновлений Telegram работает")
            connected = True
        delay = 2
        for update in updates:
            try:
                bot.update(update)
            except ApiError as error:
                LOG.warning("Обновление %s: %s %s", update["update_id"], error,
                            error.description[:240])
                payload = update.get("message") or update.get("callback_query") or {}
                uid = payload.get("from", {}).get("id")
                callback = update.get("callback_query")
                if callback and error.code == 400:
                    bot.quiet("answerCallbackQuery", callback_query_id=callback["id"],
                              text="Проверка не обновилась. Нажми кнопку ещё раз.",
                              show_alert=True)
                if uid and (error.uncertain or error.code == 429):
                    try:
                        bot.send(uid, "Telegram временно не выполнил запрос. Попробуй снова через минуту.",
                                 [bot.back()])
                    except ApiError:
                        pass
            except Exception:
                LOG.exception("Ошибка обработки обновления %s", update["update_id"])
            offset = update["update_id"] + 1
        bot.cfg = bot.store.settings()
        bot.notices()


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    env = ROOT / ".env"
    if "--setup-if-needed" in sys.argv and not env.exists() and not os.getenv("BOT_TOKEN") and sys.stdin.isatty():
        print("Первый запуск. Токен вводится локально и скрыт на экране.")
        token = getpass("Токен от @BotFather: ").strip()
        admin_text = input("Числовой Telegram ID администратора: ").strip()
        if re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]{20,}", token) and admin_text.isascii() and admin_text.isdecimal():
            with env.open("x", encoding="utf-8") as file:
                file.write(f"BOT_TOKEN={token}\nADMIN_IDS={admin_text}\n")
        else:
            LOG.error("Токен или Telegram ID введён в неверном формате.")
            return 1
    load_env(env)
    token = os.getenv("BOT_TOKEN", "")
    admin_text = os.getenv("ADMIN_IDS", "")
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]{20,}", token):
        LOG.error("Укажи BOT_TOKEN в файле .env. Пример есть в .env.example.")
        return 1
    if not re.fullmatch(r"\s*[0-9]+(?:[\s,]+[0-9]+)*\s*", admin_text):
        LOG.error("Укажи числовой Telegram ID в ADMIN_IDS в файле .env.")
        return 1
    admins = {int(part) for part in re.findall(r"[0-9]+", admin_text)}
    directory = data_directory()
    database = directory / "bot.sqlite3"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        with instance_lock(directory / "bot.lock"):
            store = Store(database)
            with closing(store.db):
                run(Telegram(token), store, admins, database)
    except KeyboardInterrupt:
        LOG.info("Бот остановлен.")
    except (ApiError, RuntimeError, OSError) as error:
        LOG.error("%s", error)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
