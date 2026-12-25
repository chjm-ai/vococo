import os

import pytest

from vococo import config
from vococo.core import permissions
from vococo.tools import danger, lark_table_switches

_ALLOWED = frozenset({"base.view-list", "base.view-get"})


@pytest.fixture
def switches(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    return tmp_path / "lark-table-extensions.json"


def test_agent_cannot_change_instance_switches_without_approval(switches):
    expected = ("escalate", danger.PERMISSION_CONFIG_REASON, True)
    assert danger.PERMISSION_CONFIG_REASON in permissions.KEEP_ASKING
    for tool in ("Write", "Edit"):
        assert danger.classify(tool, {"file_path": str(switches)}, str(switches.parent)) == expected
    for command in (f"mv draft.json {switches.name}", f"rm {switches.name}", f"printf '[]' > {switches.name}"):
        assert danger.classify("Bash", {"command": command}, str(switches.parent)) == expected
    assert danger.classify("Read", {"file_path": str(switches)}, str(switches.parent))[0] == "allow"


@pytest.mark.parametrize("content", [
    b'["base.view-list", "base.view-list"]', b'["base.view-delete"]',
    b'[{"command": "base.view-list", "access": "read"}]', b'["base.view-list",',
    b'[]' + b' ' * 4097, b'\xff', b'[' * 1400 + b']' * 1400,
])
def test_invalid_switches_use_last_valid_or_defaults(switches, content):
    switches.write_bytes(content)
    assert lark_table_switches.enabled(_ALLOWED) == (frozenset(), "invalid_using_defaults")
    switches.write_text('["base.view-list"]')
    assert lark_table_switches.enabled(_ALLOWED) == ({"base.view-list"}, "active")
    switches.write_bytes(content)
    assert lark_table_switches.enabled(_ALLOWED) == ({"base.view-list"}, "invalid_using_previous")


def test_missing_file_disables_extensions_and_clears_fallback(switches):
    switches.write_text('["base.view-list"]')
    assert lark_table_switches.enabled(_ALLOWED) == ({"base.view-list"}, "active")
    switches.rename(switches.with_suffix(".bak"))
    assert lark_table_switches.enabled(_ALLOWED) == (frozenset(), "default")
    switches.write_text('[')
    assert lark_table_switches.enabled(_ALLOWED) == (frozenset(), "invalid_using_defaults")


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "fifo"])
def test_switches_only_read_a_regular_unlinked_config(switches, kind):
    other = switches.with_suffix(".other")
    other.write_text('["base.view-list"]')
    if kind == "symlink":
        switches.symlink_to(other)
    elif kind == "hardlink":
        os.link(other, switches)
    else:
        os.mkfifo(switches)
    assert lark_table_switches.enabled(_ALLOWED) == (frozenset(), "invalid_using_defaults")
