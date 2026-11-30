import os

import pytest

from declutter import store, suggest
from declutter.util import load_env, load_sender_patterns, parse_sender, save_env, subject_topic


def test_parse_sender_normalises_and_handles_missing():
    assert parse_sender('"Big Shop" <Deals@Shop.COM>') == ("deals@shop.com", "Big Shop", "shop.com")
    assert parse_sender("") == ("", "", "")


def test_load_sender_patterns(tmp_path):
    f = tmp_path / "s.txt"
    f.write_text("# c\nA@B.com\n@Shop.com  # promo\n\n")
    assert load_sender_patterns(f) == (["a@b.com"], ["shop.com"])
    f.write_text("nonsense\n")
    with pytest.raises(ValueError):
        load_sender_patterns(f)


def test_store_message_marks_fetched_and_unsubscribe(db):
    row = db.execute("SELECT sender_email, has_unsub, labels FROM messages WHERE id='a'").fetchone()
    assert row == ("deals@shop.com", 1, ",INBOX,CATEGORY_PROMOTIONS,")
    assert db.execute("SELECT fetched FROM ids WHERE id='a'").fetchone()[0] == 1


def test_patterns_skip_trash_and_protected_by_default(db):
    assert sorted(store.select_from_patterns(db, ["deals@shop.com"], [], None, False)) == ["a"]
    assert sorted(store.select_from_patterns(db, ["deals@shop.com"], [], None, True)) == ["a", "b", "f"]


def test_patterns_by_domain_and_age(db):
    assert sorted(store.select_from_patterns(db, [], ["shop.com"], 100, False)) == ["a"]


def test_subject_topic_groups_replies_tags_and_numbers():
    assert subject_topic("Re: Fwd: [Club] Big sale 2024") == subject_topic("[Club] Big sale 2025") == "Big sale #"
    assert subject_topic("") == "(no subject)"


def test_select_ids_never_takes_starred_and_important_is_opt_in(db):
    sel = store.Selection(kind="sender", value="deals@shop.com")
    assert sorted(store.select_ids(db, sel)) == ["a"]
    sel.include_important = True
    assert sorted(store.select_ids(db, sel)) == ["a", "f"]  # b is starred, d is already in Trash
    topic = store.Selection(kind="topic", scope="@shop.com", value="Big sale #", include_important=True)
    assert store.select_ids(db, topic) == ["f"]
    ids = store.Selection(kind="ids", ids=["b", "c", "d", "zzz"])
    assert store.select_ids(db, ids) == ["c"]


def test_summarize_and_groups(db):
    s = store.summarize_ids(db, ["a", "c", "missing"])
    assert (s["selected"], s["cached"], s["size"]) == (3, 2, 4000)
    g = {r["key"]: r for r in store.groups(db, by="domain")}
    assert g["shop.com"]["count"] == 4 and g["shop.com"]["starred"] == 1
    assert [t["topic"] for t in store.topics(db, "@shop.com")][0] == "Big sale #"


def test_suggestions_explain_and_protect():
    base = {"key": "promo@shop.com", "name": "", "count": 20, "bulk": 18, "unsub": True, "starred": 0}
    assert suggest.classify(base)[0] == "delete"
    assert suggest.classify({**base, "starred": 1})[0] == "keep"
    assert suggest.classify({**base, "key": "estatement@mybank.com"})[0] == "keep"
    assert suggest.classify({**base, "key": "friend@gmail.com", "unsub": False, "bulk": 0})[0] == "review"
    # Mailing lists from personal addresses and senders of statements/confirmations are never "delete".
    assert suggest.classify({**base, "key": "friend@yahoo.com"})[0] == "review"
    assert suggest.classify({**base, "key": "noreply@broker.example", "important_hits": 10})[0] == "keep"
    assert suggest.classify({**base, "important_hits": 3})[0] == "review"
    assert suggest.important_subject("Tax lot confirmation for your order") == 1
    assert suggest.important_subject("50% off everything") == 0


