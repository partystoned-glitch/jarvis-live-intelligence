# JARVIS Live Intelligence

Private, read-only Google research integration for Home Assistant. Backend 0.1.6; WebSocket protocol 1.

**Development preview: do not install until the full repository checks have succeeded and the owner has reviewed the version.** Local unit tests do not establish compatibility with a running Home Assistant installation, real Google OAuth or Gemini.

## Capabilities

The integration accepts bounded research questions in an authenticated, owner-bound Home Assistant session. It searches relevant Gmail messages, calendars and Drive documents, reads supported attachments, and uses Gemini to summarize the evidence with source links. No mail sending, edits, device actions, shell commands, code upload or self-installation are implemented. Search and attachment limits mean results may be incomplete.

## Installation and updates

Home Assistant 2026.11 or later: Settings > Marketplace > Add from link, enter this repository, then install a reviewed version. Marketplace may require a separate GitHub device authorization. Make a full Home Assistant backup before installing. Restart if requested. Later use the native Marketplace update entity and review the version before applying an update. A GitHub release is preferred to an unversioned default-branch commit. This repository is not an official Home Assistant integration.

## Google OAuth and Gemini setup

1. In Google Cloud Console create or select a project and enable Gmail, Google Calendar and Google Drive APIs. Configure the OAuth consent screen and add the intended Google accounts as test users if required. Test-mode refresh tokens for these scopes can expire after seven days.
2. Create an OAuth client of type Web application. Use the redirect URI presented by Home Assistant (typically https://my.home-assistant.io/redirect/oauth).
3. In Home Assistant Settings > Devices & services > Application credentials, add the Google client credentials for JARVIS Live Intelligence. Never post credentials in an issue, chat, source file or dashboard.
4. Add the JARVIS integration. Select your personal, active administrator account, supply a Gemini API key and a model ID available to your API project, and explicitly consent to relevant source content being processed by Gemini. Usage may incur charges. Finish Google sign-in with the three read-only scopes. Repeat for a second account if desired. The existing Google AI integration is not automatically reused.
5. The integration provides WebSocket commands jarvis_live/status and jarvis_live/research. Test status first, then a non-confidential question. Verify answers against source links. Remove/reconnect any account whose credentials expire.

## Optional contact synchronization (0.1.6)

Enable Google People API in the existing Google Cloud OAuth project. In Home Assistant, open the existing JARVIS Live Intelligence account entry and choose Reconfigure. Enable contact synchronization and sign in with the same Google account. Grant the additional contacts.readonly permission. Existing research permissions remain required. No contacts are sent to Gemini by this feature. An hourly sync stores names and postal addresses in private Home Assistant storage (not encrypted at rest by the integration). The owner-only WebSocket status/search/refresh commands expose current results; stale or failed data are not returned by search. Disabling consent removes the local snapshot; Google account-level access can also be revoked in Google account settings. Protect HA backups and use a personal admin account. Google Maps saved-place synchronization is separate and not yet available.

## Privacy and limitations

Only the selected HA administrator may use their connected Google accounts. This is not voice authentication: do not use that account on an unattended shared device. Google and Gemini credentials remain in Home Assistant configuration storage. Protect backups and access to that storage. The integration sends relevant retrieved source contents and selected PDF attachments to Gemini with explicit consent; it does not persist live results itself. The caller and speech provider may process or store returned text. AI-generated answers can be incomplete or incorrect.

The integration limits sources to 24 and total text to 100,000 characters, searches up to three Gmail and Drive queries per account, up to 90 days of calendars, and up to four PDF attachments of at most 2 MB each. Additional search by order or tracking references is bounded. Text, HTML mail, PDF, text and CSV attachments and supported Google Drive exports are included. Office formats are not fully supported. No remote links from mail are opened. Search has a 100-second timeout; there is no automatic retry.

No personal configuration, credentials, mailbox content or private dashboard assets belong in this repository.

## Development

Run `python -m unittest -v test_research test_release test_memory test_geo_sync`. Test data are synthetic. Review the code, CI and release notes before deploying. Real Home Assistant/OAuth/API tests are still required. Use a reviewed release and a backup for rollback rather than arbitrary remote code execution.

References:
- https://developers.home-assistant.io/docs/core/platform/application_credentials/
- https://developers.home-assistant.io/docs/frontend/extending/websocket-api/
- https://developers.google.com/identity/protocols/oauth2/web-server
- https://developers.google.com/workspace/gmail/api/auth/scopes
- https://ai.google.dev/gemini-api/docs/models
- https://contributors.home-assistant.io/marketplace/reference/repository-structure/
