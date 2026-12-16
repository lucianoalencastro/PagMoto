import os
import hmac
import json
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired
from datetime import date, datetime, timedelta
from flask import Flask, flash, redirect, render_template, request, session, Response, jsonify
from werkzeug.middleware.proxy_fix import ProxyFix
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_wtf.csrf import CSRFProtect, CSRFError
from sqlalchemy import text, inspect
from models import db, Usuario, Loja, PagamentoAssinatura
from helpers import login_required, loja_required, admin_required
from services import (
    AuthService,
    FechamentoService,
    MotoboyService,
    ConfiguracaoService,
    HistoricoService,
    WebhookService,
    PagamentoService
)

auth_service = AuthService()
fechamento_service = FechamentoService()
motoboy_service = MotoboyService()
config_service = ConfiguracaoService()
historico_service = HistoricoService()
webhook_service = WebhookService()
pagamento_service = PagamentoService()

app = Flask(__name__)
em_producao = bool(os.getenv("RENDER")) or os.getenv("FLASK_ENV") == "production"

secret_key = os.getenv("SECRET_KEY", "").strip()
if em_producao and not secret_key:
    raise RuntimeError("SECRET_KEY precisa estar definida em produção.")

app.secret_key = secret_key or "chave-secreta-dev-pagmoto"
app.config["SESSION_PERMANENT"] = True
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=10)
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = em_producao

if em_producao:
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

limiter = Limiter(
    key_func=get_remote_address,
    app=app,
    storage_uri=os.getenv("LIMITER_STORAGE_URI", "memory://"),
    default_limits=[],
)


@app.errorhandler(429)
def excesso_tentativas(_e):
    if request.path.startswith("/api/") or request.path.startswith("/oauth/"):
        return jsonify({"error": "too_many_requests", "message": "Muitas tentativas. Aguarde alguns instantes."}), 429
    flash("Muitas tentativas seguidas. Aguarde 1 minuto e tente novamente.", "warning")
    return redirect(request.path)


csrf = CSRFProtect(app)


@app.errorhandler(CSRFError)
def erro_csrf(_e):
    if request.path.startswith("/api/"):
        return jsonify({"ok": False, "error": "csrf_invalid", "message": "Sessão expirada. Recarregue a página."}), 400
    flash("Sua sessão expirou ou o formulário ficou aberto por muito tempo. Tente novamente.", "warning")
    return redirect(request.referrer or "/")


database_url = os.getenv("DATABASE_URL", "sqlite:///pagmoto.db")
if database_url.startswith("postgres://"):
    database_url = database_url.replace("postgres://", "postgresql://", 1)

app.config["SQLALCHEMY_DATABASE_URI"] = database_url
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

if database_url.startswith("postgresql://"):
    app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
        "pool_pre_ping": True,
        "pool_recycle": 300,
        "connect_args": {"sslmode": "require"},
    }

db.init_app(app)


