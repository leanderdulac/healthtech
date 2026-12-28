"""Conector Core ↔ SM Click: só mocks e dados sintéticos; nenhuma rede real."""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from app.connectors.smclick_care import executor as ex
from app.connectors.smclick_care import store as st
from app.connectors.smclick_care.config import ConnectorSettings
from app.connectors.smclick_care.core_client import CoreClient
from app.connectors.smclick_care.smclick_api import SmClickApi, body_variables
from app.connectors.smclick_care.webhook import RateLimiter, create_app

NOW = datetime(2026, 12, 10, 15, 0, tzinfo=timezone.utc)
INSTANCE = "00000000-0000-4000-8000-0000000000aa"
PHONE = "+5521900000001"
PHONE2 = "+5521900000002"
SECRET = "s" * 48


def make_item(did, kind="MEDICATION_DOSE", *, pid="PAT-HOMOLOG-1", phone=PHONE, consent="cons_1", role="patient",
              lease=NOW + timedelta(minutes=10), dry=False, token="tok", variables=None):
    variables = {"conteudo": "Medicamento Fictício A"} if variables is None and kind != "WELCOME" else (variables or {})
    return {
        "dispatch_id": did, "idempotency_key": f"wa1.{did}", "claim_token": token, "lease_until": lease.isoformat(),
        "dry_run": dry, "patient_id": pid, "message_kind": kind,
        "recipient": {"consent_id": consent, "role": role.upper(), "phone_e164": phone},
        "message_text": "Next2U: ...", "reply_options": [] if kind == "WELCOME" else [
            {"code": "DONE", "label": "Já segui"}, {"code": "NOT_DONE", "label": "Ainda não"},
            {"code": "DOUBT", "label": "Tenho dúvida"}, {"code": "NEED_HELP", "label": "Preciso de ajuda"}],
        "meta_template": {"name": f"next2u_{kind.lower()}_{role}_v1", "language": "pt_BR", "category": "UTILITY",
                          "variables": variables},
    }


class FakeCore:
    def __init__(self):
        self.items = []
        self.core_dry_run = False
        self.calls = []
        self.statuses = []
        self.reports = []
        self.fail_posts = 0
        self.gate_closed = False
        self.scoped_supported = True
        self.honor_scope = True

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.replace("/api/v1/whatsapp-care", "")
        self.calls.append((request.method, path, dict(request.url.params)))
        assert request.headers.get("X-API-Key") == "core-key-synthetic"
        if self.gate_closed:
            return httpx.Response(503, json={"detail": "off"})
        if path == "/due/scoped":
            if not self.scoped_supported:
                return httpx.Response(404)
            body = json.loads(request.content)
            items = [i for i in self.items if not self.honor_scope or i["patient_id"] in body["patient_ids"]]
            if body["claim"]:
                self.items = [i for i in self.items if i not in items]
            return httpx.Response(200, json={"ok": True, "dry_run": self.core_dry_run, "items": items})
        if path == "/due":
            items = self.items
            if request.url.params.get("claim") == "true":
                self.items = []  # reservados não voltam
            return httpx.Response(200, json={"ok": True, "dry_run": self.core_dry_run, "items": items})
        if self.fail_posts:
            self.fail_posts -= 1
            return httpx.Response(500)
        body = json.loads(request.content)
        if path.startswith("/dispatches/"):
            self.statuses.append({"dispatch_id": path.split("/")[2], **body})
            return httpx.Response(200, json={"ok": True})
        if path == "/reports":
            dup = any(r["provider_event_id"] == body["provider_event_id"] for r in self.reports)
            self.reports.append(body)
            reply = "Next2U: obrigado, sua resposta foi registrada."
            return httpx.Response(200, json={"ok": True, "duplicate": dup, "suggested_reply_text": reply})
        return httpx.Response(404)


