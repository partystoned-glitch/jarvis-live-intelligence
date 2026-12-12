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

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

async def async_setup(hass, config):
    hass.data.setdefault(DOMAIN, {"entries": {}, "busy": set(), "last": {}})
    websocket_api.async_register_command(hass, ws_status)
    websocket_api.async_register_command(hass, ws_research)
    return True

async def async_setup_entry(hass, entry):
    impl = await config_entry_oauth2_flow.async_get_config_entry_implementation(hass, entry)
    session = config_entry_oauth2_flow.OAuth2Session(hass, entry, impl)
    hass.data[DOMAIN]["entries"][entry.entry_id] = (entry, session)
    return True

async def async_unload_entry(hass, entry):
    hass.data[DOMAIN]["entries"].pop(entry.entry_id, None)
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

@websocket_api.websocket_command({vol.Required("type"): "jarvis_live/research", vol.Required("query"): vol.All(str, vol.Length(min=1, max=1200))})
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
                    accounts.append((entry.data, session.token["access_token"]))
                except Exception:
                    warnings.append("Mindestens ein Google-Konto konnte nicht angemeldet werden.")
            if not accounts:
                raise ResearchError("Keines der verknüpften Google-Konten ist erreichbar. Anmeldung prüfen.")
            result = await research(async_get_clientsession(hass), accounts, msg["query"])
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