def executar_migracoes_automaticas():
    inspector = inspect(db.engine)
    tabelas = inspector.get_table_names()

    with db.engine.begin() as conn:
        if "usuarios" in tabelas:
            colunas_usuarios = [c["name"] for c in inspector.get_columns("usuarios")]
            if "loja_vinculada_id" not in colunas_usuarios:
                conn.execute(text("ALTER TABLE usuarios ADD COLUMN loja_vinculada_id INTEGER"))
            if "cargo" not in colunas_usuarios:
                conn.execute(text("ALTER TABLE usuarios ADD COLUMN cargo VARCHAR(20) NOT NULL DEFAULT 'ADMIN'"))
            if "ativo" not in colunas_usuarios:
                conn.execute(text("ALTER TABLE usuarios ADD COLUMN ativo BOOLEAN NOT NULL DEFAULT TRUE"))
            if "reset_token" not in colunas_usuarios:
                conn.execute(text("ALTER TABLE usuarios ADD COLUMN reset_token VARCHAR(120)"))
            if "reset_token_expira_em" not in colunas_usuarios:
                conn.execute(text("ALTER TABLE usuarios ADD COLUMN reset_token_expira_em TIMESTAMP"))

        if "lojas" in tabelas:
            colunas_lojas = [c["name"] for c in inspector.get_columns("lojas")]
            if "cnpj" not in colunas_lojas:
                conn.execute(text("ALTER TABLE lojas ADD COLUMN cnpj VARCHAR(20)"))
            if "reter_dinheiro_automatico" not in colunas_lojas:
                conn.execute(text("ALTER TABLE lojas ADD COLUMN reter_dinheiro_automatico BOOLEAN NOT NULL DEFAULT FALSE"))
            if "modo_calculo" not in colunas_lojas:
                conn.execute(text("ALTER TABLE lojas ADD COLUMN modo_calculo VARCHAR(20) NOT NULL DEFAULT 'FAIXAS'"))
            if "trabalha_turnos" not in colunas_lojas:
                conn.execute(text("ALTER TABLE lojas ADD COLUMN trabalha_turnos BOOLEAN NOT NULL DEFAULT TRUE"))
            if "api_token_webhook" not in colunas_lojas:
                conn.execute(text("ALTER TABLE lojas ADD COLUMN api_token_webhook VARCHAR(64)"))
            if "pdv_tipo" not in colunas_lojas:
                conn.execute(text("ALTER TABLE lojas ADD COLUMN pdv_tipo VARCHAR(30) NOT NULL DEFAULT 'MANUAL'"))
            if "pdv_id_loja" not in colunas_lojas:
                conn.execute(text("ALTER TABLE lojas ADD COLUMN pdv_id_loja VARCHAR(80)"))
            if "pdv_token_api" not in colunas_lojas:
                conn.execute(text("ALTER TABLE lojas ADD COLUMN pdv_token_api VARCHAR(255)"))
            if "trabalha_madrugada" not in colunas_lojas:
                conn.execute(text("ALTER TABLE lojas ADD COLUMN trabalha_madrugada BOOLEAN NOT NULL DEFAULT FALSE"))
            if "data_turno_ativo" not in colunas_lojas:
                conn.execute(text("ALTER TABLE lojas ADD COLUMN data_turno_ativo DATE"))
            if "turno_ativo" not in colunas_lojas:
                conn.execute(text("ALTER TABLE lojas ADD COLUMN turno_ativo VARCHAR(20)"))
            if "endereco" not in colunas_lojas:
                conn.execute(text("ALTER TABLE lojas ADD COLUMN endereco VARCHAR(255)"))
            if "latitude" not in colunas_lojas:
                conn.execute(text("ALTER TABLE lojas ADD COLUMN latitude FLOAT"))
            if "longitude" not in colunas_lojas:
                conn.execute(text("ALTER TABLE lojas ADD COLUMN longitude FLOAT"))

        if "entregas_tele" in tabelas:
            colunas_entregas = [c["name"] for c in inspector.get_columns("entregas_tele")]
            if "distancia_km" not in colunas_entregas:
                conn.execute(text("ALTER TABLE entregas_tele ADD COLUMN distancia_km FLOAT"))

        if "motoboys" in tabelas:
            colunas_mb = [c["name"] for c in inspector.get_columns("motoboys")]
            if "codigo_externo_pdv" not in colunas_mb:
                conn.execute(text("ALTER TABLE motoboys ADD COLUMN codigo_externo_pdv VARCHAR(80)"))

        if "acertos_motoboys" in tabelas:
            colunas_acertos = [c["name"] for c in inspector.get_columns("acertos_motoboys")]
            if "motoboy_reteve" not in colunas_acertos:
                conn.execute(text("ALTER TABLE acertos_motoboys ADD COLUMN motoboy_reteve NUMERIC(10, 2) DEFAULT 0.00"))
            if "qtd_entregas_avulsas" not in colunas_acertos:
                conn.execute(text("ALTER TABLE acertos_motoboys ADD COLUMN qtd_entregas_avulsas INTEGER DEFAULT 0"))
            if "valor_entregas_avulsas" not in colunas_acertos:
                conn.execute(text("ALTER TABLE acertos_motoboys ADD COLUMN valor_entregas_avulsas NUMERIC(10, 2) DEFAULT 0.00"))

        if "recebimentos_dinheiro" in tabelas:
            colunas_rec = [c["name"] for c in inspector.get_columns("recebimentos_dinheiro")]
            if "retido_motoboy" not in colunas_rec:
                conn.execute(text("ALTER TABLE recebimentos_dinheiro ADD COLUMN retido_motoboy BOOLEAN NOT NULL DEFAULT FALSE"))

        if "rascunhos_recebimentos_dinheiro" in tabelas:
            colunas_rasc = [c["name"] for c in inspector.get_columns("rascunhos_recebimentos_dinheiro")]
            if "retido_motoboy" not in colunas_rasc:
                conn.execute(text("ALTER TABLE rascunhos_recebimentos_dinheiro ADD COLUMN retido_motoboy BOOLEAN NOT NULL DEFAULT FALSE"))