class FakeSmClick:
    def __init__(self):
        self.templates = [ex.EXPECTED_TEMPLATES[i] for i in range(10)]
        self.sent = []
        self.texts = []
        self.mode = "ok"
        self.chat = {}  # protocol -> list of messages

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert request.headers.get("X-API-KEY") == "smc-token-synthetic"
        path = request.url.path
        if path == f"/instances/{INSTANCE}/templates/":
            data = [{"id": f"tpl-{n}", "name": n, "category": "UTILITY", "lang": "pt_BR", "status": "APPROVED"}
                    for n in self.templates]
            return httpx.Response(200, json={"status": True, "data": data})
        if path == "/attendances/chats/message":
            return httpx.Response(200, json={"count": 1, "results": self.chat.get(request.url.params.get("protocol"), [])})
        if path == "/instances/messages":
            body = json.loads(request.content)
            if body["type"] == "text":
                self.texts.append(body)
                return httpx.Response(200, json={"status": True, "message": "ok"})
            if self.mode == "timeout":
                raise httpx.ReadTimeout("timeout sintético", request=request)
            if self.mode == "reject":
                return httpx.Response(400, json={"status": False, "message": "template inválido"})
            self.sent.append(body)
            return httpx.Response(200, json={"status": True, "message": "Mensagem enviada com sucesso"})
        return httpx.Response(404)


@pytest.fixture
def env(tmp_path):
    core = FakeCore()
    smc = FakeSmClick()
    store = st.Store.from_url(f"sqlite:///{tmp_path / 'conn.db'}")
    store.apply_schema()
    settings = ConnectorSettings(
        enabled=True, dry_run=False, core_base_url="https://core.invalid", core_api_key="core-key-synthetic",
        smclick_api_token="smc-token-synthetic", smclick_instance_id=INSTANCE, webhook_secret=SECRET,
        database_url="sqlite://", webhook_verify_via_api=True,
    )
    core_client = CoreClient("https://core.invalid", "core-key-synthetic", transport=httpx.MockTransport(core.handler))
    smc_client = SmClickApi("https://smclick.invalid", "smc-token-synthetic", INSTANCE,
                            transport=httpx.MockTransport(smc.handler))
    return {"core": core, "smc": smc, "store": store, "settings": settings, "cc": core_client, "sc": smc_client}


def run(e, settings=None, now=NOW):
    return ex.run_once(settings or e["settings"], core=e["cc"], smc=e["sc"], store=e["store"], now=now)


# ------------------------------------------------------------------ executor


def test_disabled_calls_nothing(env):
    out = run(env, replace(env["settings"], enabled=False))
    assert out == {"ran": False, "reason": "SMCLICK_CONNECTOR_ENABLED=false"}
    assert env["core"].calls == [] and env["smc"].sent == []


def test_defaults_are_off():
    s = ConnectorSettings()
    assert s.enabled is False and s.dry_run is True and s.send_replies is False


def test_dry_run_never_claims_sends_or_writes(env):
    env["core"].items = [make_item("wad_1")]
    out = run(env, replace(env["settings"], dry_run=True))
    assert out["counts"] == {"would_send": 1}
    assert [c[2].get("claim") for c in env["core"].calls] == ["false"]
    assert env["smc"].sent == [] and env["store"].counts()["dispatches"] == {}


def test_missing_templates_stop_before_claim(env):
    env["smc"].templates = env["smc"].templates[:9]
    env["core"].items = [make_item("wad_1")]
    out = run(env)
    assert out["stopped"] == "templates_not_approved"
    assert env["core"].calls == [] and env["smc"].sent == []


def test_welcome_first_and_never_resent(env):
    welcome = make_item("wad_w", "WELCOME", phone=PHONE2, consent="cons_2")
    env["core"].items = [make_item("wad_1"), welcome]
    out = run(env)
    assert out["counts"] == {"accepted": 2}
    assert env["smc"].sent[0]["content"]["template_id"] == "tpl-next2u_welcome_patient_v1"
    sent = env["smc"].sent[1]
    assert sent["type"] == "template" and sent["instance"] == INSTANCE
    assert sent["content"]["telephone"] == "5521900000001"
    assert sent["content"]["variables"] == {"body": ["Medicamento Fictício A"]}
    # Core (ou outra execução) oferece o mesmo item de novo: não reenvia.
    env["core"].items = [make_item("wad_1"), welcome]
    out = run(env)
    assert out["counts"] == {"skipped_already_known": 2}
    assert len(env["smc"].sent) == 2


