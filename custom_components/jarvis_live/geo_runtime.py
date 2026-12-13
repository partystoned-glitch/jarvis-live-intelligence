"""Owner-bound, opt-in contacts scheduler and private Home Assistant storage."""
import asyncio
from datetime import datetime, timedelta, timezone
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from .geo_sync import CONTACT_SCOPE, PEOPLE_URL, sync_contacts, search_addresses
from .memory import digest

INTERVAL = timedelta(hours=1)
MAX_AGE = timedelta(hours=2)

def authorized(entry):
    token = entry.data.get("token", {})
    return entry.data.get("contacts_consent") is True and CONTACT_SCOPE in str(token.get("scope", "")).split()

def store_for(hass, entry):
    return Store(hass, 1, "jarvis_contacts_" + digest(entry.entry_id), private=True, atomic_writes=True)

def utc_now():
    return datetime.now(timezone.utc)

class ContactsRuntime:
    def __init__(self, hass, entry, session):
        self.hass = hass
        self.entry = entry
        self.session = session
        self.store = store_for(hass, entry)
        self.snapshot = {}
        self.lock = asyncio.Lock()
        self.stopped = False
        self.unsubscribe = None
        self.last_attempt = None
        self.error = None
        self.initialized = False

    async def start(self):
        if not authorized(self.entry):
            return
        try:
            self.snapshot = await self.store.async_load() or {}
            self.error = self.snapshot.get("last_error")
        except Exception:
            self.snapshot = {}
            self.error = "Lokaler Kontaktspeicher nicht lesbar."
        self.initialized = True
        self.unsubscribe = async_track_time_interval(self.hass, self.tick, INTERVAL)
        self.hass.async_create_task(self.refresh())

    async def tick(self, _now):
        await self.refresh()

    async def stop(self):
        self.stopped = True
        if self.unsubscribe:
            self.unsubscribe()
            self.unsubscribe = None
        async with self.lock:
            self.snapshot = {}

    async def refresh(self):
        if self.stopped or not self.initialized or not authorized(self.entry):
            return
        if self.lock.locked():
            return
        async with self.lock:
            now = utc_now()
            if self.last_attempt and now - self.last_attempt < timedelta(minutes=2):
                return
            self.last_attempt = now
            try:
                owner = await self.hass.auth.async_get_user(self.entry.data.get("owner", ""))
                if not owner or not owner.is_active or not owner.is_admin:
                    self.error = "Persönliche Administrator-Freigabe fehlt."
                    return
                async with asyncio.timeout(90):
                    await self.session.async_ensure_token_valid()
                    token = self.session.token
                    if "scope" in token and CONTACT_SCOPE not in str(token["scope"]).split():
                        raise PermissionError("Contacts scope revoked")
                    async def get(params):
                        client = async_get_clientsession(self.hass)
                        async with client.get(PEOPLE_URL, params=params,
                                              headers={"Authorization": "Bearer " + token["access_token"]},
                                              allow_redirects=False, timeout=20) as response:
                            if response.status in (401, 403):
                                raise PermissionError("Contacts access denied")
                            return response.status, await response.json()
                    fresh = await sync_contacts(get, self.snapshot)
                if self.stopped or not authorized(self.entry):
                    return
                await self.store.async_save(fresh)
                self.snapshot = fresh
                self.error = None
            except Exception:
                if self.stopped:
                    return
                self.error = "Kontaktabgleich fehlgeschlagen. Google-Freigabe und Verbindung prüfen."
                # Keep the last complete snapshot; never replace it with partial data.
                try:
                    await self.store.async_save({**self.snapshot, "last_error": self.error})
                except Exception:
                    pass

    def status(self):
        if not authorized(self.entry):
            return {"state": "consent_required"}
        at = self.snapshot.get("last_success")
        try:
            age = utc_now() - datetime.fromisoformat(at)
            stale = age > MAX_AGE or age < -timedelta(minutes=1)
        except (TypeError, ValueError):
            stale = True
        state = "error" if self.error else "syncing" if self.lock.locked() else "stale" if at and stale else "ready" if at else "pending"
        return {"state": state, "last_success": at,
                "last_attempt": self.last_attempt.isoformat() if self.last_attempt else None,
                "count": len(self.snapshot.get("rows", {})) if at else None,
                "added": self.snapshot.get("added"), "changed": self.snapshot.get("changed"),
                "deleted": self.snapshot.get("deleted"), "error": self.error}

    def search(self, query, mode="address"):
        # Do not expose old personal data after an unsuccessful or overdue sync.
        if self.stopped or self.status()["state"] != "ready":
            return []
        return search_addresses(self.snapshot.get("rows", {}), query, mode)

async def remove_contacts(hass, entry):
    await store_for(hass, entry).async_remove()