with app.app_context():
    db.create_all()
    executar_migracoes_automaticas()
    import secrets
    lojas_sem_token = Loja.query.filter(
        (Loja.api_token_webhook.is_(None)) | (Loja.api_token_webhook == "")
    ).all()
    if lojas_sem_token:
        for loja_item in lojas_sem_token:
            loja_item.api_token_webhook = secrets.token_urlsafe(24)
        db.session.commit()


@app.after_request
def after_request(response):
    if not request.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Expires"] = 0
        response.headers["Pragma"] = "no-cache"
    return response


@app.context_processor
def inject_app_version():
    return {"app_version": "v2.1"}


@app.context_processor
def inject_global_data():
    usuario = None
    loja_atual = None
    minhas_lojas = []

    if 'user_id' in session:
        usuario = Usuario.query.get(session['user_id'])
        if usuario:
            if getattr(usuario, "loja_vinculada_id", None) and usuario.loja_operacao:
                minhas_lojas = [usuario.loja_operacao] if usuario.loja_operacao.ativo else []
            else:
                minhas_lojas = [loja for loja in usuario.lojas if loja.ativo]

    if 'loja_id' in session:
        loja_atual = Loja.query.get(session['loja_id'])

    return dict(
        usuario_atual=usuario,
        loja_atual=loja_atual,
        minhas_lojas=minhas_lojas
    )


# ==============================================================================
# PLANILHA PRINCIPAL (TURNOS, FAIXAS, TELE A TELE E FECHAMENTO)
# ==============================================================================

@app.route("/", methods=["GET", "POST"])
@loja_required
def index():
    loja_id = session["loja_id"]

    if request.method == "POST":
        data_form = request.form.get("data_fechamento") or date.today().strftime("%Y-%m-%d")
        turno_form = request.form.get("turno_fechamento") or "UNICO"
        try:
            result = fechamento_service.salvar_fechamento(loja_id, request.form)
            flash("Fechamento salvo com sucesso!", "success")
            turno = result.get("turno", turno_form)
            return redirect(f"/?data={result['data']}&turno={turno}")
        except ValueError as e:
            flash(str(e), "danger")
            return redirect(f"/?data={data_form}&turno={turno_form}")

    data_query = request.args.get("data")
    turno_query = request.args.get("turno")
    dados = fechamento_service.montar_planilha_dia(loja_id, data_query, turno_query)
    return render_template("index.html", **dados)


@app.route("/api/rascunho-planilha", methods=["POST"])
@loja_required
def salvar_rascunho_planilha():
    dados = request.get_json(silent=True) or {}
    res = fechamento_service.sincronizar_rascunho_completo(
        loja_id=session["loja_id"],
        data_str=dados.get("data"),
        turno_str=dados.get("turno"),
        payload_planilha=dados.get("planilha", {}),
        itens_dinheiro=dados.get("dinheiro", [])
    )
    return jsonify(res)


@app.route("/api/rascunho-dinheiro", methods=["POST"])
@loja_required
def salvar_rascunho_dinheiro():
    dados = request.get_json(silent=True) or {}
    fechamento_service.sincronizar_rascunho_dinheiro(
        loja_id=session["loja_id"],
        data_str=dados.get("data"),
        turno_str=dados.get("turno"),
        itens=dados.get("itens", [])
    )
    return jsonify({"ok": True})


@app.route("/api/entregas", methods=["POST"])
@loja_required
def adicionar_entrega_tele():
    dados = request.get_json(silent=True) or request.form
    res = fechamento_service.adicionar_entrega_manual(
        loja_id=session["loja_id"],
        data_str=dados.get("data"),
        turno_str=dados.get("turno"),
        motoboy_id=dados.get("motoboy_id"),
        valor_str=dados.get("valor_taxa"),
        numero_pedido=dados.get("numero_pedido", ""),
        bairro=dados.get("bairro", "")
    )
    status_code = 200 if res.get("success") else 400
    return jsonify(res), status_code


