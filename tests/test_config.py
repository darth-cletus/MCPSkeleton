from __future__ import annotations

import yaml

from mcptemplate.config import load_settings


def test_profiles_differ_only_in_defaults():
    local, k8s = load_settings(profile="local"), load_settings(profile="k8s")
    assert (local.log_format, local.http.stateless, local.discovery.enabled) == ("text", False, True)
    assert (k8s.log_format, k8s.http.stateless, k8s.discovery.enabled) == ("json", True, False)


def test_precedence_env_over_file_over_profile(tmp_path, monkeypatch):
    tokens = tmp_path / "tokens.yaml"
    tokens.write_text(yaml.safe_dump([{"name": "a", "token": "t" * 20, "scopes": ["read"]}]))
    cfg = tmp_path / "c.yaml"
    cfg.write_text(yaml.safe_dump({"profile": "k8s", "name": "from-file",
                                   "http": {"port": 9000}, "auth": {"tokens_file": str(tokens)}}))
    monkeypatch.setenv("MCPTEMPLATE_HTTP__PORT", "9100")
    s = load_settings(cfg)
    assert s.profile == "k8s" and s.name == "from-file"
    assert s.http.port == 9100            # env beats file
    assert s.http.stateless is True       # profile default survives partial override
    assert [t.name for t in s.auth.tokens] == ["a"]
    assert "t" * 20 not in s.model_dump_json()  # secrets stay masked


def test_tokens_from_env_keep_their_secret(monkeypatch):
    # Regression: env values were round-tripped through JSON and masked to "**********".
    monkeypatch.setenv("MCPTEMPLATE_AUTH__TOKENS", '[{"name": "ci", "token": "s3cret-value-123", "scopes": ["read"]}]')
    s = load_settings(profile="k8s")
    assert [t.token.get_secret_value() for t in s.auth.tokens] == ["s3cret-value-123"]
