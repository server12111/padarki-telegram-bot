import json
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from settings import SERVICES


class ApiError(Exception):
    def __init__(self, source, code=0, description="", retry_after=0):
        super().__init__(f"{source}: {code or 'network/response error'}")
        self.code = code
        self.description = description
        self.retry_after = retry_after

    @property
    def uncertain(self):
        return not self.code or self.code >= 500


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPENER = build_opener(NoRedirect())
DIRECT_OPENER = build_opener(NoRedirect(), ProxyHandler({}))


def retry_delay(payload):
    parameters = payload.get("parameters")
    value = parameters.get("retry_after", 0) if isinstance(parameters, dict) else 0
    return value if type(value) is int and value >= 0 else 0


def post(url, payload, source, headers=None, timeout=10):
    request = Request(url, json.dumps(payload).encode("utf-8"), {
        "Content-Type": "application/json", **(headers or {}),
    }, method="POST")
    try:
        opener = DIRECT_OPENER if urlsplit(url).hostname == "tgrass.space" else OPENER
        with opener.open(request, timeout=timeout) as response:
            body = response.read(2_000_000)
    except HTTPError as error:
        try:
            with error:
                body = error.read(200_000)
        except (OSError, HTTPException):
            raise ApiError(source, error.code) from None
        try:
            data = json.loads(body)
        except (ValueError, UnicodeError):
            data = {}
        description = (data.get("description") or data.get("detail") or "") if isinstance(data, dict) else ""
        delay = retry_delay(data) if isinstance(data, dict) else 0
        raise ApiError(source, error.code, str(description), delay) from None
    except (URLError, HTTPException, OSError, ValueError):
        raise ApiError(source) from None
    try:
        data = json.loads(body)
    except (ValueError, UnicodeError):
        raise ApiError(source) from None
    if not isinstance(data, dict):
        raise ApiError(source)
    return data


class Telegram:
    def __init__(self, token):
        self.base = f"https://api.telegram.org/bot{token}/"

    def call(self, method, **data):
        timeout = 40 if method == "getUpdates" else 4 if method == "getChatMember" else 12
        reply = post(self.base + method, data, method, timeout=timeout)
        if reply.get("ok") is True and "result" in reply:
            return reply["result"]
        code = reply.get("error_code", 0)
        raise ApiError(method, code if type(code) is int else 0, str(reply.get("description", "")), retry_delay(reply))


class SponsorError(Exception):
    pass


class SponsorRestriction(SponsorError):
    pass


def sponsor_url(value):
    if not isinstance(value, str) or not value or any(ord(char) <= 32 for char in value) or "\\" in value:
        return None
    try:
        url = urlsplit(value)
        port = url.port
        if url.scheme == "https" and url.hostname and url.username is None and port != 0:
            return url
        if url.scheme == "tg" and url.netloc in {"resolve", "join", "addlist"}:
            return url
    except ValueError:
        pass
    return None


def sponsor_alias(url):
    parsed = sponsor_url(url)
    if not parsed:
        return ""
    if parsed.hostname in {"telegram.me", "t.me", "www.t.me", "www.telegram.me"}:
        address = parsed.path.strip("/")
        if address.startswith("addlist/"):
            return "folder:" + address.split("/", 1)[1]
        if address.startswith("joinchat/"):
            address = "+" + address.split("/", 1)[1]
        if address and not address.startswith("+"):
            address = address.split("/", 1)[0].casefold()
        return f"tg:{address}" if address else ""
    if parsed.scheme == "tg":
        query = parse_qs(parsed.query)
        if parsed.netloc == "addlist" and query.get("slug"):
            return f"folder:{query['slug'][0]}"
        if query.get("domain"):
            return f"tg:{query['domain'][0].casefold()}"
        if query.get("invite"):
            return f"tg:+{query['invite'][0]}"
        return ""
    return ""


def sponsor_identities(resource, url):
    return {resource, sponsor_alias(url), url} - {""}


def distinct_sponsor_count(resources):
    groups = []
    for resource, url in resources:
        aliases = sponsor_identities(resource, url)
        overlap = [group for group in groups if group & aliases]
        groups = [group for group in groups if group not in overlap]
        groups.append(aliases.union(*overlap))
    return len(groups)


@dataclass(frozen=True)
class Offer:
    provider: str
    key: str
    resource: str
    url: str
    label: str
    needs_action: bool
    confirmed: bool
    excluded: bool = False


