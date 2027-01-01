import logging
import sqlite3

from api import ApiError
from settings import BUTTON_ICONS
from storage import Store

LOG = logging.getLogger("padarki.broadcast")
OPT_OUT = {"inline_keyboard": [[{"text": "Отключить рассылку", "callback_data": "mail:off", "style": "primary"}]]}
PREMIUM_OPT_OUT = {"inline_keyboard": [[{
    **OPT_OUT["inline_keyboard"][0][0], "icon_custom_emoji_id": BUTTON_ICONS["cancel"][0],
}]]}


def deliver_next(store, telegram):
    delivery = store.next_delivery()
    if not delivery:
        return False
    mailing, source, message, uid = delivery
    payload = {"chat_id": uid, "from_chat_id": source, "message_id": message}
    premium = store.setting("premium")
    try:
        try:
            telegram.call("copyMessage", **payload, reply_markup=PREMIUM_OPT_OUT if premium else OPT_OUT)
        except ApiError as error:
            if not premium or error.code != 400 or not any(
                part in error.description.lower() for part in ("emoji", "icon", "premium", "button_type_invalid")
            ):
                raise
            telegram.call("copyMessage", **payload, reply_markup=OPT_OUT)
    except ApiError as error:
        if error.code == 429:
            delay = error.retry_after if isinstance(error.retry_after, int) else 0
            store.finish_delivery(mailing, uid, "pending", retry_after=max(1, delay or 5))
        else:
            store.finish_delivery(mailing, uid, "uncertain" if error.uncertain else "failed")
    else:
        store.finish_delivery(mailing, uid, "sent")
    return True


def run_mailings(file, telegram, stop):
    store = Store(file, initialize=False)
    try:
        needs_recovery = True
        while not stop.is_set():
            try:
                if needs_recovery:
                    store.recover_mailings()
                    needs_recovery = False
                sent = deliver_next(store, telegram)
            except sqlite3.Error:
                LOG.exception("Ошибка очереди рассылки")
                needs_recovery = True
                sent = False
            stop.wait(0.12 if sent else 1.0)
    finally:
        store.db.close()
