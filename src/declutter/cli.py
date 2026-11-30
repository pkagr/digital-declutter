"""Find what fills your cloud storage and clean it up safely. Run `declutter ui` for the web UI."""
from __future__ import annotations

import argparse
import csv
import logging
import sys
from collections.abc import Sequence
from pathlib import Path

from . import __version__, store, suggest
from .config import Settings
from .providers import gmail_imap, outlook
from .providers.base import Stopped
from .providers.gmail_api import SCOPE_MODIFY, SCOPE_READONLY, AuthError, GmailApi
from .util import human_size, load_sender_patterns, save_env

log = logging.getLogger("declutter")
LARGE_SELECTION = 30000


def _progress(message: str, done: int, total: int) -> None:
    text = f"{message}: {done:,}/{total:,}" if total else f"{message}: {done:,}"
    print(f"\r  {text}   ", end="", flush=True)


def cmd_scan(args, settings: Settings, api: GmailApi) -> None:
    conn = store.open_db(settings.db_path)
    if args.imap:
        n = gmail_imap.scan(settings, conn, _progress)
        print(f"\nIMAP scan complete: {n:,} messages cached.")
    else:
        n = api.scan(conn, args.query, args.resume_only, _progress)
        print(f"\nScan complete: {n:,} messages fetched.")
    print("Next: declutter report   or   declutter ui")