def test_body_variable_order_matches_template_positions():
    assert body_variables({"quando": "10/12 14h", "conteudo": "Consulta", "nome": "Pessoa Fictícia"}) == [
        "Pessoa Fictícia", "Consulta", "10/12 14h"]


def test_uncertain_acceptance_is_never_retried(env):
    env["smc"].mode = "timeout"
    env["core"].items = [make_item("wad_1")]
    out = run(env)
    assert out["counts"] == {"uncertain": 1}
    assert env["core"].statuses == []  # Core decide UNCERTAIN pelo lease
    assert env["store"].get_dispatch("wad_1")["state"] == st.UNCERTAIN
    env["smc"].mode = "ok"
    env["core"].items = [make_item("wad_1")]
    run(env)
    assert env["smc"].sent == []


def test_explicit_rejection_posts_failed(env):
    env["smc"].mode = "reject"
    env["core"].items = [make_item("wad_1")]
    run(env)
    assert env["core"].statuses == [{"dispatch_id": "wad_1", "status": "FAILED",
                                     "provider_event_id": "smcconn:wad_1:rejected", "error_code": "smclick_http_400"}]


@pytest.mark.parametrize(
    "item_kw,settings_kw,reason",
    [
        ({"lease": NOW + timedelta(seconds=10)}, {}, "lease_expired_before_send"),
        ({"role": "caregiver"}, {}, None),
    ],
)
def test_connector_blocks_post_failed_without_sending(env, item_kw, settings_kw, reason):
    env["core"].items = [make_item("wad_1", **item_kw)]
    run(env, replace(env["settings"], **settings_kw))
    if reason is None:
        assert len(env["smc"].sent) == 1
        return
    assert env["smc"].sent == []
    assert env["core"].statuses[0]["status"] == "FAILED" and env["core"].statuses[0]["error_code"] == reason


def test_unapproved_template_blocks(env):
    env["core"].items = [make_item("wad_1")]
    env["core"].items[0]["meta_template"]["name"] = "next2u_unknown_patient_v1"
    run(env)
    assert env["smc"].sent == [] and env["core"].statuses[0]["error_code"] == "template_not_approved"


def test_core_dry_run_or_masked_items_are_never_sent(env):
    env["core"].core_dry_run = True
    env["core"].items = [make_item("wad_1", dry=True, token=None, phone="+551*****01")]
    out = run(env)
    assert out["counts"] == {"core_dry_run_items": 1} and env["smc"].sent == []
    env["core"].core_dry_run = False
    env["core"].items = [make_item("wad_2", phone="+551*****01")]
    out = run(env)
    assert out["counts"] == {"skipped_not_sendable": 1} and env["smc"].sent == []


def test_second_item_same_phone_is_deferred(env):
    env["core"].items = [make_item("wad_1"), make_item("wad_2", "CARE_ITEM")]
    out = run(env)
    assert out["counts"] == {"accepted": 1, "blocked_deferred_same_recipient": 1}
    assert env["core"].statuses[0]["dispatch_id"] == "wad_2"
    assert env["core"].statuses[0]["error_code"] == "deferred_same_recipient"
    stored = env["store"].get_dispatch("wad_2")
    assert stored["state"] == st.DEFERRED
    assert env["store"].known("wad_2", "wa1.wad_2") is False


def test_deferred_same_recipient_retries_after_bind_window(env):
    env["core"].items = [make_item("wad_1"), make_item("wad_2", "CARE_ITEM")]
    run(env)
    assert len(env["smc"].sent) == 1
    env["store"].set_state("wad_1", st.BOUND)
    env["core"].items = [make_item("wad_2", "CARE_ITEM")]
    env["core"].statuses.clear()
    later = NOW + timedelta(minutes=16)
    env["core"].items[0]["lease_until"] = (later + timedelta(minutes=10)).isoformat()
    out = run(env, now=later)
    assert out["counts"].get("accepted") == 1
    assert len(env["smc"].sent) == 2
    assert env["store"].get_dispatch("wad_2")["state"] == st.ACCEPTED
    assert env["core"].statuses == []


