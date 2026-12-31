import os
import re
from concurrent.futures import ThreadPoolExecutor

from api import ApiError, inspect_sponsors
from settings import BUTTONS, BUTTON_ICONS, FIELDS, HIDDEN_BUTTONS, SERVICES, parse_field, valid_id
from rewards import SPECIAL, gift_setting, target_for, terms


def button(text, data, style=None, *, icon="", fallback=""):
    result = {"text": text, "callback_data": data}
    if not icon and data.startswith("a:"):
        section = data.split(":", 2)[1]
        name = "mail" if section.startswith("mail") else "orders" if section in {"order", "orders"} else "admin"
        icon, fallback = BUTTON_ICONS[name]
    if icon:
        result.update(icon_custom_emoji_id=icon, _fallback=fallback)
    if style:
        result["style"] = style
    return result


def pairs(buttons):
    return [buttons[i:i + 2] for i in range(0, len(buttons), 2)]


GIFT_FIELDS = {
    "label": ("Название кнопки", "Введи до 48 символов или «-», чтобы взять исходное название."),
    "emoji": ("Премиум-эмодзи", "Пришли эмодзи, его ID или «-», чтобы вернуть исходный."),
    "text": ("Текст карточки", "Введи свой текст или «-», чтобы убрать."),
    "photo": ("Фото карточки", "Пришли фото или «-», чтобы убрать."),
    "cost": ("Число приглашений", "Введи число от 1 до 100000 или «-», чтобы взять порог цены."),
    "minimum": ("Подписок от каждого", "Введи число от 1 до 30 или «-», чтобы взять минимум цены."),
}
STATUS = {
    "sent": "Отправлен", "review": "Требует сверки", "sending": "Отправляется",
    "failed": "Отклонён", "released": "Заявка закрыта", "manual": "Ждёт выдачи",
}
MAIL_STATUS = {"running": "Идёт отправка", "done": "Завершена", "stopped": "Остановлена"}
MAIL_CONTENT = {"text", "photo", "video", "document", "audio", "animation", "voice", "sticker", "video_note"}