@app.route("/api/entregas/<int:entrega_id>/remover", methods=["POST"])
@loja_required
def remover_entrega_tele(entrega_id):
    res = fechamento_service.remover_entrega_manual(session["loja_id"], entrega_id)
    status_code = 200 if res.get("success") else 400
    return jsonify(res), status_code


@app.route("/api/pdv/sincronizar-motoboy", methods=["POST"])
@loja_required
def sincronizar_pdv_motoboy():
    dados = request.get_json(silent=True) or {}
    res = fechamento_service.sincronizar_pdv_motoboy(
        loja_id=session["loja_id"],
        data_str=dados.get("data"),
        turno_str=dados.get("turno"),
        motoboy_id=dados.get("motoboy_id")
    )
    return jsonify(res)


@app.route("/fechamento/pdf", methods=["GET"])
@loja_required
def baixar_pdf_fechamento():
    data_query = request.args.get("data")
    turno_query = request.args.get("turno")
    pdf_bytes = fechamento_service.gerar_pdf_fechamento(session["loja_id"], data_query, turno_query)
    sufixo_turno = f"_{turno_query.lower()}" if turno_query else ""
    nome_arquivo = f"fechamento_{data_query or 'hoje'}{sufixo_turno}.pdf"
    return Response(
        pdf_bytes,
        mimetype="application/pdf",
        headers={"Content-Disposition": f"attachment; filename={nome_arquivo}"}
    )


# ==============================================================================
# AUTENTICAÇÃO, MÚLTIPLAS LOJAS, MINHA CONTA E RECUPERAÇÃO DE SENHA
# ==============================================================================

@app.route("/register", methods=["GET", "POST"])
@limiter.limit("5 per minute", methods=["POST"])
def register():
    if request.method == "POST":
        result = auth_service.register(
            nome=request.form.get("nome"),
            email=request.form.get("email"),
            nome_loja=request.form.get("nome_loja"),
            password=request.form.get("password"),
            confirmation=request.form.get("confirmation")
        )
        if not result["success"]:
            flash(result["message"], "danger")
            return render_template("auth/register.html"), result["status"]

        session["user_id"] = result["user_id"]
        session["loja_id"] = result["loja_id"]
        return redirect("/")

    return render_template("auth/register.html")


@app.route("/login", methods=["GET", "POST"])
@limiter.limit("5 per minute", methods=["POST"])
def login():
    session.clear()

    if request.method == "POST":
        result = auth_service.login(
            email=request.form.get("email"),
            password=request.form.get("password")
        )
        if not result["success"]:
            flash(result["message"], "danger")
            return render_template("auth/login.html"), result["status"]

        session["user_id"] = result["user_id"]
        session.permanent = True

        if result.get("loja_id"):
            session["loja_id"] = result["loja_id"]
            return redirect("/")

        return redirect("/selecionar-loja")

    return render_template("auth/login.html")


@app.route("/logout")
@login_required
def logout():
    session.clear()
    return redirect("/login")


@app.route("/selecionar-loja", methods=["GET", "POST"])
@login_required
def selecionar_loja():
    usuario = Usuario.query.get(session["user_id"])
    if getattr(usuario, "loja_vinculada_id", None) and usuario.loja_operacao:
        lojas = [usuario.loja_operacao] if usuario.loja_operacao.ativo else []
    else:
        lojas = [l for l in usuario.lojas if l.ativo]

    if request.method == "POST":
        loja_id = int(request.form.get("loja_id") or 0)
        if any(l.id == loja_id for l in lojas):
            session["loja_id"] = loja_id
            return redirect("/")
        flash("Loja inválida.", "danger")

    return render_template("selecionar_loja.html", lojas=lojas)


@app.route("/nova-loja", methods=["POST"])
@login_required
def criar_nova_loja():
    usuario = Usuario.query.get(session["user_id"])
    if not usuario or getattr(usuario, "cargo", "ADMIN") != "ADMIN":
        flash("Apenas administradores podem criar novas lojas.", "danger")
        return redirect("/")

    res = auth_service.criar_nova_loja_usuario(
        user_id=session["user_id"],
        nome_loja=request.form.get("nome_loja")
    )
    if res["success"]:
        session["loja_id"] = res["loja_id"]
        flash("Nova unidade criada com 7 dias de período de teste gratuito!", "info")
        return redirect("/assinatura")
    flash(res["message"], "danger")
    return redirect("/selecionar-loja")


