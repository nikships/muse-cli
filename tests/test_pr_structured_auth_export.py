"""Tests for structured auth diagnostics, stable feed/goals export, and MUSE_CLI_NO_UPDATE_CHECK."""
import json
import os
import stat
from unittest import mock

import pytest

from muse_cli import cli, update
from muse_cli.gateway import AuthError


class _FakeGateway:
    def __init__(self, responses):
        self._responses = responses
        self.closed = False

    def call_json(self, method, query=None, path_params=None, body=None):
        return self._responses[method]

    def close(self):
        self.closed = True


def _run_cli(argv):
    parser = cli.build_parser()
    args = parser.parse_args(argv)
    args.fn(args)


def test_auth_status_cookie_missing(tmp_path, capsys, monkeypatch):
    missing = tmp_path / "cookies.txt"
    monkeypatch.setattr(cli, "load_config", lambda: {"cookies_file": str(missing)})
    with pytest.raises(SystemExit) as exc:
        _run_cli(["auth", "status", "--json"])
    assert exc.value.code == 2
    out = capsys.readouterr()
    doc = json.loads(out.out)
    assert doc["ok"] is False
    assert doc["status"] == "cookie_missing"
    assert doc["cookie_file_exists"] is False


@pytest.mark.skipif(os.name == "nt", reason="POSIX file mode check")
def test_auth_status_insecure_permissions_no_cookie_leak(tmp_path, capsys, monkeypatch):
    secret = "SUPER_SECRET_HATCH_COOKIE_999"
    cf = tmp_path / "cookies.txt"
    cf.write_text(f"hatch_sess={secret}\n", encoding="utf-8")
    os.chmod(cf, 0o644)
    monkeypatch.setattr(cli, "load_config", lambda: {"cookies_file": str(cf)})
    with pytest.raises(SystemExit) as exc:
        _run_cli(["auth", "status", "--json"])
    assert exc.value.code == 2
    out = capsys.readouterr()
    assert secret not in out.out
    assert secret not in out.err
    assert "hatch_sess" not in out.out
    doc = json.loads(out.out)
    assert doc["status"] == "cookie_permissions_insecure"
    assert doc["cookie_file_mode_ok"] is False


def test_auth_status_expired_401_network_and_ok_no_cookie_leak(tmp_path, capsys, monkeypatch):
    secret = "TOP_SECRET_COOKIE_VAL_12345"
    cf = tmp_path / "cookies.txt"
    cf.write_text(f"hatch_sess={secret}\n", encoding="utf-8")
    if os.name != "nt":
        os.chmod(cf, 0o600)
    monkeypatch.setattr(cli, "load_config", lambda: {"cookies_file": str(cf)})

    # 1. Expired cookie -> exit 2
    monkeypatch.setattr(cli, "fetch_session_info", mock.Mock(side_effect=AuthError(f"session -> 401 expired {secret}")))
    with pytest.raises(SystemExit) as exc:
        _run_cli(["auth", "status", "--json"])
    assert exc.value.code == 2
    captured = capsys.readouterr()
    assert secret not in captured.out and secret not in captured.err
    doc = json.loads(captured.out)
    assert doc["status"] == "cookie_expired"
    assert doc["http_status"] == 401

    # 2. Gateway 401 -> exit 2
    monkeypatch.setattr(cli, "fetch_session_info", mock.Mock(side_effect=AuthError("session -> 401 unauthorized")))
    with pytest.raises(SystemExit) as exc:
        _run_cli(["auth", "status", "--json"])
    assert exc.value.code == 2
    captured = capsys.readouterr()
    assert secret not in captured.out and secret not in captured.err
    doc = json.loads(captured.out)
    assert doc["status"] == "gateway_401"
    assert doc["http_status"] == 401

    # 3. Network error -> exit 3
    monkeypatch.setattr(cli, "fetch_session_info", mock.Mock(side_effect=TimeoutError("timed out")))
    with pytest.raises(SystemExit) as exc:
        _run_cli(["auth", "status", "--json"])
    assert exc.value.code == 3
    captured = capsys.readouterr()
    assert secret not in captured.out and secret not in captured.err
    doc = json.loads(captured.out)
    assert doc["status"] == "network_error"

    # 4. Valid session -> exit 0
    monkeypatch.setattr(cli, "fetch_session_info", mock.Mock(return_value={"vm_id": "vm-1"}))
    with pytest.raises(SystemExit) as exc:
        _run_cli(["auth", "status", "--json"])
    assert exc.value.code == 0
    captured = capsys.readouterr()
    assert secret not in captured.out and secret not in captured.err
    doc = json.loads(captured.out)
    assert doc["ok"] is True
    assert doc["status"] == "ok"
    assert doc["http_status"] == 200


