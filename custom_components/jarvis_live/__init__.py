"""Private WebSocket commands; no general-purpose proxy or HA actions."""
import asyncio
import time
import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.core import callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import config_entry_oauth2_flow
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from .const import DOMAIN, BACKEND_VERSION
from .research import research, ResearchError
from .memory import Memory, AsyncMemory, digest
from .geo_runtime import ContactsRuntime, authorized, remove_contacts
from .mail_runtime import setup_mail

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

async def async_setup(hass, config):
    hass.data.setdefault(DOMAIN, {"entries": {}, "busy": set(), "last": {}, "contacts": {}})
    setup_mail(hass)
    websocket_api.async_register_command(hass, ws_status)
    websocket_api.async_register_command(hass, ws_research)
    websocket_api.async_register_command(hass, ws_memory_status)
    websocket_api.async_register_command(hass, ws_memory_search)
    websocket_api.async_register_command(hass, ws_memory_clear)
    websocket_api.async_register_command(hass, ws_contacts_status)
    websocket_api.async_register_command(hass, ws_contacts_search)
    websocket_api.async_register_command(hass, ws_contacts_refresh)
    return True

async def async_setup_entry(hass, entry):
    impl = await config_entry_oauth2_flow.async_get_config_entry_implementation(hass, entry)
    session = config_entry_oauth2_flow.OAuth2Session(hass, entry, impl)
    hass.data[DOMAIN]["entries"][entry.entry_id] = (entry, session)
    if authorized(entry):
        runtime = ContactsRuntime(hass, entry, session)
        hass.data[DOMAIN]["contacts"][entry.entry_id] = runtime
        await runtime.start()
    else:
        await remove_contacts(hass, entry)
    return True

async def async_unload_entry(hass, entry):
    hass.data[DOMAIN]["entries"].pop(entry.entry_id, None)
    runtime = hass.data[DOMAIN]["contacts"].pop(entry.entry_id, None)
    if runtime:
        await runtime.stop()
    return True

def owned(hass, connection):
    user = connection.user
    if not user.is_admin or not user.is_active:
        return []
    return [(e, s) for e, s in hass.data[DOMAIN]["entries"].values()
            if e.data.get("owner") == user.id and e.data.get("consent") is True and e.data.get("gemini_key")]

@websocket_api.websocket_command({vol.Required("type"): "jarvis_live/status"})
@callback
def ws_status(hass, connection, msg):
    entries = owned(hass, connection)
    connection.send_result(msg["id"], {"version": 1, "backend_version": BACKEND_VERSION, "ready": bool(entries), "accounts": len(entries), "read_only": True})

def memory_for(hass, owner, entries):
    scope = digest("|".join(sorted(e.entry_id+":"+e.data.get("email","") for e,_ in entries)))
    path = hass.config.path(".storage","jarvis_memory_"+digest(owner)+".sqlite")
    return AsyncMemory(hass,Memory(path,scope))

async def async_remove_entry(hass, entry):
    await remove_contacts(hass, entry)
    owner = entry.data.get("owner")
    if owner:
        mem = memory_for(hass,owner,[])
        await mem.call("clear")

@websocket_api.websocket_command({vol.Required("type"): "jarvis_live/memory_status"})
@websocket_api.async_response
async def ws_memory_status(hass, connection, msg):
    entries = owned(hass,connection)
    if not entries:
        connection.send_error(msg["id"],"unauthorized","Persönlicher Zugriff nicht eingerichtet.")
        return
    mem = memory_for(hass,connection.user.id,entries)
    await mem.call("prepare")
    result = await mem.call("status")
    if result is None:
        connection.send_error(msg["id"],"memory_failed","Lokaler Index nicht verfügbar.")
        return
    if {e.entry_id for e,_ in entries} != {e.entry_id for e,_ in owned(hass,connection)}:
        connection.send_error(msg["id"],"unauthorized","Zugriff geändert.")
        return
    connection.send_result(msg["id"],{"version":1,**result})

@websocket_api.websocket_command({vol.Required("type"): "jarvis_live/memory_search",vol.Required("query"):vol.All(str,vol.Length(min=1,max=160))})
@websocket_api.async_response
async def ws_memory_search(hass, connection, msg):
    entries = owned(hass,connection)
    if not entries:
        connection.send_error(msg["id"],"unauthorized","Persönlicher Zugriff nicht eingerichtet.")
        return
    mem = memory_for(hass,connection.user.id,entries)
    rows = await mem.call("search",msg["query"])
    if rows is None or {e.entry_id for e,_ in entries} != {e.entry_id for e,_ in owned(hass,connection)}:
        connection.send_error(msg["id"],"memory_failed","Index nicht verfügbar oder Zugriff geändert.")
        return
    connection.send_result(msg["id"],{"version":1,"sources":rows,"notice":"Lokale Indexeinträge, nicht live auf Änderungen oder Löschung geprüft."})

@websocket_api.websocket_command({vol.Required("type"): "jarvis_live/memory_clear",vol.Required("confirm"):True})
@websocket_api.async_response
async def ws_memory_clear(hass, connection, msg):
    entries = owned(hass,connection)
    if not entries:
        connection.send_error(msg["id"],"unauthorized","Persönlicher Zugriff nicht eingerichtet.")
        return
    state=hass.data[DOMAIN]
    owner=connection.user.id
    if owner in state["busy"]:
        connection.send_error(msg["id"],"busy","Recherche läuft. Danach erneut versuchen.")
        return
    state["busy"].add(owner)
    try:
        mem=memory_for(hass,owner,entries)
        await mem.call("clear")
        status=await mem.call("status")
        if status is None or status["indexed"] or status["cached_answers"]:
            connection.send_error(msg["id"],"memory_failed","Löschen nicht bestätigt.")
        else:
            connection.send_result(msg["id"],{"version":1,"cleared":True})
    finally:
        state["busy"].discard(owner)

