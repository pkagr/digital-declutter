"""Rule-based suggestions: what kind of mail a sender sends, and whether to delete, keep or review it.

The rules live in a data file (data/rules.toml), so they can be read, changed and extended without
touching code: put your own rules.toml in the data folder and it is applied on top of the built-in one
(see the comments in that file). Every suggestion carries its reason, and nothing is acted on without
the user's review and confirmation.
"""
from __future__ import annotations

import hashlib
import re
import sqlite3
import sys
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path

from . import store

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover
    import tomli as tomllib

SUGGESTIONS = ("keep", "review", "delete")
SETTINGS = {"bulk_share_for_delete", "min_mails_for_delete", "unsubscribe_min_mails_for_delete",
            "important_share_for_keep", "important_hits_for_review"}
USER_RULES = "rules.toml"


class RulesError(ValueError):
    """A rules file has a mistake; the message says which file and what."""


@dataclass
class Category:
    name: str
    senders: re.Pattern
    suggest: str = ""  # "", or one of SUGGESTIONS
    reason: str = ""


@dataclass
class Rules:
    settings: dict
    personal_domains: set[str]
    important: re.Pattern | None
    categories: list[Category] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)
    fingerprint: str = ""  # changes when the important-subject patterns change


def _compile(patterns: list, where: str) -> re.Pattern | None:
    if not patterns:
        return None
    if not all(isinstance(p, str) and p for p in patterns):
        raise RulesError(f"{where}: patterns must be non-empty strings")
    try:
        return re.compile("|".join(f"(?:{p})" for p in patterns), re.I)
    except re.error as exc:
        raise RulesError(f"{where}: bad pattern ({exc})") from exc


def _read(text: str, source: str) -> dict:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise RulesError(f"{source}: {exc}") from exc


def load_rules(home: Path | None = None) -> Rules:
    """The built-in rules, with <home>/rules.toml (if any) applied on top."""
    base = _read(resources.files("declutter").joinpath("data/rules.toml").read_text(encoding="utf-8"),
                 "built-in rules")
    layers = [(base, "built-in")]
    user_path = home / USER_RULES if home else None
    if user_path and user_path.exists():
        layers.insert(0, (_read(user_path.read_text(encoding="utf-8"), str(user_path)), str(user_path)))

    settings: dict = {}
    domains: set[str] = set()
    important: list[str] = []
    categories: list[Category] = []
    for layer, source in reversed(layers):  # built-in first, so the user's settings win
        for key, value in layer.get("settings", {}).items():
            if key not in SETTINGS or isinstance(value, bool) or not isinstance(value, int | float):
                raise RulesError(f"{source}: unknown or non-numeric setting {key!r}")
            settings[key] = value
    for layer, source in layers:  # the user's categories are checked first
        domains.update(d.lower() for d in layer.get("personal_domains", []))
        important += layer.get("important_subjects", [])
        for i, cat in enumerate(layer.get("category", [])):
            where = f"{source}: category {cat.get('name') or i + 1}"
            if not cat.get("name") or not cat.get("senders"):
                raise RulesError(f"{where}: needs a name and a list of sender patterns")
            if cat.get("suggest", "") not in ("", *SUGGESTIONS):
                raise RulesError(f"{where}: suggest must be one of {', '.join(SUGGESTIONS)} (or left out)")
            categories.append(Category(cat["name"], _compile(cat["senders"], where), cat.get("suggest", ""),
                                       cat.get("reason", "")))
    fingerprint = hashlib.sha256("\n".join(important).encode()).hexdigest()[:16]
    return Rules(settings, domains, _compile(important, "important_subjects"), categories,
                 [src for _, src in layers], fingerprint)


_rules: Rules | None = None


def rules() -> Rules:
    global _rules
    if _rules is None:
        _rules = load_rules()
    return _rules


def use_rules(home: Path | None) -> Rules:
    """Load the rules for a data folder (built-in + its rules.toml) and use them from now on."""
    global _rules
    _rules = load_rules(home)
    return _rules


def important_subject(subject: str | None) -> int:
    pattern = rules().important
    return 1 if subject and pattern and pattern.search(subject) else 0


def category(group: dict) -> Category | None:
    """The first category whose sender patterns match the group's address or display name."""
    text = f"{group['key']} {group.get('name') or ''}"
    return next((c for c in rules().categories if c.senders.search(text)), None)


def classify(group: dict) -> tuple[str, str]:
    """Return (suggestion, reason) for a sender or domain group from store.groups()."""
    r, s = rules(), rules().settings
    domain = group["key"].rsplit("@", 1)[-1]
    count, bulk = group["count"], group["bulk"]
    if group["starred"]:
        return "keep", f"{group['starred']} starred message(s)"
    cat = category(group)
    if cat and cat.suggest:
        return cat.suggest, cat.reason or cat.name
    hits = group.get("important_hits", 0)
    if count and hits / count >= s["important_share_for_keep"]:
        return "keep", f"{hits / count:.0%} of subjects look like statements, receipts or confirmations"
    if domain in r.personal_domains:
        return "review", "personal address; may be real conversations or a mailing list"
    if hits >= s["important_hits_for_review"]:
        return "review", f"{hits} subjects look like statements, receipts or confirmations"
    if count >= s["min_mails_for_delete"] and bulk / count >= s["bulk_share_for_delete"]:
        return "delete", f"{bulk / count:.0%} Promotions/Social" + (", has unsubscribe" if group["unsub"] else "")
    if group["unsub"] and count >= s["unsubscribe_min_mails_for_delete"]:
        return "delete", "bulk mail with an unsubscribe link"
    return "review", "mixed or low-volume"


def annotate(group: dict) -> dict:
    """Add suggestion, reason and category (kind of mail) to a group, in place."""
    group["suggestion"], group["reason"] = classify(group)
    cat = category(group)
    group["category"] = cat.name if cat else ""
    return group


def suggestions(conn: sqlite3.Connection, by: str = "sender", limit: int = 300,
                only: str = "") -> list[dict]:
    out = []
    for g in store.groups(conn, by=by, sort="size", limit=limit):
        annotate(g)
        if not only or g["suggestion"] == only:
            out.append(g)
    return out
