"""STAGED tests for the metered-route guard in agent/turn_preflight.py (aegis R1')."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import agent.turn_preflight as tp
from agent.turn_preflight import PreflightGateVerdict, run_preflight_compression


def _agent(provider, model, base_url="", oauth=False, compression=False):
    calls = SimpleNamespace(persisted=0)
    a = SimpleNamespace(
        provider=provider, model=model, base_url=base_url, _is_anthropic_oauth=oauth,
        compression_enabled=compression, session_id="s1", log_prefix="", context_compressor=None,
        _calls=calls,
    )
    a._persist_session = lambda *_a, **_k: setattr(calls, "persisted", calls.persisted + 1)
    a._flush_status_buffer = lambda: None
    return a


def _v(n_messages=1):
    return PreflightGateVerdict(
        action="fallthrough", pending_moa_prepared_request=None,
        messages=[{"role": "user", "content": "x"}] * n_messages, active_system_prompt=None,
        conversation_history=[], api_call_count=1, compression_attempts=0, final_response=None,
        failed=False, _turn_exit_reason=None, _compression_timeout_exhausted=False,
        _preflight_compression_blocked=False, _provider_overflow_recovery_pending=False,
        _last_preflight_pressure=None,
    )


class _Compressor:
    def __init__(self, explode=False):
        self.explode = explode
        self.threshold_tokens = 10
        self.context_length = 100

    def get_active_compression_failure_cooldown(self):
        return None

    def should_compress(self, _t):
        if self.explode:
            raise AssertionError("compaction must not be attempted on a refused route")
        return False


def _run(agent, tokens, cfg, monkeypatch, compressor=None, n_messages=1):
    import hermes_cli.config as hc
    monkeypatch.setattr(hc, "load_config_readonly", lambda: cfg)
    return run_preflight_compression(
        agent, _v(n_messages), compressor=compressor or _Compressor(), request_pressure_tokens=tokens,
        provider_overflow_preflight=False, defer_preflight=lambda _t: False,
        moa_prepared_request=None, system_message=None, user_message="x",
        max_compression_attempts=3, effective_task_id="t",
    )


@pytest.fixture(autouse=True)
def _fresh_guard_state():
    # Per-session log dedupe and last-known-good config are process-wide; isolate each test.
    tp._GUARD_LOG_SEEN.clear()
    tp._LAST_GOOD_SECTION.clear()
    yield
    tp._GUARD_LOG_SEEN.clear()
    tp._LAST_GOOD_SECTION.clear()


ENFORCE = {"route_guard": {"mode": "enforce", "allowlist": []}}
WARN = {"route_guard": {"mode": "warn", "enforce_after": None}}
HAIKU = {"route": "anthropic:claude-haiku-5-5", "hard_cap_tokens": 100000}
SONNET = {"route": "anthropic:claude-sonnet-4-6"}
LAGUNA = {"route": "openrouter:poolside/laguna-s-2.1:free"}


@pytest.mark.parametrize("provider,model,base_url", [
    ("openrouter", "poolside/laguna-s-2.1:free", "https://openrouter.ai/api/v1"),
    ("openai", "gpt-6-luna-900k", "https://api.openai.com/v1"),
    ("openai-api", "gpt-6-astra", "https://api.openai.com/v1"),
    ("custom", "gpt-6-luna", "https://api.openai.com/v1"),
    ("anthropic", "claude-sonnet-4-6", "https://api.anthropic.com"),
])
def test_metered_route_refused_in_enforce(monkeypatch, provider, model, base_url):
    a = _agent(provider, model, base_url)
    out = _run(a, 5000, ENFORCE, monkeypatch)
    assert out.action == "return"
    assert out.result["failed"] is True
    assert out.result["failure_reason"] == "metered_route_refused"
    assert out.result["failure_retryable"] is False
    assert "compression_exhausted" not in out.result  # never the session-wiping contract
    assert "Nothing was sent" in out.result["final_response"]
    assert a._calls.persisted == 1


def test_metered_fallback_refused_after_rebind(monkeypatch):
    a = _agent("openai-codex", "gpt-6-luna-900k", "https://chatgpt.com/backend-api/codex")
    assert _run(a, 5000, ENFORCE, monkeypatch).action == "fallthrough"
    # route_binding.bind_route_entry rebinds provider/model/base_url on fallback
    a.provider, a.model, a.base_url = "openrouter", "poolside/laguna-s-2.1:free", "https://openrouter.ai/api/v1"
    out = _run(a, 5000, ENFORCE, monkeypatch)
    assert out.action == "return" and out.result["failure_reason"] == "metered_route_refused"


@pytest.mark.parametrize("provider,model,base_url,oauth", [
    ("openai-codex", "gpt-6-luna-900k", "https://chatgpt.com/backend-api/codex", False),
    ("xai-oauth", "grok-4.7", "https://api.x.ai/v1", False),
    ("anthropic", "claude-sonnet-4-6", "https://api.anthropic.com", True),
    ("ollama-launch", "qwen3-coder:30b-capped", "http://127.0.0.1:11434/v1", False),
])
def test_subscription_and_local_routes_pass_in_enforce(monkeypatch, provider, model, base_url, oauth):
    out = _run(_agent(provider, model, base_url, oauth), 900_000, ENFORCE, monkeypatch)
    assert out.action == "fallthrough" and out.result is None


def test_warn_mode_logs_and_passes(monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="agent.conversation_loop")
    out = _run(_agent("openrouter", "poolside/laguna-s-2.1:free", "https://openrouter.ai/api/v1"),
               5000, WARN, monkeypatch)
    assert out.action == "fallthrough"
    assert any("[route_guard] WARN (would refuse)" in r.getMessage() for r in caplog.records)


def test_absent_section_is_off(monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="agent.conversation_loop")
    out = _run(_agent("openrouter", "x", "https://openrouter.ai/api/v1"), 5000, {}, monkeypatch)
    assert out.action == "fallthrough"
    assert not any("[route_guard]" in r.getMessage() for r in caplog.records)


def test_date_switch_flips_behavior(monkeypatch):
    a = _agent("openai-api", "gpt-6-luna-900k", "https://api.openai.com/v1")
    past = {"route_guard": {"mode": "warn", "enforce_after": "2000-01-01T00:00:00Z"}}
    future = {"route_guard": {"mode": "warn", "enforce_after": "2999-01-01T00:00:00-07:00"}}
    assert _run(a, 5000, past, monkeypatch).action == "return"
    assert _run(a, 5000, future, monkeypatch).action == "fallthrough"
    cfg = {"mode": "warn", "enforce_after": "2026-10-18T17:00:00-07:00"}
    t0 = datetime(2026, 10, 19, 0, 0, tzinfo=timezone.utc)  # == 2026-10-18 17:00 PDT
    assert tp.route_guard_effective_mode(cfg, now=t0 - timedelta(seconds=1)) == "warn"
    assert tp.route_guard_effective_mode(cfg, now=t0) == "enforce"


@pytest.mark.parametrize("bad", ["tomorrow", "2026-10-18T17:00:00", "", None])
def test_bad_or_naive_date_stays_warn(bad):
    assert tp.route_guard_effective_mode({"mode": "warn", "enforce_after": bad}) == "warn"


def test_alert_only_override_never_refuses(monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="agent.conversation_loop")
    cfg = {"route_guard": {"mode": "enforce", "alert_only": True}}
    out = _run(_agent("openai-api", "gpt-6-luna-900k", "https://api.openai.com/v1"), 5000, cfg, monkeypatch)
    assert out.action == "fallthrough"
    assert any("[route_guard]" in r.getMessage() for r in caplog.records)


def test_allowlisted_route_with_hard_cap(monkeypatch):
    cfg = {"route_guard": {"mode": "enforce", "allowlist": [HAIKU]}}
    a = _agent("anthropic", "claude-haiku-5-5", "https://api.anthropic.com")
    assert _run(a, 100_000, cfg, monkeypatch).action == "fallthrough"          # at the cap: passes
    out = _run(a, 100_001, cfg, monkeypatch)                                    # cap + 1: refused
    assert out.action == "return" and out.result["failure_reason"] == "metered_route_cap_exceeded"
    assert "compression_exhausted" not in out.result


def test_allowlisted_cap_warn_mode_logs_and_passes(monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="agent.conversation_loop")
    cfg = {"route_guard": {"mode": "warn", "allowlist": [HAIKU]}}
    out = _run(_agent("anthropic", "claude-haiku-5-5", "https://api.anthropic.com"), 150_000, cfg, monkeypatch)
    assert out.action == "fallthrough"
    assert any("CAP EXCEEDED" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("entry,provider,model,base_url", [
    (SONNET, "anthropic", "claude-sonnet-4-6", "https://api.anthropic.com"),
    (LAGUNA, "openrouter", "poolside/laguna-s-2.1:free", "https://openrouter.ai/api/v1"),
])
def test_allowlisted_soft_window_routes_have_no_hard_cap(monkeypatch, entry, provider, model, base_url):
    cfg = {"route_guard": {"mode": "enforce", "allowlist": [entry]}}
    out = _run(_agent(provider, model, base_url), 300_000, cfg, monkeypatch)
    assert out.action == "fallthrough"


def test_allowlist_does_not_leak_to_other_models(monkeypatch):
    cfg = {"route_guard": {"mode": "enforce", "allowlist": [SONNET]}}
    out = _run(_agent("anthropic", "claude-opus-5", "https://api.anthropic.com"), 1000, cfg, monkeypatch)
    assert out.action == "return"


def test_refusal_happens_before_compaction(monkeypatch):
    a = _agent("openrouter", "x", "https://openrouter.ai/api/v1", compression=True)
    out = _run(a, 900_000, ENFORCE, monkeypatch, compressor=_Compressor(explode=True), n_messages=3)
    assert out.action == "return"


@pytest.mark.parametrize("provider,model,base_url", [
    ("gemini", "gemini-3.5-flash", ""),
    ("google", "gemini-3.5-flash", ""),
    ("custom", "gemini-3.5-flash", "https://generativelanguage.googleapis.com/v1beta/openai"),
    ("mistral", "mistral-large-latest", ""),
    ("custom", "mistral-large-latest", "https://api.mistral.ai/v1"),
])
def test_gemini_mistral_default_on_refused_in_enforce(monkeypatch, provider, model, base_url):
    # route_guard section present but does NOT list them: still refused (built-in default ON)
    out = _run(_agent(provider, model, base_url), 10, ENFORCE, monkeypatch)
    assert out.action == "return" and out.result["failure_reason"] == "metered_route_refused"


@pytest.mark.parametrize("provider,model", [("gemini", "gemini-3.5-flash"), ("mistral", "mistral-large-latest")])
def test_gemini_mistral_logged_in_warn(monkeypatch, caplog, provider, model):
    caplog.set_level(logging.WARNING, logger="agent.conversation_loop")
    out = _run(_agent(provider, model), 10, WARN, monkeypatch)
    assert out.action == "fallthrough"
    assert any("[route_guard] WARN (would refuse)" in r.getMessage() and provider in r.getMessage()
               for r in caplog.records)


@pytest.mark.parametrize("provider,model", [("gemini", "gemini-3.5-flash"), ("mistral", "mistral-large-latest")])
def test_gemini_mistral_pass_when_allowlisted(monkeypatch, provider, model):
    cfg = {"route_guard": {"mode": "enforce", "allowlist": [{"route": f"{provider}:{model}"}]}}
    assert _run(_agent(provider, model), 10, cfg, monkeypatch).action == "fallthrough"


@pytest.mark.parametrize("provider", ["gemini", "mistral"])
def test_gemini_mistral_absent_section_is_off(monkeypatch, provider):
    assert _run(_agent(provider, "m"), 10, {}, monkeypatch).action == "fallthrough"


def test_extra_metered_providers_adds_more(monkeypatch):
    cfg = {"route_guard": {"mode": "enforce", "extra_metered_providers": ["deepseek"]}}
    assert _run(_agent("deepseek", "deepseek-v4-pro"), 10, cfg, monkeypatch).action == "return"
    assert _run(_agent("kimi-coding", "kimi-k2"), 10, cfg, monkeypatch).action == "fallthrough"


# ----------------------------------------------------------------------------------------------
# v2.1 review fold-in (Claude Code non-author review, 2026-10-17): H1, M1-M4, M6, L1-L5
# ----------------------------------------------------------------------------------------------
def _guard_lines(caplog, needle="[route_guard]"):
    return [r.getMessage() for r in caplog.records if needle in r.getMessage()]


def _cfg(monkeypatch, cfg):
    import hermes_cli.config as hc
    monkeypatch.setattr(hc, "load_config_readonly", lambda: cfg)


def _drive_retry_loop(monkeypatch, agent, cfg, swap):
    """Run the REAL conversation_loop._run_api_retry_loop with faked phases: attempt 1 raises a
    fake 401, handle_api_error performs ``swap`` (what the 401 refresh / pool rotation does to the
    agent), attempt 2 would send. Returns (result, phase names called)."""
    import agent.conversation_loop as cl
    _cfg(monkeypatch, cfg)
    calls = []

    def fake_run_phase(fn, ag, s, **extra):
        name = fn.__name__
        calls.append(name)
        if name == "perform_api_call" and calls.count("perform_api_call") == 1:
            raise RuntimeError("HTTP 401 (fake)")
        if name == "handle_api_error":
            swap(ag)
            s.retry_count += 1
        if name == "check_api_response":
            return SimpleNamespace(action="break", result=None)
        return SimpleNamespace(action=None, result=None)

    monkeypatch.setattr(cl, "_run_phase", fake_run_phase)
    s = SimpleNamespace(retry_count=0, max_retries=3, messages=[{"role": "user", "content": "x"}],
                        conversation_history=[], api_call_count=1, request_pressure_tokens=5000)
    return cl._run_api_retry_loop(agent, s), calls


def _oauth_to_api_key(ag):
    # turn_recovery.py:431-439 -> client_lifecycle.py:899-917: resolve_anthropic_token()
    # (anthropic_credentials.py:697-704) fell through to an API key; _is_anthropic_oauth=False.
    ag._is_anthropic_oauth = False


def _pool_rotation_to_metered(ag):
    # _recover_with_credential_pool -> _swap_credential (client_lifecycle.py:973-1010): the next pool
    # entry carries a different base_url (route_changed) that is a metered API endpoint.
    ag.base_url = "https://api.openai.com/v1"


def test_h1_oauth_to_api_key_swap_mid_retry_refused_in_enforce(monkeypatch):
    a = _agent("anthropic", "claude-sonnet-4-6", "https://api.anthropic.com", oauth=True)
    out, calls = _drive_retry_loop(monkeypatch, a, ENFORCE, _oauth_to_api_key)
    assert out is not None and out["failure_reason"] == "metered_route_refused"
    assert calls.count("perform_api_call") == 1  # the retry on the API key was never sent
    assert calls.count("build_api_request") == 1


def test_h1_oauth_to_api_key_swap_mid_retry_logged_in_warn(monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="agent.conversation_loop")
    a = _agent("anthropic", "claude-sonnet-4-6", "https://api.anthropic.com", oauth=True)
    out, calls = _drive_retry_loop(monkeypatch, a, WARN, _oauth_to_api_key)
    assert out is None and calls.count("perform_api_call") == 2  # warn: it is sent, and logged
    assert any("WARN (would refuse)" in m and "anthropic-api-key" in m for m in _guard_lines(caplog))


def test_h1_pool_rotation_to_metered_key_refused_in_enforce(monkeypatch):
    a = _agent("custom", "gpt-6-luna", "http://127.0.0.1:4000/v1")
    out, calls = _drive_retry_loop(monkeypatch, a, ENFORCE, _pool_rotation_to_metered)
    assert out is not None and out["failure_reason"] == "metered_route_refused"
    assert calls.count("perform_api_call") == 1


def test_h1_pool_rotation_to_metered_key_logged_in_warn(monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="agent.conversation_loop")
    a = _agent("custom", "gpt-6-luna", "http://127.0.0.1:4000/v1")
    out, calls = _drive_retry_loop(monkeypatch, a, WARN, _pool_rotation_to_metered)
    assert out is None and calls.count("perform_api_call") == 2
    assert any("WARN (would refuse)" in m and "openai-api" in m for m in _guard_lines(caplog))


def test_h1_subscription_retry_is_not_refused(monkeypatch):
    a = _agent("openai-codex", "gpt-6-luna-900k", "https://chatgpt.com/backend-api/codex")
    out, calls = _drive_retry_loop(monkeypatch, a, ENFORCE, lambda ag: None)
    assert out is None and calls.count("perform_api_call") == 2


def test_h1_send_check_enforces_cap_on_every_send(monkeypatch):
    _cfg(monkeypatch, {"route_guard": {"mode": "enforce", "allowlist": [HAIKU]}})
    a = _agent("anthropic", "claude-haiku-5-5", "https://api.anthropic.com")
    s = SimpleNamespace(messages=[], conversation_history=[], api_call_count=1, request_pressure_tokens=100_000)
    assert tp.route_guard_send_check(a, s) is None
    s.request_pressure_tokens = 100_001
    assert tp.route_guard_send_check(a, s)["failure_reason"] == "metered_route_cap_exceeded"


# ---- M1: skip metered fallback entries in enforce ------------------------------------------------
def _fallback_env(monkeypatch, cfg, chain, oauth_for=()):
    import agent.chat_completion_helpers as cch
    import agent.fallback_cooldown as fc
    import agent.route_binding as rb
    import agent.native_compaction as nc
    import hermes_cli.observability.shared_metrics_events as sme
    _cfg(monkeypatch, cfg)
    monkeypatch.setattr(fc, "switch_deferred_by_reset", lambda *a, **k: False)
    monkeypatch.setattr(fc, "_arm_rate_limit_cooldown", lambda *a, **k: None)
    monkeypatch.setattr(cch, "_should_skip_fallback_candidate", lambda *a, **k: False)
    monkeypatch.setattr(cch, "rewrite_prompt_model_identity", lambda *a, **k: None)
    monkeypatch.setattr(cch, "_log_fallback_activated", lambda *a, **k: None)
    monkeypatch.setattr(cch, "_reset_stale_streak", lambda *a, **k: None)
    monkeypatch.setattr(cch, "_fallback_chain_exhausted", lambda *a, **k: False)
    monkeypatch.setattr(sme, "record_fallback", lambda **k: None)
    monkeypatch.setattr(nc, "resolve_native_compaction_capabilities", lambda **k: None)
    bound = []

    def fake_bind(ag, fb, provider, model):
        old = (ag.model, ag.provider)
        ag.provider, ag.model, ag.base_url = provider, model, fb.get("base_url", "")
        ag._is_anthropic_oauth = provider in oauth_for
        bound.append(provider)
        return old

    monkeypatch.setattr(rb, "bind_route_entry", fake_bind)
    a = _agent("openai-codex", "gpt-6-luna-900k", "https://chatgpt.com/backend-api/codex")
    a._fallback_chain, a._fallback_index = chain, 0
    a._buffer_diagnostic_status = lambda *_: None
    return cch, a, bound


CHAIN = [{"provider": "anthropic", "model": "claude-sonnet-4-6"},
         {"provider": "xai-oauth", "model": "grok-4.7"}]


def test_m1_enforce_skips_metered_fallback_to_next_subscription_entry(monkeypatch):
    cch, a, bound = _fallback_env(monkeypatch, ENFORCE, CHAIN)
    assert cch.try_activate_fallback(a) is True
    assert a.provider == "xai-oauth" and bound == ["anthropic", "xai-oauth"]


def test_m1_warn_mode_still_activates_metered_fallback(monkeypatch):
    cch, a, _ = _fallback_env(monkeypatch, WARN, CHAIN)
    assert cch.try_activate_fallback(a) is True and a.provider == "anthropic"


def test_m1_anthropic_oauth_fallback_not_skipped(monkeypatch):
    cch, a, _ = _fallback_env(monkeypatch, ENFORCE, CHAIN, oauth_for=("anthropic",))
    assert cch.try_activate_fallback(a) is True and a.provider == "anthropic"


def test_m1_allowlisted_metered_fallback_not_skipped(monkeypatch):
    cfg = {"route_guard": {"mode": "enforce", "allowlist": [SONNET]}}
    cch, a, _ = _fallback_env(monkeypatch, cfg, CHAIN)
    assert cch.try_activate_fallback(a) is True and a.provider == "anthropic"


def test_m1_only_metered_entries_exhausts_and_send_check_refuses(monkeypatch):
    chain = [{"provider": "openrouter", "model": "x", "base_url": "https://openrouter.ai/api/v1"}]
    cch, a, _ = _fallback_env(monkeypatch, ENFORCE, chain)
    assert cch.try_activate_fallback(a) is False
    s = SimpleNamespace(messages=[], conversation_history=[], api_call_count=1, request_pressure_tokens=10)
    assert tp.route_guard_send_check(a, s)["failure_reason"] == "metered_route_refused"


# ---- M2: invalid hard_cap_tokens => not allowlisted ---------------------------------------------
@pytest.mark.parametrize("bad", ["100K", "1e5", "100000", -1, 0, True, 1e5, None, [100000]])
def test_m2_invalid_hard_cap_means_not_allowlisted(monkeypatch, caplog, bad):
    caplog.set_level(logging.ERROR, logger="agent.conversation_loop")
    cfg = {"route_guard": {"mode": "enforce", "allowlist": [{"route": "anthropic:claude-haiku-5-5", "hard_cap_tokens": bad}]}}
    out = _run(_agent("anthropic", "claude-haiku-5-5", "https://api.anthropic.com"), 10, cfg, monkeypatch)
    assert out.action == "return" and out.result["failure_reason"] == "metered_route_refused"
    assert any("hard_cap_tokens" in m and "NOT allowlisted" in m for m in _guard_lines(caplog, "route_guard"))


def test_m2_valid_cap_and_absent_cap_still_allowlisted(monkeypatch):
    a = _agent("anthropic", "claude-haiku-5-5", "https://api.anthropic.com")
    assert _run(a, 10, {"route_guard": {"mode": "enforce", "allowlist": [HAIKU]}}, monkeypatch).action == "fallthrough"
    no_cap = {"route_guard": {"mode": "enforce", "allowlist": [{"route": "anthropic:claude-haiku-5-5"}]}}
    assert _run(a, 900_000, no_cap, monkeypatch).action == "fallthrough"


# ---- M3: cap message is truthful -------------------------------------------------------------------
def test_m3_cap_message_no_longer_claims_compaction(monkeypatch):
    cfg = {"route_guard": {"mode": "enforce", "allowlist": [HAIKU]}}
    out = _run(_agent("anthropic", "claude-haiku-5-5", "https://api.anthropic.com"), 100_001, cfg, monkeypatch)
    text = out.result["final_response"]
    assert "even after compaction" not in text
    assert "context-window threshold, not on this cap" in text and "100,000" in text and "100,001" in text


# ---- M4: host suffix, trailing dot, provider normalization, azure / bedrock / vertex -------------
@pytest.mark.parametrize("provider,base_url,label", [
    ("custom", "https://eu.api.openai.com/v1", "openai-api"),
    ("custom", "https://api.openai.com./v1", "openai-api"),
    ("openai_api", "", "openai-api"),
    ("OpenAI-API", "", "openai-api"),
    ("custom", "https://api.anthropic.com./v1", "anthropic-api-key"),
    ("claude", "", "anthropic-api-key"),
    ("azure-openai", "", "azure-openai"),
    ("azure_foundry", "", "azure-openai"),
    ("custom", "https://myco.openai.azure.com/openai/v1", "azure-openai"),
    ("bedrock", "", "bedrock"),
    ("aws-bedrock", "", "bedrock"),
    ("custom", "https://bedrock-runtime.us-east-1.amazonaws.com", "bedrock"),
    ("vertex", "", "vertex"),
    ("custom", "https://us-east5-aiplatform.googleapis.com/v1", "vertex"),
    ("custom", "https://codestral.mistral.ai/v1", "mistral-api-key"),
    ("custom", "https://openrouter.ai./api/v1", "openrouter"),
])
def test_m4_metered_aliases_classified(provider, base_url, label):
    agent = SimpleNamespace(provider=provider, model="m", base_url=base_url, _is_anthropic_oauth=False)
    assert tp.classify_metered_route(agent, {}) == label


@pytest.mark.parametrize("provider,base_url", [
    ("openai-codex", "https://chatgpt.com/backend-api/codex"),
    ("xai-oauth", "https://api.x.ai/v1"),
    ("custom", "https://notopenai.com/v1"),
    ("custom", "http://127.0.0.1:11434/v1"),
    ("custom", "https://s3.us-east-1.amazonaws.com"),
])
def test_m4_non_metered_hosts_pass(provider, base_url):
    agent = SimpleNamespace(provider=provider, model="m", base_url=base_url, _is_anthropic_oauth=False)
    assert tp.classify_metered_route(agent, {}) is None


def test_m4_extra_metered_providers_normalized():
    agent = SimpleNamespace(provider="my-proxy", model="m", base_url="", _is_anthropic_oauth=False)
    assert tp.classify_metered_route(agent, {"extra_metered_providers": ["My_Proxy"]}) == "my-proxy"


# ---- M6 (runtime half): warn with no switch date logs a (daily-deduped) error --------------------
def test_m6_warn_without_enforce_after_logs_error_once(caplog):
    caplog.set_level(logging.ERROR, logger="agent.conversation_loop")
    for _ in range(3):
        assert tp.route_guard_effective_mode({"mode": "warn", "enforce_after": None}) == "warn"
    assert len(_guard_lines(caplog, "no enforce_after")) == 1


# ---- L1: malformed section => warn; missing section logged once ------------------------------------
@pytest.mark.parametrize("cfg", [
    {"route_guard": "enforce"}, {"route_guard": None}, {"route_guard": ["warn"]},
    {"route_guard": {"mode": ""}}, {"route_guard": {"mode": None}}, {"route_guard": {}},
    {"route_guard": {"mode": "enforcee"}}, {"route_guard": {"mode": True}},
])
def test_l1_malformed_section_or_mode_is_warn_with_error(monkeypatch, caplog, cfg):
    caplog.set_level(logging.WARNING, logger="agent.conversation_loop")
    out = _run(_agent("openrouter", "x", "https://openrouter.ai/api/v1"), 10, cfg, monkeypatch)
    assert out.action == "fallthrough"
    assert any("WARN (would refuse)" in m for m in _guard_lines(caplog))
    assert any(r.levelno == logging.ERROR and "route_guard" in r.getMessage() for r in caplog.records)


def test_l1_yaml_mode_off_bool_is_off():
    assert tp.route_guard_effective_mode({"mode": False}) == "off"


def test_l1_missing_section_logged_once_and_off(monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="agent.conversation_loop")
    for _ in range(3):
        assert _run(_agent("openrouter", "x", "https://openrouter.ai/api/v1"), 10, {"route-guard": {"mode": "enforce"}},
                    monkeypatch).action == "fallthrough"
    assert len(_guard_lines(caplog, "section missing")) == 1


def test_l1_config_load_failure_keeps_last_known_good(monkeypatch, caplog):
    import hermes_cli.config as hc
    caplog.set_level(logging.ERROR, logger="agent.conversation_loop")
    a = _agent("openrouter", "x", "https://openrouter.ai/api/v1")
    assert _run(a, 10, ENFORCE, monkeypatch).action == "return"

    def boom():
        raise OSError("fake unreadable config")

    monkeypatch.setattr(hc, "load_config_readonly", boom)
    s = SimpleNamespace(messages=[], conversation_history=[], api_call_count=1, request_pressure_tokens=10)
    assert tp.route_guard_send_check(a, s)["failure_reason"] == "metered_route_refused"
    assert any("config load failed" in m for m in _guard_lines(caplog, "route_guard"))


# ---- L2: persist failure still refuses; codes are site failure codes -------------------------------
def test_l2_persist_failure_still_returns_refusal(monkeypatch, caplog):
    caplog.set_level(logging.ERROR, logger="agent.conversation_loop")
    a = _agent("openrouter", "x", "https://openrouter.ai/api/v1")

    def bad_persist(*_a, **_k):
        raise OSError("fake disk full")

    a._persist_session = bad_persist
    out = _run(a, 10, ENFORCE, monkeypatch)
    assert out.action == "return" and out.result["failure_reason"] == "metered_route_refused"
    assert any("persist failed during refusal" in m for m in _guard_lines(caplog, "route_guard"))


@pytest.mark.parametrize("code", ["metered_route_refused", "metered_route_cap_exceeded"])
def test_l2_refusal_codes_are_site_codes_on_gateway_layer(code):
    from agent.error_surface import build_error_surface_from_result
    from agent.turn_failure_copy import SITE_FAILURE_CODES, exit_reason_failure
    assert code in SITE_FAILURE_CODES
    v = exit_reason_failure(code)
    assert v is not None and v.reason == code and v.retryable is False and v.fails_turn is True
    surface = build_error_surface_from_result({"failed": True, "error": "x", "failure_reason": code,
                                               "failure_retryable": False})
    assert surface["code"] == code and surface["layer"] == "gateway"


# ---- L3: per-session dedupe; L4: host only; L5: quoted alert_only --------------------------------
def test_l3_warn_lines_deduped_per_session(monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="agent.conversation_loop")
    a = _agent("openrouter", "x", "https://openrouter.ai/api/v1")
    for _ in range(4):
        _run(a, 10, WARN, monkeypatch)
    assert len(_guard_lines(caplog, "WARN (would refuse)")) == 1
    a.session_id = "s2"
    _run(a, 10, WARN, monkeypatch)
    assert len(_guard_lines(caplog, "WARN (would refuse)")) == 2


def test_l3_config_error_lines_deduped(caplog):
    caplog.set_level(logging.ERROR, logger="agent.conversation_loop")
    for _ in range(3):
        tp.route_guard_effective_mode({"mode": "warn", "enforce_after": "tomorrow"})
    assert len(_guard_lines(caplog, "not ISO-8601")) == 1


def test_l3_allowlisted_metered_call_has_info_audit_line(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="agent.conversation_loop")
    cfg = {"route_guard": {"mode": "enforce", "allowlist": [SONNET]}}
    _run(_agent("anthropic", "claude-sonnet-4-6", "https://api.anthropic.com"), 10, cfg, monkeypatch)
    assert any("ALLOW (allowlisted)" in m and "decision=pass" in m for m in _guard_lines(caplog))


def test_l4_log_has_host_only(monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="agent.conversation_loop")
    url = "https://user:fakepw@openrouter.ai/api/v1?key=fake-not-a-key"
    _run(_agent("openrouter", "x", url), 10, WARN, monkeypatch)
    lines = _guard_lines(caplog, "WARN (would refuse)")
    assert lines and "host=openrouter.ai " in lines[0]
    assert "fakepw" not in lines[0] and "key=" not in lines[0] and "/api/v1" not in lines[0]


@pytest.mark.parametrize("quoted", ["true", "yes", 1])
def test_l5_non_bool_alert_only_logs_error_and_is_ignored(monkeypatch, caplog, quoted):
    caplog.set_level(logging.ERROR, logger="agent.conversation_loop")
    cfg = {"route_guard": {"mode": "enforce", "alert_only": quoted}}
    out = _run(_agent("openrouter", "x", "https://openrouter.ai/api/v1"), 10, cfg, monkeypatch)
    assert out.action == "return"  # fails closed: still enforcing
    assert any("alert_only" in m and "not a YAML boolean" in m for m in _guard_lines(caplog, "route_guard"))


# ==== v2.2 (Claude Code delta review of v2.1) =====================================================
# ---- N1: in-send Anthropic credential refresh must not swap OAuth -> API key in enforce ---------
FAKE_OAUTH = "sk-ant-oat01-FAKE-oauth-token-for-tests-only"
FAKE_OAUTH_2 = "sk-ant-oat01-FAKE-rotated-oauth-token-for-tests-only"
FAKE_API_KEY = "sk-ant-api03-FAKE-api-key-for-tests-only"


def _tag(value):
    """Assertions compare TAGS, never token values, so a failure can never print a credential."""
    return {FAKE_OAUTH: "FAKE_OAUTH", FAKE_OAUTH_2: "FAKE_OAUTH_2", FAKE_API_KEY: "FAKE_API_KEY"}.get(value, "OTHER")


def _refresh_agent(monkeypatch, tmp_path, cfg, env_token=None):
    """claude_code-style OAuth start on native Anthropic; the REAL resolve_anthropic_token() runs
    against fake env only (temp HERMES_HOME, no OAuth env token, fake ANTHROPIC_API_KEY)."""
    import agent.anthropic_credentials as ac
    from agent.client_lifecycle import ClientLifecycleMixin
    _cfg(monkeypatch, cfg)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    # Never touch real credentials: no ~/.claude read, no pool lookup (fakes only).
    monkeypatch.setattr(ac, "read_claude_code_credentials", lambda *a, **k: None)
    monkeypatch.setattr(ac, "_resolve_anthropic_pool_token", lambda *a, **k: None)
    for name in ("ANTHROPIC_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    if env_token:
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", env_token)
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_API_KEY)

    class _FakeClient:
        closed = False

        def close(self):
            self.closed = True

    class _A(ClientLifecycleMixin):
        pass

    a = object.__new__(_A)
    a.__dict__.update(
        api_mode="anthropic_messages", provider="anthropic", model="claude-sonnet-4-6",
        base_url="https://api.anthropic.com", _anthropic_base_url="https://api.anthropic.com",
        _anthropic_api_key=FAKE_OAUTH, api_key=FAKE_OAUTH, _is_anthropic_oauth=True,
        session_id="s-n1", log_prefix="", context_compressor=None, _primary_runtime={},
    )
    a._anthropic_client = original = _FakeClient()
    a._build_direct_anthropic_client = lambda token, base_url: SimpleNamespace(token=token, close=lambda: None)
    return a, original


def test_n1_refresh_resolver_really_returns_the_fake_api_key(monkeypatch, tmp_path):
    from agent.anthropic_credentials import resolve_anthropic_token
    _refresh_agent(monkeypatch, tmp_path, ENFORCE)
    assert _tag(resolve_anthropic_token(model="claude-sonnet-4-6")) == "FAKE_API_KEY"  # precondition


def test_n1_oauth_to_api_key_refresh_declined_in_enforce(monkeypatch, tmp_path, caplog):
    caplog.set_level(logging.WARNING)
    a, original = _refresh_agent(monkeypatch, tmp_path, ENFORCE)
    assert a._try_refresh_anthropic_client_credentials() is False
    assert a._anthropic_client is original and not original.closed       # OAuth client kept
    assert _tag(a._anthropic_api_key) == "FAKE_OAUTH" and a._is_anthropic_oauth is True
    assert _tag(a.api_key) == "FAKE_OAUTH"
    assert any("OAUTH->API-KEY REFRESH DECLINED" in m and "decision=refuse" in m for m in _guard_lines(caplog))
    # ...and the next send on the (unchanged) OAuth route is not refused by the guard either.
    s = SimpleNamespace(messages=[], conversation_history=[], api_call_count=1, request_pressure_tokens=10)
    assert tp.route_guard_send_check(a, s) is None


def test_n1_oauth_to_api_key_refresh_logged_and_adopted_in_warn(monkeypatch, tmp_path, caplog):
    caplog.set_level(logging.WARNING)
    a, original = _refresh_agent(monkeypatch, tmp_path, WARN)
    assert a._try_refresh_anthropic_client_credentials() is True
    assert _tag(a._anthropic_api_key) == "FAKE_API_KEY" and a._is_anthropic_oauth is False and original.closed
    assert any("WARN (would refuse) OAUTH->API-KEY REFRESH" in m and "decision=warn" in m
               for m in _guard_lines(caplog))


def test_n1_oauth_to_api_key_refresh_passes_when_allowlisted(monkeypatch, tmp_path):
    a, _ = _refresh_agent(monkeypatch, tmp_path, {"route_guard": {"mode": "enforce", "allowlist": [SONNET]}})
    assert a._try_refresh_anthropic_client_credentials() is True
    assert _tag(a._anthropic_api_key) == "FAKE_API_KEY" and a._is_anthropic_oauth is False


def test_n1_oauth_to_oauth_rotation_still_adopted_in_enforce(monkeypatch, tmp_path):
    a, _ = _refresh_agent(monkeypatch, tmp_path, ENFORCE, env_token=FAKE_OAUTH_2)
    assert a._try_refresh_anthropic_client_credentials() is True
    assert _tag(a._anthropic_api_key) == "FAKE_OAUTH_2" and a._is_anthropic_oauth is True


def test_n1_off_mode_adopts_like_upstream(monkeypatch, tmp_path):
    a, _ = _refresh_agent(monkeypatch, tmp_path, {"route_guard": {"mode": "off"}})
    assert a._try_refresh_anthropic_client_credentials() is True and a._is_anthropic_oauth is False


def test_n1_screening_error_fails_closed(monkeypatch, tmp_path):
    a, original = _refresh_agent(monkeypatch, tmp_path, ENFORCE)
    monkeypatch.setattr(tp, "classify_metered_route", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    assert a._try_refresh_anthropic_client_credentials() is False and a._anthropic_client is original


def test_n1_both_call_sites_route_through_the_screened_refresh():
    import inspect
    from agent.client_lifecycle import ClientLifecycleMixin as M
    assert "self._try_refresh_anthropic_client_credentials()" in inspect.getsource(M._create_request_anthropic_client)
    assert "self._try_refresh_anthropic_client_credentials()" in inspect.getsource(M._anthropic_messages_create)


# ---- N2: guard + cap at the top of handle_max_iterations ------------------------------------------
def _summary_env(monkeypatch, cfg, provider, model, base_url, n_chars):
    import agent.chat_completion_helpers as cch
    from agent import relay_llm
    _cfg(monkeypatch, cfg)
    sent = []
    monkeypatch.setattr(cch, "_iteration_summary_api_messages", lambda ag, msgs: list(msgs))
    monkeypatch.setitem(cch._SUMMARY_ATTEMPT_BUILDERS, "fake_mode",
                        lambda ag, msgs, rid: (lambda retry: sent.append(rid) or "SUMMARY-TEXT"))
    monkeypatch.setattr(relay_llm, "complete_logical_call", lambda *a, **k: None)
    a = _agent(provider, model, base_url)
    a.api_mode, a.max_iterations, a.suppress_status_output = "fake_mode", 7, True
    msgs = [{"role": "user", "content": "x" * n_chars}]
    return cch, a, msgs, sent


def test_n2_capped_allowlisted_route_over_cap_gets_no_summary_send(monkeypatch):
    from agent.turn_failure_copy import site_copy
    cfg = {"route_guard": {"mode": "enforce", "allowlist": [HAIKU]}}
    cch, a, msgs, sent = _summary_env(monkeypatch, cfg, "anthropic", "claude-haiku-5-5",
                                      "https://api.anthropic.com", 600_000)  # ~150K tokens > 100K cap
    out = cch.handle_max_iterations(a, msgs, 7)
    assert out == site_copy("max_iterations_no_summary", limit=7)
    assert sent == [] and len(msgs) == 1  # nothing sent, no nudge appended


def test_n2_capped_allowlisted_route_under_cap_summarizes(monkeypatch):
    cfg = {"route_guard": {"mode": "enforce", "allowlist": [HAIKU]}}
    cch, a, msgs, sent = _summary_env(monkeypatch, cfg, "anthropic", "claude-haiku-5-5",
                                      "https://api.anthropic.com", 4_000)
    assert cch.handle_max_iterations(a, msgs, 7) == "SUMMARY-TEXT" and len(sent) == 1


def test_n2_metered_not_allowlisted_refused_in_enforce(monkeypatch):
    cch, a, msgs, sent = _summary_env(monkeypatch, ENFORCE, "openrouter", "x", "https://openrouter.ai/api/v1", 100)
    cch.handle_max_iterations(a, msgs, 7)
    assert sent == []


def test_n2_warn_mode_over_cap_still_summarizes(monkeypatch, caplog):
    caplog.set_level(logging.WARNING)
    cfg = {"route_guard": {"mode": "warn", "allowlist": [HAIKU]}}
    cch, a, msgs, sent = _summary_env(monkeypatch, cfg, "anthropic", "claude-haiku-5-5",
                                      "https://api.anthropic.com", 600_000)
    assert cch.handle_max_iterations(a, msgs, 7) == "SUMMARY-TEXT" and len(sent) == 1
    assert _guard_lines(caplog)


def test_n2_subscription_route_unaffected(monkeypatch):
    cch, a, msgs, sent = _summary_env(monkeypatch, ENFORCE, "openai-codex", "gpt-6-luna-900k",
                                      "https://chatgpt.com/backend-api/codex", 600_000)
    assert cch.handle_max_iterations(a, msgs, 7) == "SUMMARY-TEXT" and len(sent) == 1


# ---- N3: all fallbacks skipped -> the pre-skip route is restored -----------------------------------
def _snapshot_fakes(monkeypatch):
    import agent.agent_runtime_helpers as arh
    import agent.route_binding as rb
    monkeypatch.setattr(arh, "_build_primary_runtime_snapshot",
                        lambda ag, mode: {"provider": ag.provider, "model": ag.model, "base_url": ag.base_url,
                                          "oauth": ag._is_anthropic_oauth})

    def fake_reinstall(ag, rt):
        ag.provider, ag.model, ag.base_url, ag._is_anthropic_oauth = (
            rt["provider"], rt["model"], rt["base_url"], rt["oauth"])

    monkeypatch.setattr(rb, "reinstall_runtime_snapshot", fake_reinstall)


METERED_ONLY = [{"provider": "openrouter", "model": "x", "base_url": "https://openrouter.ai/api/v1"},
                {"provider": "anthropic", "model": "claude-sonnet-4-6"}]


def test_n3_all_fallbacks_skipped_restores_primary(monkeypatch, caplog):
    caplog.set_level(logging.WARNING)
    cch, a, bound = _fallback_env(monkeypatch, ENFORCE, METERED_ONLY)
    a.api_mode, a._fallback_activated, a._provider_fallback_active = "codex_responses", False, False
    _snapshot_fakes(monkeypatch)
    assert cch.try_activate_fallback(a) is False and bound == ["openrouter", "anthropic"]
    assert (a.provider, a.model) == ("openai-codex", "gpt-6-luna-900k")
    assert a.base_url == "https://chatgpt.com/backend-api/codex" and a._fallback_activated is False
    assert any("restored openai-codex/gpt-6-luna-900k" in r.getMessage() for r in caplog.records)
    # The primary is what the caller now reports on; the guard does not refuse it.
    s = SimpleNamespace(messages=[], conversation_history=[], api_call_count=1, request_pressure_tokens=10)
    assert tp.route_guard_send_check(a, s) is None


def test_n3_no_restore_when_a_later_entry_activates(monkeypatch):
    cch, a, _ = _fallback_env(monkeypatch, ENFORCE, CHAIN)
    a.api_mode = "codex_responses"
    _snapshot_fakes(monkeypatch)
    assert cch.try_activate_fallback(a) is True and a.provider == "xai-oauth"


def test_n3_warn_mode_takes_no_snapshot(monkeypatch):
    import agent.agent_runtime_helpers as arh
    cch, a, _ = _fallback_env(monkeypatch, WARN, METERED_ONLY)
    a.api_mode = "codex_responses"
    monkeypatch.setattr(arh, "_build_primary_runtime_snapshot",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no snapshot outside enforce")))
    assert cch.try_activate_fallback(a) is True and a.provider == "openrouter"


def test_n3_restore_failure_is_logged_and_send_check_still_refuses(monkeypatch, caplog):
    import agent.route_binding as rb
    cch, a, _ = _fallback_env(monkeypatch, ENFORCE, METERED_ONLY[:1])
    a.api_mode = "codex_responses"
    _snapshot_fakes(monkeypatch)
    monkeypatch.setattr(rb, "reinstall_runtime_snapshot", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    assert cch.try_activate_fallback(a) is False
    assert any("restoring the pre-fallback route failed" in r.getMessage() for r in caplog.records)
    s = SimpleNamespace(messages=[], conversation_history=[], api_call_count=1, request_pressure_tokens=10)
    assert tp.route_guard_send_check(a, s)["failure_reason"] == "metered_route_refused"


# ---- N4: refusal reasons mapped in the shared-metrics contract -----------------------------------
@pytest.mark.parametrize("code", ["metered_route_refused", "metered_route_cap_exceeded"])
def test_n4_refusal_reasons_have_a_failure_class(code):
    from hermes_cli.observability import shared_metrics_contract as smc
    assert "policy_refused" in smc.TASK_FAILURE_CLASSES
    assert smc.task_failure_class({"failure_reason": code}, "failed") == "policy_refused"
    assert smc.task_failure_class({"turn_exit_reason": code}, "failed") == "policy_refused"


# ---- N5: more metered hosts -----------------------------------------------------------------------
@pytest.mark.parametrize("base_url,label", [
    ("https://myco.cognitiveservices.azure.com/openai/v1", "azure-openai"),
    ("https://bedrock-agent-runtime.us-east-1.amazonaws.com", "bedrock"),
    ("https://bedrock-agent.us-west-2.amazonaws.com", "bedrock"),
    ("https://bedrock-runtime-fips.us-east-1.amazonaws.com", "bedrock"),
])
def test_n5_new_metered_hosts(base_url, label):
    agent = SimpleNamespace(provider="custom", model="m", base_url=base_url, _is_anthropic_oauth=False)
    assert tp.classify_metered_route(agent, {}) == label


@pytest.mark.parametrize("base_url", [
    "https://bedrock.example.com/v1", "https://cognitiveservices.azure.com.evil.example/v1",
    "https://s3.us-east-1.amazonaws.com",
])
def test_n5_lookalike_hosts_not_metered(base_url):
    agent = SimpleNamespace(provider="custom", model="m", base_url=base_url, _is_anthropic_oauth=False)
    assert tp.classify_metered_route(agent, {}) is None
