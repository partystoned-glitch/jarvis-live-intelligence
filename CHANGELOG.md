# Changelog

## 0.1.1 - Build 102

- Prepared versioned repository and native Home Assistant Marketplace installation/update workflow.
- Added backend version to authenticated status response (protocol v1 unchanged).
- Replaced order-related test identifiers with synthetic fixtures.
- Retained read-only Google OAuth scopes and explicit Gemini consent. No generic remote execution, self-install or update endpoint.
- Local tests only; actual Marketplace installation, OAuth and live API calls remain unverified.

## 0.1.0 - Build 101

- Read-only research backend for Google Gmail, Calendar, Drive and relevant attachments.
- Owner-bound authenticated WebSocket status/research interface and bounded evidence gathering.