class Admin:
    def __init__(self, bot):
        self.bot = bot
        self.store = bot.store

    @staticmethod
    def back():
        return [button("‹ Админка", "a:home")]

    def key(self, uid, field):
        name, prompt = FIELDS[field]
        value = self.bot.cfg[field]
        if field.startswith("key_"):
            value = "задан" if self.bot.service_key(field[4:]) else "отсутствует"
        elif field.startswith("photo_"):
            value = "загружено" if value else "пусто"
        elif field == "reserve_channels":
            value = ", ".join(entry["name"] for entry in value) or "пусто"
        elif isinstance(value, list):
            value = " ".join(map(str, value)) or "пусто"
        elif not value and value != 0:
            value = "пусто"
        self.store.set_state(uid, {"type": "admin", "field": field})
        self.bot.send(uid, f"{name}\n\nСейчас: {value}\n{prompt}", [self.back()])

    def home(self, uid):
        self.store.set_state(uid)
        colors = "включены" if self.bot.cfg["premium"] else "выключены"
        self.bot.send(uid, f"Админка\n\nВыдача вручную. Премиум-эмодзи {colors}.", [
            [button("Мишки и подарки", "a:gifts", "primary"), button("Приглашения", "a:costs")],
            [button("Обязательная подписка", "a:sponsors"), button("Кнопки и тексты", "a:visual")],
            [button("Заявки на выдачу", "a:orders", "primary"), button("Статистика", "a:stats")],
            [button("Рассылка", "a:mail"), button("Каналы выдач", "a:channels")],
            [button("Главное меню", "menu")],
        ])

    def fields(self, *items):
        return [[button(FIELDS[key][0], f"a:set:{key}")] for key in items]

    def catalog(self, uid, slot, page):
        gifts = [gift for gift in self.bot.catalog(refresh=True).values() if self.bot.gift_icon(gift) != "🧸"]
        page = min(page, max(0, (len(gifts) - 1) // 12))
        block = gifts[page * 12:(page + 1) * 12]
        rows = pairs([self.bot.gift_button(
            gift, f"{self.bot.gift_name(gift)} · {gift['star_count']} зв.",
            f"a:gift_cfg:{gift['id']}" if slot == "edit" else f"a:pick:{slot}:{gift['id']}",
            "success" if slot in SPECIAL and self.bot.cfg[SPECIAL[slot][0]] == gift["id"] else "primary",
        ) for gift in block])
        nav = []
        if page:
            nav.append(button("‹", f"a:catalog:{slot}:{page - 1}"))
        if (page + 1) * 12 < len(gifts):
            nav.append(button("›", f"a:catalog:{slot}:{page + 1}"))
        if nav:
            rows.append(nav)
        rows.append([button("‹ К настройкам подарков", "a:gifts")])
        label = SPECIAL[slot][1] if slot in SPECIAL else "Карточки подарков"
        self.bot.send(uid, f"{label}\n\nВыбери подарок из каталога." if block
                      else "В каталоге Telegram сейчас нет доступных подарков.", rows)

    def gift_config(self, uid, gift_id):
        self.store.set_state(uid)
        cfg = self.bot.cfg
        gift = self.bot.catalog().get(gift_id)
        special = next((kind for kind, (field, _, _) in SPECIAL.items() if cfg[field] == gift_id), None)
        kind = special or (str(gift["star_count"]) if gift else None)
        cost, minimum = terms(cfg, target_for(kind, gift_id)) if kind else (0, 0)
        edit = [button(label, f"a:gift_set:{key}:{gift_id}") for key, (label, _) in GIFT_FIELDS.items()
                if not special or key not in {"cost", "minimum", "label"}]
        if special:
            edit.extend([button("Название кнопки", f"a:set:label_{SPECIAL[special][2]}"),
                         button("Число приглашений", f"a:set:cost_{special}"),
                         button("Подписок от каждого", f"a:set:min_{special}")])
        text = (f"{self.bot.gift_icon(gift)} {gift['star_count']} ⭐" if gift else "Подарок сейчас недоступен")
        text += f" · {gift_id}\n\nПриглашений: {cost}\nПодписок от каждого: {minimum}"
        description = gift_setting(cfg, gift_id, "text", "")
        self.bot.send(uid, f"{text}\n\n{description}" if description else text,
                      [*pairs(edit), [button("‹ К списку подарков", "a:catalog:edit:0")]],
                      photo=gift_setting(cfg, gift_id, "photo", ""))

    def gift_input(self, msg, state):
        gift_id, field = state["gift"], state["field"]
        uid = msg["from"]["id"]
        value = msg.get("text", "").strip()
        key = f"gift_{gift_id}_{field}"
        back = [[button("‹ К карточке", f"a:gift_cfg:{gift_id}")]]
        try:
            if field == "photo" and value != "-":
                value = self.photo(msg)
            elif value != "-":
                example = {"label": "label_ny", "text": "text_ny", "cost": "cost_ny",
                           "minimum": "min_ny", "emoji": "emoji_ny"}
                value = self.emoji_value(msg, value) if field == "emoji" else value
                value = parse_field(example[field], value)
        except ValueError as error:
            self.bot.send(uid, str(error), back)
            return
        if value == "-":
            self.store.reset_setting(key)
        else:
            self.store.configure(key, value)
        self.store.set_state(uid)
        self.bot.send(uid, "Сохранено.", back)

    @staticmethod
    def photo(msg):
        photos = msg.get("photo", [])
        if not photos:
            raise ValueError("Пришли изображение как фото или отправь «-», чтобы убрать его.")
        return photos[-1]["file_id"]

    @staticmethod
    def emoji_value(msg, text):
        return next((e["custom_emoji_id"] for e in msg.get("entities", []) if e["type"] == "custom_emoji"), text)

    def reserve_channels(self, text):
        if text == "-":
            return []
        handles = list(dict.fromkeys(part.casefold() for part in text.split()))
        if not 1 <= len(handles) <= 10 or any(not re.fullmatch(r"@[a-z0-9_]{4,32}", handle) for handle in handles):
            raise ValueError("Пришли от одного до десяти публичных @username или «-».")
        try:
            bot_id = self.bot.tg.call("getMe")["id"]
        except ApiError:
            raise ValueError("Telegram не ответил. Попробуй сохранить список позже.") from None

        def resolve(handle):
            try:
                chat = self.bot.tg.call("getChat", chat_id=handle)
                member = self.bot.tg.call("getChatMember", chat_id=chat["id"], user_id=bot_id)
            except ApiError:
                raise ValueError(f"Добавь бота в администраторы {handle} и проверь юзернейм.") from None
            if chat["id"] == self.bot.cfg["admin_channel_id"]:
                raise ValueError("Канал для админов нельзя показывать пользователям.")
            if (chat.get("type") not in {"channel", "supergroup"} or not chat.get("username")
                    or member.get("status") not in {"administrator", "creator"}):
                raise ValueError(f"{handle} должен быть публичным каналом или группой, где бот администратор.")
            return {"id": chat["id"], "name": f"@{chat['username']}", "url": f"https://t.me/{chat['username']}"}

        with ThreadPoolExecutor(max_workers=min(5, len(handles))) as pool:
            return list({entry["id"]: entry for entry in pool.map(resolve, handles)}.values())

    def receive(self, msg, state):
        field = state["field"]
        uid = msg["from"]["id"]
        text = msg.get("text", "").strip()
        if field.startswith("key_"):
            self.bot.quiet("deleteMessage", chat_id=uid, message_id=msg["message_id"])
        if field.startswith("emoji_"):
            text = self.emoji_value(msg, text)
        try:
            if field == "reserve_channels":
                value = self.reserve_channels(text)
            else:
                value = self.photo(msg) if field.startswith("photo_") and text != "-" else parse_field(field, text)
            if field in {names[0] for names in SPECIAL.values()} and value:
                if any(config_key != field and self.bot.cfg[config_key] == value for config_key, _, _ in SPECIAL.values()):
                    raise ValueError("Этот подарок уже назначен второй кнопке мишки.")
            if field in {"admin_channel_id", "payments_channel_id"} and value is not None:
                try:
                    chat = self.bot.tg.call("getChat", chat_id=value)
                    bot_id = self.bot.tg.call("getMe")["id"]
                    member = self.bot.tg.call("getChatMember", chat_id=chat["id"], user_id=bot_id)
                except ApiError:
                    raise ValueError("Telegram не дал доступ к каналу. Добавь бота в администраторы канала.") from None
                if chat.get("type") != "channel" or not (
                    member.get("status") == "creator"
                    or member.get("status") == "administrator" and member.get("can_post_messages")
                ):
                    raise ValueError("Нужен канал, в котором бот может публиковать сообщения.")
                value = chat["id"]
                other = "payments_channel_id" if field == "admin_channel_id" else "admin_channel_id"
                if self.bot.cfg[other] == value:
                    raise ValueError("Выбери отдельный канал для каждой роли.")
            if field.startswith("key_"):
                service = field[4:]
                effective = value or os.getenv(f"{service.upper()}_KEY", "")
                active = self.bot.cfg[f"on_{service}"] if service != "tgrass" else self.bot.tgrass_active()
                if active and effective != self.bot.service_key(service):
                    _, errors = inspect_sponsors(msg["from"], {service: (effective, self.bot.cfg[f"limit_{service}"])})
                    if errors:
                        raise ValueError("Сервис не принял новый ключ. Текущий ключ продолжает работать.")
        except ValueError as error:
            self.bot.send(uid, str(error), [self.back()])
            return
        self.store.configure(field, value)
        self.store.set_state(uid)
        prefix, _, design = field.partition("_")
        rows = [[button("‹ К оформлению кнопки", f"a:design:{design}")]] if (
            prefix in {"label", "text", "photo", "emoji", "color"} and design in BUTTONS) else [self.back()]
        if field in {"admin_channel_id", "payments_channel_id", "payments_channel_link"}:
            rows = [[button("‹ К каналам", "a:channels")]]
        elif field == "reserve_channels":
            rows = [[button("‹ К спонсорам", "a:sponsors")]]
        self.bot.send(uid, "Сохранено.", rows)

    def mailing_input(self, msg):
        uid = msg["from"]["id"]
        if msg.get("media_group_id") or not MAIL_CONTENT.intersection(msg):
            self.bot.send(uid, "Пришли одно сообщение с текстом или одним вложением.",
                          [[button("‹ К рассылкам", "a:mail")]])
            return
        try:
            preview = self.bot.tg.call("copyMessage", chat_id=uid, from_chat_id=uid, message_id=msg["message_id"])
        except ApiError:
            self.bot.send(uid, "Telegram не смог скопировать это сообщение. Попробуй другое.",
                          [[button("‹ К рассылкам", "a:mail")]])
            return
        mailing = self.store.mailing_draft(uid, preview["message_id"])
        self.store.set_state(uid)
        audience = self.store.mail_audience()
        self.bot.send(uid, f"Выше предпросмотр. Получателей сейчас: {audience}.", [
            [button("Разослать", f"a:mail_send:{mailing}", "danger")],
            [button("Отменить", f"a:mail_discard:{mailing}")],
        ])

    def mailing_screen(self, uid):
        self.store.set_state(uid)
        rows = [[button("Создать рассылку", "a:mail_new", "primary")]]
        for mailing in self.store.recent_mailings():
            label = f"{MAIL_STATUS[mailing['status']]} · {mailing['id'][:6]}"
            rows.append([button(label, f"a:mail_show:{mailing['id']}")])
        self.bot.send(uid, f"Рассылки\nПолучателей сейчас: {self.store.mail_audience()}.",
                      [*rows, self.back()])

    def mailing_details(self, uid, mailing):
        row = self.store.mailing(mailing)
        if not row or row["status"] not in MAIL_STATUS:
            return
        counts = self.store.mailing_counts(mailing)
        rows = [[button("Обновить", f"a:mail_show:{mailing}")]]
        if row["status"] == "running":
            rows.append([button("Остановить рассылку", f"a:mail_stop:{mailing}", "danger")])
        rows.append([button("‹ К рассылкам", "a:mail")])
        self.bot.send(uid, f"{MAIL_STATUS[row['status']]}\n"
                      f"Отправлено: {counts.get('sent', 0)} из {sum(counts.values())}\n"
                      f"В очереди: {counts.get('pending', 0) + counts.get('sending', 0)}\n"
                      f"Ошибок: {counts.get('failed', 0)}\n"
                      f"Без подтверждения Telegram: {counts.get('uncertain', 0)}\n"
                      f"Пропущено: {counts.get('skipped', 0)}", rows)

    def order_details(self, uid, order_id):
        row = self.store.order(order_id)
        if not row or row["status"] not in STATUS:
            return
        manual = self.store.manual_order(order_id)
        rows = []
        if manual and row["status"] == "manual":
            if manual["assignee"] is None:
                rows.append([button("Взять в работу", f"a:take_order:{order_id}", "primary")])
            elif manual["assignee"] == uid:
                rows.extend([
                    [button("Отметить выданным", f"a:manual_review:sent:{order_id}", "success"),
                     button("Отклонить", f"a:manual_review:released:{order_id}", "danger")],
                    [button("Вернуть в очередь", f"a:unassign_order:{order_id}")],
                ])
        if row["status"] == "review":
            rows += [
                [button("Подтвердить по истории списаний", f"a:review:sent:{order_id}", "success")],
                [button("Вернуть приглашения", f"a:review:released:{order_id}", "danger")],
            ]
        gift = manual["gift_label"] if manual else f"{row['gift']} · {row['stars']} ⭐"
        text = (f"{STATUS[row['status']]}\n\nПодарок: {gift}\n"
                f"Получатель: {row['recipient_label']}\nTelegram ID: {row['recipient']}\n"
                f"Заказал: {manual['owner_label'] if manual else row['owner']}\n"
                f"Приглашения: {row['cost']} · подписок от каждого: {row['min_sponsors']}")
        if manual and manual["assignee"]:
            text += f"\nВыдаёт: {self.store.user_label(manual['assignee'])}"
        self.bot.send(uid, text, [*rows, [button("‹ К заявкам", "a:orders")]])

    def callback(self, user, data):
        uid = user["id"]
        command, _, arg = data.partition(":")
        cfg = self.bot.cfg
        if command == "home":
            self.home(uid)
        elif command == "channels":
            self.bot.send(uid, "Каналы выдач\n\nВ канале админов появляются заявки. "
                          "Пользовательский канал показывает их статус, ник и Telegram ID получателя.", [
                              *self.fields("admin_channel_id", "payments_channel_id", "payments_channel_link"),
                              self.back(),
                          ])
        elif command == "mail":
            self.mailing_screen(uid)
        elif command == "mail_new":
            self.store.set_state(uid, {"type": "admin_mailing"})
            self.bot.send(uid, "Пришли сообщение для рассылки. Можно добавить одно фото, видео или файл. "
                          "Бот покажет предпросмотр перед отправкой.", [[button("‹ К рассылкам", "a:mail")]])
        elif command == "mail_send":
            result = self.store.start_mailing(uid, arg)
            if isinstance(result, int):
                self.bot.send(uid, f"Рассылка началась. Получателей: {result}.",
                              [[button("Статус рассылки", f"a:mail_show:{arg}")]])
            else:
                messages = {"busy": "Предыдущая рассылка ещё выполняется.",
                            "empty": "Пока нет получателей рассылки.",
                            "expired": "Черновик уже использован или устарел."}
                self.bot.send(uid, messages[result], [[button("‹ К рассылкам", "a:mail")]])
        elif command == "mail_discard":
            self.store.discard_mailing(uid, arg)
            self.mailing_screen(uid)
        elif command == "mail_show":
            self.mailing_details(uid, arg)
        elif command == "mail_stop":
            self.store.stop_mailing(arg)
            self.mailing_details(uid, arg)
        elif command == "set" and arg in FIELDS:
            self.key(uid, arg)
        elif command == "gifts":
            self.bot.send(uid, "Каталог подарков\n\nНовогодний мишка доступен для ручной выдачи.", [
                [button("Настроить новогоднего мишку", "a:holiday", "danger",
                        icon=BUTTONS["ny"][2], fallback="🧸")],
                [button("Карточки подарков", "a:catalog:edit:0", "primary")],
                [button("Условия подарков", "a:costs")],
                *self.fields("enabled_prices", "excluded_gifts"), self.back(),
            ])
        elif command == "holiday":
            self.bot.send(uid, "Новогодний мишка\n\nДля ручной заявки достаточно названия подарка.", [
                *self.fields("cost_ny", "min_ny"),
                [button("Текст, фото и эмодзи", "a:design:ny")],
                [button("‹ К подаркам", "a:gifts")],
            ])
        elif command == "costs":
            labels = {"ny": "Новогодний мишка",
                      **{str(price): f"{price} ⭐" for price in (15, 25, 50, 100)}}
            rows = [
                [button(f"{label} · {cfg[f'cost_{kind}']} чел.", f"a:set:cost_{kind}"),
                 button(f"{cfg[f'min_{kind}']} подписок / чел.", f"a:set:min_{kind}")]
                for kind, label in labels.items()
            ]
            rows.extend(self.fields("min_general"))
            rows.append([button("Условия конкретного подарка", "a:catalog:edit:0")])
            self.bot.send(uid, "Условия подарков\n\nСлева — сколько нужно приглашённых. Справа — минимум "
                          "подтверждённых подписок от каждого. У конкретного подарка могут быть свои условия.",
                          [*rows, self.back()])
        elif command == "catalog":
            slot, _, page = arg.partition(":")
            if not page:
                slot, page = "edit", slot
            if slot in {"ny", "edit"} and page.isdecimal() and len(page) <= 3:
                self.catalog(uid, slot, int(page))
        elif command == "pick":
            slot, _, gift_id = arg.partition(":")
            if not gift_id:
                slot, gift_id = "b", slot
            if slot != "ny" or not valid_id(gift_id):
                return
            gift = self.bot.catalog(refresh=True).get(gift_id)
            if gift:
                self.bot.preview_gift(uid, gift)
                self.bot.send(uid, f"{self.bot.gift_icon(gift)} {gift['star_count']} ⭐ · {gift_id}", [
                    [button(f"Назначить: {SPECIAL[slot][1]}", f"a:bear_yes:{slot}:{gift_id}", "success")],
                    [button("‹ К каталогу", f"a:catalog:{slot}:0")],
                ])
            else:
                self.bot.send(uid, "Этот подарок исчез из каталога.", [self.back()])
        elif command == "bear_yes":
            slot, _, gift_id = arg.partition(":")
            if not gift_id:
                slot, gift_id = "b", slot
            if slot != "ny" or not valid_id(gift_id):
                return
            gift = self.bot.catalog(refresh=True).get(gift_id)
            field, label, _ = SPECIAL[slot]
            if gift:
                if any(other != slot and cfg[values[0]] == gift_id for other, values in SPECIAL.items()):
                    self.bot.send(uid, "Этот подарок уже назначен второй кнопке мишки.",
                                  [[button("‹ К каталогу", f"a:catalog:{slot}:0")]])
                    return
                self.store.configure(field, gift_id)
                self.bot.send(uid, f"{self.bot.gift_icon(gift)} Подарок {gift_id} выбран для кнопки «{label}».",
                              [[button("Оформить карточку", f"a:gift_cfg:{gift_id}")], self.back()])
            else:
                self.bot.send(uid, "Этот подарок исчез из каталога.", [self.back()])
        elif command == "gift_cfg" and valid_id(arg):
            self.gift_config(uid, arg)
        elif command == "gift_set":
            field, _, gift_id = arg.partition(":")
            if field in GIFT_FIELDS and valid_id(gift_id):
                name, prompt = GIFT_FIELDS[field]
                self.store.set_state(uid, {"type": "gift_admin", "gift": gift_id, "field": field})
                self.bot.send(uid, f"{name}\n\n{prompt}", [[button("‹ К карточке", f"a:gift_cfg:{gift_id}")]])
        elif command == "sponsors":
            rows = [[button(f"{name} · {'вкл' if cfg['on_' + service] else 'выкл'}", f"a:svc:{service}")]
                    for service, name in SERVICES.items()]
            reserve = "вкл" if cfg["reserve_payments"] else "выкл"
            rows.extend(self.fields("reserve_channels"))
            rows.append([button(f"Канал выдач как резерв · {reserve}", "a:reserve_payments")])
            self.bot.send(uid, "Спонсоры\n\nРезервные каналы помогают, когда сервисы выдали мало заданий.", [
                *rows, self.back(),
            ])
        elif command == "reserve_payments":
            self.store.configure("reserve_payments", not cfg["reserve_payments"])
            self.bot.cfg = self.store.settings()
            self.callback(user, "sponsors")
        elif command == "svc" and arg in SERVICES:
            enabled = cfg[f"on_{arg}"]
            description = SERVICES[arg]
            toggle = "Выключить" if enabled else "Включить"
            if arg == "tgrass":
                if enabled:
                    status = "Подключён" if self.bot.tgrass_active() else "Ожидает доступа. Повторная проверка автоматическая."
                    description += f"\n\n{status}"
                toggle = "Выключить автоподключение" if enabled else "Включить автоподключение"
            self.bot.send(uid, description, [
                [button(toggle, f"a:toggle:{arg}", "primary")],
                *self.fields(f"key_{arg}", f"limit_{arg}"),
                [button("Проверить ответ сервиса", f"a:probe:{arg}")], self.back(),
            ])
        elif command == "toggle" and arg in SERVICES:
            if not cfg[f"on_{arg}"] and not self.bot.service_key(arg):
                self.bot.send(uid, "Сначала добавь API-ключ.", self.fields(f"key_{arg}") + [self.back()])
            else:
                if not cfg[f"on_{arg}"] and arg != "tgrass":
                    _, errors = self.bot.sponsors(user, [arg])
                    if errors:
                        self.bot.send(uid, "Сервис не удалось включить.\n" + "\n".join(errors),
                                      [[button("К настройкам сервиса", f"a:svc:{arg}")], self.back()])
                        return
                self.store.configure(f"on_{arg}", not cfg[f"on_{arg}"])
                message = "Сохранено."
                if arg == "tgrass" and not cfg[f"on_{arg}"]:
                    message = "Автоподключение включено. Бот проверяет доступ к Tgrass каждые 5 минут."
                self.bot.send(uid, message, [[button("К сервису", f"a:svc:{arg}")], self.back()])
        elif command == "probe" and arg in SERVICES:
            links, errors = self.bot.sponsors(user, [arg])
            if errors:
                message = "Сервис не дал результата.\n" + "\n".join(errors)
            elif links:
                message = f"Сервис ответил. Доступных заданий для твоего аккаунта: {len(links)}."
            else:
                message = "Сервис ответил. Для твоего аккаунта сейчас нет доступных заданий."
            self.bot.send(uid, message, [[button("К сервису", f"a:svc:{arg}")], self.back()])
        elif command == "visual":
            self.bot.send(uid, "Кнопки и тексты", [
                *self.fields("welcome", "photo_menu", "sponsor_text"),
                [button("Переключить премиум-эмодзи", "a:premium")],
                [button("Карточки подарков", "a:catalog:edit:0", "primary")],
                *pairs([button(cfg[f"label_{key}"], f"a:design:{key}", icon=cfg[f"emoji_{key}"],
                               fallback=BUTTONS[key][3]) for key in BUTTONS if key not in HIDDEN_BUTTONS]),
                self.back(),
            ])
        elif command == "design" and arg in BUTTONS:
            text = f"Кнопка «{cfg[f'label_{arg}']}»"
            if cfg[f"text_{arg}"]:
                text += f"\n\n{cfg[f'text_{arg}']}"
            self.bot.send(uid, text, [
                [button("Название", f"a:set:label_{arg}"), button("Текст экрана", f"a:set:text_{arg}")],
                [button("Фото экрана", f"a:set:photo_{arg}"), button("Цвет", f"a:set:color_{arg}")],
                [button("Премиум-эмодзи", f"a:set:emoji_{arg}")],
                [button("‹ К кнопкам", "a:visual")],
            ], photo=cfg[f"photo_{arg}"])
        elif command == "premium":
            self.store.configure("premium", not cfg["premium"])
            self.bot.send(uid, "Сохранено.", [self.back()])
        elif command in {"balance", "live", "live_yes"}:
            self.bot.send(uid, "Выдача вручную. Открой заявки, чтобы выбрать подарок для выдачи.",
                          [[button("К заявкам", "a:orders")], self.back()])
        elif command == "stats":
            users, active, refs, sent, _, review = self.store.stats()
            self.bot.send(uid, f"Пользователей: {users}\nПрошли вход: {active}\n"
                          f"Подтверждённых приглашений: {refs}\nОтмечено выданных подарков: {sent}\n"
                          f"На сверке: {review}", [self.back()])
        elif command == "orders":
            rows = [[button(f"{STATUS[row['status']]} · {row['gift_label'] or (str(row['stars']) + ' зв.')} · {row['id'][:6]}",
                            f"a:order:{row['id']}")] for row in self.store.recent()]
            self.bot.send(uid, "Заявки на выдачу" if rows else "Заявок пока нет.", [*rows, self.back()])
        elif command == "order":
            self.order_details(uid, arg)
        elif command == "take_order":
            self.store.take_manual_order(arg, uid)
            self.order_details(uid, arg)
        elif command == "unassign_order":
            self.store.unassign_manual_order(arg, uid)
            self.order_details(uid, arg)
        elif command == "manual_review":
            status, _, order = arg.partition(":")
            manual = self.store.manual_order(order)
            row = self.store.order(order)
            if status in {"sent", "released"} and manual and row["status"] == "manual" and manual["assignee"] == uid:
                label = "Я выдал подарок" if status == "sent" else "Отклонить и вернуть приглашения"
                self.bot.send(uid, f"{manual['gift_label']}\nПолучатель: {row['recipient_label']}", [
                    [button(label, f"a:manual_done:{status}:{order}", "success" if status == "sent" else "danger")],
                    [button("‹ К заявке", f"a:order:{order}")],
                ])
        elif command == "manual_done":
            status, _, order = arg.partition(":")
            self.store.close_manual_order(order, uid, status)
            self.order_details(uid, order)
        elif command == "review":
            status, _, order = arg.partition(":")
            row = self.store.order(order)
            if status in {"sent", "released"} and row and row["status"] == "review":
                label = "Отметить подарок отправленным" if status == "sent" else "Вернуть приглашения"
                self.bot.send(uid, f"{label} по заявке {order}? Сверь её с историей звёзд перед подтверждением.", [
                    [button(label, f"a:resolve:{status}:{order}", "danger")],
                    [button("‹ К заявке", f"a:order:{order}")],
                ])
        elif command == "resolve":
            status, _, order = arg.partition(":")
            row = self.store.order(order)
            if status in {"sent", "released"} and row and row["status"] == "review":
                self.store.finish(order, status, "resolved by admin")
                message = ("Отправка подарка подтверждена администратором." if status == "sent"
                           else "Приглашения по заявке возвращены. Подарок можно выбрать заново.")
                try:
                    self.bot.send(row["owner"], message, [[self.bot.nav("back", "menu")]])
                except ApiError:
                    pass
                self.bot.send(uid, "Заявка закрыта.", [[button("‹ К выдачам", "a:orders")]])