@dataclass
class SponsorReport:
    offers: list
    errors: list
    confirmed: list
    restricted: list = field(default_factory=list)
    unavailable: set = field(default_factory=set)
    responded: set = field(default_factory=set)

    def pending_offers(self, *, verified=(), additional=(), provider=None):
        unique = {}
        seen = set().union(*(sponsor_identities(row["resource"], row["url"]) for row in verified))
        verified_actions = {(row["provider"], row["offer"]) for row in verified}
        verified_links = {row["url"] for row in verified}
        for offer in (*self.offers, *additional):
            if not offer.needs_action or (provider is not None and offer.provider != provider):
                continue
            query = parse_qs(urlsplit(offer.url).query)
            deep_link = any(key in query for key in ("start", "startapp", "startgroup"))
            if deep_link:
                if (offer.provider, offer.key) in verified_actions or offer.url in verified_links:
                    continue
            elif seen & sponsor_identities(offer.resource, offer.url):
                continue
            identity = offer.url if deep_link else sponsor_alias(offer.url) or offer.url
            unique.setdefault(identity, offer)
        return list(unique.values())

    def links(self):
        return [(offer.label, offer.url) for offer in self.pending_offers()]


def offer(provider, url, *, key="", resource="", name="", needs_action=False, confirmed=False, eligible=True):
    url = url if sponsor_url(url) else ""
    alias = sponsor_alias(url)
    display_name = str(name).casefold()
    if any(word in display_name or alias.startswith(f"tg:{word}") for word in ("флаер", "flyer")):
        eligible = False
    resource = str(resource or "")
    numeric = resource.lstrip("-").isdecimal()
    identity = f"id:{resource}" if numeric else alias
    if not name and alias.startswith("tg:") and not alias.startswith("tg:+"):
        name = "@" + alias[3:]
    label = f"{SERVICES[provider]} · {str(name)[:34] or 'Подписаться'}"
    return Offer(provider, str(key or url), identity if eligible else "", url, label,
                 bool(url and needs_action and eligible), confirmed and eligible,
                 excluded=needs_action and not eligible)


def botohub_tasks(user, key, limit):
    data = post("https://botohub.me/get-tasks-extended", {
        "chat_id": user["id"], "max_op": limit, "only_has_check": True,
    }, "BotoHub", {"Auth": key, "User-Agent": "Padarki-TelegramBot/1.0"})
    if data.get("fake") is True:
        raise SponsorRestriction("BotoHub")
    tasks = data.get("tasks")
    if not isinstance(tasks, list) or not tasks and not (data.get("completed") is True or data.get("skip") is True):
        raise SponsorError("BotoHub")
    tasks = [task for task in tasks if isinstance(task, dict)]
    offers = [offer("botohub", task.get("url"), key=task.get("resource_id"),
                  resource=task.get("resource_id"), needs_action=task.get("completed") is False,
                  confirmed=task.get("completed") is True) for task in tasks]
    pending = [item for task, item in zip(tasks, offers) if task.get("completed") is False]
    if pending and not any(item.needs_action for item in pending) and not all(item.excluded for item in pending):
        raise SponsorError("BotoHub")
    if not pending and not (data.get("completed") is True or data.get("skip") is True):
        raise SponsorError("BotoHub")
    return offers


TGRASS_STATUSES = {"ok", "no_offers", "not_ok"}


def tgrass_response(user, key, limit):
    payload = {
        "tg_user_id": user["id"], "is_premium": bool(user.get("is_premium")),
        "lang": user.get("language_code") or "ru", "offers_limit": limit,
    }
    if user.get("username"):
        payload["tg_login"] = user["username"]
    return post("https://tgrass.space/offers", payload, "Tgrass", {"Auth": key}, timeout=4)


def tgrass_accessible(admin_id, key):
    try:
        return tgrass_response({"id": admin_id}, key, 1).get("status") in TGRASS_STATUSES
    except ApiError as error:
        return False if error.code in {401, 403} else None
    except TypeError:
        return False


def tgrass_tasks(user, key, limit):
    data = tgrass_response(user, key, limit)
    if data.get("is_fake") is True:
        raise SponsorRestriction("Tgrass")
    if data.get("status") not in TGRASS_STATUSES:
        raise SponsorError("Tgrass")
    items = data.get("offers", [])
    if not isinstance(items, list):
        raise SponsorError("Tgrass")
    items = [item for item in items if isinstance(item, dict)]
    offers = [offer("tgrass", item.get("link"), key=item.get("offer_id"), resource=item.get("channel_id"),
                  name=item.get("name") or "", needs_action=item.get("subscribed") is False,
                  confirmed=item.get("subscribed") is True,
                  eligible=item.get("type", "channel") in {"channel", "chat", "bot", "folder"})
            for item in items]
    if data["status"] == "not_ok":
        pending = [offer for item, offer in zip(items, offers) if item.get("subscribed") is False]
        if not pending or (not any(item.needs_action for item in pending) and not all(item.excluded for item in pending)):
            raise SponsorError("Tgrass")
    return offers