@websocket_api.websocket_command({vol.Required("type"): "jarvis_live/research", vol.Required("query"): vol.All(str, vol.Length(min=1, max=1200)), vol.Optional("refresh", default=False): bool})
@websocket_api.async_response
async def ws_research(hass, connection, msg):
    entries = owned(hass, connection)
    if not entries:
        connection.send_error(msg["id"], "unauthorized", "Persönlicher Zugriff nicht eingerichtet.")
        return
    user_id = connection.user.id
    state = hass.data[DOMAIN]
    now = time.monotonic()
    if user_id in state["busy"] or now - state["last"].get(user_id, -1000) < 5:
        connection.send_error(msg["id"], "busy", "Eine Recherche läuft oder wurde gerade gestartet.")
        return
    state["busy"].add(user_id)
    state["last"][user_id] = now
    try:
        async with asyncio.timeout(100):
            accounts = []
            warnings = []
            for entry, session in entries:
                try:
                    await session.async_ensure_token_valid()
                    accounts.append(({**entry.data, "_entry_id":entry.entry_id}, session.token["access_token"]))
                except Exception:
                    warnings.append("Mindestens ein Google-Konto konnte nicht angemeldet werden.")
            if not accounts:
                raise ResearchError("Keines der verknüpften Google-Konten ist erreichbar. Anmeldung prüfen.")
            mem = None
            if len(accounts) == len(entries):
                mem = memory_for(hass,user_id,entries)
                await mem.call("prepare")
            result = await research(async_get_clientsession(hass), accounts, msg["query"], mem, msg.get("refresh",False))
            result["warnings"] = sorted(set(result.get("warnings", []) + warnings))
            # Recheck access after I/O: removal of an account must not reveal stale private data.
            if {e.entry_id for e, _ in entries} != {e.entry_id for e, _ in owned(hass, connection)}:
                connection.send_error(msg["id"], "unauthorized", "Zugriff während der Recherche geändert.")
                return
            connection.send_result(msg["id"], {"version": 1, **result})
    except TimeoutError:
        connection.send_error(msg["id"], "timeout", "Live-Recherche hat das Zeitlimit erreicht.")
    except ResearchError as exc:
        connection.send_error(msg["id"], "research_failed", str(exc))
    except Exception:
        connection.send_error(msg["id"], "research_failed", "Live-Recherche fehlgeschlagen. Verbindung und Freigaben prüfen.")
    finally:
        state["busy"].discard(user_id)


def contacts_owned(hass, connection):
    return [(e, hass.data[DOMAIN]["contacts"].get(e.entry_id)) for e, _ in owned(hass, connection)]

def contacts_status(hass, connection):
    return [{"account": e.data.get("email", ""), **(r.status() if r and authorized(e) else {"state":"consent_required"})}
            for e, r in contacts_owned(hass, connection)]

@websocket_api.websocket_command({vol.Required("type"): "jarvis_live/contacts_status"})
@callback
def ws_contacts_status(hass, connection, msg):
    if not owned(hass, connection):
        connection.send_error(msg["id"], "unauthorized", "Persönlicher Zugriff nicht eingerichtet.")
        return
    connection.send_result(msg["id"], {"version":1,"accounts":contacts_status(hass,connection)})

@websocket_api.websocket_command({vol.Required("type"): "jarvis_live/contacts_search",vol.Required("query"):vol.All(str,vol.Length(min=1,max=160)),vol.Optional("mode",default="address"):vol.In(("address","name","any"))})
@callback
def ws_contacts_search(hass, connection, msg):
    entries = contacts_owned(hass,connection)
    if not entries:
        connection.send_error(msg["id"],"unauthorized","Persönlicher Zugriff nicht eingerichtet.")
        return
    query = msg["query"].strip()
    if not query:
        connection.send_error(msg["id"],"invalid_query","Bitte einen Namen oder Ort angeben.")
        return
    results = []
    for e, r in entries:
        if r and authorized(e) and r.status()["state"] == "ready":
            results.extend({**x,"account":e.data.get("email","")} for x in r.search(query,msg["mode"]))
    connection.send_result(msg["id"],{"version":1,"matches":results[:100],"total":len(results),
                                      "accounts":contacts_status(hass,connection)})

@websocket_api.websocket_command({vol.Required("type"): "jarvis_live/contacts_refresh"})
@websocket_api.async_response
async def ws_contacts_refresh(hass, connection, msg):
    entries = contacts_owned(hass,connection)
    if not entries:
        connection.send_error(msg["id"],"unauthorized","Persönlicher Zugriff nicht eingerichtet.")
        return
    await asyncio.gather(*(r.refresh() for e,r in entries if r and authorized(e)))
    if {e.entry_id for e,_ in entries} != {e.entry_id for e,_ in contacts_owned(hass,connection)}:
        connection.send_error(msg["id"],"unauthorized","Zugriff geändert.")
        return
    connection.send_result(msg["id"],{"version":1,"accounts":contacts_status(hass,connection)})
