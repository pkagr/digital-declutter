# Features

Everything digital-declutter can do today. It runs on your own computer as a small web app at
<http://127.0.0.1:8765>; nothing is sent anywhere except to your mail providers.

## Getting started

- **Guided setup page** (the landing page until you're set up): what access is needed and why, then
  step-by-step instructions with direct links for the Google sign-in file, the Gmail app password and
  the first scan. Saving a step tests it and opens the next one.
- **Demo mode** (`declutter demo`): a synthetic mailbox, including a pretend second account, to try
  everything without connecting anything.

## Understanding the mailbox

- **Fast scan:** about 100,000 mails in a few minutes over IMAP, newest first; you can browse and act
  while older mail is still loading. A slower, resumable Gmail API scan works without an app password.
  Only sender, subject, size, date and labels are stored.
- **Overview:** total size, how much the suggestions would free, biggest senders, size by Gmail
  category and by year; every number links to the mails behind it.
- **Groups:** mail grouped by sender, domain or conversation topic, with count, size, date span and
  whether you replied. Filter by category, year or text; sort by size, count or age.
- **Large mail:** the biggest mails and attachments, including ones you sent; attachment names are
  fetched on demand.

## Suggestions

- **Delete / keep / review** for every sender or domain, each with a plain-language reason
  ("92% Promotions/Social, has unsubscribe", "looks like a bank, broker or investment account").
- **Kind of mail:** each sender is tagged with a category (Finance & investments, Shopping & orders,
  Travel, Social, News & newsletters, Bills & utilities, …).
- **Rules in a file, not in code:** categories, keywords and thresholds live in
  [`src/declutter/data/rules.toml`](../src/declutter/data/rules.toml). Add your own `rules.toml` in the
  data folder to add categories, keywords, personal domains or important-subject patterns, or to
  change thresholds; yours are applied first. Mistakes are reported, naming the file, when the app
  starts.
- **Protective defaults:** starred mail is never selected (use **☆ Unstar** on a mail, in the preview, or
  *Unstar all starred* on a sender's page when you do want to clean it up); senders whose subjects look like
  statements, receipts, bookings or medical/legal mail are kept or sent to review.

## Selecting and acting

- **Fast selection:** click, drag across rows, Shift-click a range, or one-click filters (over 5 MB,
  50+ mails, nothing in two years, has unsubscribe). A bar shows the running count and size, and
  selections survive moving between pages.
- **Sort by any column:** click a heading on any table (▲/▼); sizes, counts, dates and year spans sort by
  value. On long lists the page only partly shows, sorting by size, count or date asks the server, so
  nothing is missed.
- **Drill down:** from a sender or domain to its topics and to individual mails.
- **Read before deciding:** open any mail to see its text, pictures (gallery) and attachments, and act
  on that mail, its conversation, its sender or its domain from one panel. Quick preview with ← →
  to step through a list and one key to trash or keep. Remote images (tracking pixels) are blocked
  unless you choose to show them.
- **Review, then one click:** every action first shows exactly which mails it covers (count, size,
  top senders, what was left out and why). Confirming acts on those frozen IDs only, within 15 minutes.
- **Review queue:** collect groups from different pages and confirm them together.
- **Move to Trash, add labels, trash a whole label:** all through the same review. Labels you add show
  up immediately.
- **Empty Trash:** the only permanent action; shows what is in Gmail's Trash and asks first. Works in
  resilient batches for very large Trash folders.

## Background jobs

- Scans, trashing, labelling, moves, downloads and uploads run in the background, one after another;
  you keep working while they run. A banner shows progress, what's next, and a Stop button.
- When a job finishes the page updates in place (rows show "in Trash ✓", "copied ✓", counts refresh) —
  no reloads.

## Moving mail to another account

- **Two panes, drag and drop:** Gmail labels, senders and mails on the left; the other account's folders
  on the right. Drag selected rows, or a whole label or sender, onto a folder; or use a folder's ⇢ button.
- **Move or copy:** *Move* copies each mail (original date and read state kept) and only then puts the
  Gmail copy in Trash; *Copy only* leaves Gmail alone. Starred mail always stays in Gmail too.
  Mails already copied to a folder are never uploaded twice.
- **Browse the other account:** folder counts, the newest mails in a folder, create folders.
- **Providers:** Outlook.com / Hotmail (Microsoft sign-in with your own free app registration — the
  page explains each step), and Yahoo, iCloud, AOL, Zoho, Fastmail, another Gmail or any IMAP server
  with an app password.

## Attachments to OneDrive

- **Drag mail onto a OneDrive folder** (Move page → ☁ OneDrive tab): browse and create OneDrive folders,
  drop selected mails, a whole label or a sender.
- **All attachments or only photos and videos;** uploaded 6 at a time, big files in 10 MB pieces; each
  file dated when the photo was taken or when the mail arrived. Files already uploaded are skipped.
- **Replace attachments with links:** Gmail can't edit a mail, so the app adds a rebuilt copy — same
  headers (sender, recipients, date, subject, Message-ID), labels and conversation — where each uploaded
  attachment is replaced by a note with a link to the file in your OneDrive, then puts the original in
  Trash (recoverable for 30 days). A 7 MB mail typically becomes ~20 KB. Images that are part of the
  mail's design (logos) stay. Starred mail is never changed.
- Or keep the mails as they are, or move them to Trash once all their attachments are in OneDrive.

## Photos and videos

- **One-click zip** of every photo and video in a mail, or across many selected mails or whole senders
  (background job). Files are named and dated by when the photo was taken (else the mail's date), so
  photo apps put them in the right place. Logos and tiny images are skipped.
- **Send to a OneDrive album:** uploads the photos and videos straight to
  `Pictures/From Gmail/<album>` and into an album of that name, dated by when they were taken; no
  duplicates on reruns.

## Privacy and safety

- Listens on `127.0.0.1` only; rejects other host names; CSRF token on every change; strict
  Content-Security-Policy; no analytics, no CDN.
- Mail content is fetched only when you open it, kept briefly in memory, never written to disk (except
  zips you ask for).
- Secrets, tokens, the cache and downloads live in one data folder with owner-only permissions.

## Command line

`declutter scan | report | trash | label | copy-to-outlook | empty-trash | demo | ui` — see the README.
