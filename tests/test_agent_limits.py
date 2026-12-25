"""The committed Claude Code limits: a short guard rail, not a wall."""

import json
from pathlib import Path

SETTINGS = Path(__file__).resolve().parents[1] / ".claude" / "settings.json"
PERMISSIONS = json.loads(SETTINGS.read_text(encoding="utf-8"))["permissions"]


def test_only_deny_rules_since_cloud_sessions_ignore_the_rest() -> None:
    assert list(PERMISSIONS) == ["deny"]


def test_exactly_these_commands_are_refused() -> None:
    # Compared as written: Claude Code decides what a pattern matches, and a copy
    # of that here could be wrong. A bare "Bash" would refuse every command.
    assert [rule for rule in PERMISSIONS["deny"] if rule.startswith("Bash")] == [
        "Bash(gh release create *)",
        "Bash(gh release edit *)",
        "Bash(gh release upload *)",
        "Bash(gh release delete *)",
        "Bash(gh release delete-asset *)",
    ]