def _print_table(settings: Settings, title: str, headers: list[str], rows: list[tuple], csv_name: str,
                 top: int) -> None:
    settings.report_dir.mkdir(exist_ok=True)
    with open(settings.report_dir / csv_name, "w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(headers)
        writer.writerows(rows)
    print(f"\n=== {title}  (full list: {settings.report_dir / csv_name})")
    shown = [tuple(human_size(v) if h == "size" else v for h, v in zip(headers, row, strict=False)) for row in rows]
    widths = [min(max(len(str(x)) for x in col), 60) for col in zip(headers, *shown, strict=False)] if shown else []
    print("  ".join(h.ljust(w) for h, w in zip(headers, widths, strict=False)))
    for row in shown[:top]:
        print("  ".join(str(v)[:w].ljust(w) for v, w in zip(row, widths, strict=False)))


def cmd_report(args, settings: Settings, _api: GmailApi) -> None:
    conn = store.open_db(settings.db_path)
    ov = store.overview(conn)
    if not ov["total"][0]:
        sys.exit("Cache is empty. Run: declutter scan")
    print(f"Cached messages: {ov['total'][0]:,}  total size: {human_size(ov['total'][1])}"
          + (f"  ({ov['pending']:,} not yet fetched - rerun scan)" if ov["pending"] else ""))
    nt = store.NOT_TRASH
    if args.sender:
        rows = conn.execute(f"""SELECT date(internal_ts,'unixepoch'), size, subject, labels FROM messages
            WHERE (sender_email = ? OR domain = ?) AND {nt} ORDER BY size DESC""",
                            (args.sender.lower(), args.sender.lower().lstrip("@"))).fetchall()
        _print_table(settings, f"Messages from {args.sender}", ["date", "size", "subject", "labels"],
                     rows, "sender_detail.csv", args.top)
        return
    for title, order, name in (("Top senders by total size", "SUM(size)", "senders_by_size.csv"),
                               ("Top senders by message count", "COUNT(*)", "senders_by_count.csv")):
        _print_table(settings, title, ["sender", "count", "size", "unsubscribable", "last_date"],
                     conn.execute(f"""SELECT sender_email, COUNT(*), SUM(size), MAX(has_unsub),
                         date(MAX(internal_ts),'unixepoch') FROM messages WHERE {nt}
                         GROUP BY sender_email ORDER BY {order} DESC""").fetchall(), name, args.top)
    _print_table(settings, "Top domains by total size", ["domain", "count", "size", "senders"],
                 conn.execute(f"""SELECT domain, COUNT(*), SUM(size), COUNT(DISTINCT sender_email)
                     FROM messages WHERE {nt} GROUP BY domain ORDER BY SUM(size) DESC""").fetchall(),
                 "domains_by_size.csv", args.top)
    _print_table(settings, "Largest individual messages", ["date", "size", "sender", "subject"],
                 conn.execute(f"""SELECT date(internal_ts,'unixepoch'), size, sender_email, subject
                     FROM messages WHERE {nt} ORDER BY size DESC LIMIT 1000""").fetchall(),
                 "largest_messages.csv", args.top)
    _print_table(settings, "By category / label", ["label", "count", "size"],
                 sorted(((c["label"], c["count"], c["size"]) for c in ov["categories"]), key=lambda r: -r[2]),
                 "categories.csv", args.top)
    _print_table(settings, "By year", ["year", "count", "size"],
                 [(y["year"], y["count"], y["size"]) for y in ov["years"]], "by_year.csv", args.top)


def cmd_trash(args, settings: Settings, api: GmailApi) -> None:
    conn = store.open_db(settings.db_path)
    if args.senders_file:
        emails, domains = load_sender_patterns(Path(args.senders_file))
        ids = store.select_from_patterns(conn, emails, domains, args.older_than_days, args.include_protected)
        desc = f"senders file {Path(args.senders_file).name}"
    else:
        query = args.query if args.include_protected else f"({args.query}) -is:starred -is:important"
        if args.older_than_days is not None:
            query += f" older_than:{args.older_than_days}d"
        print(f"Gmail query: {query}")
        ids = api.list_ids(query, _progress, scope=SCOPE_MODIFY if args.execute else SCOPE_READONLY)
        print()
        desc = f"query {query}"
    if not ids:
        print("Nothing matched.")
        return
    summary = store.summarize_ids(conn, ids) if len(ids) < LARGE_SELECTION else None
    print(f"\nSelected {len(ids):,} messages"
          + (f", ~{human_size(summary['size'])} (from {summary['cached']:,} cached)"
             if summary and summary["cached"] else ""))
    for sender, cnt, size in (summary or {}).get("senders", []):
        print(f"  {cnt:>6,}  {human_size(size):>9}  {sender}")
    if not args.include_protected:
        print("(Starred and Important messages are excluded.)")
    if not args.execute:
        print("\nDRY RUN - nothing changed. Re-run with --execute to move these to Trash.")
        return
    if input(f"\nType TRASH to move {len(ids):,} messages to Trash: ").strip() != "TRASH":
        print("Aborted.")
        return
    moved, failed = api.trash(conn, ids, _progress)
    store.log_action(conn, "trash", desc, moved, summary["size"] if summary else 0, failed)
    print(f"\nDone. {moved:,} moved to Trash" + (f", {failed:,} failed" if failed else "")
          + ". Space is freed once Trash is emptied (automatically after 30 days, or manually).")


def cmd_label(args, settings: Settings, api: GmailApi) -> None:
    ids = api.list_ids(args.query, _progress, scope=SCOPE_MODIFY if args.execute else SCOPE_READONLY)
    print(f"\n{len(ids):,} messages match: {args.query}")
    if not ids or not args.execute:
        if ids:
            print(f"DRY RUN - re-run with --execute to add label '{args.name}'.")
        return
    done = api.add_label(ids, args.name, _progress)
    conn = store.open_db(settings.db_path)
    store.add_label_cached(conn, ids, args.name)
    store.log_action(conn, "label", f"{args.name} <- {args.query}", done, 0, len(ids) - done)
    print(f"\nLabelled {done:,}/{len(ids):,} messages '{args.name}'.")


def cmd_copy_to_outlook(args, settings: Settings, _api: GmailApi) -> None:
    conn = store.open_db(settings.db_path)
    if not args.execute:
        print(f"DRY RUN - would copy Gmail label '{args.gmail_label}' to Outlook folder '{args.folder}'. "
              "Re-run with --execute (Gmail is never changed).")
        return
    copied, skipped = outlook.copy_label(settings, conn, args.gmail_label, args.folder, _progress)
    store.log_action(conn, "copy", f"{args.gmail_label} -> outlook:{args.folder}", copied, 0)
    print(f"\nDone: {copied:,} copied, {skipped:,} were already there. Gmail was not changed.")


def cmd_empty_trash(args, settings: Settings, _api: GmailApi) -> None:
    count = gmail_imap.trash_count(settings)
    if not count:
        print("Gmail Trash is already empty.")
        return
    print(f"Gmail Trash holds {count:,} messages. Emptying it deletes them PERMANENTLY (mail outside Trash "
          "is never touched).")
    if not args.yes and input("Delete them forever? [y/N] ").strip().lower() != "y":
        print("Aborted.")
        return
    conn = store.open_db(settings.db_path)
    n = gmail_imap.empty_trash(settings, conn, _progress)
    store.log_action(conn, "empty-trash", "Permanently deleted everything in Gmail Trash", n, 0)
    print(f"\nDone: {n:,} messages permanently deleted. The space is freed now.")


def cmd_demo(args, settings: Settings, _api: GmailApi) -> None:
    from . import demo

    if settings.db_path.exists() and store.overview(store.open_db(settings.db_path))["total"][0]:
        sys.exit(f"{settings.db_path} already has data; use an empty --home for the demo.")
    n = demo.build(store.open_db(settings.db_path))
    save_env(settings.env_path, {"DEST_KIND": "demo"})  # a pretend second mailbox for the Move page
    print(f"Created a synthetic mailbox with {n:,} messages in {settings.home}.")
    print(f"Next: declutter --home {settings.home} ui")


def cmd_start(args, settings: Settings, _api: GmailApi) -> None:
    from . import service

    started, message = service.start(settings, args.port)
    print(message)
    state = service.read_state(settings)
    if state and args.open:
        import webbrowser
        webbrowser.open(f"http://127.0.0.1:{state['port']}")
    if not started and not state:
        sys.exit(1)


def cmd_stop(args, settings: Settings, _api: GmailApi) -> None:
    from . import service

    stopped, message = service.stop(settings, force=args.force)
    print(message)
    if not stopped and message != "Not running.":
        sys.exit(1)


def cmd_status(args, settings: Settings, _api: GmailApi) -> None:
    from . import service

    print(service.status(settings))


def cmd_restart(args, settings: Settings, _api: GmailApi) -> None:
    from . import service

    state = service.read_state(settings)
    stopped, message = service.stop(settings, force=args.force)
    if state and not stopped:
        sys.exit(message)
    print(service.start(settings, args.port or (state or {}).get("port", 8765))[1])


def cmd_ui(args, settings: Settings, _api: GmailApi) -> None:
    import uvicorn

    from .web.app import create_app

    url = f"http://127.0.0.1:{args.port}"
    print(f"digital-declutter UI on {url}  (local only; Ctrl-C to stop)")
    if not args.no_browser:
        import threading
        import webbrowser
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    uvicorn.run(create_app(settings), host="127.0.0.1", port=args.port, log_level="warning")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="declutter", description=__doc__)
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--home", help="data folder (default: $DECLUTTER_HOME or ~/.digital-declutter)")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("scan", help="cache message metadata locally (read-only)")
    p.add_argument("--imap", action="store_true", help="fast scan over IMAP (needs an app password)")
    p.add_argument("--query", help="limit the API scan with a Gmail search, e.g. 'older_than:1y'")
    p.add_argument("--resume-only", action="store_true", help="API scan: fetch only pending ids")
    p.set_defaults(func=cmd_scan)

    p = sub.add_parser("report", help="print what is using space and write CSVs")
    p.add_argument("--top", type=int, default=25)
    p.add_argument("--sender", help="drill into one sender email or @domain")
    p.set_defaults(func=cmd_report)

    p = sub.add_parser("trash", help="move selected mail to Trash (dry run unless --execute)")
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--senders-file", help="file of emails / @domains (uses the scan cache)")
    src.add_argument("--query", help="Gmail search, e.g. 'category:promotions older_than:1y'")
    p.add_argument("--older-than-days", type=int)
    p.add_argument("--include-protected", action="store_true", help="also include Starred/Important")
    p.add_argument("--execute", action="store_true")
    p.set_defaults(func=cmd_trash)

    p = sub.add_parser("label", help="add a label to messages matching a Gmail search")
    p.add_argument("--query", required=True)
    p.add_argument("--name", required=True)
    p.add_argument("--execute", action="store_true")
    p.set_defaults(func=cmd_label)

    p = sub.add_parser("copy-to-outlook", help="copy a Gmail label's mail into an Outlook.com folder")
    p.add_argument("--gmail-label", required=True)
    p.add_argument("--folder", required=True)
    p.add_argument("--execute", action="store_true")
    p.set_defaults(func=cmd_copy_to_outlook)

    p = sub.add_parser("empty-trash", help="permanently delete everything in Gmail Trash (needs app password)")
    p.add_argument("--yes", action="store_true", help="don't ask for confirmation")
    p.set_defaults(func=cmd_empty_trash)

    p = sub.add_parser("demo", help="fill an empty --home with a synthetic mailbox to try the UI")
    p.set_defaults(func=cmd_demo)

    p = sub.add_parser("start", help="run the web UI in the background (keeps running after you close the terminal)")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--open", action="store_true", help="also open it in your browser")
    p.set_defaults(func=cmd_start)
    p = sub.add_parser("stop", help="stop the background web UI")
    p.add_argument("--force", action="store_true", help="stop even if a job (scan, move, upload) is running")
    p.set_defaults(func=cmd_stop)
    p = sub.add_parser("status", help="is the background web UI running, and on which address")
    p.set_defaults(func=cmd_status)
    p = sub.add_parser("restart", help="stop and start the background web UI (e.g. after an upgrade)")
    p.add_argument("--port", type=int, default=0, help="default: the port it was running on")
    p.add_argument("--force", action="store_true", help="restart even if a job is running")
    p.set_defaults(func=cmd_restart)
    p = sub.add_parser("ui", help="open the local web UI")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--no-browser", action="store_true")
    p.set_defaults(func=cmd_ui)
    return parser


def main(argv: Sequence[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(levelname)s %(message)s")
    settings = Settings.load(args.home)
    try:
        suggest.use_rules(settings.home)
        args.func(args, settings, GmailApi(settings))
    except KeyboardInterrupt:
        print("\nInterrupted. Progress is saved; rerun the same command to continue.")
    except Stopped:
        print("\nStopped.")
    except (AuthError, gmail_imap.ImapError, RuntimeError, ValueError) as exc:
        sys.exit(f"Error: {exc}")


if __name__ == "__main__":
    main()
