"""Owner-bound Gmail reader, attachments and explicitly authorized replies."""
import asyncio
import base64
import re
from email.message import EmailMessage
from email.utils import getaddresses
from datetime import datetime, timezone
from urllib.parse import urlencode

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import DOMAIN, SEND_SCOPE, MODIFY_SCOPE
from .research import GMAIL, get_json, safe_id, mime_parts, decode64, html_text, clean_text, get_bytes

FOLDERS = {"inbox": "INBOX", "unread": "INBOX", "important": "IMPORTANT",
           "sent": "SENT", "drafts": "DRAFT", "trash": "TRASH"}

def accounts(hass, connection, account="all"):
    user = connection.user
    if not user.is_active or not user.is_admin:
        return []
    return [(e, s) for e, s in hass.data[DOMAIN]["entries"].values()
            if e.data.get("owner") == user.id and e.data.get("consent") is True
            and (account == "all" or e.data.get("email", "").lower() == account.lower())]

def still_authorized(hass, connection, original, account="all"):
    return bool(original) and {(e.entry_id, id(s)) for e, s in original} == {(e.entry_id, id(s)) for e, s in accounts(hass, connection, account)}

def headers(msg):
    return {str(h.get("name", "")).lower(): h.get("value", "") for h in msg.get("payload", {}).get("headers", [])}

def row(msg, email):
    h = headers(msg)
    mid = safe_id(msg["id"])
    labels = set(msg.get("labelIds", []))
    stamp = int(msg.get("internalDate", 0))
    return {"id": mid, "account": email, "from": clean_text(h.get("from"), 250),
            "subject": clean_text(h.get("subject") or "(Ohne Betreff)", 300),
            "date": datetime.fromtimestamp(stamp / 1000, timezone.utc).isoformat(),
            "snippet": clean_text(msg.get("snippet"), 600), "unread": "UNREAD" in labels,
            "important": "IMPORTANT" in labels, "attachment": None, "can_modify": False,
            "url": "https://mail.google.com/mail/u/?" + urlencode({"authuser": email}) + "#all/" + mid}

async def list_account(client, entry, session, folder, query, limit):
    await session.async_ensure_token_valid()
    token = session.token["access_token"]
    labels = [FOLDERS[folder]]
    if folder == "unread":
        labels.append("UNREAD")
    params = [("labelIds", label) for label in labels] + [("maxResults", str(limit))]
    if folder == "trash":
        params.append(("includeSpamTrash", "true"))
    if query:
        params.append(("q", query))
    result = await get_json(client, token, GMAIL + "/messages", params)
    sem = asyncio.Semaphore(5)
    async def fetch(item):
        async with sem:
            mid = safe_id(item["id"])
            msg = await get_json(client, token, GMAIL + "/messages/" + mid,
                                 [("format", "metadata"), ("metadataHeaders", "From"),
                                  ("metadataHeaders", "Subject")])
            return {**row(msg, entry.data["email"]), "can_modify": modify_allowed(entry, session)}
    records = await asyncio.gather(*(fetch(x) for x in result.get("messages", [])[:limit]), return_exceptions=True)
    return [x for x in records if isinstance(x, dict)], bool(result.get("nextPageToken")), any(isinstance(x, BaseException) for x in records)

@websocket_api.websocket_command({vol.Required("type"): "jarvis_live/mail_list",
    vol.Optional("account", default="all"): vol.All(str, vol.Length(min=1, max=254)),
    vol.Optional("folder", default="inbox"): vol.In(tuple(FOLDERS)),
    vol.Optional("query", default=""): vol.All(str, vol.Length(max=180)),
    vol.Optional("limit", default=20): vol.All(vol.Coerce(int), vol.Range(min=1, max=30))})
@websocket_api.async_response
async def ws_mail_list(hass, connection, msg):
    account = msg["account"]
    owned = accounts(hass, connection, account)
    if not owned:
        connection.send_error(msg["id"], "unauthorized", "Kein freigegebenes Mailkonto.")
        return
    try:
        async with asyncio.timeout(45):
            client = async_get_clientsession(hass)
            results = await asyncio.gather(*(list_account(client, e, s, msg["folder"], msg["query"], msg["limit"])
                                             for e, s in owned), return_exceptions=True)
        if not still_authorized(hass, connection, owned, account):
            connection.send_error(msg["id"], "unauthorized", "Zugriff geändert.")
            return
        rows, coverage, more = [], [], False
        for (entry, _), result in zip(owned, results):
            ok = not isinstance(result, BaseException)
            if ok:
                items, additional, partial = result
                rows.extend(items)
                more = more or additional
                ok = not partial
            coverage.append({"account": entry.data.get("email", ""), "ok": ok})
        rows.sort(key=lambda x: x["date"], reverse=True)
        more = more or len(rows) > msg["limit"]
        connection.send_result(msg["id"], {"version": 1, "messages": rows[:msg["limit"]],
            "complete": all(x["ok"] for x in coverage), "accounts": coverage, "more": more})
    except Exception:
        connection.send_error(msg["id"], "mail_failed", "Gmail-Abruf fehlgeschlagen; Anmeldung prüfen.")