def test_feed_export_since_and_legacy_feed_unchanged(capsys, monkeypatch):
    sample_feed = {
        "days": [
            {
                "local_date": "2026-12-10",
                "editions": [{
                    "kind": "morning",
                    "units": [{
                        "unit_id": "u-old",
                        "title": "Old brief",
                        "created_at": "2026-12-10T08:00:00Z",
                        "summary": "old",
                        "custom_tag": "x",
                    }],
                }],
            },
            {
                "local_date": "2026-12-14",
                "editions": [{
                    "kind": "evening",
                    "units": [{
                        "unit_id": "u-new",
                        "title": "New brief",
                        "created_at": "2026-12-14T09:00:00Z",
                        "summary": "fresh",
                        "custom_tag": "y",
                    }],
                }],
            },
        ]
    }
    monkeypatch.setattr(cli, "load_config", lambda: {})
    monkeypatch.setattr(cli, "connect", lambda cfg: _FakeGateway({"feed.list": sample_feed}))

    # New export contract with --since
    _run_cli(["feed", "export", "--since", "2026-12-12T00:00:00Z", "--json"])
    doc = json.loads(capsys.readouterr().out)
    assert doc["schema_version"] == "1.0"
    assert doc["since"] == "2026-12-12T00:00:00Z"
    assert [i["id"] for i in doc["items"]] == ["u-new"]
    assert doc["items"][0]["kind"] == "evening"
    assert doc["items"][0]["raw_extra"] == {"custom_tag": "y"}

    # Invalid --since fails cleanly with exit 2
    with pytest.raises(SystemExit) as exc:
        _run_cli(["feed", "export", "--since", "not-a-date", "--json"])
    assert exc.value.code == 2
    capsys.readouterr()

    # Legacy `muse-cli feed --limit 1` remains backward-compatible plain list
    _run_cli(["feed", "--limit", "1"])
    legacy = json.loads(capsys.readouterr().out)
    assert isinstance(legacy, list)
    assert len(legacy) == 1
    assert legacy[0]["id"] == "u-old"


def test_goals_list_envelope_and_legacy_goals_unchanged(capsys, monkeypatch):
    monkeypatch.setattr(cli, "load_config", lambda: {})

    # Empty goals envelope
    monkeypatch.setattr(cli, "connect", lambda cfg: _FakeGateway({"goals.list": {"goals": []}}))
    _run_cli(["goals", "list", "--json"])
    doc_empty = json.loads(capsys.readouterr().out)
    assert doc_empty == {"schema_version": "1.0", "goals": []}

    # Non-empty goals envelope
    sample = {"goals": [{"id": "g-1", "title": "Ship PR", "status": "active", "summary": "v1"}]}
    monkeypatch.setattr(cli, "connect", lambda cfg: _FakeGateway({"goals.list": sample}))
    _run_cli(["goals", "list", "--json"])
    doc_full = json.loads(capsys.readouterr().out)
    assert doc_full["schema_version"] == "1.0"
    assert len(doc_full["goals"]) == 1
    assert doc_full["goals"][0]["id"] == "g-1"

    # Legacy `muse-cli goals` remains plain list
    _run_cli(["goals"])
    legacy = json.loads(capsys.readouterr().out)
    assert isinstance(legacy, list)
    assert legacy[0]["id"] == "g-1"


def test_muse_cli_no_update_check_env_skips_pypi(monkeypatch):
    monkeypatch.delenv("MUSE_NO_UPDATE_CHECK", raising=False)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setattr(update.sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(update.sys.stderr, "isatty", lambda: True)
    fetch_mock = mock.Mock()
    monkeypatch.setattr(update, "_fetch_latest", fetch_mock)

    monkeypatch.setenv("MUSE_CLI_NO_UPDATE_CHECK", "1")
    assert update._should_check() is False
    assert update.start_update_check() is None
    fetch_mock.assert_not_called()

    monkeypatch.setenv("MUSE_CLI_NO_UPDATE_CHECK", "TRUE")
    assert update._should_check() is False
    fetch_mock.assert_not_called()

    # Legacy MUSE_NO_UPDATE_CHECK still respected
    monkeypatch.delenv("MUSE_CLI_NO_UPDATE_CHECK", raising=False)
    monkeypatch.setenv("MUSE_NO_UPDATE_CHECK", "1")
    assert update._should_check() is False