def test_save_env_is_private_and_keeps_other_lines(tmp_path, monkeypatch):
    for k in ("GMAIL_ADDRESS", "GMAIL_APP_PASSWORD"):
        monkeypatch.delenv(k, raising=False)
    f = tmp_path / ".env"
    f.write_text("# note\nOUTLOOK_ADDRESS=x@y.com\nGMAIL_ADDRESS=old@g.com\n")
    save_env(f, {"GMAIL_ADDRESS": "new@g.com", "GMAIL_APP_PASSWORD": "abcdabcdabcdabcd"})
    assert oct(os.stat(f).st_mode & 0o777) == "0o600"
    assert load_env(f) == {"OUTLOOK_ADDRESS": "x@y.com", "GMAIL_ADDRESS": "new@g.com",
                           "GMAIL_APP_PASSWORD": "abcdabcdabcdabcd"}
    assert f.read_text().startswith("# note\n")
    with pytest.raises(ValueError):
        save_env(f, {"GMAIL_ADDRESS": "a\nEVIL=1"})


def test_excluded_counts_explain_what_a_selection_leaves_out(db):
    sel = store.Selection(kind="sender", value="deals@shop.com")
    assert store.excluded_counts(db, sel) == {"important": 1, "starred": 1}


def test_user_rules_file_extends_and_overrides_the_built_in_rules(tmp_path):
    import pytest
    (tmp_path / "rules.toml").write_text('''
important_subjects = ['quarterly maintenance']
[settings]
min_mails_for_delete = 50
[[category]]
name = "Housing society"
suggest = "delete"
reason = "old society notices"
senders = ['my-society']
''')
    try:
        r = suggest.use_rules(tmp_path)
        assert r.categories[0].name == "Housing society" and r.settings["min_mails_for_delete"] == 50
        base = {"key": "notify@my-society.example", "name": "", "count": 3, "bulk": 0, "unsub": False, "starred": 0}
        assert suggest.annotate(dict(base))["suggestion"] == "delete"
        assert suggest.annotate(dict(base))["category"] == "Housing society"
        promo = {"key": "promo@shop.com", "name": "", "count": 20, "bulk": 18, "unsub": False, "starred": 0}
        assert suggest.classify(promo)[0] == "review"  # 20 < the raised minimum of 50
        assert suggest.important_subject("Quarterly maintenance due") == 1
        assert suggest.important_subject("Your statement") == 1  # built-in patterns still apply
        (tmp_path / "rules.toml").write_text('[[category]]\nname = "x"\nsuggest = "burn"\nsenders = ["a"]\n')
        with pytest.raises(suggest.RulesError, match="rules.toml: category x: suggest must be"):
            suggest.use_rules(tmp_path)
    finally:
        suggest.use_rules(None)


def test_relink_swaps_exactly_the_named_parts_even_when_nested():
    import email
    from email.message import EmailMessage

    from declutter.relink import Moved, replace_attachments
    m = EmailMessage()
    m["From"], m["Subject"], m["Message-ID"] = "a@x.example", "Report", "<r@x>"
    m.set_content("plain")
    m.add_alternative("<p>html</p>", subtype="html")  # part 0 becomes multipart/alternative (0.0, 0.1)
    m.add_attachment(b"%PDF" + b"x" * 5000, maintype="application", subtype="pdf", filename="report.pdf")  # part 1
    m.add_attachment(b"keep me", maintype="text", subtype="plain", filename="notes.txt")  # part 2
    moved = {"1": Moved("report.pdf", 5004, "https://od/1", "OneDrive")}
    new = email.message_from_bytes(replace_attachments(m.as_bytes(), moved))
    assert [p.get_filename() for p in new.walk() if p.get_filename()] == ["notes.txt"]
    assert new.get_payload()[0].get_content_type() == "multipart/alternative"
    assert b"https://od/1" in new.get_payload()[1].get_payload(decode=True)
    assert new["Message-ID"] == "<r@x>" and "1 attachment" in new["X-Digital-Declutter"]
    import pytest
    with pytest.raises(ValueError):
        replace_attachments(m.as_bytes(), {"9": Moved("x", 1, "u", "w")})
