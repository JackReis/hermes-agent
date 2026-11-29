"""STAGED v2.1 tests: warn-only metered-route log for auxiliary / MoA calls (fakes only)."""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest

import agent.auxiliary_client as ac

WARN_CFG = {"route_guard": {"mode": "warn"}}
ENFORCE_CFG = {"route_guard": {"mode": "enforce"}}
FAKE_SECRET = "fake-not-a-key-0000"


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    import agent.turn_preflight as tp
    ac._METERED_AUX_WARNED.clear()
    tp._GUARD_LOG_SEEN.clear()
    tp._LAST_GOOD_SECTION.clear()
    yield
    ac._METERED_AUX_WARNED.clear()
    tp._GUARD_LOG_SEEN.clear()
    tp._LAST_GOOD_SECTION.clear()


def _cfg(monkeypatch, cfg):
    import hermes_cli.config as hc
    monkeypatch.setattr(hc, "load_config_readonly", lambda: cfg)


def _client(base_url, api_key=FAKE_SECRET):
    return SimpleNamespace(base_url=base_url, api_key=api_key)


def _warn_lines(caplog):
    return [r.getMessage() for r in caplog.records if "[route_guard] WARN auxiliary" in r.getMessage()]


def _call(task, provider, base_url, model="m", api_key=FAKE_SECRET):
    token = ac._RELAY_AUX_CALL_CONTEXT.set({"task": task, "provider": provider, "model": model})
    try:
        ac._warn_metered_aux_route(_client(base_url, api_key), {"model": model, "messages": [{"role": "user", "content": "SECRET-CONTENT"}]}, provider)
    finally:
        ac._RELAY_AUX_CALL_CONTEXT.reset(token)


@pytest.mark.parametrize("task,provider,base_url", [
    ("title_generation", "openrouter", "https://openrouter.ai/api/v1"),
    ("moa_reference", "openrouter", "https://openrouter.ai/api/v1"),
    ("moa_aggregator", "anthropic", "https://api.anthropic.com"),
    ("vision", "openai", "https://api.openai.com/v1"),
    ("curator", "gemini", "https://generativelanguage.googleapis.com/v1beta/openai"),
    ("web_extract", "mistral", "https://api.mistral.ai/v1"),
])
def test_metered_aux_route_warns_task_and_provider_only(monkeypatch, caplog, task, provider, base_url):
    caplog.set_level(logging.WARNING, logger="agent.auxiliary_client")
    _cfg(monkeypatch, WARN_CFG)
    _call(task, provider, base_url, model="poolside/laguna-s-2.1:free")
    lines = _warn_lines(caplog)
    assert len(lines) == 1
    assert f"task={task}" in lines[0] and f"provider={provider}" in lines[0]
    assert "laguna" not in lines[0] and FAKE_SECRET not in lines[0] and "SECRET-CONTENT" not in lines[0]


@pytest.mark.parametrize("provider,base_url,api_key", [
    ("openai-codex", "https://chatgpt.com/backend-api/codex", FAKE_SECRET),
    ("xai-oauth", "https://api.x.ai/v1", FAKE_SECRET),
    ("ollama-launch", "http://127.0.0.1:11434/v1", FAKE_SECRET),
    ("anthropic", "https://api.anthropic.com", "sk-ant-oat01-fake"),  # OAuth-shaped fake
])
def test_subscription_oauth_local_aux_routes_silent(monkeypatch, caplog, provider, base_url, api_key):
    caplog.set_level(logging.WARNING, logger="agent.auxiliary_client")
    _cfg(monkeypatch, ENFORCE_CFG)
    _call("title_generation", provider, base_url, api_key=api_key)
    assert _warn_lines(caplog) == []


def test_anthropic_api_key_shaped_fake_warns(monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="agent.auxiliary_client")
    _cfg(monkeypatch, WARN_CFG)
    _call("moa_reference", "anthropic", "https://api.anthropic.com", api_key="sk-ant-api03-fake")
    assert len(_warn_lines(caplog)) == 1


