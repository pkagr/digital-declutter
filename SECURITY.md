# Security policy

digital-declutter runs locally and handles access to your mailbox, so security reports are very welcome.

## Reporting a vulnerability

Please **do not open a public issue**. Use GitHub's private
[security advisory form](https://github.com/pkagr/digital-declutter/security/advisories/new) instead.
We aim to reply within 7 days.

## Design notes

- The web UI binds to `127.0.0.1`, rejects non-localhost `Host` headers, requires a per-launch CSRF
  token for every state change, and sets a strict Content-Security-Policy, `X-Frame-Options: DENY`
  and `Cache-Control: no-store`.
- Secrets (`credentials.json`, OAuth tokens, `.env`) and the metadata cache are written with
  owner-only permissions in the data folder (`~/.digital-declutter` by default).
- Google read-only and modify access use separate tokens. Cleanup actions are reversible (labels,
  moving to Trash). The only permanent action, Empty Trash, works on Gmail's Trash folder alone.
- Opened messages are shown in a sandboxed iframe with a strict CSP (no scripts, remote images blocked
  by default); only images and PDFs are served inline, everything else as a download.
- Outgoing Google API requests carry an `X-From: digital-declutter` header.