def reset_tgrass_offers(uid, key):
    post("https://tgrass.space/reset_offers", {"tg_user_id": uid}, "Tgrass", {"Auth": key}, timeout=4)


TASKS = {"botohub": botohub_tasks, "tgrass": tgrass_tasks}


def verify_tgrass(user, key, tracked):
    def check(row):
        try:
            data = post("https://tgrass.space/check", {"tg_user_id": user["id"], "offer_id": int(row["offer"])},
                        "Tgrass", {"Auth": key}, timeout=4)
        except ApiError as error:
            return None, error.code != 404
        if data.get("is_fake") is True:
            raise SponsorRestriction("Tgrass")
        status = data.get("status")
        if status == "subscribed":
            return ("tgrass", row["offer"]), False
        return None, status not in {"subscribed", "not_subscribed", "user_not_found", "offer_not_found", "offer_expired"}

    valid = [row for row in tracked if row["offer"].isdigit()][:15]
    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(check, valid))
    return [proof for proof, _ in results if proof], any(error for _, error in results)


def provider_report(provider, user, key, limit, tracked):
    offers = TASKS[provider](user, key, limit)
    proof = [(provider, item.key) for item in offers if item.confirmed and item.key]
    if tracked and provider == "tgrass":
        verified = {key for _, key in proof}
        unconfirmed = [row for row in tracked if row["offer"] not in verified]
        try:
            found, error = verify_tgrass(user, key, unconfirmed)
            proof += found
            if error:
                return offers, proof, SERVICES[provider]
        except SponsorRestriction:
            raise
        except (ApiError, SponsorError, KeyError, TypeError, AttributeError, ValueError):
            return offers, proof, SERVICES[provider]
    return offers, proof, None


def sponsor_report(user, enabled, tracked=(), *, optional=()):
    report = SponsorReport([], [], [])
    if not enabled:
        return report
    with ThreadPoolExecutor(max_workers=len(enabled)) as pool:
        calls = {
            name: pool.submit(provider_report, name, user, key, limit,
                              [row for row in tracked if row["provider"] == name])
            for name, (key, limit) in enabled.items() if key
        }
        for name in enabled:
            problem = None
            try:
                offers, proof, problem = calls[name].result()
                report.offers.extend(offers)
                report.confirmed.extend(proof)
                report.responded.add(name)
            except SponsorRestriction:
                report.restricted.append(SERVICES[name])
            except ApiError as error:
                if error.code in {401, 403}:
                    report.unavailable.add(name)
                key = enabled[name][0]
                diagnostic = error.description.replace(key, "[скрыто]") if key else error.description
                detail = f" · {diagnostic[:80]}" if diagnostic else ""
                problem = f"{SERVICES[name]} · HTTP {error.code}{detail}" if error.code else SERVICES[name]
            except (SponsorError, KeyError, TypeError, AttributeError, ValueError):
                problem = SERVICES[name]
            if problem and name not in optional:
                report.errors.append(problem)
    return report


def inspect_sponsors(user, enabled):
    report = sponsor_report(user, enabled)
    restricted = [f"{name} не выдаёт задания для этого аккаунта." for name in report.restricted]
    return report.links(), [*report.errors, *restricted]


def confirm_telegram_memberships(telegram, uid, tracked):
    by_chat = {}
    for row in tracked:
        resource = row["resource"]
        alias = sponsor_alias(row["url"])
        query = parse_qs(urlsplit(row["url"]).query)
        if alias.startswith("folder:") or any(key in query for key in ("start", "startapp", "startgroup")):
            continue
        if re.fullmatch(r"id:-[1-9][0-9]{1,15}", resource):
            chat_id = int(resource[3:])
        elif re.fullmatch(r"tg:[a-z0-9_]{4,32}", alias):
            chat_id = f"@{alias[3:]}"
        else:
            continue
        by_chat.setdefault(chat_id, []).append((row["provider"], row["offer"]))
    if not by_chat:
        return []

    def joined(chat_id):
        try:
            member = telegram.call("getChatMember", chat_id=chat_id, user_id=uid)
        except ApiError:
            return False
        if not isinstance(member, dict):
            return False
        status = member.get("status")
        return status in {"creator", "administrator", "member"} or (
            status == "restricted" and member.get("is_member") is True
        )

    chats = list(by_chat)[:12]
    with ThreadPoolExecutor(max_workers=min(6, len(chats))) as pool:
        return [identity for chat_id, member in zip(chats, pool.map(joined, chats))
                if member for identity in by_chat[chat_id]]


def botohub(user, key, limit):
    return SponsorReport(botohub_tasks(user, key, limit), [], []).links()
