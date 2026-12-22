import json
from dataclasses import replace

from src.account_manager import AccountManager
from src.config import load_settings
from src.fingerprint import DEFAULT_EXAMPLE_UAS, UA_POOL

COOKIES = [{"name": "auth_token", "value": "a" * 40}, {"name": "ct0", "value": "b" * 32}]
CUSTOM_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36"


def _load(path, **overrides):
    settings = replace(load_settings(), account_state_file="", force_regen_ua=False)
    return AccountManager.load(replace(settings, **overrides), str(path))


def _write(path, accounts):
    path.write_text(json.dumps(accounts), encoding="utf-8")


def test_pool():
    majors = {ua.split("Chrome/")[1].split(".")[0] for ua in UA_POOL}
    assert 8 <= len(set(UA_POOL)) <= 15 and len(majors) >= 8


def test_assigned_once_unique_and_consistent(tmp_path):
    path = tmp_path / "accounts.json"
    example = next(iter(DEFAULT_EXAMPLE_UAS))
    _write(path, [{"id": "acc_001", "cookies": COOKIES, "note": "keep"},
                  {"id": "acc_002", "cookies": COOKIES, "user_agent": example, "impersonate": "chrome"},
                  {"id": "acc_003", "cookies": COOKIES, "user_agent": ""}])
    states = _load(path).states
    assert len({s.account.user_agent for s in states}) == 3
    for s in states:
        major = s.account.user_agent.split("Chrome/")[1].split(".")[0]
        assert s.account.user_agent in UA_POOL
        assert s.account.impersonate.startswith(f"chrome{major}")
        assert s.account.accept_language
    saved = path.read_text(encoding="utf-8")
    assert json.loads(saved)[0]["note"] == "keep"
    _load(path)
    assert path.read_text(encoding="utf-8") == saved


def test_custom_ua_kept_unless_forced(tmp_path):
    path = tmp_path / "accounts.json"
    _write(path, [{"id": "acc_001", "cookies": COOKIES, "user_agent": CUSTOM_UA, "accept_language": "ru-RU"},
                  {"id": "acc_002", "cookies": COOKIES, "user_agent": CUSTOM_UA}])
    first = _load(path).states
    assert [s.account.user_agent for s in first] == [CUSTOM_UA, CUSTOM_UA]
    assert first[0].account.accept_language == "ru-RU" and first[0].account.impersonate == "chrome142"
    forced = _load(path, force_regen_ua=True).states
    assert len({s.account.user_agent for s in forced}) == 2
    assert all(s.account.user_agent in UA_POOL for s in forced)
