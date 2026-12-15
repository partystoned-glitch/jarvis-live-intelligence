"""Owner-bound Google OAuth and explicit model-data consent."""
import logging
import re
import voluptuous as vol
from homeassistant.helpers import config_entry_oauth2_flow, selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from .const import DOMAIN, SCOPES, DEFAULT_MODEL, SEND_SCOPE, MODIFY_SCOPE
from .geo_sync import CONTACT_SCOPE
from homeassistant.config_entries import SOURCE_REAUTH, SOURCE_RECONFIGURE

_LOGGER = logging.getLogger(__name__)

class OAuth2FlowHandler(config_entry_oauth2_flow.AbstractOAuth2FlowHandler, domain=DOMAIN):
    DOMAIN = DOMAIN
    VERSION = 1
    _settings = None

    @property
    def logger(self):
        return _LOGGER

    @property
    def extra_authorize_data(self):
        scopes = SCOPES | ({CONTACT_SCOPE} if self._settings and self._settings.get("contacts_consent") else set())
        if self._settings and self._settings.get("send_consent"):
            scopes = scopes | {SEND_SCOPE}
        if self._settings and self._settings.get("modify_consent"):
            scopes = scopes | {MODIFY_SCOPE}
        return {"scope": " ".join(sorted(scopes)), "access_type": "offline", "prompt": "consent select_account"}

    async def async_step_user(self, user_input=None):
        return await self.async_step_owner(user_input)

    async def async_step_reconfigure(self, user_input=None):
        entry = self._get_reconfigure_entry()
        if user_input is None:
            return self.async_show_form(step_id="reconfigure", data_schema=vol.Schema({
                vol.Required("contacts_consent", default=entry.data.get("contacts_consent", False)): bool,
                vol.Required("send_consent", default=entry.data.get("send_consent", False)): bool,
                vol.Required("modify_consent", default=entry.data.get("modify_consent", False)): bool,
            }))
        return await self._renew_entry(entry, user_input["contacts_consent"] is True, user_input.get("send_consent") is True, user_input.get("modify_consent") is True)

    async def async_step_reauth(self, entry_data):
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input=None):
        if user_input is None:
            return self.async_show_form(step_id="reauth_confirm", data_schema=vol.Schema({}))
        entry = self._get_reauth_entry()
        return await self._renew_entry(entry, entry.data.get("contacts_consent") is True, entry.data.get("send_consent") is True, entry.data.get("modify_consent") is True)

    async def _renew_entry(self, entry, contacts_consent, send_consent=False, modify_consent=False):
        owner = await self.hass.auth.async_get_user(entry.data.get("owner", ""))
        if not owner or not owner.is_active or not owner.is_admin or owner.system_generated or entry.data.get("consent") is not True:
            return self.async_abort(reason="consent_required")
        self._settings = {"owner": owner.id, "gemini_key": entry.data["gemini_key"], "model": entry.data["model"], "consent": True, "contacts_consent": contacts_consent, "send_consent": send_consent, "modify_consent": modify_consent}
        return await super().async_step_user()

    async def async_step_owner(self, user_input=None):
        users = {u.id: u.name or u.id for u in await self.hass.auth.async_get_users()
                 if u.is_admin and u.is_active and not u.system_generated}
        if not users:
            return self.async_abort(reason="no_owner")
        errors = {}
        if user_input is not None:
            owner = user_input.get("owner")
            key = str(user_input.get("gemini_key", "")).strip()
            model = str(user_input.get("model", "")).strip()
            if owner not in users or not user_input.get("consent"):
                errors["base"] = "consent_required"
            elif not key or not re.fullmatch(r"gemini-[a-zA-Z0-9._-]{1,70}", model):
                errors["base"] = "invalid_model"
            else:
                self._settings = {"owner": owner, "gemini_key": key, "model": model, "consent": True, "contacts_consent": user_input.get("contacts_consent") is True, "send_consent": user_input.get("send_consent") is True, "modify_consent": user_input.get("modify_consent") is True}
                return await super().async_step_user()
        return self.async_show_form(step_id="owner", data_schema=vol.Schema({
            vol.Required("owner"): vol.In(users),
            vol.Required("gemini_key"): selector.TextSelector(selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)),
            vol.Required("model", default=DEFAULT_MODEL): str,
            vol.Required("consent", default=False): bool,
            vol.Optional("contacts_consent", default=False): bool,
            vol.Optional("send_consent", default=False): bool,
            vol.Optional("modify_consent", default=False): bool,
        }), errors=errors)

    async def async_oauth_create_entry(self, data):
        if not self._settings:
            return self.async_abort(reason="consent_required")
        token = data.get("token", {})
        required = SCOPES | ({CONTACT_SCOPE} if self._settings.get("contacts_consent") else set())
        if self._settings.get("send_consent"):
            required = required | {SEND_SCOPE}
        if self._settings.get("modify_consent"):
            required = required | {MODIFY_SCOPE}
        if not required.issubset(set(str(token.get("scope", "")).split())) or not token.get("refresh_token"):
            return self.async_abort(reason="incomplete_scopes")
        try:
            async with async_get_clientsession(self.hass).get(
                "https://gmail.googleapis.com/gmail/v1/users/me/profile",
                headers={"Authorization": "Bearer " + token["access_token"]},
                allow_redirects=False, timeout=15,
            ) as response:
                if response.status != 200:
                    return self.async_abort(reason="cannot_connect")
                email = (await response.json()).get("emailAddress", "")
        except Exception:
            return self.async_abort(reason="cannot_connect")
        if not email or "@" not in email:
            return self.async_abort(reason="cannot_connect")
        await self.async_set_unique_id(email.lower())
        if self.source in (SOURCE_REAUTH, SOURCE_RECONFIGURE):
            entry = self._get_reauth_entry() if self.source == SOURCE_REAUTH else self._get_reconfigure_entry()
            self._abort_if_unique_id_mismatch()
            if email.lower() != str(entry.data.get("email", "")).lower():
                return self.async_abort(reason="unique_id_mismatch")
            return self.async_update_reload_and_abort(entry, data_updates={**data, **self._settings, "email": email})
        self._abort_if_unique_id_configured()
        return self.async_create_entry(title=email, data={**data, **self._settings, "email": email})