def test_core_gate_closed_stops(env):
    env["core"].gate_closed = True
    assert run(env)["stopped"] == "core_503_gate_closed"


def test_core_post_failure_goes_to_outbox_and_drains(env):
    env["smc"].mode = "reject"
    env["core"].fail_posts = 1
    env["core"].items = [make_item("wad_1")]
    run(env)
    assert env["store"].counts()["events"] == {"PENDING": 1}
    out = run(env)
    assert out["outbox"] == {"FORWARDED": 1} and len(env["core"].statuses) == 1


def test_config_problems_block_real_send(env):
    out = run(env, replace(env["settings"], smclick_instance_id=""))
    assert out["stopped"].startswith("config:")
    assert not any(c[1] == "/due" for c in env["core"].calls)


# ------------------------------------------------------------------ webhook


def msg_event(event, message_id, *, from_me, stage="sent", type_="template", phone=PHONE, quoted=None, text=None,
              instance=INSTANCE, protocol=7):
    return {
        "event": event, "event_time": NOW.isoformat(),
        "infos": {
            "chat": {"id": "chat-1", "protocol": protocol, "instance": {"id": instance},
                     "contact": {"telephone": phone.lstrip("+"), "name": "Pessoa Fictícia"}, "group": None},
            "message": {"id": message_id, "type": type_, "from_me": from_me, "stage": stage,
                        "whatsapp_id": f"wamid.{message_id}", "content": {"text": text or ""},
                        "quoted": quoted, "instance": {"id": instance}, "internal": False,
                        "sent_at": NOW.isoformat(), "fail_reason": "x" if stage == "failed" else None},
        },
    }


@pytest.fixture
def hook(env):
    app = create_app(env["settings"], store=env["store"], core=env["cc"], smc=env["sc"], limiter=RateLimiter(1000))
    token = env["settings"].webhook_path_token()
    client = TestClient(app)

    def post(payload, *, register=True, tok=None):
        if register:
            m = payload["infos"]["message"]
            env["smc"].chat.setdefault(str(payload["infos"]["chat"]["protocol"]), []).append(
                {"id": m["id"], "from_me": m["from_me"]})
        return client.post(f"/smclick/webhook/{tok or token}", json=payload)

    return post


def accept_one(env, did="wad_1", **kw):
    env["core"].items = [make_item(did, **kw)]
    run(env)
    assert env["store"].get_dispatch(did)["state"] == st.ACCEPTED


def test_webhook_auth_instance_and_verification(env, hook):
    assert hook(msg_event("new-chat-message-sent", "m1", from_me=True), tok="x" * 64).status_code == 404
    r = hook(msg_event("new-chat-message-sent", "m1", from_me=True, instance="other"))
    assert r.json()["outcome"] == "IGNORED_INSTANCE"
    r = hook(msg_event("new-chat-message-sent", "m2", from_me=True), register=False)
    assert r.status_code == 403 and r.json()["outcome"] == "unverified_message"
    assert hook({"event": "chat-finished", "infos": {}}, register=False).json()["outcome"] == "IGNORED_EVENT"


def test_webhook_disabled_drops_with_2xx_and_touches_nothing(env):
    class Boom:
        def __getattr__(self, name):
            raise AssertionError("não deveria tocar em " + name)

    app = create_app(replace(env["settings"], enabled=False), store=Boom(), core=Boom(), smc=Boom())
    tok = env["settings"].webhook_path_token()
    c = TestClient(app)
    r = c.post(f"/smclick/webhook/{tok}", json=msg_event("new-chat-message", "m", from_me=False, text="sair"))
    assert r.status_code == 200 and r.json()["outcome"] == "DISABLED_DROPPED"
    assert c.post(f"/smclick/webhook/{'x' * 64}", json={}).status_code == 404
    assert c.post(f"/smclick/webhook/{tok}", content=b"nao-json").status_code == 200
    assert env["core"].calls == []