MAX_ATTACHMENT = 8 * 1024 * 1024

def send_allowed(entry, session):
    return entry.data.get("send_consent") is True and SEND_SCOPE in str(session.token.get("scope", "")).split()

def reply_address(h):
    value = str(h.get("reply-to") or h.get("from") or "")
    addresses = getaddresses([value])
    if len(addresses) != 1:
        return ""
    address = addresses[0][1]
    return address if len(address) <= 254 and re.fullmatch(r"[^@\s<>,;]+@[^@\s<>,;]+\.[^@\s<>,;]+", address) else ""

def attachments_of(message):
    result = []
    for index, part in enumerate(mime_parts(message.get("payload", {}))):
        if part.get("filename"):
            body = part.get("body", {})
            result.append((index, part, {"index": index,
                "name": clean_text(part["filename"], 250),
                "mime": clean_text(part.get("mimeType") or "application/octet-stream", 100),
                "size": body.get("size", 0)}))
    return result

async def part_data(client, token, mid, body, limit):
    if int(body.get("size") or 0) > limit:
        raise ValueError("File too large")
    encoded = body.get("data")
    if encoded is None and body.get("attachmentId"):
        aid = safe_id(body["attachmentId"])
        import json
        raw = await get_bytes(client, token, GMAIL + "/messages/" + mid + "/attachments/" + aid,
                              limit=limit * 2 + 4096)
        encoded = json.loads(raw).get("data")
    if encoded is None:
        if body.get("size") or body.get("attachmentId"):
            raise ValueError("Missing attachment data")
        return b""
    data = decode64(encoded)
    if len(data) > limit:
        raise ValueError("File too large")
    return data

def decode_part(part, data):
    h = {str(x.get("name", "")).lower(): str(x.get("value", "")) for x in part.get("headers", [])}
    match = re.search(r'charset\s*=\s*["\']?([^;"\'\s]+)', h.get("content-type", ""), re.I)
    charset = match.group(1) if match else "utf-8"
    try:
        return data.decode(charset, "replace")
    except (LookupError, UnicodeError):
        return data.decode("utf-8", "replace")

def one_account(hass, connection, msg):
    owned = accounts(hass, connection, msg["account"])
    if msg["account"] == "all" or len(owned) != 1:
        connection.send_error(msg["id"], "unauthorized", "Kein eindeutiges freigegebenes Konto.")
        return []
    return owned

@websocket_api.websocket_command({vol.Required("type"): "jarvis_live/mail_read",
    vol.Required("account"): vol.All(str, vol.Length(min=1, max=254)),
    vol.Required("message_id"): vol.All(str, vol.Length(min=1, max=160))})
@websocket_api.async_response
async def ws_mail_read(hass, connection, msg):
    owned = one_account(hass, connection, msg)
    if not owned:
        return
    entry, session = owned[0]
    try:
        async with asyncio.timeout(35):
            mid = safe_id(msg["message_id"])
            await session.async_ensure_token_valid()
            token = session.token["access_token"]
            client = async_get_clientsession(hass)
            message = await get_json(client, token, GMAIL + "/messages/" + mid, {"format": "full"})
            if message.get("id") != mid:
                raise ValueError("ID mismatch")
            plain, html = [], []
            complete = True
            files = [meta for _, _, meta in attachments_of(message)]
            for part in mime_parts(message.get("payload", {})):
                mime = part.get("mimeType")
                if part.get("filename") or mime not in ("text/plain", "text/html"):
                    continue
                try:
                    data = await part_data(client, token, mid, part.get("body", {}), 1000000)
                    decoded = decode_part(part, data)
                    (plain if mime == "text/plain" else html).append(decoded if mime == "text/plain" else html_text(decoded))
                except Exception:
                    complete = False
            body = "\n".join(plain or html)
            if not body and message.get("snippet"):
                body = message["snippet"]
                complete = False
            if len(body) > 250000:
                complete = False
            h = headers(message)
        if not still_authorized(hass, connection, owned, msg["account"]):
            connection.send_error(msg["id"], "unauthorized", "Zugriff geändert.")
            return
        connection.send_result(msg["id"], {"version": 1, "id": mid,
            "body": clean_text(body, 250000), "to": clean_text(h.get("to"), 500),
            "reply_to": reply_address(h), "can_send": send_allowed(entry, session),
            "attachments": [x["name"] for x in files[:50]], "files": files[:50],
            "complete": complete and len(files) <= 50})
    except Exception:
        connection.send_error(msg["id"], "mail_failed", "Nachricht nicht abrufbar. Öffne sie bei Bedarf in Gmail.")

