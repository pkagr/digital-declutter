import pytest

from declutter import cli
from declutter.providers import gmail_api


def test_trash_dry_run_makes_no_api_call(db, settings, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(gmail_api.GmailApi, "_build_service",
                        lambda self, scope: pytest.fail("API must not be called"))
    f = tmp_path / "s.txt"
    f.write_text("@shop.com\n")
    cli.main(["--home", str(settings.home), "trash", "--senders-file", str(f)])
    out = capsys.readouterr().out
    assert "Selected 2 messages" in out and "DRY RUN" in out


def test_report_writes_csvs(db, settings, capsys):
    cli.main(["--home", str(settings.home), "report", "--top", "5"])
    assert "Top senders by total size" in capsys.readouterr().out
    assert (settings.report_dir / "senders_by_count.csv").exists()


def test_demo_builds_a_browsable_mailbox_and_refuses_real_data(tmp_path, db, settings):
    from declutter import store

    home = tmp_path / "demo"
    cli.main(["--home", str(home), "demo"])
    conn = store.open_db(home / "mail_cache.sqlite")
    assert store.overview(conn)["total"][0] > 5000
    with pytest.raises(SystemExit):
        cli.main(["--home", str(settings.home), "demo"])
