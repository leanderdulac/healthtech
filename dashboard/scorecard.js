/* Scorecard pós-implantação: só métricas agregadas, autenticado. */
(function () {
    "use strict";

    const REASON_LABELS = {
        SENSOR_FALSE_ALARM: "Falso alarme de sensor",
        MOTION_ARTIFACT: "Artefato de movimento",
        ALREADY_EVALUATED_STABLE: "Já avaliado / estável",
        CONDUCT_ADJUSTED: "Conduta ajustada",
        READING_ERROR: "Erro de leitura",
        OTHER: "Outro",
    };

    function headers() {
        const details = window.HealthtechDeviceDetails || {};
        const apiKey = localStorage.getItem("api_key") || "";
        const sessionUser = document.getElementById("header-user") && !document.getElementById("header-user").hidden;
        if (typeof details.buildReadHeaders === "function") {
            return details.buildReadHeaders(apiKey, !!sessionUser, {});
        }
        const out = {};
        if (apiKey && !sessionUser) out["X-API-Key"] = apiKey;
        return out;
    }

    function setStatus(text) {
        const el = document.getElementById("scorecard-status");
        if (el) el.textContent = text;
    }

    function metricCard(label, value) {
        return `<div class="scorecard-metric"><div class="label">${label}</div><div class="value">${value}</div></div>`;
    }

    function pct(rate) {
        const n = Number(rate);
        if (!Number.isFinite(n)) return "0%";
        return `${Math.round(n * 1000) / 10}%`;
    }

    function render(payload) {
        const emptyEl = document.getElementById("scorecard-empty");
        const grid = document.getElementById("scorecard-metrics");
        const reasons = document.getElementById("scorecard-reasons");
        const totals = (payload && payload.totals) || {};
        const follow = totals.follow_up || {};
        if (emptyEl) emptyEl.hidden = !payload.empty;
        if (grid) {
            grid.hidden = false;
            grid.innerHTML = [
                metricCard("Pacientes ativos", totals.active_patients || 0),
                metricCard("Telemetria recente (48 h)", totals.patients_with_recent_telemetry || 0),
                metricCard("Adesão de telemetria", pct(totals.telemetry_adherence_rate)),
                metricCard("Alertas gerados", totals.alerts_generated || 0),
                metricCard("Alertas escalonados", totals.alerts_escalated || 0),
                metricCard("Alertas encerrados", totals.alerts_closed || 0),
                metricCard("Overrides", totals.overrides || 0),
                metricCard("Taxa de override", pct(totals.override_rate)),
                metricCard("Falsos alarmes", totals.false_alarm_overrides || 0),
                metricCard("Transições concluídas", follow.transitions_completed || 0),
                metricCard("Visitas ACS concluídas", follow.visits_completed || 0),
                metricCard("Planos concluídos", follow.care_plans_completed || 0),
            ].join("");
        }
        if (reasons) {
            const dist = totals.override_reasons || {};
            const rows = Object.keys(REASON_LABELS).map((code) =>
                `<tr><td>${REASON_LABELS[code]}</td><td>${dist[code] || 0}</td></tr>`
            ).join("");
            reasons.hidden = false;
            reasons.innerHTML = `<h3>Motivos de override</h3><table><thead><tr><th>Motivo</th><th>Quantidade</th></tr></thead><tbody>${rows}</tbody></table>`;
        }
        const start = payload.window_start || "";
        const end = payload.window_end || "";
        setStatus(`Janela de ${payload.window_days || 30} dias (${start} → ${end}). Somente agregados.`);
    }

    async function loadScorecard(ev) {
        if (ev) ev.preventDefault();
        const mun = (document.getElementById("scorecard-municipality") || {}).value || "";
        const ubs = (document.getElementById("scorecard-ubs") || {}).value || "";
        const days = (document.getElementById("scorecard-days") || {}).value || "30";
        if (!mun.trim()) {
            setStatus("Informe o município.");
            return;
        }
        const qs = new URLSearchParams({ municipality_id: mun.trim(), days: String(days) });
        if (ubs.trim()) qs.set("ubs_id", ubs.trim());
        setStatus("Carregando scorecard…");
        try {
            const res = await fetch(`/api/v1/ops/scorecard?${qs}`, {
                credentials: "same-origin",
                headers: headers(),
            });
            if (res.status === 401 || res.status === 403) {
                setStatus("Entre no painel ou informe a chave de leitura para ver o scorecard.");
                return;
            }
            if (res.status === 422) {
                setStatus("Território ou janela inválidos.");
                return;
            }
            if (!res.ok) {
                setStatus("Scorecard indisponível no momento.");
                return;
            }
            render(await res.json());
        } catch (err) {
            setStatus("Não foi possível consultar o scorecard.");
        }
    }

    function bind() {
        const form = document.getElementById("scorecard-form");
        if (form) form.addEventListener("submit", loadScorecard);
        const original = window.switchTab;
        window.switchTab = function (targetTab) {
            if (typeof original === "function") original(targetTab);
            if (targetTab === "scorecard") {
                const mun = document.getElementById("scorecard-municipality");
                if (mun && mun.value.trim()) loadScorecard();
            }
        };
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", bind);
    } else {
        bind();
    }

    window.HealthtechScorecard = { loadScorecard, render, REASON_LABELS };
})();
