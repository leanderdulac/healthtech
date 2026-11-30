(function () {
    "use strict";
    var MESSAGES = {
        sem_acesso: "Sua conta entrou, mas não tem acesso a este painel. Peça liberação ao administrador.",
        sessao_expirada: "A tentativa de login expirou. Tente de novo.",
        token: "Não foi possível validar o login. Tente de novo.",
        auth0: "O login foi cancelado.",
        indisponivel: "O serviço de login não respondeu. Tente em alguns minutos."
    };
    var params = new URLSearchParams(window.location.search);
    var msg = document.getElementById("login-message");
    var erro = params.get("erro");
    if (msg && erro && Object.prototype.hasOwnProperty.call(MESSAGES, erro)) {
        msg.textContent = MESSAGES[erro];
        msg.hidden = false;
    } else if (msg && params.get("saiu") === "1") {
        msg.textContent = "Você saiu do painel.";
        msg.hidden = false;
    }
    var btn = document.getElementById("btn-login");
    var off = document.getElementById("login-unavailable");
    fetch("/api/v1/ops/auth/me", { cache: "no-store", credentials: "same-origin" })
        .then(function (res) { return res.ok ? res.json() : null; })
        .then(function (data) {
            var auth = (data && data.auth) || {};
            if (data && data.authenticated) {
                window.location.replace("/dashboard/index.html");
                return;
            }
            if (auth.mode === "off" || !auth.configured) {
                if (btn) btn.hidden = true;
                if (off) off.hidden = false;
            }
        })
        .catch(function () { /* mantém o botão; o servidor responde no clique */ });
}());