@websocket_api.websocket_command({vol.Required("type"): "jarvis_live/mail_attachment",
    vol.Required("account"): vol.All(str, vol.Length(min=1, max=254)),
    vol.Required("message_id"): vol.All(str, vol.Length(min=1, max=160)),
    vol.Required("index"): vol.All(int, vol.Range(min=0, max=1000))})
@websocket_api.async_response
async def ws_mail_attachment(hass, connection, msg):
    owned = one_account(hass, connection, msg)
    if not owned:
        return
    entry, session = owned[0]
    try:
        async with asyncio.timeout(45):
            mid = safe_id(msg["message_id"])
            await session.async_ensure_token_valid()
            token = session.token["access_token"]
            client = async_get_clientsession(hass)
            message = await get_json(client, token, GMAIL + "/messages/" + mid, {"format": "full"})
            if message.get("id") != mid:
                raise ValueError("ID mismatch")
            found = next(((part, meta) for index, part, meta in attachments_of(message) if index == msg["index"]), None)
            if not found:
                raise ValueError("Unknown attachment")
            part, meta = found
            if int(meta["size"] or 0) > MAX_ATTACHMENT:
                connection.send_error(msg["id"], "too_large", "Anhang ist größer als 8 MB. Bitte in Gmail öffnen.")
                return
            data = await part_data(client, token, mid, part.get("body", {}), MAX_ATTACHMENT)
        if not still_authorized(hass, connection, owned, msg["account"]):
            connection.send_error(msg["id"], "unauthorized", "Zugriff geändert.")
            return
        connection.send_result(msg["id"], {"version": 1, "id": mid, **meta,
            "data": base64.b64encode(data).decode("ascii")})
    except Exception:
        connection.send_error(msg["id"], "attachment_failed", "Anhang konnte nicht geladen werden. Bitte in Gmail öffnen.")

def reply_message(original, account, expected_to, body):
    h = headers(original)
    target = reply_address(h)
    if not target or target.lower() != expected_to.lower():
        raise ValueError("Recipient changed or ambiguous")
    email = EmailMessage()
    email["From"] = account
    email["To"] = target
    subject = str(h.get("subject") or "").replace("\r", " ").replace("\n", " ")[:900]
    email["Subject"] = subject if subject.lower().startswith("re:") else "Re: " + subject
    msgid = str(h.get("message-id") or "").strip()
    if not re.fullmatch(r"<[^<>\s]+>", msgid):
        raise ValueError("Missing valid Message-ID")
    email["In-Reply-To"] = msgid
    refs = re.findall(r"<[^<>\s]+>", str(h.get("references") or ""))[-20:]
    email["References"] = " ".join(dict.fromkeys([*refs, msgid]))
    email.set_content(body)
    return {"raw": base64.urlsafe_b64encode(email.as_bytes()).decode("ascii").rstrip("="),
            "threadId": safe_id(original["threadId"])}

@websocket_api.websocket_command({vol.Required("type"): "jarvis_live/mail_reply",
    vol.Required("account"): vol.All(str, vol.Length(min=1, max=254)),
    vol.Required("message_id"): vol.All(str, vol.Length(min=1, max=160)),
    vol.Required("to"): vol.All(str, vol.Length(min=3, max=254)),
    vol.Required("body"): vol.All(str, vol.Length(min=1, max=30000)),
    vol.Required("confirm"): True})
@websocket_api.async_response
async def ws_mail_reply(hass, connection, msg):
    owned = one_account(hass, connection, msg)
    if not owned:
        return
    entry, session = owned[0]
    if not entry.data.get("send_consent") or not msg["body"].strip():
        connection.send_error(msg["id"], "send_not_allowed", "Senden ist nicht freigegeben oder die Antwort ist leer.")
        return
    locks = hass.data[DOMAIN].setdefault("mail_send_busy", set())
    key = (entry.entry_id, msg["message_id"])
    if key in locks:
        connection.send_error(msg["id"], "busy", "Diese Antwort wird bereits gesendet.")
        return
    locks.add(key)
    attempted = False
    try:
        async with asyncio.timeout(45):
            mid = safe_id(msg["message_id"])
            await session.async_ensure_token_valid()
            if not send_allowed(entry, session):
                connection.send_error(msg["id"], "send_not_allowed", "Google-Sendefreigabe fehlt.")
                return
            token = session.token["access_token"]
            client = async_get_clientsession(hass)
            original = await get_json(client, token, GMAIL + "/messages/" + mid, {"format": "metadata"})
            if original.get("id") != mid:
                raise ValueError("ID mismatch")
            payload = reply_message(original, entry.data["email"], msg["to"], msg["body"])
            if not still_authorized(hass, connection, owned, msg["account"]) or not send_allowed(entry, session):
                connection.send_error(msg["id"], "unauthorized", "Zugriff geändert.")
                return
            attempted = True
            async with client.post(GMAIL + "/messages/send", json=payload,
                headers={"Authorization": "Bearer " + token}, allow_redirects=False, timeout=20) as response:
                if response.status != 200:
                    connection.send_error(msg["id"], "send_failed", "Gmail hat das Senden nicht bestätigt. Bitte Gesendet prüfen.")
                    return
                result = await response.json()
            sent = safe_id(result["id"])
        connection.send_result(msg["id"], {"version": 1, "sent": True, "id": sent})
    except Exception:
        connection.send_error(msg["id"], "send_uncertain" if attempted else "send_failed",
            "Versand nicht bestätigt. Bitte zuerst Gesendet prüfen; nicht automatisch erneut senden." if attempted else "Antwort konnte nicht vorbereitet werden.")
    finally:
        locks.discard(key)


