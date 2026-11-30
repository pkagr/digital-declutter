# Contributing

Thanks for helping! A few ground rules keep this tool safe for people's mailboxes.

## Development setup

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest                      # unit and web tests; no network access needed
ruff check src tests        # lint
declutter --home /tmp/dd-demo demo && declutter --home /tmp/dd-demo ui   # try the UI on fake data
```

## Safety rules for changes

- **No permanent deletion outside Empty Trash.** Do not add `messages.delete`, `batchDelete`, or the
  `https://mail.google.com/` scope. The single permanent action is emptying the Trash folder over IMAP,
  behind its own review and tick box.
- **Review first.** Any new bulk write must go through a review that freezes the selection, plus an explicit confirmation.
- **Starred mail is never selected**, and Important mail is excluded by default.
- **Don't store message bodies or attachments.** Metadata only.
- **Never log secrets or personal data** (passwords, tokens, addresses, subjects).
- **The UI must stay local-only:** bind to 127.0.0.1, keep the Host check, CSRF and CSP. No inline scripts and no CDNs.
- **Add focused tests** for new behaviour; tests must not call real services.

## Adding a provider

Implement the `MailProvider` protocol in `src/declutter/providers/base.py` (list, trash, label) and
a scan that writes rows through `store.store_message`. Keep reads and writes in separate permission
scopes where the provider supports it.

## Pull requests

Keep them small and focused, describe the user-visible change, and update README.md if behaviour
or setup steps change.
