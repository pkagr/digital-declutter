# TODO / roadmap

Ideas and planned work, roughly in priority order. Contributions welcome — open an issue to discuss
before starting anything large.

## Next

- [ ] **Unsubscribe helper:** one click to unsubscribe from the biggest bulk senders (List-Unsubscribe
      mailto/one-click), then trash their old mail.
- [ ] **Auto-label rules:** turn a suggestion or a group into a saved rule ("always label NSDL mail
      *Finance*") applied after each scan.
- [ ] **Rules editor in the UI:** view and edit `rules.toml` (categories, keywords, thresholds) with a live
      preview of how suggestions change.
- [ ] **Scheduled scan:** pick up new mail automatically (e.g. daily) and show what changed since last time.
- [ ] **Undo:** restore the last batch from Trash in one click.

## Moving and saving mail

- [ ] **Open mail from the other account** (read the full message, not just the list).
- [ ] **Move in both directions** (other account → Gmail) and between two non-Gmail accounts.
- [ ] **Gmail labels with sub-labels** shown as a tree on the Move page.
- [ ] **Google Photos / Google Drive** as destinations for photos and attachments, like OneDrive today.
- [ ] **Write "date taken"** into photos that have none (e.g. a camera with an unset clock), optionally.

## More sources

- [ ] **Generic IMAP and Outlook.com as cleanup sources** (not only as destinations).
- [ ] **Google Drive:** biggest files, duplicates, old shared files.
- [ ] **Photos and videos:** duplicates and near-duplicates, large videos, screenshots, in Google Photos
      exports and local folders.

## Packaging and quality

- [ ] Publish to PyPI (`pipx install digital-declutter`).
- [ ] Desktop launcher (menu-bar / tray icon that starts the UI).
- [ ] Windows and Linux CI runs; browser tests for drag and drop.
- [ ] Translations.

## Done recently

See [CHANGELOG.md](CHANGELOG.md) and [docs/FEATURES.md](docs/FEATURES.md).