def test_callable_credential_never_invoked(monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="agent.auxiliary_client")
    _cfg(monkeypatch, WARN_CFG)
    def boom():
        raise AssertionError("token source must not be minted by the observer")
    _call("moa_reference", "anthropic", "https://api.anthropic.com", api_key=boom)
    assert len(_warn_lines(caplog)) == 1  # unknown auth -> treated as metered, warn only


def test_absent_section_and_mode_off_silent(monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="agent.auxiliary_client")
    for cfg in ({}, {"route_guard": {"mode": "off"}}):
        _cfg(monkeypatch, cfg)
        _call("title_generation", "openrouter", "https://openrouter.ai/api/v1")
    assert _warn_lines(caplog) == []


def test_allowlisted_aux_route_silent(monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="agent.auxiliary_client")
    _cfg(monkeypatch, {"route_guard": {"mode": "enforce", "allowlist": [{"route": "openrouter:poolside/laguna-s-2.1:free"}]}})
    _call("title_generation", "openrouter", "https://openrouter.ai/api/v1", model="poolside/laguna-s-2.1:free")
    assert _warn_lines(caplog) == []


def test_dedupe_per_task_provider_within_interval(monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="agent.auxiliary_client")
    _cfg(monkeypatch, WARN_CFG)
    for _ in range(3):
        _call("title_generation", "openrouter", "https://openrouter.ai/api/v1")
    _call("curator", "openrouter", "https://openrouter.ai/api/v1")
    assert len(_warn_lines(caplog)) == 2
    monkeypatch.setattr(ac, "_METERED_AUX_WARN_INTERVAL_S", 0.0)
    _call("title_generation", "openrouter", "https://openrouter.ai/api/v1")
    assert len(_warn_lines(caplog)) == 3


def test_relay_sync_seam_warns_and_never_refuses_even_in_enforce(monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="agent.auxiliary_client")
    _cfg(monkeypatch, ENFORCE_CFG)
    monkeypatch.setattr("agent.auxiliary_wire.prepare_chat_messages", lambda client, kw: kw)
    sent = []
    out = ac._relay_sync_completion(_client("https://openrouter.ai/api/v1"), {"model": "m", "messages": []},
                                    provider="openrouter", create=lambda req: sent.append(req) or "RESPONSE")
    assert out == "RESPONSE" and len(sent) == 1
    assert len(_warn_lines(caplog)) == 1


def test_relay_async_seam_warns(monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="agent.auxiliary_client")
    _cfg(monkeypatch, WARN_CFG)
    monkeypatch.setattr("agent.auxiliary_wire.prepare_chat_messages", lambda client, kw: kw)
    async def create(req):
        return "ARESPONSE"
    out = asyncio.run(ac._relay_async_completion(_client("https://api.openai.com/v1"), {"model": "m"},
                                                 provider="openai-api", create=create))
    assert out == "ARESPONSE" and len(_warn_lines(caplog)) == 1


def test_relay_stream_seam_warns(monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="agent.auxiliary_client")
    _cfg(monkeypatch, WARN_CFG)
    monkeypatch.setattr("agent.auxiliary_wire.prepare_chat_messages", lambda client, kw: kw)
    monkeypatch.setattr(ac, "bypass_chat_sdk_request_transform", lambda req, client: req)
    client = SimpleNamespace(base_url="https://openrouter.ai/api/v1", api_key=FAKE_SECRET,
                             chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kw: "STREAM")))
    assert ac._relay_sync_stream(client, {"model": "m"}, provider="openrouter") == "STREAM"
    assert len(_warn_lines(caplog)) == 1


def test_observer_failure_never_breaks_call(monkeypatch):
    import agent.turn_preflight as tp
    monkeypatch.setattr(tp, "_route_guard_config", lambda config=None: (_ for _ in ()).throw(RuntimeError("x")))
    monkeypatch.setattr("agent.auxiliary_wire.prepare_chat_messages", lambda client, kw: kw)
    out = ac._relay_sync_completion(_client("https://openrouter.ai/api/v1"), {"model": "m"},
                                    provider="openrouter", create=lambda req: "OK")
    assert out == "OK"