def modify_allowed(entry, session):
    return entry.data.get("modify_consent") is True and MODIFY_SCOPE in str(session.token.get("scope", "")).split()

@websocket_api.websocket_command({vol.Required("type"): "jarvis_live/mail_action",
    vol.Required("account"): vol.All(str, vol.Length(min=1, max=254)),
    vol.Required("message_id"): vol.All(str, vol.Length(min=1, max=160)),
    vol.Required("action"): vol.In(("trash", "untrash", "archive", "read", "unread", "important", "unimportant")),
    vol.Required("confirm"): True})
@websocket_api.async_response
async def ws_mail_action(hass, connection, msg):
    owned = one_account(hass, connection, msg)
    if not owned:
        return
    entry, session = owned[0]
    if entry.data.get("modify_consent") is not True:
        connection.send_error(msg["id"], "modify_not_allowed", "Bitte zuerst die Google-Freigabe zur Mailverwaltung erteilen.")
        return
    key = (entry.entry_id, msg["message_id"])
    locks = hass.data[DOMAIN].setdefault("mail_action_busy", set())
    if key in locks:
        connection.send_error(msg["id"], "busy", "Diese Nachricht wird bereits bearbeitet.")
        return
    locks.add(key)
    try:
        async with asyncio.timeout(35):
            mid = safe_id(msg["message_id"])
            await session.async_ensure_token_valid()
            if not still_authorized(hass, connection, owned, msg["account"]) or not modify_allowed(entry, session):
                connection.send_error(msg["id"], "modify_not_allowed", "Google-Freigabe zur Mailverwaltung fehlt.")
                return
            action = msg["action"]
            changes = {"archive": {"removeLabelIds": ["INBOX"]},
                       "read": {"removeLabelIds": ["UNREAD"]},
                       "unread": {"addLabelIds": ["UNREAD"]},
                       "important": {"addLabelIds": ["IMPORTANT"]},
                       "unimportant": {"removeLabelIds": ["IMPORTANT"]}}
            endpoint = action if action in ("trash", "untrash") else "modify"
            payload = changes.get(action, {})
            client = async_get_clientsession(hass)
            async with client.post(GMAIL + "/messages/" + mid + "/" + endpoint,
                json=payload, headers={"Authorization": "Bearer " + session.token["access_token"]},
                allow_redirects=False, timeout=20) as response:
                if response.status != 200:
                    connection.send_error(msg["id"], "mail_action_failed", "Gmail hat die Änderung nicht bestätigt.")
                    return
                result = await response.json()
            if result.get("id") != mid:
                raise ValueError("ID mismatch")
            labels = set(result.get("labelIds", []))
            check = {"trash": "TRASH" in labels, "untrash": "TRASH" not in labels,
                     "archive": "INBOX" not in labels, "read": "UNREAD" not in labels,
                     "unread": "UNREAD" in labels, "important": "IMPORTANT" in labels,
                     "unimportant": "IMPORTANT" not in labels}
            if not check[action]:
                raise ValueError("Action not confirmed")
        if not still_authorized(hass, connection, owned, msg["account"]):
            connection.send_error(msg["id"], "unauthorized", "Zugriff geändert.")
            return
        connection.send_result(msg["id"], {"version": 1, "id": mid, "action": action, "ok": True})
    except Exception:
        connection.send_error(msg["id"], "mail_action_uncertain", "Änderung nicht bestätigt. Bitte Postfach aktualisieren.")
    finally:
        locks.discard(key)

def setup_mail(hass):
    websocket_api.async_register_command(hass, ws_mail_action)
    websocket_api.async_register_command(hass, ws_mail_list)
    websocket_api.async_register_command(hass, ws_mail_read)
    websocket_api.async_register_command(hass, ws_mail_attachment)
    websocket_api.async_register_command(hass, ws_mail_reply)
