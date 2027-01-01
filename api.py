import json
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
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
        description = (data.get("description") or data.get("detail") or data.get("message") or "") if isinstance(data, dict) else ""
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


def piarflow_mini_app(url):
    return (url.hostname in {"t.me", "telegram.me", "www.t.me", "www.telegram.me"}
            and url.path.strip("/").casefold() == "piarflowbot"
            and "startapp" in parse_qs(url.query))


def sponsor_alias(url):
    parsed = sponsor_url(url)
    if not parsed:
        return ""
    if parsed.hostname in {"telegram.me", "t.me", "www.t.me", "www.telegram.me"}:
        address = parsed.path.strip("/")
        if piarflow_mini_app(parsed):
            return ""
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


def sponsor_start_link(url):
    query = parse_qs(urlsplit(url).query)
    return any(key in query for key in ("start", "startapp", "startgroup"))


def sponsor_action(url):
    return url if sponsor_start_link(url) else sponsor_alias(url) or url


def group_sponsors(entries):
    groups = []
    for identities, entry in entries:
        matching = [i for i, (known, _) in enumerate(groups) if known & identities]
        if not matching:
            groups.append((identities, entry))
            continue
        first = matching[0]
        groups[first] = (identities.union(*(groups[i][0] for i in matching)), groups[first][1])
        for i in reversed(matching[1:]):
            del groups[i]
    return groups


def distinct_sponsor_count(resources):
    return len(group_sponsors((sponsor_identities(resource, url), None) for resource, url in resources))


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
    discarded: list = field(default_factory=list)
    piarflow_batch_missing: bool = False

    def pending_offers(self, *, verified=(), additional=(), provider=None):
        pending = []
        seen = set().union(*(sponsor_identities(row["resource"], row["url"]) for row in verified))
        verified_actions = {(row["provider"], row["offer"]) for row in verified}
        verified_links = {row["url"] for row in verified}
        for offer in (*self.offers, *additional):
            if not (offer.needs_action and offer.resource and offer.key) or (
                provider is not None and offer.provider != provider
            ):
                continue
            deep_link = sponsor_start_link(offer.url)
            if deep_link:
                if (offer.provider, offer.key) in verified_actions or offer.url in verified_links:
                    continue
                identities = {offer.url}
            else:
                identities = sponsor_identities(offer.resource, offer.url)
                if seen & identities:
                    continue
            pending.append((identities, offer))
        return [offer for _, offer in group_sponsors(pending)]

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


def botohub_tasks(user, key, limit, *, excluded_ids=()):
    payload = {
        "chat_id": user["id"], "max_op": limit, "only_has_check": True,
    }
    if excluded_ids:
        payload["excluded_ids"] = excluded_ids
    data = post("https://botohub.me/get-tasks-extended", payload,
                "BotoHub", {"Auth": key, "User-Agent": "Padarki-TelegramBot/1.0"})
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


def tgrass_response(user, key, limit, *, excluded_ids=()):
    payload = {
        "tg_user_id": user["id"], "is_premium": bool(user.get("is_premium")),
        "lang": user.get("language_code") or "ru", "offers_limit": limit,
    }
    if user.get("username"):
        payload["tg_login"] = user["username"]
    excluded_channels = [resource for resource in excluded_ids if resource.startswith("-")]
    if excluded_channels:
        payload["exclude_channels"] = excluded_channels
    return post("https://tgrass.space/offers", payload, "Tgrass", {"Auth": key}, timeout=4)


def tgrass_accessible(admin_id, key):
    try:
        return tgrass_response({"id": admin_id}, key, 1).get("status") in TGRASS_STATUSES
    except ApiError as error:
        return False if error.code in {401, 403} else None
    except TypeError:
        return False


def tgrass_tasks(user, key, limit, *, excluded_ids=()):
    data = tgrass_response(user, key, limit, excluded_ids=excluded_ids)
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


PIARFLOW_URL = "https://piarflow.com/v1/sponsors"


def piarflow_request(key, payload, *, check=False):
    data = post(PIARFLOW_URL + ("/check" if check else ""), payload,
                "PiarFlow", {"Authorization": f"Bearer {key}"}, timeout=5)
    items = data.get("sponsors")
    if data.get("status") != "ok" or not isinstance(items, list):
        raise SponsorError("PiarFlow")
    return [item for item in items if isinstance(item, dict)]


def piarflow_offers(user, key, limit):
    payload = {"user_id": user["id"], "chat_id": user["id"], "max_sponsors": limit}
    try:
        items = piarflow_request(key, payload)
    except ApiError as error:
        if error.code not in {400, 422}:
            raise
        # Bots registered without a Telegram token require these profile fields.
        items = piarflow_request(key, {
            **payload, "first_name": user.get("first_name"), "username": user.get("username"),
            "language_code": user.get("language_code"), "bio": None,
        })
    offers = []
    for item in items:
        if item.get("status") == "unsubscribed":
            entry = piarflow_offer(item)
            if entry:
                offers.append(entry)
    return offers