@app.route("/esqueci-senha", methods=["GET", "POST"])
@limiter.limit("3 per minute", methods=["POST"])
def esqueci_senha():
    link_gerado = None
    if request.method == "POST":
        res = auth_service.solicitar_recuperacao_senha(
            email=request.form.get("email"),
            base_url=request.host_url.rstrip("/")
        )
        flash(res["message"], "info" if res["success"] else "danger")
        link_gerado = res.get("link_debug")

    return render_template("auth/esqueci_senha.html", link_gerado=link_gerado)


@app.route("/redefinir-senha/<string:token>", methods=["GET", "POST"])
@limiter.limit("5 per minute", methods=["POST"])
def redefinir_senha(token):
    if request.method == "POST":
        res = auth_service.redefinir_senha(
            token=token,
            nova_senha=request.form.get("password"),
            confirmacao=request.form.get("confirmation")
        )
        flash(res["message"], "success" if res["success"] else "danger")
        if res["success"]:
            return redirect("/login")

    return render_template("auth/redefinir_senha.html", token=token)


@app.route("/minha-conta", methods=["GET", "POST"])
@login_required
def minha_conta():
    usuario = Usuario.query.get(session["user_id"])
    loja_id = session.get("loja_id")

    if request.method == "POST":
        acao = request.form.get("acao")
        if acao == "perfil":
            res = auth_service.atualizar_perfil(
                user_id=usuario.id,
                nome=request.form.get("nome"),
                email=request.form.get("email")
            )
            flash(res["message"], "success" if res["success"] else "danger")
        elif acao == "senha":
            res = auth_service.alterar_senha_logado(
                user_id=usuario.id,
                senha_atual=request.form.get("senha_atual"),
                nova_senha=request.form.get("nova_senha"),
                confirmacao=request.form.get("confirmacao")
            )
            flash(res["message"], "success" if res["success"] else "danger")
        elif acao == "novo_operador" and loja_id:
            res = auth_service.cadastrar_operador_loja(
                admin_user_id=usuario.id,
                loja_id=loja_id,
                nome=request.form.get("op_nome"),
                email=request.form.get("op_email"),
                senha=request.form.get("op_senha")
            )
            flash(res["message"], "success" if res["success"] else "danger")
        elif acao == "toggle_operador" and loja_id:
            res = auth_service.alternar_status_operador(
                admin_user_id=usuario.id,
                loja_id=loja_id,
                operador_id=int(request.form.get("operador_id") or 0)
            )
            flash(res["message"], "success" if res["success"] else "danger")
        return redirect("/minha-conta")

    operadores = auth_service.listar_operadores_loja(loja_id) if loja_id else []
    return render_template("minha_conta.html", usuario=usuario, operadores=operadores)


@app.route("/assinatura")
@login_required
@admin_required
def assinatura():
    loja = Loja.query.filter_by(
        id=session["loja_id"],
        usuario_id=session["user_id"],
    ).first()
    if not loja:
        return redirect("/selecionar-loja")

    resumo = pagamento_service.calcular_mensalidade(session["user_id"])
    dias_restantes = (
        (loja.vencimento_assinatura - date.today()).days
        if loja.vencimento_assinatura
        else None
    )
    ultimo_pagamento = (
        PagamentoAssinatura.query
        .filter_by(usuario_id=session["user_id"], status="APROVADO")
        .order_by(PagamentoAssinatura.aprovado_em.desc(), PagamentoAssinatura.id.desc())
        .first()
    )

    if not ultimo_pagamento:
        em_teste = True
    elif loja.vencimento_assinatura and ultimo_pagamento.aprovado_em:
        data_pg = ultimo_pagamento.aprovado_em.date()
        em_teste = loja.vencimento_assinatura < (data_pg + timedelta(days=25))
    else:
        em_teste = False

    return render_template(
        "assinatura.html",
        loja=loja,
        resumo=resumo,
        dias_restantes=dias_restantes,
        em_teste=em_teste,
    )


@app.route("/assinatura/pagar", methods=["POST"])
@login_required
@admin_required
def assinatura_pagar():
    res = pagamento_service.criar_checkout_mensal(
        usuario_id=session["user_id"],
        base_url=request.host_url.rstrip("/"),
    )
    if res.get("success") and res.get("url"):
        return redirect(res["url"])
    flash(res.get("message", "Erro ao iniciar pagamento."), "danger")
    return redirect("/assinatura")