def test_sent_event_binds_and_posts_sent_once(env, hook):
    accept_one(env)
    assert hook(msg_event("new-chat-message-processing", "m1", from_me=True, stage="processing")).json()["outcome"] == "BOUND"
    r = hook(msg_event("new-chat-message-sent", "m1", from_me=True))
    assert r.json()["outcome"] == "FORWARDED"
    # A mesma mensagem chega de novo (reenvio do SM Click e new-chat-message com stage=sent).
    assert hook(msg_event("new-chat-message-sent", "m1", from_me=True)).json()["outcome"] == "DUPLICATE"
    assert hook(msg_event("new-chat-message", "m1", from_me=True)).json()["outcome"] == "DUPLICATE"
    assert env["core"].statuses == [{"dispatch_id": "wad_1", "status": "SENT", "provider_event_id": "smc:m1:sent",
                                     "occurred_at": NOW.isoformat(), "provider_message_id": "wamid.m1"}]


def test_failed_stage_posts_failed(env, hook):
    accept_one(env)
    hook(msg_event("new-chat-message", "m1", from_me=True, stage="processing"))
    hook(msg_event("new-chat-message", "m1", from_me=True, stage="failed"))
    assert env["core"].statuses[-1]["status"] == "FAILED"


def test_attendant_text_is_not_bound(env, hook):
    accept_one(env)
    r = hook(msg_event("new-chat-message", "m9", from_me=True, type_="text"))
    assert r.json()["outcome"] == "IGNORED_NOT_CONNECTOR_TYPE"
    assert env["store"].get_dispatch("wad_1")["state"] == st.ACCEPTED


def bound(env, hook, did="wad_1", mid="m1", **kw):
    accept_one(env, did, **kw)
    hook(msg_event("new-chat-message-sent", mid, from_me=True, phone=kw.get("phone", PHONE)))


def test_quoted_button_reply_maps_to_code(env, hook):
    bound(env, hook)
    r = hook(msg_event("new-chat-message", "r1", from_me=False, type_="list_response", stage="received",
                       quoted={"id": "m1"}, text="Já segui"))
    assert r.json() == {"ok": True, "outcome": "FORWARDED", "matched_by": "quoted"}
    assert env["core"].reports == [{"dispatch_id": "wad_1", "provider_event_id": "smc:r1:reply", "report_code": "DONE",
                                    "occurred_at": NOW.isoformat()}]


def test_sair_goes_as_keyword_and_free_text_never_leaves(env, hook):
    bound(env, hook)
    hook(msg_event("new-chat-message", "r1", from_me=False, stage="received", text=" sair! "))
    hook(msg_event("new-chat-message", "r2", from_me=False, stage="received", text="estou com dor de cabeça"))
    assert env["core"].reports[0]["keyword"] == "SAIR" and "report_code" not in env["core"].reports[0]
    assert env["core"].reports[1]["report_code"] == "OTHER"
    assert "dor" not in json.dumps(env["core"].reports)


def test_duplicate_reply_does_not_repost_or_rereply(env, hook):
    env["settings"] = replace(env["settings"], send_replies=True)
    app = create_app(env["settings"], store=env["store"], core=env["cc"], smc=env["sc"], limiter=RateLimiter(1000))
    client = TestClient(app)
    tok = env["settings"].webhook_path_token()
    bound(env, hook)
    ev = msg_event("new-chat-message", "r1", from_me=False, stage="received", quoted={"id": "m1"}, text="Já segui")
    env["smc"].chat["7"].append({"id": "r1", "from_me": False})
    assert client.post(f"/smclick/webhook/{tok}", json=ev).json()["outcome"] == "FORWARDED"
    assert client.post(f"/smclick/webhook/{tok}", json=ev).json()["outcome"] == "DUPLICATE"
    assert len(env["core"].reports) == 1 and len(env["smc"].texts) == 1
    assert env["smc"].texts[0]["content"]["telephone"] == "5521900000001"


