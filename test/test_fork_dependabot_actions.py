"""Fork pin: Dependabot opens only security updates for GitHub Actions here."""

from pathlib import Path

import yaml

_REPO_ROOT = Path(__file__).resolve().parents[1]


def test_dependabot_opens_no_action_version_pull_request() -> None:
    # Upstream bumps the actions and each sync brings them in; see the
    # `dependabot-actions-security-only` divergence in .fork-sync.yml.
    text = (_REPO_ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8")
    updates = yaml.safe_load(text)["updates"]
    actions = [u for u in updates if u["package-ecosystem"] == "github-actions"]

    assert len(actions) == 1
    assert actions[0].get("open-pull-requests-limit") == 0
