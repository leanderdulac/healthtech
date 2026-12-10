/* Convites do tablet ACS/enfermagem. Só admin (sessão do painel). Sem segredo no navegador:
   a sessão é o cookie HttpOnly; POST manda Origin do painel (regra CSRF do servidor). */
(function () {
    "use strict";
    const API = "/api/v1/admin/acs/invites";
    const LABEL = { PENDING: "Aguardando primeiro acesso", ACCEPTED: "Acesso ativo", EXPIRED: "Link vencido", REVOKED: "Revogado" };
    const ERRORS = {
        ACS_INVITE_EXISTS: "Já existe um convite em aberto para este e-mail. Use \"Novo link\" na lista.",
        ACS_INVITE_EMAIL_INVALID: "E-mail inválido.",
        ACS_INVITE_NAME_INVALID: "Nome inválido.",
        ACS_TERRITORY_INVALID: "Lotação inválida (use letras, números, ponto, hífen).",
        ACS_INVITES_NOT_CONFIGURED: "Convites ainda não configurados no servidor (Auth0).",
        ACS_INVITE_AUTH0_FAILED: "O Auth0 recusou a operação. Tente de novo em instantes.",
        ACS_INVITE_AUTH0_UNAVAILABLE: "Auth0 indisponível. Tente de novo em instantes.",
        ACS_INVITE_REVOKED: "Convite revogado. Crie um convite novo.",
    };
    const $ = (id) => document.getElementById(id);

    function text(el, value) { el.textContent = value == null ? "" : String(value); return el; }
    function fmt(iso) { if (!iso) return "—"; const d = new Date(iso); return isNaN(d) ? iso : d.toLocaleString("pt-BR", { timeZone: "America/Sao_Paulo" }); }

    async function call(method, url, body) {
        const res = await fetch(url, {
            method, credentials: "same-origin", cache: "no-store",
            headers: body ? { "Content-Type": "application/json" } : {},
            body: body ? JSON.stringify(body) : undefined,
        });
        let data = {};
        try { data = await res.json(); } catch (e) { /* vazio */ }
        if (!res.ok) {
            const detail = data.detail || {};
            const code = detail.error_code || data.error_code || `HTTP_${res.status}`;
            const err = new Error(ERRORS[code] || (res.status === 404 ? "Convites desligados neste servidor." : `Erro ${res.status} (${code}).`));
            err.status = res.status;
            throw err;
        }
        return data;
    }

    function showLink(data) {
        const box = $("convite-link");
        if (data.link) {
            text($("convite-link-text"), data.link);
            box.hidden = false;
        } else {
            box.hidden = true;
        }
        const fb = $("convite-feedback");
        fb.hidden = false;
        text(fb, data.delivery === "email"
            ? `Convite de ${data.display_name}: o Auth0 enviou o e-mail para criar a senha.`
            : `Convite de ${data.display_name} pronto. Copie o link abaixo.`);
    }

    function render(items) {
        const tbody = $("convites-rows");
        tbody.replaceChildren();
        if (!items.length) {
            const tr = document.createElement("tr");
            const td = text(document.createElement("td"), "Nenhum convite ainda.");
            td.colSpan = 6; tr.appendChild(td); tbody.appendChild(tr);
            return;
        }
        for (const it of items) {
            const tr = document.createElement("tr");
            tr.appendChild(text(document.createElement("td"), it.display_name));
            tr.appendChild(text(document.createElement("td"), it.email));
            tr.appendChild(text(document.createElement("td"), (it.assignments || []).map((a) => `${a.municipality_id} / ${a.ubs_id} / ${a.microarea_id}`).join("; ")));
            const st = text(document.createElement("td"), LABEL[it.status] || it.status);
            st.className = `st-${it.status}`; tr.appendChild(st);
            tr.appendChild(text(document.createElement("td"), it.status === "PENDING" || it.status === "EXPIRED" ? fmt(it.expires_at) : (it.status === "ACCEPTED" ? `1º acesso ${fmt(it.accepted_at)}` : fmt(it.revoked_at))));
            const actions = document.createElement("td");
            if (it.status !== "REVOKED") {
                const resend = text(document.createElement("button"), it.status === "ACCEPTED" ? "Link p/ nova senha" : "Novo link");
                resend.className = "btn btn-secondary"; resend.type = "button";
                resend.addEventListener("click", () => act(`${API}/${encodeURIComponent(it.invite_id)}/resend`, null));
                const revoke = text(document.createElement("button"), "Revogar");
                revoke.className = "btn btn-secondary"; revoke.type = "button";
                revoke.addEventListener("click", () => {
                    if (window.confirm(`Revogar o acesso de ${it.display_name}? Ela perde o acesso ao tablet na hora.`)) {
                        act(`${API}/${encodeURIComponent(it.invite_id)}/revoke`, null, true);
                    }
                });
                actions.append(resend, " ", revoke);
            }
            tr.appendChild(actions);
            tbody.appendChild(tr);
        }
    }

    async function load() {
        const data = await call("GET", API);
        render(data.items || []);
    }

    async function act(url, body, isRevoke) {
        try {
            const data = await call("POST", url, body || {});
            if (isRevoke) {
                const fb = $("convite-feedback"); fb.hidden = false;
                text(fb, data.auth0 === "failed"
                    ? `Acesso de ${data.display_name} revogado no Core. O bloqueio no Auth0 falhou; tente revogar de novo depois.`
                    : `Acesso de ${data.display_name} revogado.`);
                $("convite-link").hidden = true;
            } else {
                showLink(data);
            }
            await load();
        } catch (err) {
            const fb = $("convite-feedback"); fb.hidden = false; text(fb, err.message);
        }
    }

    async function init() {
        try {
            const me = await call("GET", "/api/v1/ops/auth/me");
            if (!me.authenticated) { window.location.replace("/dashboard/login.html"); return; }
            if (me.role !== "admin") { const b = $("convites-blocked"); b.hidden = false; text(b, "Só administradores podem convidar profissionais."); return; }
            await load();
            $("convites-new").hidden = false; $("convites-list").hidden = false;
        } catch (err) {
            const b = $("convites-blocked"); b.hidden = false; text(b, err.message);
        }
    }

    $("convite-form").addEventListener("submit", async (ev) => {
        ev.preventDefault();
        const f = new FormData(ev.target);
        const ttl = parseInt(f.get("ttl_hours"), 10);
        const body = {
            email: String(f.get("email") || "").trim(),
            display_name: String(f.get("display_name") || "").trim(),
            assignments: [{ municipality_id: String(f.get("municipality_id") || "").trim(), ubs_id: String(f.get("ubs_id") || "").trim(), microarea_id: String(f.get("microarea_id") || "").trim() }],
        };
        if (!isNaN(ttl)) body.ttl_hours = ttl;
        try {
            const data = await call("POST", API, body);
            showLink(data);
            ev.target.reset();
            await load();
        } catch (err) {
            const fb = $("convite-feedback"); fb.hidden = false; text(fb, err.message); $("convite-link").hidden = true;
        }
    });
    $("btn-copy-link").addEventListener("click", async () => {
        try { await navigator.clipboard.writeText($("convite-link-text").textContent); text($("btn-copy-link"), "Copiado"); } catch (e) { /* seleção manual */ }
    });
    $("btn-hide-link").addEventListener("click", () => { $("convite-link").hidden = true; text($("convite-link-text"), ""); });
    init();
})();
