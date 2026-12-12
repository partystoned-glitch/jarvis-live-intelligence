"""Owner-bound Google OAuth and explicit model-data consent."""
import logging
import re
import voluptuous as vol
from homeassistant.helpers import config_entry_oauth2_flow, selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from .const import DOMAIN, SCOPES, DEFAULT_MODEL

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
        return {"scope": " ".join(sorted(SCOPES)), "access_type": "offline", "prompt": "consent select_account"}

    async def async_step_user(self, user_input=None):
        return await self.async_step_owner(user_input)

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
                self._settings = {"owner": owner, "gemini_key": key, "model": model, "consent": True}
                return await super().async_step_user()
        return self.async_show_form(step_id="owner", data_schema=vol.Schema({
            vol.Required("owner"): vol.In(users),
            vol.Required("gemini_key"): selector.TextSelector(selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)),
            vol.Required("model", default=DEFAULT_MODEL): str,
            vol.Required("consent", default=False): bool,
        }), errors=errors)

    async def async_oauth_create_entry(self, data):
        if not self._settings:
            return self.async_abort(reason="consent_required")
        token = data.get("token", {})
        if not SCOPES.issubset(set(str(token.get("scope", "")).split())) or not token.get("refresh_token"):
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
        self._abort_if_unique_id_configured()
        return self.async_create_entry(title=email, data={**data, **self._settings, "email": email})
