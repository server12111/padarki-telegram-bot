import json
import sqlite3
import time
from contextlib import contextmanager
from uuid import uuid4

from api import distinct_sponsor_count
from rewards import target_for
from settings import DEFAULTS, SERVICES


class Store:
    def __init__(self, file, *, initialize=True):
        self.db = sqlite3.connect(file, isolation_level=None, timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        if not initialize:
            return
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY, value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY, username TEXT COLLATE NOCASE, first_name TEXT NOT NULL,
                inviter INTEGER REFERENCES users(id),
                active INTEGER NOT NULL DEFAULT 0, created INTEGER NOT NULL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS users_username ON users(username)
                WHERE username IS NOT NULL;
            CREATE INDEX IF NOT EXISTS users_inviter ON users(inviter, active);
            CREATE TABLE IF NOT EXISTS states (
                id INTEGER PRIMARY KEY, data TEXT NOT NULL, updated INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sponsor_screens (
                user_id INTEGER PRIMARY KEY REFERENCES users(id), message_id INTEGER NOT NULL,
                photo TEXT NOT NULL, has_caption INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS watches (
                owner INTEGER REFERENCES users(id), kind TEXT,
                status INTEGER NOT NULL DEFAULT 0, next_try INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (owner, kind)
            );
            CREATE INDEX IF NOT EXISTS watches_due ON watches(status, next_try);
            CREATE TABLE IF NOT EXISTS orders (
                id TEXT PRIMARY KEY, owner INTEGER NOT NULL REFERENCES users(id),
                recipient INTEGER NOT NULL, recipient_label TEXT NOT NULL,
                kind TEXT NOT NULL, gift TEXT NOT NULL, stars INTEGER NOT NULL, cost INTEGER NOT NULL,
                status TEXT NOT NULL, created INTEGER NOT NULL, started INTEGER, detail TEXT
            );
            CREATE INDEX IF NOT EXISTS orders_owner ON orders(owner, status);
            CREATE INDEX IF NOT EXISTS orders_started ON orders(started, status);
            CREATE TABLE IF NOT EXISTS mail_opt_out (
                user_id INTEGER PRIMARY KEY REFERENCES users(id)
            );
            CREATE TABLE IF NOT EXISTS mailings (
                id TEXT PRIMARY KEY, owner INTEGER NOT NULL REFERENCES users(id),
                message_id INTEGER NOT NULL, status TEXT NOT NULL, created INTEGER NOT NULL,
                retry_at INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS mail_deliveries (
                mailing TEXT NOT NULL REFERENCES mailings(id), user_id INTEGER NOT NULL REFERENCES users(id),
                status TEXT NOT NULL DEFAULT 'pending', PRIMARY KEY (mailing, user_id)
            );
            CREATE INDEX IF NOT EXISTS mail_deliveries_queue ON mail_deliveries(mailing, status, user_id);
            CREATE INDEX IF NOT EXISTS mail_pending_by_user ON mail_deliveries(user_id) WHERE status='pending';
            CREATE TABLE IF NOT EXISTS migrations (name TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS referrals (
                guest INTEGER PRIMARY KEY REFERENCES users(id), owner INTEGER NOT NULL REFERENCES users(id),
                target TEXT NOT NULL, credited INTEGER NOT NULL DEFAULT 0, verified INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS referral_owner ON referrals(owner, credited, verified);
            CREATE TABLE IF NOT EXISTS referral_offers (
                guest INTEGER NOT NULL REFERENCES referrals(guest), provider TEXT NOT NULL,
                offer TEXT NOT NULL, resource TEXT NOT NULL, url TEXT NOT NULL,
                confirmed INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (guest, provider, offer)
            );
            CREATE TABLE IF NOT EXISTS referral_tgrass_refresh (
                guest INTEGER PRIMARY KEY REFERENCES referrals(guest),
                next_try INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS referral_sponsor_queues (
                guest INTEGER PRIMARY KEY REFERENCES referrals(guest),
                offers TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS referral_spends (
                guest INTEGER PRIMARY KEY REFERENCES referrals(guest), order_id TEXT NOT NULL REFERENCES orders(id)
            );
            CREATE INDEX IF NOT EXISTS referral_spends_order ON referral_spends(order_id);
            CREATE TABLE IF NOT EXISTS referral_events (
                guest INTEGER NOT NULL REFERENCES referrals(guest), event TEXT NOT NULL,
                owner INTEGER NOT NULL REFERENCES users(id), text TEXT NOT NULL, target TEXT NOT NULL,
                sent INTEGER NOT NULL DEFAULT 0, next_try INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (guest, event)
            );
            CREATE INDEX IF NOT EXISTS referral_event_queue ON referral_events(sent, next_try);
            CREATE TABLE IF NOT EXISTS manual_orders (
                order_id TEXT PRIMARY KEY REFERENCES orders(id), gift_label TEXT NOT NULL,
                owner_label TEXT NOT NULL, assignee INTEGER REFERENCES users(id)
            );
            CREATE TABLE IF NOT EXISTS order_notices (
                order_id TEXT NOT NULL REFERENCES manual_orders(order_id), chat_id INTEGER NOT NULL,
                event TEXT NOT NULL, sent INTEGER NOT NULL DEFAULT 0, next_try INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (order_id, chat_id, event)
            );
            CREATE INDEX IF NOT EXISTS order_notice_queue ON order_notices(sent, next_try);
            CREATE TABLE IF NOT EXISTS order_channel_posts (
                order_id TEXT NOT NULL REFERENCES manual_orders(order_id),
                audience TEXT NOT NULL, chat_id INTEGER NOT NULL, message_id INTEGER,
                pending INTEGER NOT NULL DEFAULT 1, next_try INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (order_id, audience)
            );
            CREATE INDEX IF NOT EXISTS order_channel_queue ON order_channel_posts(pending, next_try);
        """)
        self.migrate_referrals()
        self.migrate_manual_orders()
        self.migrate_verified_referrals()
        self.migrate_menu_colors()

    def migrate_menu_colors(self):
        name = "menu_colors_v1"
        with self.transaction():
            if self.db.execute("INSERT OR IGNORE INTO migrations VALUES (?)", (name,)).rowcount:
                self.db.execute("DELETE FROM settings WHERE key IN ('color_ny', 'color_gifts', 'color_refs')")

    def migrate_verified_referrals(self):
        name = "verified_referrals_v1"
        if self.db.execute("SELECT 1 FROM migrations WHERE name=?", (name,)).fetchone():
            return
        with self.transaction():
            if self.db.execute("SELECT 1 FROM migrations WHERE name=?", (name,)).fetchone():
                return
            orders = self.db.execute("""
                SELECT o.id, o.owner FROM orders AS o JOIN manual_orders AS m ON m.order_id=o.id
                WHERE o.status='manual' AND m.assignee IS NULL
                AND EXISTS (
                    SELECT 1 FROM referral_spends AS s JOIN referrals AS r ON r.guest=s.guest
                    WHERE s.order_id=o.id AND r.verified=0
                )
            """).fetchall()
            for order in orders:
                oid = order["id"]
                self.db.execute("UPDATE orders SET status='released', detail='sponsors_missing' WHERE id=?", (oid,))
                self.db.execute("DELETE FROM referral_spends WHERE order_id=?", (oid,))
                self.db.execute("INSERT OR IGNORE INTO order_notices (order_id, chat_id, event) VALUES (?, ?, 'sponsor_hold')",
                                (oid, order["owner"]))
                self.db.execute("""
                    INSERT OR IGNORE INTO order_notices (order_id, chat_id, event)
                    SELECT order_id, chat_id, 'sponsor_hold_admin' FROM order_notices
                    WHERE order_id=? AND event='request' AND sent=1 AND chat_id<>?
                """, (oid, order["owner"]))
            self.reopen_unverified_referrals()
            self.db.execute("DELETE FROM settings WHERE key IN ('key_subgram', 'on_subgram', 'limit_subgram')")
            self.db.execute("INSERT INTO migrations VALUES (?)", (name,))

    def reopen_unverified_referrals(self, owner=None):
        query = """
            SELECT r.guest FROM referrals r
            WHERE r.credited=1 AND r.verified=0
            AND NOT EXISTS (SELECT 1 FROM referral_spends s WHERE s.guest=r.guest)
        """
        guests = self.db.execute(query + " AND r.owner=?", (owner,)) if owner is not None else self.db.execute(query)
        for row in guests.fetchall():
            self.db.execute("UPDATE referrals SET credited=0 WHERE guest=?", (row["guest"],))
            self.db.execute("""
                UPDATE referral_events SET event='credited_unverified', sent=1
                WHERE guest=? AND event='credited'
            """, (row["guest"],))

    def migrate_manual_orders(self):
        if self.db.execute("SELECT 1 FROM migrations WHERE name='manual_order_names_v1'").fetchone():
            return
        with self.transaction():
            if not self.db.execute("SELECT 1 FROM migrations WHERE name='manual_order_names_v1'").fetchone():
                self.db.execute("ALTER TABLE orders ADD COLUMN gift_name TEXT NOT NULL DEFAULT ''")
                self.db.execute("INSERT INTO migrations VALUES ('manual_order_names_v1')")

    def migrate_referrals(self):
        if self.db.execute("SELECT 1 FROM migrations WHERE name='referral_credits_v1'").fetchone():
            return
        with self.transaction():
            if self.db.execute("SELECT 1 FROM migrations WHERE name='referral_credits_v1'").fetchone():
                return
            self.db.execute("ALTER TABLE orders ADD COLUMN min_sponsors INTEGER NOT NULL DEFAULT 0")
            self.db.execute("""
                INSERT INTO referrals (guest, owner, target, credited)
                SELECT id, inviter, 'general', active FROM users WHERE inviter IS NOT NULL
            """)
            pending = self.db.execute("""
                SELECT id, owner, cost FROM orders WHERE status IN ('sending','sent','review')
                ORDER BY started, created, rowid
            """).fetchall()
            for order in pending:
                credits = self.available_credits(order["owner"], 0, order["cost"])
                if len(credits) != order["cost"]:
                    raise RuntimeError("История выдач не сходится с сохранёнными приглашениями.")
                self.db.executemany("INSERT INTO referral_spends VALUES (?, ?)",
                                    [(row["guest"], order["id"]) for row in credits])
            self.db.execute("INSERT INTO migrations VALUES ('referral_credits_v1')")

    @contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def settings(self):
        return {**DEFAULTS, **{
            row["key"]: json.loads(row["value"]) for row in self.db.execute("SELECT * FROM settings")
        }}

    def setting(self, key):
        row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return json.loads(row["value"]) if row else DEFAULTS[key]

    def configure(self, key, value):
        self.db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", (key, json.dumps(value)))

    def reset_setting(self, key):
        self.db.execute("DELETE FROM settings WHERE key=?", (key,))

    def register(self, user, inviter=None, target="general", arrival=""):
        uid = user["id"]
        username = user.get("username") or None
        name = user.get("first_name", "")[:80]
        with self.transaction():
            if username:
                # Telegram usernames can be reassigned. Trust the latest observed sender.
                self.db.execute("UPDATE users SET username=NULL WHERE username=? AND id<>?", (username, uid))
            if inviter is not None and (
                inviter == uid or not self.db.execute("SELECT 1 FROM users WHERE id=?", (inviter,)).fetchone()
            ):
                inviter = None
            cursor = self.db.execute("""
                INSERT INTO users (id, username, first_name, inviter, created) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(id) DO NOTHING
            """, (uid, username, name, inviter, int(time.time())))
            if not cursor.rowcount:
                self.db.execute("""
                    UPDATE users SET username=?, first_name=? WHERE id=?
                    AND (username COLLATE BINARY IS NOT ? OR first_name<>?)
                """, (username, name, uid, username, name))
            elif inviter is not None:
                self.db.execute("INSERT INTO referrals (guest, owner, target) VALUES (?, ?, ?)", (uid, inviter, target))
                if arrival:
                    self.queue_ref_event(uid, "arrival", inviter, arrival, target)

    def activate(self, uid):
        self.db.execute("UPDATE users SET active=1 WHERE id=? AND active=0", (uid,))

    def person(self, username):
        return self.db.execute("SELECT id, first_name FROM users WHERE username=?", (username,)).fetchone()

    def user_label(self, uid):
        row = self.db.execute("SELECT username, first_name FROM users WHERE id=?", (uid,)).fetchone()
        if row:
            return f"@{row['username']}" if row["username"] else row["first_name"] or str(uid)
        return str(uid)

    def balance(self, uid, minimum=1):
        row = self.db.execute("""
            SELECT COUNT(*) AS total, COUNT(*) - COUNT(s.guest) AS available FROM referrals AS r
            LEFT JOIN referral_spends AS s ON s.guest=r.guest
            WHERE r.owner=? AND r.credited=1 AND r.verified>=?
        """, (uid, minimum)).fetchone()
        return row["total"], row["available"]

    def available_credits(self, owner, minimum, count):
        return self.db.execute("""
            SELECT r.guest FROM referrals AS r LEFT JOIN referral_spends AS s ON s.guest=r.guest
            WHERE r.owner=? AND r.credited=1 AND r.verified>=? AND s.guest IS NULL
            ORDER BY r.verified, r.guest LIMIT ?
        """, (owner, minimum, count)).fetchall()

    def pending_referral(self, guest):
        return self.db.execute("SELECT * FROM referrals WHERE guest=? AND credited=0", (guest,)).fetchone()

    def referral(self, guest):
        return self.db.execute("SELECT * FROM referrals WHERE guest=?", (guest,)).fetchone()

    def referral_offers(self, guest, *, confirmed=False):
        return self.db.execute("""
            SELECT * FROM referral_offers WHERE guest=? AND confirmed=? ORDER BY rowid DESC LIMIT 90
        """, (guest, int(confirmed))).fetchall()

    def discarded_piarflow_offers(self, guest):
        return {row["offer"] for row in self.db.execute("""
            SELECT offer FROM referral_offers WHERE guest=? AND provider='piarflow' AND confirmed=-1
        """, (guest,))}

    def sponsor_queue(self, guest):
        row = self.db.execute("SELECT offers FROM referral_sponsor_queues WHERE guest=?", (guest,)).fetchone()
        if not row:
            return [], set()
        batch = json.loads(row["offers"])
        return batch["offers"], set(batch["refill"])

    def set_sponsor_queue(self, guest, offers, refill=()):
        if offers:
            batch = {"offers": offers, "refill": sorted(refill)}
            self.db.execute("""
                INSERT INTO referral_sponsor_queues (guest, offers) VALUES (?, ?)
                ON CONFLICT(guest) DO UPDATE SET offers=excluded.offers
            """, (guest, json.dumps(batch, ensure_ascii=False)))
        else:
            self.db.execute("DELETE FROM referral_sponsor_queues WHERE guest=?", (guest,))

    def claim_tgrass_refresh(self, guest, cooldown):
        now = int(time.time())
        return bool(self.db.execute("""
            INSERT INTO referral_tgrass_refresh (guest, next_try) VALUES (?, ?)
            ON CONFLICT(guest) DO UPDATE SET next_try=excluded.next_try
            WHERE referral_tgrass_refresh.next_try<=?
        """, (guest, now + cooldown, now)).rowcount)

    def defer_tgrass_refresh(self, guest, delay):
        self.db.execute("UPDATE referral_tgrass_refresh SET next_try=MAX(next_try, ?) WHERE guest=?",
                        (int(time.time()) + delay, guest))

    def complete_tgrass_refresh(self, guest):
        self.db.execute("DELETE FROM referral_tgrass_refresh WHERE guest=?", (guest,))

    def record_referral_offers(self, guest, offered, confirmed, *, excluded_providers=(), discarded=()):
        with self.transaction():
            for provider, offer in confirmed:
                self.db.execute("""
                    UPDATE referral_offers SET confirmed=1 WHERE guest=? AND provider=? AND offer=? AND confirmed=0
                """, (guest, provider, offer))
            # -1 stores the provider's final rejection and excludes it from future checks.
            for provider, offer in discarded:
                self.db.execute("""
                    UPDATE referral_offers SET confirmed=-1 WHERE guest=? AND provider=? AND offer=? AND confirmed=0
                """, (guest, provider, offer))
            for provider, offer, resource, url in offered:
                self.db.execute("""
                    INSERT OR IGNORE INTO referral_offers (guest, provider, offer, resource, url)
                    VALUES (?, ?, ?, ?, ?)
                """, (guest, provider, offer, resource, url))
            rows = self.db.execute("""
                SELECT provider, resource, url FROM referral_offers WHERE guest=? AND confirmed=1
            """, (guest,))
            count = distinct_sponsor_count((row["resource"], row["url"]) for row in rows
                                           if row["provider"] in SERVICES and row["provider"] not in excluded_providers)
            self.db.execute("UPDATE referrals SET verified=? WHERE guest=? AND verified<>?", (count, guest, count))
            return count

    def queue_ref_event(self, guest, event, owner, text, target):
        self.db.execute("""
            INSERT OR IGNORE INTO referral_events (guest, event, owner, text, target)
            VALUES (?, ?, ?, ?, ?)
        """, (guest, event, owner, text, target))

    def credit_referral(self, guest, name, label, cost, minimum, watch_rules):
        with self.transaction():
            referral = self.pending_referral(guest)
            if not referral or referral["verified"] < max(1, minimum):
                return False
            owner, target = referral["owner"], referral["target"]
            self.set_sponsor_queue(guest, ())
            self.db.execute("UPDATE referrals SET credited=1 WHERE guest=?", (guest,))
            available = self.balance(owner, minimum)[1]
            progress = f"\n{label}: {min(available, cost)}/{cost}. Осталось: {max(0, cost - available)}." if cost else f"\nДоступно приглашений: {available}."
            self.queue_ref_event(guest, "credited", owner,
                                 f"✅ Реферал {name} засчитан.{progress}", target)
            self.ready_watches(owner, watch_rules)
            return True

    def ready_watches(self, owner, watch_rules):
        for watched, (needed, required) in watch_rules.items():
            if self.balance(owner, required)[1] >= needed:
                self.db.execute("""
                    UPDATE watches SET status=1, next_try=0 WHERE owner=? AND kind=? AND status=0
                """, (owner, watched))

    def waiting_watch_owners(self):
        return [row["owner"] for row in self.db.execute("SELECT DISTINCT owner FROM watches WHERE status=0")]

    def has_gift_watch(self, owner):
        return self.db.execute("SELECT 1 FROM watches WHERE owner=? AND kind<>'b' LIMIT 1", (owner,)).fetchone() is not None

    def watched(self, owner):
        return [row["kind"] for row in self.db.execute(
            "SELECT kind FROM watches WHERE owner=? AND status=0", (owner,))]

    def referral_events(self):
        return self.db.execute("""
            SELECT * FROM referral_events WHERE sent=0 AND next_try<=? ORDER BY rowid LIMIT 12
        """, (int(time.time()),)).fetchall()

    def settle_ref_event(self, guest, event, retry=False):
        self.db.execute("UPDATE referral_events SET sent=?, next_try=? WHERE guest=? AND event=?",
                        (int(not retry), int(time.time()) + 60 if retry else 0, guest, event))

    def watch(self, uid, kind):
        self.db.execute("""
            INSERT INTO watches (owner, kind) VALUES (?, ?)
            ON CONFLICT (owner, kind) DO UPDATE SET status=0, next_try=0 WHERE watches.status=2
        """, (uid, kind))

    def notices(self, limit=10):
        return self.db.execute("""
            SELECT owner, kind FROM watches WHERE status=1 AND next_try<=?
            ORDER BY next_try LIMIT ?
        """, (int(time.time()), limit)).fetchall()

    def settle_notice(self, uid, kind, retry=False, reset=False):
        status = 1 if retry else 0 if reset else 2
        self.db.execute("UPDATE watches SET status=?, next_try=? WHERE owner=? AND kind=?",
                        (status, int(time.time()) + 60 if retry else 0, uid, kind))

    def sponsor_screen(self, uid):
        return self.db.execute("SELECT * FROM sponsor_screens WHERE user_id=?", (uid,)).fetchone()

    def set_sponsor_screen(self, uid, message_id, photo, *, has_caption):
        self.db.execute("INSERT OR REPLACE INTO sponsor_screens VALUES (?, ?, ?, ?)",
                        (uid, message_id, photo, int(has_caption)))

    def clear_sponsor_screen(self, uid):
        self.db.execute("DELETE FROM sponsor_screens WHERE user_id=?", (uid,))

    def state(self, uid, *, include_expired=False):
        row = self.db.execute("SELECT data, updated FROM states WHERE id=?", (uid,)).fetchone()
        if row and (include_expired or row["updated"] >= time.time() - 1200):
            return json.loads(row["data"])
        return {}

    def set_state(self, uid, data=None):
        if data:
            self.db.execute("INSERT OR REPLACE INTO states VALUES (?, ?, ?)",
                            (uid, json.dumps(data), int(time.time())))
        else:
            self.db.execute("DELETE FROM states WHERE id=?", (uid,))

    def draft(self, owner, recipient, label, kind, gift, stars, cost, minimum=0, gift_name=""):
        order = uuid4().hex[:20]
        with self.transaction():
            self.db.execute("DELETE FROM orders WHERE owner=? AND status='draft'", (owner,))
            self.db.execute("""
                INSERT INTO orders (id, owner, recipient, recipient_label, kind, gift, stars, cost,
                                    status, created, min_sponsors, gift_name)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'draft', ?, ?, ?)
            """, (order, owner, recipient, label, kind, gift, stars, cost, int(time.time()), minimum, gift_name))
        return order

    def order(self, order_id, owner=None):
        if owner is None:
            return self.db.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
        return self.db.execute("SELECT * FROM orders WHERE id=? AND owner=?", (order_id, owner)).fetchone()

    def cancel(self, owner, order_id=None):
        if order_id:
            cursor = self.db.execute("DELETE FROM orders WHERE owner=? AND id=? AND status='draft'", (owner, order_id))
        else:
            cursor = self.db.execute("DELETE FROM orders WHERE owner=? AND status='draft'", (owner,))
        return cursor.rowcount > 0

    def submit_manual(self, owner, order_id, gift_label, admins, channels=()):
        with self.transaction():
            row = self.order(order_id, owner)
            if not row or row["status"] != "draft" or row["created"] < time.time() - 1200:
                return "expired"
            if self.db.execute("""
                SELECT 1 FROM orders WHERE owner=? AND recipient=? AND gift=? AND status='manual'
            """, (owner, row["recipient"], row["gift"])).fetchone():
                return "duplicate"
            credits = self.available_credits(owner, max(1, row["min_sponsors"]), row["cost"])
            if len(credits) < row["cost"]:
                return "balance"
            self.db.execute("UPDATE orders SET status='manual', started=? WHERE id=?", (int(time.time()), order_id))
            self.db.execute("INSERT INTO manual_orders (order_id, gift_label, owner_label) VALUES (?, ?, ?)",
                            (order_id, gift_label, self.user_label(owner)))
            self.db.executemany("INSERT INTO order_notices (order_id, chat_id, event) VALUES (?, ?, 'request')",
                                [(order_id, admin) for admin in sorted(admins)])
            self.db.executemany("INSERT INTO order_channel_posts (order_id, audience, chat_id) VALUES (?, ?, ?)",
                                [(order_id, audience, chat_id) for audience, chat_id in channels if chat_id])
            self.db.executemany("INSERT INTO referral_spends VALUES (?, ?)",
                                [(credit["guest"], order_id) for credit in credits])
            self.db.execute("DELETE FROM watches WHERE owner=? AND kind=?",
                            (owner, target_for(row["kind"], row["gift"])))
        return "manual"

    def manual_order(self, order_id):
        return self.db.execute("SELECT * FROM manual_orders WHERE order_id=?", (order_id,)).fetchone()

    def take_manual_order(self, order_id, admin):
        with self.transaction():
            cursor = self.db.execute("""
                UPDATE manual_orders SET assignee=? WHERE order_id=? AND assignee IS NULL
                AND EXISTS (SELECT 1 FROM orders WHERE id=? AND status='manual')
            """, (admin, order_id, order_id))
            if cursor.rowcount:
                self.queue_order_channel_updates(order_id)
            return cursor.rowcount == 1

    def unassign_manual_order(self, order_id, admin):
        with self.transaction():
            cursor = self.db.execute("""
                UPDATE manual_orders SET assignee=NULL WHERE order_id=? AND assignee=?
                AND EXISTS (SELECT 1 FROM orders WHERE id=? AND status='manual')
            """, (order_id, admin, order_id))
            if cursor.rowcount:
                self.queue_order_channel_updates(order_id)

    def close_manual_order(self, order_id, admin, status):
        if status not in {"sent", "released"}:
            return False
        with self.transaction():
            manual = self.manual_order(order_id)
            order = self.order(order_id)
            if not manual or manual["assignee"] != admin or order["status"] != "manual":
                return False
            self.db.execute("UPDATE orders SET status=?, detail='manual' WHERE id=?", (status, order_id))
            if status == "released":
                self.db.execute("DELETE FROM referral_spends WHERE order_id=?", (order_id,))
                self.reopen_unverified_referrals(order["owner"])
            self.db.execute("INSERT OR IGNORE INTO order_notices (order_id, chat_id, event) VALUES (?, ?, ?)",
                            (order_id, order["owner"], status))
            self.queue_order_channel_updates(order_id)
            return True

    def queue_order_channel_updates(self, order_id):
        self.db.execute("UPDATE order_channel_posts SET pending=1, next_try=0 WHERE order_id=?", (order_id,))

    def channel_posts(self):
        return self.db.execute("""
            SELECT c.*, o.status, o.owner, o.recipient, o.recipient_label, o.cost, o.min_sponsors, o.gift,
                   m.gift_label, m.owner_label, m.assignee
            FROM order_channel_posts AS c JOIN orders AS o ON o.id=c.order_id
            JOIN manual_orders AS m ON m.order_id=c.order_id
            WHERE c.pending=1 AND c.next_try<=? ORDER BY c.rowid LIMIT 10
        """, (int(time.time()),)).fetchall()

    def settle_channel_post(self, order_id, audience, message_id=None, retry_after=0):
        self.db.execute("""
            UPDATE order_channel_posts SET message_id=COALESCE(?, message_id), pending=?, next_try=?
            WHERE order_id=? AND audience=?
        """, (message_id, int(bool(retry_after)), int(time.time()) + retry_after if retry_after else 0,
              order_id, audience))

    def forget_channel_message(self, order_id, audience):
        self.db.execute("""
            UPDATE order_channel_posts SET message_id=NULL, next_try=0
            WHERE order_id=? AND audience=?
        """, (order_id, audience))

    def order_notices(self):
        return self.db.execute("""
            SELECT n.order_id, n.chat_id, n.event, o.status, o.owner, o.recipient, o.recipient_label,
                   o.cost, o.min_sponsors, o.stars, o.gift, m.gift_label, m.owner_label
            FROM order_notices AS n JOIN orders AS o ON o.id=n.order_id
            JOIN manual_orders AS m ON m.order_id=n.order_id
            WHERE n.sent=0 AND n.next_try<=? ORDER BY n.rowid LIMIT 12
        """, (int(time.time()),)).fetchall()

    def settle_order_notice(self, order_id, chat_id, event, retry_after=0):
        self.db.execute("""
            UPDATE order_notices SET sent=?, next_try=? WHERE order_id=? AND chat_id=? AND event=?
        """, (int(not retry_after), int(time.time()) + retry_after if retry_after else 0,
              order_id, chat_id, event))

    def finish(self, order_id, status, detail=None):
        with self.transaction():
            cursor = self.db.execute("""
                UPDATE orders SET status=?, detail=? WHERE id=? AND status IN ('sending','review')
            """, (status, detail, order_id))
            if cursor.rowcount and status in {"failed", "released"}:
                self.db.execute("DELETE FROM referral_spends WHERE order_id=?", (order_id,))
                self.reopen_unverified_referrals(self.order(order_id)["owner"])
            return cursor.rowcount == 1

    def recover(self):
        self.db.execute("""
            UPDATE orders SET status='review', detail='interrupted'
            WHERE status='sending'
        """)

    def recent(self):
        return self.db.execute("""
            SELECT o.*, m.gift_label, m.assignee FROM orders AS o
            LEFT JOIN manual_orders AS m ON m.order_id=o.id
            WHERE o.status <> 'draft'
            ORDER BY (o.status='manual') DESC, (o.status='review') DESC, o.started DESC LIMIT 20
        """).fetchall()

    def stats(self):
        users = self.db.execute("SELECT COUNT(*), COALESCE(SUM(active),0) FROM users").fetchone()
        referrals = self.db.execute("SELECT COUNT(*) FROM referrals WHERE credited=1 AND verified>0").fetchone()[0]
        orders = self.db.execute("""
            SELECT COUNT(*), COALESCE(SUM(CASE WHEN detail='manual' THEN 0 ELSE stars END),0)
            FROM orders WHERE status='sent'
        """).fetchone()
        review = self.db.execute("SELECT COUNT(*) FROM orders WHERE status='review'").fetchone()[0]
        return (*users, referrals, *orders, review)

    def set_mail_opt_out(self, uid, disabled):
        if not disabled:
            self.db.execute("DELETE FROM mail_opt_out WHERE user_id=?", (uid,))
            return
        with self.transaction():
            self.db.execute("INSERT OR IGNORE INTO mail_opt_out VALUES (?)", (uid,))
            self.db.execute("UPDATE mail_deliveries SET status='skipped' WHERE user_id=? AND status='pending'", (uid,))

    def mail_audience(self):
        return self.db.execute("""
            SELECT COUNT(*) FROM users WHERE id NOT IN (SELECT user_id FROM mail_opt_out)
        """).fetchone()[0]

    def mailing_draft(self, owner, message_id):
        mailing = uuid4().hex[:20]
        with self.transaction():
            self.db.execute("DELETE FROM mailings WHERE owner=? AND status='draft'", (owner,))
            self.db.execute("INSERT INTO mailings (id, owner, message_id, status, created) VALUES (?, ?, ?, 'draft', ?)",
                            (mailing, owner, message_id, int(time.time())))
        return mailing

    def mailing(self, mailing):
        return self.db.execute("SELECT * FROM mailings WHERE id=?", (mailing,)).fetchone()

    def recent_mailings(self):
        return self.db.execute("""
            SELECT * FROM mailings WHERE status<>'draft' ORDER BY rowid DESC LIMIT 8
        """).fetchall()

    def start_mailing(self, owner, mailing):
        with self.transaction():
            row = self.mailing(mailing)
            if not row or row["owner"] != owner or row["status"] != "draft":
                return "expired"
            if row["created"] < time.time() - 1200:
                return "expired"
            if self.db.execute("SELECT 1 FROM mailings WHERE status='running'").fetchone():
                return "busy"
            recipients = self.db.execute("""
                INSERT INTO mail_deliveries (mailing, user_id)
                SELECT ?, id FROM users WHERE id NOT IN (SELECT user_id FROM mail_opt_out)
            """, (mailing,)).rowcount
            if not recipients:
                return "empty"
            self.db.execute("UPDATE mailings SET status='running' WHERE id=?", (mailing,))
            return recipients

    def discard_mailing(self, owner, mailing):
        self.db.execute("DELETE FROM mailings WHERE id=? AND owner=? AND status='draft'", (mailing, owner))

    def stop_mailing(self, mailing):
        with self.transaction():
            self.db.execute("UPDATE mailings SET status='stopped' WHERE id=? AND status='running'", (mailing,))
            self.db.execute("""
                UPDATE mail_deliveries SET status='skipped' WHERE mailing=? AND status='pending'
                AND EXISTS (SELECT 1 FROM mailings WHERE id=? AND status='stopped')
            """, (mailing, mailing))

    def mailing_counts(self, mailing):
        return {row["status"]: row["total"] for row in self.db.execute("""
            SELECT status, COUNT(*) AS total FROM mail_deliveries WHERE mailing=? GROUP BY status
        """, (mailing,))}

    def recover_mailings(self):
        self.db.execute("UPDATE mail_deliveries SET status='uncertain' WHERE status='sending'")

    def next_delivery(self):
        now = int(time.time())
        if not self.db.execute("SELECT 1 FROM mailings WHERE status='running' AND retry_at<=?", (now,)).fetchone():
            return None
        with self.transaction():
            row = self.db.execute("""
                SELECT id, owner, message_id FROM mailings WHERE status='running' AND retry_at<=?
            """, (now,)).fetchone()
            if not row:
                return None
            recipient = self.db.execute("""
                SELECT user_id FROM mail_deliveries WHERE mailing=? AND status='pending'
                ORDER BY user_id LIMIT 1
            """, (row["id"],)).fetchone()
            if not recipient:
                self.db.execute("UPDATE mailings SET status='done' WHERE id=?", (row["id"],))
                return None
            uid = recipient["user_id"]
            self.db.execute("UPDATE mail_deliveries SET status='sending' WHERE mailing=? AND user_id=?",
                            (row["id"], uid))
            return row["id"], row["owner"], row["message_id"], uid

    def finish_delivery(self, mailing, uid, status, retry_after=0):
        with self.transaction():
            if retry_after:
                subscribed = not self.db.execute("SELECT 1 FROM mail_opt_out WHERE user_id=?", (uid,)).fetchone()
                if self.mailing(mailing)["status"] == "running":
                    status = "pending" if subscribed else "skipped"
                    self.db.execute("UPDATE mailings SET retry_at=? WHERE id=?",
                                    (int(time.time()) + retry_after, mailing))
                else:
                    status = "skipped"
            self.db.execute("""
                UPDATE mail_deliveries SET status=? WHERE mailing=? AND user_id=? AND status='sending'
            """, (status, mailing, uid))
