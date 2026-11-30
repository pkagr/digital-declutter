# Changelog

## 0.1.0

First release.

- **Local web UI:** guided *Get started* page (what access is needed and why, then sign-in file, app
  password and first scan), then suggestions, overview, groups and topics, large mail, mail viewer with
  quick preview, review queue, labels and scan. Long tasks run as background jobs; pages update in place.
- **Gmail scans:** IMAP (fast, newest first, browsable while running) or the Gmail API (resumable,
  paced for new Cloud projects).
- **Suggestions from a rules file:** what kind of mail a sender sends and whether to delete, keep or
  review it come from `data/rules.toml`; a `rules.toml` in the data folder extends or overrides it.
- **Trash and labels:** done with Gmail's bulk call (1,000 messages per request), always after a review
  and a one-click confirmation (the command line asks you to type TRASH). Trash a whole label.
- **Attachments to OneDrive:** drag mail onto a OneDrive folder; upload all attachments or only photos
  and videos, then replace them in Gmail with OneDrive links (mail kept, space freed), keep, or trash.
- **Background service:** `declutter start | stop | status | restart` and `./declutter.sh`.
- **Sort by column** on every table (click a heading; server-side for long lists).
- **Unstar:** per mail, in the preview, or all starred mail from a sender, so it can be cleaned up.
- **Empty Trash:** the only permanent action, after a review; resilient for very large Trash folders.
- **Move to another account:** two-pane page; drag Gmail mail (rows, a label or a sender) onto folders of
  Outlook.com / Hotmail (Microsoft sign-in) or any IMAP account with an app password. Move = copy, then
  Gmail copy to Trash; Copy only leaves Gmail alone. No duplicates on reruns.
- **Photos & videos:** one-click zip of every photo and video in a mail, or across many selected mails
  (background job, files named by date).
- **Send to OneDrive:** upload a mail's photos and videos into a OneDrive album, dated by when they were
  taken; no duplicates on reruns. Uploads and Gmail fetches run 6 at a time; album adds are batched.
- **`declutter demo`:** a synthetic mailbox for trying the tool.