def piarflow_offer(item):
    link = item.get("link")
    parsed = sponsor_url(link)
    if not parsed:
        return None
    tracker = piarflow_mini_app(parsed) or (parsed.hostname == "piarflow.com" and parsed.path == "/track")
    if not sponsor_alias(link) and not tracker:
        return None
    entry = offer("piarflow", link, needs_action=True, name=item.get("name") or "",
                  resource=item.get("channel_id") or item.get("chat_id"))
    if tracker and not entry.resource and not entry.excluded:
        return replace(entry, resource=link)
    return entry


def sponsor_api_problem(provider, error, key):
    diagnostic = error.description.replace(key, "[скрыто]") if key else error.description
    detail = f" · {diagnostic[:80]}" if diagnostic else ""
    problem = f"{SERVICES[provider]} · HTTP {error.code}{detail}" if error.code else SERVICES[provider]
    if error.code == 401:
        problem += "\nСервис отклонил API-ключ. Проверь ключ в кабинете сервиса и обнови его в админке."
    return problem


def piarflow_report(user, key, limit, tracked, issue=True):
    report = SponsorReport([], [], [])
    links = list(dict.fromkeys(row["url"] for row in tracked))
    if links:
        try:
            items = piarflow_request(key, {"user_id": user["id"], "links": links}, check=True)
        except ApiError as error:
            if error.code != 404:
                report.errors.append(sponsor_api_problem("piarflow", error, key))
                if error.code in {401, 403}:
                    report.unavailable.add("piarflow")
                return report
            report.piarflow_batch_missing = True
            report.discarded.extend(("piarflow", row["offer"]) for row in tracked)
        except SponsorError:
            report.errors.append(SERVICES["piarflow"])
            return report
        else:
            statuses = {item["link"]: item for item in items if isinstance(item.get("link"), str)}
            if any(statuses.get(link, {}).get("reason") == "block_twink" for link in links):
                report.discarded.extend(("piarflow", row["offer"]) for row in tracked)
                report.restricted.append(SERVICES["piarflow"])
                return report
            for row in tracked:
                item = statuses.get(row["url"], {})
                status = item.get("status")
                if status == "subscribed":
                    report.confirmed.append(("piarflow", row["offer"]))
                elif status == "not_counted":
                    report.discarded.append(("piarflow", row["offer"]))
                elif status == "unsubscribed":
                    entry = piarflow_offer(item)
                    if entry and entry.needs_action:
                        report.offers.append(replace(entry, key=row["offer"], resource=row["resource"]))
                elif SERVICES["piarflow"] not in report.errors:
                    report.errors.append(SERVICES["piarflow"])
            if report.offers or report.errors:
                report.responded.add("piarflow")
                return report
    if not issue:
        report.responded.add("piarflow")
        return report
    try:
        report.offers = piarflow_offers(user, key, limit)
        report.responded.add("piarflow")
    except ApiError as error:
        report.errors.append(sponsor_api_problem("piarflow", error, key))
        if error.code in {401, 403}:
            report.unavailable.add("piarflow")
    except SponsorError:
        report.errors.append(SERVICES["piarflow"])
    return report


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


def provider_report(provider, user, key, limit, tracked, excluded_ids):
    offers = TASKS[provider](user, key, limit, excluded_ids=excluded_ids)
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


def sponsor_report(user, enabled, tracked=(), *, excluded_ids=(), issue_piarflow=True):
    report = SponsorReport([], [], [])
    if not enabled:
        return report
    with ThreadPoolExecutor(max_workers=len(enabled)) as pool:
        calls = {
            name: pool.submit(
                piarflow_report, user, key, limit, [row for row in tracked if row["provider"] == name], issue_piarflow
            ) if name == "piarflow" else pool.submit(
                provider_report, name, user, key, limit,
                [row for row in tracked if row["provider"] == name], excluded_ids
            )
            for name, (key, limit) in enabled.items() if key
        }
        for name, call in calls.items():
            problem = None
            try:
                result = call.result()
                if name == "piarflow":
                    report.offers.extend(result.offers)
                    report.confirmed.extend(result.confirmed)
                    report.errors.extend(result.errors)
                    report.restricted.extend(result.restricted)
                    report.responded.update(result.responded)
                    report.discarded.extend(result.discarded)
                    report.unavailable.update(result.unavailable)
                    report.piarflow_batch_missing = result.piarflow_batch_missing
                    continue
                offers, proof, problem = result
                report.offers.extend(offers)
                report.confirmed.extend(proof)
                report.responded.add(name)
            except SponsorRestriction:
                report.restricted.append(SERVICES[name])
            except ApiError as error:
                if error.code in {401, 403}:
                    report.unavailable.add(name)
                problem = sponsor_api_problem(name, error, enabled[name][0])
            except (SponsorError, KeyError, TypeError, AttributeError, ValueError):
                problem = SERVICES[name]
            if problem:
                report.errors.append(problem)
    return report


def inspect_sponsors(user, enabled):
    report = sponsor_report(user, enabled)
    restricted = [f"{name} не выдаёт задания для этого аккаунта." for name in report.restricted]
    return report.links(), [*report.errors, *restricted]


def confirm_telegram_memberships(telegram, uid, tracked):
    by_chat = {}
    for row in tracked:
        if row["provider"] == "piarflow":
            continue
        resource = row["resource"]
        alias = sponsor_alias(row["url"])
        if alias.startswith("folder:") or sponsor_start_link(row["url"]):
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
