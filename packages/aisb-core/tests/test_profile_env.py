"""AISB_EMBED_API_BASE_MAP: 配備ごとの Bridge 接続先をプロファイルを書き換えずに注入する。"""
import json

import pytest

from aisb_embed.profile import EmbedProfile


def _write(tmp_path, client):
    (tmp_path / "profile.json").write_text(json.dumps({"client": client}), encoding="utf-8")
    return tmp_path


def test_no_env_keeps_profile(tmp_path, monkeypatch):
    monkeypatch.delenv("AISB_EMBED_API_BASE_MAP", raising=False)
    p = EmbedProfile.load(_write(tmp_path, {"instance": "erp", "api_base_map": {"a": "b"}}))
    assert p.client == {"instance": "erp", "api_base_map": {"a": "b"}}


def test_env_merges_over_profile(tmp_path, monkeypatch):
    monkeypatch.setenv(
        "AISB_EMBED_API_BASE_MAP",
        '{"https://aisync.0101.click":"https://aisync.0101.click/a2a-erp-ai","http://localhost:5040":"http://localhost:5041"}',
    )
    p = EmbedProfile.load(_write(tmp_path, {"instance": "erp", "api_base_map": {"https://aisync.0101.click": "/old", "x": "y"}}))
    assert p.client["instance"] == "erp"
    assert p.client["api_base_map"] == {
        "https://aisync.0101.click": "https://aisync.0101.click/a2a-erp-ai",
        "x": "y",
        "http://localhost:5040": "http://localhost:5041",
    }


def test_env_without_profile_client(tmp_path, monkeypatch):
    monkeypatch.setenv("AISB_EMBED_API_BASE_MAP", '{"o":"/p"}')
    assert EmbedProfile.load(tmp_path).client == {"api_base_map": {"o": "/p"}}


@pytest.mark.parametrize("bad", ["not json", "[1,2]", '{"a": 1}'])
def test_env_invalid_fails_fast(tmp_path, monkeypatch, bad):
    # 設定ミスで誤った接続先のまま起動するより、起動時に落ちるほうが安全
    monkeypatch.setenv("AISB_EMBED_API_BASE_MAP", bad)
    with pytest.raises(ValueError):
        EmbedProfile.load(tmp_path)