def test_shared_phone_without_quote_is_ambiguous(env, hook):
    bound(env, hook, "wad_1", "m1", consent="cons_1")
    # Outro consentimento (cuidador) no mesmo telefone, fora da janela de envio simultâneo.
    later = NOW + timedelta(minutes=20)
    env["core"].items = [make_item("wad_2", consent="cons_2", role="caregiver", lease=later + timedelta(minutes=10))]
    run(env, now=later)
    hook(msg_event("new-chat-message-sent", "m2", from_me=True))
    r = hook(msg_event("new-chat-message", "r1", from_me=False, stage="received", text="Já segui"))
    assert r.json()["outcome"] == "AMBIGUOUS"
    assert env["core"].reports == []
    # Com citação, resolve sem adivinhar.
    r = hook(msg_event("new-chat-message", "r2", from_me=False, stage="received", quoted={"id": "m2"}, text="sair"))
    assert r.json()["matched_by"] == "quoted" and env["core"].reports[0]["dispatch_id"] == "wad_2"


def test_no_phone_or_text_in_store_or_logs(env, hook, caplog):
    caplog.set_level(logging.DEBUG)
    bound(env, hook)
    hook(msg_event("new-chat-message", "r1", from_me=False, stage="received", quoted={"id": "m1"}, text="Tenho dúvida"))
    dump = []
    with env["store"].engine.connect() as conn:
        for t in ("smc_conn_dispatches", "smc_conn_events"):
            dump += [str(dict(r)) for r in conn.execute(st.text(f"SELECT * FROM {t}")).mappings()]
    blob = " ".join(dump) + caplog.text
    for secret in ("900000001", "Fictício", "Tenho dúvida", "Pessoa", "smc-token-synthetic", "core-key-synthetic", SECRET):
        assert secret not in blob


def test_rate_limit(env):
    app = create_app(env["settings"], store=env["store"], core=env["cc"], smc=env["sc"], limiter=RateLimiter(1))
    c = TestClient(app)
    tok = env["settings"].webhook_path_token()
    c.post(f"/smclick/webhook/{tok}", json={"event": "chat-finished"})
    assert c.post(f"/smclick/webhook/{tok}", json={"event": "chat-finished"}).status_code == 429


def test_purge_keeps_open_items(env):
    accept_one(env)
    env["smc"].mode = "reject"
    env["core"].items = [make_item("wad_2", phone=PHONE2)]
    run(env)
    out = env["store"].purge(days=90, apply=True, now=NOW + timedelta(days=200))
    assert out["dispatches"] == 1  # REJECTED sai; ACCEPTED (aberto) fica
    assert env["store"].get_dispatch("wad_1") is not None


def test_pilot_claims_only_the_selected_fictional_patient(env):
    allowed = make_item("wad_test", pid="PAT-FICT-A")
    excluded = make_item("wad_excluded", pid="PAT-FICT-B", phone=PHONE2)
    env["core"].items = [allowed, excluded]
    out = run(env, replace(env["settings"], patient_allowlist=frozenset({"PAT-FICT-A"})))
    assert out["counts"] == {"accepted": 1}
    assert env["core"].calls == [("POST", "/due/scoped", {})]
    assert env["core"].items == [excluded]
    assert env["core"].statuses == []
    assert env["store"].get_dispatch("wad_excluded") is None
    assert len(env["smc"].sent) == 1


def test_pilot_never_falls_back_to_unscoped_claim_if_core_is_old(env):
    env["core"].scoped_supported = False
    out = run(env, replace(env["settings"], patient_allowlist=frozenset({"PAT-FICT-A"})))
    assert out["stopped"] == "core_error:http_404"
    assert env["core"].calls == [("POST", "/due/scoped", {})]
    assert env["core"].statuses == [] and env["smc"].sent == []


def test_unexpected_patient_is_never_reported_or_sent_by_connector(env):
    env["core"].honor_scope = False
    env["core"].items = [make_item("wad_excluded", pid="PAT-FICT-B")]
    out = run(env, replace(env["settings"], patient_allowlist=frozenset({"PAT-FICT-A"})))
    assert out["counts"] == {"unexpected_patient_scope": 1}
    assert env["core"].statuses == [] and env["smc"].sent == []
    assert env["store"].get_dispatch("wad_excluded") is None