@app.route("/assinatura/loja/<int:loja_id>/desativar", methods=["POST"])
@login_required
@admin_required
def assinatura_desativar_loja(loja_id):
    ativas = (
        Loja.query
        .filter_by(usuario_id=session["user_id"], ativo=True)
        .order_by(Loja.id.asc())
        .all()
    )
    if len(ativas) <= 1:
        flash("Você precisa manter pelo menos 1 loja ativa na conta.", "warning")
        return redirect("/assinatura")

    alvo = next((l for l in ativas if l.id == loja_id), None)
    if not alvo:
        flash("Loja não encontrada.", "danger")
        return redirect("/assinatura")

    alvo.ativo = False
    db.session.commit()

    if session.get("loja_id") == alvo.id:
        restante = next(l for l in ativas if l.id != alvo.id)
        session["loja_id"] = restante.id

    flash(f"Unidade '{alvo.nome}' desativada. O valor da assinatura foi recalculado.", "info")
    return redirect("/assinatura")


@app.route("/api/webhook/mercadopago", methods=["POST"])
@csrf.exempt
def webhook_mercadopago():
    dados = request.get_json(silent=True) or {}
    payment_id = (
        (dados.get("data") or {}).get("id")
        or request.args.get("data.id")
        or request.args.get("id")
    )
    tipo = dados.get("type") or request.args.get("topic") or ""
    if tipo in ("", "order", "payment") and payment_id:
        res = pagamento_service.processar_webhook_mp(str(payment_id))
        return jsonify(res), 200
    return jsonify({"ok": True, "status": "ignorado"}), 200


@app.route("/bloqueado")
def bloqueado():
    return render_template("bloqueado.html")


# ==============================================================================
# MOTOBOYS E PORTAL PÚBLICO DO ENTREGADOR
# ==============================================================================

@app.route("/motoboys", methods=["GET", "POST"])
@loja_required
def motoboys():
    loja_id = session["loja_id"]

    if request.method == "POST":
        res = motoboy_service.cadastrar(
            loja_id=loja_id,
            nome=request.form.get("nome"),
            telefone=request.form.get("telefone"),
            chave_pix=request.form.get("chave_pix"),
            codigo_externo_pdv=request.form.get("codigo_externo_pdv")
        )
        flash(res["message"], "success" if res["success"] else "danger")
        return redirect("/motoboys")

    lista = motoboy_service.listar(loja_id)
    return render_template("motoboys.html", motoboys=lista)


@app.route("/motoboys/<int:motoboy_id>/editar", methods=["POST"])
@loja_required
def editar_motoboy(motoboy_id):
    res = motoboy_service.editar(
        loja_id=session["loja_id"],
        motoboy_id=motoboy_id,
        nome=request.form.get("nome"),
        telefone=request.form.get("telefone"),
        chave_pix=request.form.get("chave_pix"),
        codigo_externo_pdv=request.form.get("codigo_externo_pdv")
    )
    flash(res["message"], "success" if res["success"] else "danger")
    return redirect("/motoboys")


@app.route("/motoboys/<int:motoboy_id>/toggle", methods=["POST"])
@loja_required
def toggle_motoboy(motoboy_id):
    res = motoboy_service.alternar_ativo(session["loja_id"], motoboy_id)
    flash(res["message"], "success" if res["success"] else "danger")
    return redirect("/motoboys")


@app.route("/motoboys/<int:motoboy_id>/novo-link", methods=["POST"])
@loja_required
def novo_link_motoboy(motoboy_id):
    res = motoboy_service.renovar_link_acesso(session["loja_id"], motoboy_id)
    flash(res["message"], "success" if res["success"] else "danger")
    return redirect("/motoboys")


@app.route("/extrato/<string:token>", methods=["GET"])
def app_motoboy(token):
    dados = historico_service.obter_extrato_publico_motoboy(token)
    if not dados:
        return render_template("bloqueado.html"), 404
    return render_template("app_motoboy.html", **dados)


# ==============================================================================
# CONFIGURAÇÕES DA LOJA, FAIXAS DE KM E INTEGRAÇÕES PDV
# ==============================================================================

@app.route("/configuracoes", methods=["GET"])
@loja_required
@admin_required
def configuracoes():
    dados = config_service.carregar_dados(session["loja_id"])
    return render_template("configuracoes.html", **dados)


