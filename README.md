# digital-declutter

**Free up space in Gmail — safely, on your own computer.** digital-declutter scans your mailbox, shows
what is taking the space, suggests what to clean up (and explains why), and moves nothing until you
review and confirm. Drag a mail, a conversation, a label or a sender onto a OneDrive folder: the
attachments are uploaded and replaced in the mail with inline links, so the conversation stays in Gmail
while the space is freed. It can also move mail you want to keep to another account (Hotmail, Yahoo,
iCloud…) and save the photos buried in old mail to a zip or a OneDrive album.

![Suggestions](docs/screenshots/suggestions.png)

- **Fast:** scans ~100,000 mails in minutes; you can start cleaning while it runs.
- **Explainable:** every suggestion says why (“92% Promotions, has unsubscribe”, “looks like a bank”).
  The rules are a text file you can extend.
- **Keep the mail, lose the weight:** big attachments go to OneDrive; the mail keeps a link to each file.
- **Safe:** review before anything changes, Trash first (recoverable 30 days), starred mail never touched.
- **Private:** runs on `127.0.0.1`; your data stays in one folder on your computer.

All features: [docs/FEATURES.md](docs/FEATURES.md) · What's next: [TODO.md](TODO.md)

| Get started | Move to another account | Groups |
|---|---|---|
| ![Get started](docs/screenshots/setup.png) | ![Move](docs/screenshots/move.png) | ![Groups](docs/screenshots/groups.png) |

## What you need

| | Needed for | |
|---|---|---|
| Python 3.10+ | running the app | required |
| A **Google sign-in file** (your own free Google Cloud "Desktop app" client) | reading and cleaning up Gmail | required |
| A **Gmail app password** | fast scan, Empty Trash, moving mail to another account | strongly recommended |
| A **Microsoft app ID** or another account's app password | moving mail to Hotmail/Outlook.com or another mailbox, OneDrive | optional |

The app's **Get started** page walks you through each one with direct links; the steps are also below.

## Install

```bash
git clone https://github.com/pkagr/digital-declutter.git
cd digital-declutter
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -e ".[outlook]"        # [outlook] adds Microsoft sign-in (Hotmail, OneDrive); optional
```

Try it first without connecting anything:

```bash
declutter --home /tmp/declutter-demo demo    # creates a synthetic mailbox
declutter --home /tmp/declutter-demo ui      # opens http://127.0.0.1:8765
```

## First run

```bash
declutter ui
```

Your browser opens <http://127.0.0.1:8765> on **Get started**, which shows what access is needed and why,
and these steps:

