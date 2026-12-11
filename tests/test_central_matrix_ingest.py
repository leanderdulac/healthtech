"""Matriz de alertas → Central (ops_alerts): política aprovada em 11/12/2026. Só dados sintéticos."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, text

from src.ops import central_store as cs
from src.ops import operational_patients as op

_ENROLLMENTS = """CREATE TABLE enrollments (patient_id TEXT PRIMARY KEY, display_name TEXT, phone TEXT, programs TEXT,
 diseases TEXT, is_demo INTEGER DEFAULT 0, municipality_id TEXT, ubs_id TEXT, microarea_id TEXT, created_at TEXT, updated_at TEXT)"""
__all__ = ["db", "test_critico_opens_level3_now_and_repeat_goes_to_timeline", "test_moderado_opens_level2_unless_false_positive_filter", "test_isolated_leve_stays_in_history_and_third_in_7_days_opens_level1", "test_leves_outside_7_day_window_do_not_add_up", "test_count_restarts_after_alert_is_closed", "test_model_prediction_alone_never_opens_alert", "test_level_rises_with_severity_and_never_drops", "test_patient_without_territory_is_logged_not_alerted", "test_without_db_or_schema_is_a_noop", "test_kill_switch"]  # reexportados no job PostgreSQL (test_wearable_durable_store)
T0 = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(params=["sqlite", "postgres"])
def db(request, tmp_path):
    if request.param == "postgres":
        from tests.support_wearable_db import POSTGRES_URL, require_postgres

        require_postgres()  # pula fora do job PostgreSQL do CI (lá é obrigatório)
        # Schema próprio: não encosta nas tabelas dos testes do armazenamento durável.
        admin = create_engine(POSTGRES_URL)
        with admin.begin() as conn:
            conn.execute(text("DROP SCHEMA IF EXISTS central_matrix_test CASCADE"))
            conn.execute(text("CREATE SCHEMA central_matrix_test"))
        admin.dispose()
        engine = create_engine(POSTGRES_URL, connect_args={"options": "-csearch_path=central_matrix_test -ctimezone=UTC"})
    else:
        engine = create_engine(f"sqlite:///{tmp_path / 'matrix.db'}")
    cs.apply_schema(engine, confirm=True)
    cs.apply_schema(engine, confirm=True)  # idempotente (010 + 012)
    with engine.begin() as conn:
        conn.execute(text(_ENROLLMENTS))
        conn.execute(text("INSERT INTO enrollments (patient_id, display_name, is_demo, municipality_id, ubs_id, microarea_id) "
                          "VALUES ('PAT-A', 'Sintético A', 1, 'mun-a', 'ubs-1', 'ma-1'), "
                          "('PAT-SEM', 'Sintético sem território', 1, NULL, NULL, NULL)"))
    op.set_engine(engine)
    try:
        yield engine
    finally:
        op.reset_engine()
        if request.param == "postgres":
            engine.dispose()


def _matrix(rule_id, severity, *, fp=False, decision="rule_only", true_alert=True, hits=None, engine="alert_matrix_rules"):
    return {
        "is_true_alert": true_alert, "is_false_positive": fp, "severity": severity, "decision": decision,
        "primary_rule_id": rule_id if true_alert else None, "engine": engine, "matrix_version": "test",
        "rule_hits": hits if hits is not None else [{"rule_id": rule_id, "category": "x", "severity": severity,
                                                     "name": "sintética", "matched": True}],
    }


def _ingest(matrix, at, ref, patient="PAT-A", **kw):
    return cs.ingest_matrix_result(patient, matrix, occurred_at=at, received_at=at, reading_ref=ref, **kw)


def _alerts(engine):
    with engine.connect() as conn:
        return [dict(r) for r in conn.execute(text("SELECT * FROM ops_alerts ORDER BY created_at, alert_id")).mappings()]


def _events(engine, alert_id):
    with engine.connect() as conn:
        return [r[0] for r in conn.execute(text("SELECT action FROM ops_record_events WHERE entity_id=:a "
                                                "ORDER BY occurred_at, event_id"), {"a": alert_id})]


def _occurrences(engine):
    with engine.connect() as conn:
        return [dict(r) for r in conn.execute(text("SELECT * FROM ops_matrix_occurrences ORDER BY occurred_at")).mappings()]


def test_critico_opens_level3_now_and_repeat_goes_to_timeline(db):
    first = _ingest(_matrix("n2u_034", "critico"), T0, "r1")
    assert first["outcome"] == "ALERT_OPENED" and first["level"] == 3
    [alert] = _alerts(db)
    assert alert["alert_level"] == 3 and alert["alert_type"] == "n2u_034" and alert["status"] == "NEW"
    assert alert["source"] == "ALERT_MATRIX" and (alert["municipality_id"], alert["ubs_id"], alert["microarea_id"]) == ("mun-a", "ubs-1", "ma-1")
    assert alert["display_name"]  # nome vem do catálogo do motor
    assert cs._iso(alert["nurse_conduct_deadline_at"]).startswith("2026-12-10T14:00")  # decisão da Enfermeira em 2 h
    # mesma leitura reenviada: nada muda
    assert _ingest(_matrix("n2u_034", "critico"), T0, "r1")["outcome"] == "DUPLICATE_READING"
    # nova ocorrência: sem duplicar alerta, entra na timeline
    again = _ingest(_matrix("n2u_034", "critico"), T0 + timedelta(minutes=10), "r2")
    assert again["outcome"] == "ALERT_UPDATED" and again["alert_id"] == alert["alert_id"]
    assert len(_alerts(db)) == 1
    assert _events(db, alert["alert_id"]) == ["ALERT_RECORDED", "ALERT_MATRIX_REPEAT"]
    # regra diferente → outro alerta (dedupe é por paciente + regra)
    assert _ingest(_matrix("n2u_092", "critico"), T0, "r3")["outcome"] == "ALERT_OPENED"
    assert len(_alerts(db)) == 2


def test_moderado_opens_level2_unless_false_positive_filter(db):
    fp = _ingest(_matrix("n2u_031", "moderado", fp=True), T0, "r1")
    assert fp["outcome"] == "HISTORY_FALSE_POSITIVE" and fp["alert_id"] is None
    # forma real da matriz quando o filtro segura: severidade none, sem regra principal, hits mantidos
    suppressed = _matrix("n2u_031", "none", fp=True, decision="suppressed_sample_discrepancy", true_alert=False,
                         hits=[{"rule_id": "n2u_031", "severity": "moderado", "matched": True}])
    assert _ingest(suppressed, T0 + timedelta(minutes=1), "r2")["outcome"] == "HISTORY_FALSE_POSITIVE"
    assert _alerts(db) == []
    assert [o["outcome"] for o in _occurrences(db)] == ["HISTORY_FALSE_POSITIVE"] * 2
    ok = _ingest(_matrix("n2u_031", "moderado"), T0 + timedelta(minutes=2), "r3")
    assert ok["outcome"] == "ALERT_OPENED" and ok["level"] == 2
    assert _alerts(db)[0]["alert_level"] == 2


def test_isolated_leve_stays_in_history_and_third_in_7_days_opens_level1(db):
    r1 = _ingest(_matrix("n2u_030", "leve"), T0, "r1")
    assert r1["outcome"] == "HISTORY" and _alerts(db) == []
    assert _ingest(_matrix("n2u_030", "leve"), T0 + timedelta(days=3), "r2")["outcome"] == "HISTORY"
    # outra regra leve não soma
    assert _ingest(_matrix("n2u_091", "leve"), T0 + timedelta(days=4), "r3")["outcome"] == "HISTORY"
    third = _ingest(_matrix("n2u_030", "leve"), T0 + timedelta(days=6, hours=23), "r4")
    assert third["outcome"] == "ALERT_OPENED" and third["level"] == 1
    [alert] = _alerts(db)
    assert alert["alert_level"] == 1 and alert["alert_type"] == "n2u_030"
    assert cs._iso(alert["occurred_at"]).startswith("2026-12-10T12:00")  # 1ª ocorrência da série
    assert _events(db, alert["alert_id"]) == ["ALERT_MATRIX_REPEAT", "ALERT_MATRIX_REPEAT", "ALERT_RECORDED"]
    # 4ª leve com alerta aberto: só timeline
    assert _ingest(_matrix("n2u_030", "leve"), T0 + timedelta(days=7), "r5")["outcome"] == "ALERT_UPDATED"
    assert len(_alerts(db)) == 1


def test_leves_outside_7_day_window_do_not_add_up(db):
    _ingest(_matrix("n2u_030", "leve"), T0, "r1")
    _ingest(_matrix("n2u_030", "leve"), T0 + timedelta(days=5), "r2")
    assert _ingest(_matrix("n2u_030", "leve"), T0 + timedelta(days=8), "r3")["outcome"] == "HISTORY"
    assert _alerts(db) == []
    assert _ingest(_matrix("n2u_030", "leve"), T0 + timedelta(days=9), "r4")["outcome"] == "ALERT_OPENED"


def test_count_restarts_after_alert_is_closed(db):
    for i in range(3):
        _ingest(_matrix("n2u_030", "leve"), T0 + timedelta(hours=i), f"r{i}")
    [alert] = _alerts(db)
    with db.begin() as conn:
        conn.execute(text("UPDATE ops_alerts SET status='CLOSED', closed_at=:t WHERE alert_id=:a"),
                     {"t": T0 + timedelta(hours=4), "a": alert["alert_id"]})
    assert _ingest(_matrix("n2u_030", "leve"), T0 + timedelta(hours=5), "r9")["outcome"] == "HISTORY"
    assert len(_alerts(db)) == 1


def test_model_prediction_alone_never_opens_alert(db):
    ml_only = {"is_true_alert": True, "is_false_positive": False, "severity": "critico", "decision": "ml_alert",
               "primary_rule_id": None, "rule_hits": [], "engine": "alert_matrix_ml", "ml": {"p_true_alert": 0.99}}
    assert _ingest(ml_only, T0, "r1")["action"] == "ignore"
    # regra principal que não disparou (ex.: rótulo vindo do modelo) também não abre
    bogus = _matrix("n2u_034", "critico", hits=[{"rule_id": "n2u_030", "severity": "leve", "matched": True}])
    assert _ingest(bogus, T0, "r2")["reason"] == "regra_principal_sem_disparo"
    # fluxo de cuidado/escore sem regra da matriz
    flow = {"is_true_alert": True, "severity": "moderado", "decision": "care_flow_overlay", "primary_rule_id": None, "rule_hits": []}
    assert _ingest(flow, T0, "r3")["action"] == "ignore"
    assert _ingest(_matrix(None, "none", true_alert=False, hits=[]), T0, "r4")["action"] == "ignore"
    assert _alerts(db) == [] and _occurrences(db) == []


def test_level_rises_with_severity_and_never_drops(db):
    for i in range(3):
        _ingest(_matrix("n2u_100", "leve"), T0 + timedelta(hours=i), f"r{i}")
    [alert] = _alerts(db)
    assert alert["alert_level"] == 1
    up = _ingest(_matrix("n2u_100", "moderado"), T0 + timedelta(hours=5), "r5")
    assert up["outcome"] == "ALERT_UPDATED"
    [alert] = _alerts(db)
    assert alert["alert_level"] == 2 and alert["version"] == 2
    assert cs._iso(alert["received_at"]).startswith("2026-12-10T17:00")  # prazo do novo nível conta da escalada
    assert cs._iso(alert["nurse_conduct_deadline_at"]).startswith("2026-12-10T19:00")
    _ingest(_matrix("n2u_100", "critico"), T0 + timedelta(hours=6), "r6")
    assert _alerts(db)[0]["alert_level"] == 3
    _ingest(_matrix("n2u_100", "leve"), T0 + timedelta(hours=7), "r7")
    _ingest(_matrix("n2u_100", "moderado"), T0 + timedelta(hours=8), "r8")
    [alert] = _alerts(db)
    assert alert["alert_level"] == 3
    assert _events(db, alert["alert_id"]).count("ALERT_LEVEL_RAISED") == 2


def test_patient_without_territory_is_logged_not_alerted(db):
    res = _ingest(_matrix("n2u_034", "critico"), T0, "r1", patient="PAT-SEM")
    assert res["outcome"] == "NO_TERRITORY" and _alerts(db) == []
    assert _occurrences(db)[0]["outcome"] == "NO_TERRITORY"
    assert _ingest(_matrix("n2u_034", "critico"), T0, "r2", patient="PAT-NAO-CADASTRADO")["outcome"] == "NO_TERRITORY"


def test_without_db_or_schema_is_a_noop(tmp_path):
    op.reset_engine()
    bare = create_engine(f"sqlite:///{tmp_path / 'bare.db'}")
    assert cs.ingest_matrix_result("PAT-A", _matrix("n2u_034", "critico"), engine=bare)["outcome"] == "SKIPPED_NO_SCHEMA"


def test_kill_switch(monkeypatch):
    assert cs.matrix_alerts_enabled()
    monkeypatch.setenv("CENTRAL_MATRIX_ALERTS", "off")
    assert not cs.matrix_alerts_enabled()