@app.route("/configuracoes/loja", methods=["POST"])
@loja_required
@admin_required
def atualizar_loja():
    trabalha_turnos = request.form.get("trabalha_turnos") == "on"
    trabalha_madrugada = trabalha_turnos and (request.form.get("trabalha_madrugada") == "on")
    reter_dinheiro = request.form.get("reter_dinheiro_automatico") == "on"
    res = config_service.salvar_dados_loja(
        loja_id=session["loja_id"],
        nome=request.form.get("nome"),
        cnpj=request.form.get("cnpj"),
        endereco=request.form.get("endereco"),
        encostada_str=request.form.get("valor_encostada_padrao"),
        modo_calculo=request.form.get("modo_calculo", "FAIXAS"),
        trabalha_turnos=trabalha_turnos,
        trabalha_madrugada=trabalha_madrugada,
        reter_dinheiro_automatico=reter_dinheiro
    )
    flash(res["message"], "success" if res["success"] else "danger")
    return redirect("/configuracoes")


@app.route("/configuracoes/integracao", methods=["POST"])
@loja_required
@admin_required
def atualizar_integracao_loja():
    res = config_service.salvar_integracao_pdv(
        loja_id=session["loja_id"],
        pdv_tipo=request.form.get("pdv_tipo", "MANUAL"),
        pdv_id_loja=request.form.get("pdv_id_loja"),
        pdv_token_api=request.form.get("pdv_token_api")
    )
    flash(res["message"], "success" if res["success"] else "danger")
    return redirect("/integracoes")


@app.route("/configuracoes/integracao/novo-token", methods=["POST"])
@loja_required
@admin_required
def gerar_novo_token_webhook():
    res = config_service.regenerar_token_webhook(session["loja_id"])
    flash(res["message"], "success" if res["success"] else "danger")
    return redirect("/integracoes")


@app.route("/integracoes", methods=["GET"])
@loja_required
@admin_required
def integracoes():
    dados = config_service.carregar_dados_integracao(
        loja_id=session["loja_id"],
        base_url=request.host_url.rstrip("/")
    )
    return render_template(
        "integracoes.html",
        **dados,
        saipos_client_id=os.getenv("SAIPOS_CLIENT_ID", "").strip(),
        saipos_client_secret=os.getenv("SAIPOS_CLIENT_SECRET", "").strip(),
    )


@app.route("/configuracoes/faixas", methods=["POST"])
@loja_required
@admin_required
def adicionar_faixa():
    res = config_service.adicionar_faixa(
        loja_id=session["loja_id"],
        descricao=request.form.get("descricao"),
        valor_str=request.form.get("valor"),
        ordem_str=request.form.get("ordem")
    )
    flash(res["message"], "success" if res["success"] else "danger")
    return redirect("/configuracoes")


@app.route("/configuracoes/faixas/<int:faixa_id>/editar", methods=["POST"])
@loja_required
@admin_required
def editar_faixa(faixa_id):
    res = config_service.editar_faixa(
        loja_id=session["loja_id"],
        faixa_id=faixa_id,
        descricao=request.form.get("descricao"),
        valor_str=request.form.get("valor"),
        ordem_str=request.form.get("ordem")
    )
    flash(res["message"], "success" if res["success"] else "danger")
    return redirect("/configuracoes")


@app.route("/configuracoes/faixas/<int:faixa_id>/toggle", methods=["POST"])
@loja_required
@admin_required
def toggle_faixa(faixa_id):
    res = config_service.alternar_faixa(session["loja_id"], faixa_id)
    flash(res["message"], "success" if res["success"] else "danger")
    return redirect("/configuracoes")


# ==============================================================================
# HISTÓRICO E RELATÓRIOS
# ==============================================================================

@app.route("/historico", methods=["GET"])
@loja_required
def historico():
    dados = historico_service.obter_historico(
        loja_id=session["loja_id"],
        data_inicio_str=request.args.get("data_inicio"),
        data_fim_str=request.args.get("data_fim"),
        motoboy_id_str=request.args.get("motoboy_id")
    )
    return render_template("historico.html", **dados)


# ==============================================================================
# WEBHOOKS DOS PDVs (SAIPOS, ANOTA AI, CARDÁPIO WEB, MENU INTEGRADO, GENÉRICO)
# ==============================================================================

@app.route("/api/webhook/saipos/<string:token>", methods=["POST"])
@csrf.exempt
def webhook_saipos(token):
    payload = request.get_json(silent=True) or {}
    res, status_code = webhook_service.receber_webhook("SAIPOS", token, payload)
    return jsonify(res), status_code