1. **Google sign-in file** (about 5 minutes)
   1. [Create a Google Cloud project](https://console.cloud.google.com/projectcreate) (any name, e.g. `declutter`).
   2. [Enable the Gmail API](https://console.cloud.google.com/apis/library/gmail.googleapis.com).
   3. [Google Auth Platform](https://console.cloud.google.com/auth/overview) → *Get started*: audience
      **External**; then *Audience → Test users* → add your own Gmail address. Leave it in *Testing*.
   4. [Clients](https://console.cloud.google.com/auth/clients) → *Create client* → **Desktop app** →
      *Download JSON*. You get `client_secret_….json` in Downloads.
   5. On Get started, **choose that file as it is** — no renaming or moving needed; the app keeps a private
      copy as `credentials.json` in its data folder.
2. **Gmail app password** (2 minutes): turn on [2-Step Verification](https://myaccount.google.com/signinoptions/twosv),
   create an [app password](https://myaccount.google.com/apppasswords), paste it with your address and click
   *Save and test*. (If IMAP is off: Gmail → Settings → Forwarding and POP/IMAP → Enable IMAP.)
3. **Scan:** click *Start scan* on the same page. The first time, a browser tab asks you to sign in to
   Google and warns the app "isn't verified" — it is your own app, so choose *Continue*.

When the scan has run, the app opens on **Suggestions** from then on.

### Starting and stopping

`declutter ui` runs in the terminal until you press Ctrl-C. To run it in the background instead (it keeps
running after you close the terminal):

```bash
./declutter.sh start      # or: declutter start [--open] [--port 8765]
./declutter.sh status     # address, and the job running right now, if any
./declutter.sh stop       # refuses while a scan/move/upload runs; --force to stop anyway
./declutter.sh restart    # e.g. after git pull
```

If your data folder isn't the default `~/.digital-declutter`, set it once, e.g. in `~/.zshrc`:
`export DECLUTTER_HOME=~/path/to/data`. The log is `ui.log` in the data folder.

## Everyday use

1. **Suggestions** — senders grouped into *delete*, *review* and *keep*, each with a reason and a kind
   (Finance, Shopping, Travel…). Tick rows (click, drag, Shift-click, or quick filters) and choose
   **Move to Trash…**. Check the review (count, size, senders) and confirm.
2. **Overview, Groups, Large mail** — explore by sender, domain, topic, category, year or size, down to
   single mails. Click a subject to read it; ← → steps through the list.
3. **Move to another account** — Gmail on the left, the other account's folders on the right: drag mail
   (or a whole label or sender) onto a folder, then choose *Move* (copy, then Gmail copy to Trash) or
   *Copy only*.
4. **Attachments to OneDrive** — on the Move page, switch the right side to **☁ OneDrive** and drag mail
   (or a label or sender) onto a OneDrive folder. Choose all attachments or only photos and videos, then
   what happens in Gmail: **replace the attachments with OneDrive links** (the mail stays — same sender,
   date, labels and conversation — but the space is freed), keep the mail, or move it to Trash.
5. **Photos** — on a mail, or for many selected mails: *Download all (.zip)* or *☁ Send to OneDrive…* (album).
6. **Free the space** — Gmail counts Trash against your storage until it's emptied (automatically after
   30 days). **Empty Trash…** on the Overview page does it now; it is the only permanent action and asks first.

Long tasks (scans, trashing, moves, uploads) run in the background; keep working while they run.

### Connecting another account

On **Move to another account**, choose the provider and follow the steps shown there:

- **Yahoo, iCloud, AOL, Zoho, Fastmail, another Gmail, any IMAP:** create an app password in that
  account's security settings and paste it in.
- **Outlook.com / Hotmail (and OneDrive):** Microsoft only accepts sign-ins from registered apps, and a
  personal account needs a free Azure directory to register one (otherwise you see `AADSTS50020`):
  1. Sign up at <https://azure.microsoft.com/free> with the Hotmail address (phone and card are only
     identity checks).
  2. [Entra → App registrations](https://entra.microsoft.com/#view/Microsoft_AAD_RegisteredApps/ApplicationsListBlade)
     → *New registration* → **Personal Microsoft accounts only**, no redirect URI.
  3. *Authentication* → **Allow public client flows: Yes** → *Save*.
  4. Paste the **Application (client) ID**, click *Sign in to Microsoft* and enter the code at microsoft.com/link.
     OneDrive asks once more for "access your files" the first time you send photos.

## Customising suggestions

What kind of mail a sender sends, and what to suggest, comes from
[`src/declutter/data/rules.toml`](src/declutter/data/rules.toml). To change it, create `rules.toml` in
your data folder:

```toml
# ~/.digital-declutter/rules.toml — applied on top of the built-in rules
important_subjects = ['quarterly maintenance']   # added to the built-in list

[settings]
min_mails_for_delete = 10                       # replaces the default (5)

[[category]]                                    # your categories are checked first
name = "Housing society"
suggest = "delete"                              # keep | review | delete, or leave out to only tag
reason = "old society notices"
senders = ['my-society', 'residents']         # regular expressions, matched on address and name
```

Restart `declutter ui` to apply. A mistake is reported with the file name.

## Your data

Everything lives in `~/.digital-declutter` (change with `--home` or `DECLUTTER_HOME`), owner-only:

| File | What it is |
|---|---|
| `credentials.json` | your Google sign-in client |
| `token_readonly.json`, `token_modify.json`, `token_outlook.json` | access granted by Google / Microsoft |
| `.env` | Gmail address, app passwords, other-account settings |
| `mail_cache.sqlite` | the scan: sender, subject, size, date, labels (no mail content) |
| `downloads/` | photo zips you asked for |
| `rules.toml` | your own suggestion rules (optional) |

To remove the app's access: Google <https://myaccount.google.com/permissions>, app passwords
<https://myaccount.google.com/apppasswords>, Microsoft <https://account.live.com/consent/Manage>. Then
delete the data folder.

## Safety

- **Trash first.** Cleanup moves mail to Trash (recoverable for 30 days). Only *Empty Trash* deletes for
  good, and only what is already in Trash, after a review and a tick box.
- **Starred mail is never selected** (click **☆ Unstar** first if you do want to delete it); mail Gmail marks *Important* is left out unless you include it,
  and reviews say how many were left out and why.
- **Review freezes the exact mails**; confirming acts on those only, within 15 minutes.
- **Moves copy first**; the Gmail copy goes to Trash only after the other account has it.
- **Local only:** listens on `127.0.0.1`, rejects other host names, CSRF token on every change, strict
  Content-Security-Policy, no analytics or CDN. Mail content is fetched only when you open it and is not stored.

## Command line

Everything in the UI is also available from the terminal:

```bash
declutter scan --imap                                   # fast scan (app password)
declutter scan                                          # Gmail API scan (slow on new projects, resumable)
declutter report --top 30                               # tables + CSVs in <home>/reports
declutter report --sender @example.com                  # drill into a sender or domain
declutter trash --senders-file senders.txt              # dry run (one email or @domain per line)
declutter trash --query "category:promotions older_than:1y" --execute
declutter label --query "from:bank.example older_than:2y" --name Bank --execute
declutter copy-to-outlook --gmail-label Bank --folder Bank --execute
declutter empty-trash                                   # PERMANENT: empties Gmail Trash (asks first)
```

`trash` is a dry run unless you add `--execute`, and then it asks you to type `TRASH`. Starred and
Important mail is excluded unless you add `--include-protected`.

## Troubleshooting

| Problem | Fix |
|---|---|
| The API scan is slow, or `403 rateLimitExceeded` | New Cloud projects allow about 5 messages per second; the tool paces itself and retries. Use the IMAP scan instead. |
| `IMAP login failed` | Use an *app password*, not your normal password. Check that IMAP is enabled in Gmail settings. |
| "This app isn't verified" | Expected for your own OAuth client in Testing mode. Make sure your address is listed under *Test users*. |
| `AADSTS50020` or "does not exist in tenant" (Azure) | Your browser signed in with a different Microsoft account, or the account has no directory. Use a private window, and create a free directory if needed. |
| A dry run shows 0 messages | The matching mail is marked Important or Starred. The dry run says how many were left out; use *Include Important* on the queue item. |

## Project layout

```
src/declutter/
  data/rules.toml   what kind of mail a sender sends; delete/keep/review rules (extend with your own)
  suggest.py        applies the rules; explains every suggestion
  store.py          SQLite cache, selections, analysis queries
  viewer.py         safe message rendering, attachments, photo dates
  providers/        gmail_api, gmail_imap, other_account (IMAP/Outlook), outlook (Microsoft sign-in), onedrive
  web/              FastAPI + HTMX UI (no build step, no CDN)
  cli.py            the `declutter` command
  demo.py           synthetic mailbox and pretend second account
```

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) and [TODO.md](TODO.md). Security reports: [SECURITY.md](SECURITY.md).

## License

[MIT](LICENSE). Bundles [htmx](https://htmx.org) (0BSD).
