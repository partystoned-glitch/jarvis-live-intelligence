"""Direct, read-only Gmail mailbox endpoints. No model calls or persistent mail cache."""
import asyncio
from datetime import datetime, timezone
from urllib.parse import urlencode

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import DOMAIN
from .research import GMAIL, get_json, safe_id, mime_parts, decode64, html_text, clean_text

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
    return {e.entry_id for e, _ in original} == {e.entry_id for e, _ in accounts(hass, connection, account)}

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
            "important": "IMPORTANT" in labels, "attachment": None,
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
            return row(msg, entry.data["email"])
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

@websocket_api.websocket_command({vol.Required("type"): "jarvis_live/mail_read",
    vol.Required("account"): vol.All(str, vol.Length(min=1, max=254)),
    vol.Required("message_id"): vol.All(str, vol.Length(min=1, max=160))})
@websocket_api.async_response
async def ws_mail_read(hass, connection, msg):
    owned = accounts(hass, connection, msg["account"])
    if len(owned) != 1:
        connection.send_error(msg["id"], "unauthorized", "Kein eindeutiges freigegebenes Konto.")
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
            plain, html, attachments = [], [], []
            complete = True
            for part in mime_parts(message.get("payload", {})):
                body = part.get("body", {})
                filename = part.get("filename")
                if filename:
                    attachments.append(clean_text(filename, 250))
                    continue
                mime = part.get("mimeType")
                if mime not in ("text/plain", "text/html"):
                    continue
                encoded = body.get("data")
                if not encoded and body.get("attachmentId") and body.get("size", 0) <= 500000:
                    try:
                        aid = safe_id(body["attachmentId"])
                        encoded = (await get_json(client, token, GMAIL + "/messages/" + mid + "/attachments/" + aid)).get("data")
                    except Exception:
                        complete = False
                if not encoded:
                    if body.get("size") or body.get("attachmentId"):
                        complete = False
                    continue
                decoded = decode64(encoded).decode("utf-8", "replace")
                (plain if mime == "text/plain" else html).append(decoded if mime == "text/plain" else html_text(decoded))
            body = "\n".join(plain or html)
            if not body and message.get("snippet"):
                body = message["snippet"]
                complete = False
            if len(body) > 50000:
                complete = False
            h = headers(message)
        if not still_authorized(hass, connection, owned, msg["account"]):
            connection.send_error(msg["id"], "unauthorized", "Zugriff geändert.")
            return
        connection.send_result(msg["id"], {"version": 1, "id": mid, "body": clean_text(body, 50000),
            "to": clean_text(h.get("to"), 500), "attachments": attachments[:30],
            "complete": complete and len(attachments) <= 30})
    except Exception:
        connection.send_error(msg["id"], "mail_failed", "Nachricht nicht abrufbar.")

def setup_mail(hass):
    websocket_api.async_register_command(hass, ws_mail_list)
    websocket_api.async_register_command(hass, ws_mail_read)