@app.route("/api/webhook/anotaai/<string:token>", methods=["POST"])
@csrf.exempt
def webhook_anotaai(token):
    payload = request.get_json(silent=True) or {}
    res, status_code = webhook_service.receber_webhook("ANOTAAI", token, payload)
    return jsonify(res), status_code


@app.route("/api/webhook/cardapioweb/<string:token>", methods=["POST"])
@csrf.exempt
def webhook_cardapioweb(token):
    payload = request.get_json(silent=True) or {}
    res, status_code = webhook_service.receber_webhook("CARDAPIOWEB", token, payload)
    return jsonify(res), status_code


@app.route("/api/webhook/menuintegrado/<string:token>", methods=["POST"])
@csrf.exempt
def webhook_menuintegrado(token):
    payload = request.get_json(silent=True) or {}
    res, status_code = webhook_service.receber_webhook("MENUINTEGRADO", token, payload)
    return jsonify(res), status_code


@app.route("/api/webhook/entregas/<string:token>", methods=["POST"])
@csrf.exempt
def webhook_generico(token):
    payload = request.get_json(silent=True) or {}
    res, status_code = webhook_service.receber_webhook("GENERICO", token, payload)
    return jsonify(res), status_code


def _saipos_token_serializer():
    return URLSafeTimedSerializer(app.secret_key, salt="saipos-open-delivery")


@app.route("/oauth/token", methods=["POST"])
@app.route("/v1/logistics/delivery/oauth/token", methods=["POST"])
@limiter.limit("20 per minute", methods=["POST"])
@csrf.exempt
def saipos_oauth_token():
    dados = request.get_json(silent=True) or request.form.to_dict() or {}
    client_id = (dados.get("client_id") or "").strip()
    client_secret = (dados.get("client_secret") or "").strip()

    esperado_id = os.getenv("SAIPOS_CLIENT_ID", "").strip()
    esperado_secret = os.getenv("SAIPOS_CLIENT_SECRET", "").strip()

    if not esperado_id or not esperado_secret:
        return jsonify({"error": "server_not_configured"}), 500

    if not (
        hmac.compare_digest(client_id, esperado_id)
        and hmac.compare_digest(client_secret, esperado_secret)
    ):
        return jsonify({"error": "invalid_client"}), 401

    token = _saipos_token_serializer().dumps({"client_id": client_id})
    return jsonify({
        "access_token": token,
        "token_type": "Bearer",
        "expires_in": 3600,
    }), 200


@app.route("/v1/logistics/delivery", methods=["POST"])
@app.route("/v1/logistics/delivery/v1/logistics/delivery", methods=["POST"])
@csrf.exempt
def saipos_logistics_delivery():
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return jsonify({"error": "unauthorized"}), 401

    bearer = auth.split(" ", 1)[1].strip()
    try:
        _saipos_token_serializer().loads(bearer, max_age=3600)
    except (BadSignature, SignatureExpired):
        return jsonify({"error": "invalid_token"}), 401

    payload = request.get_json(silent=True) or {}

    merchant_id = str(
        payload.get("merchantId")
        or payload.get("merchant_id")
        or (payload.get("merchant") or {}).get("id")
        or (payload.get("data") or {}).get("merchantId")
        or ""
    ).strip()

    if not merchant_id:
        return jsonify({"error": "missing_merchant_id"}), 400

    loja = Loja.query.filter_by(pdv_id_loja=merchant_id, ativo=True).first()
    if not loja or not loja.api_token_webhook:
        return jsonify({"error": "merchant_not_found"}), 404

    res, status_code = webhook_service.receber_webhook("SAIPOS", loja.api_token_webhook, payload)
    if status_code in (200, 201):
        import uuid

        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        order_id = str(
            data.get("orderId")
            or data.get("order_id")
            or payload.get("orderId")
            or payload.get("order_id")
            or data.get("id")
            or payload.get("id")
            or uuid.uuid4()
        )
        
        delivery_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"pagmoto:{merchant_id}:{order_id}"))

        return jsonify({
            "deliveryId": delivery_id,
            "event": "PENDING",
            "completion": {
                "pickupLimit": 15,
                "deliveryLimit": 45,
            },
        }), 200

    return jsonify(res), status_code


if __name__ == "__main__":
    app.run(debug=True)
