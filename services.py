from datetime import datetime, date, timedelta
from decimal import Decimal
import json
import re
import secrets
import os
import urllib.request
from math import radians, sin, cos, sqrt, atan2
import urllib.parse
from werkzeug.security import generate_password_hash, check_password_hash
from fpdf import FPDF

from models import (
    db,
    Loja,
    Motoboy,
    FechamentoDiario,
    AcertoMotoboy,
    AcertoItemFaixa,
    EntregaTele,
    RecebimentoDinheiro,
    RascunhoRecebimentoDinheiro,
    RascunhoPlanilha,
    WebhookLog,
    PagamentoAssinatura,
    Usuario
)
from repositories import (
    AuthRepository,
    FechamentoRepository,
    MotoboyRepository,
    ConfiguracaoRepository,
    HistoricoRepository,
    WebhookRepository
)
from helpers import parse_decimal, parse_int
from zoneinfo import ZoneInfo

FUSO_BRASIL = ZoneInfo("America/Sao_Paulo")


def agora_brasil() -> datetime:
    return datetime.now(FUSO_BRASIL)


def geocodificar_endereco(endereco: str):
    """Converte endereço textual em (latitude, longitude) via Photon e Nominatim (OpenStreetMap)."""
    if not endereco or not str(endereco).strip():
        return None, None

    texto_base = str(endereco).strip()
    # Gera variações progressivas (completo -> sem bairro/nº extra) para garantir localização
    partes = [p.strip() for p in texto_base.split(",") if p.strip()]
    tentativas = [texto_base]
    if len(partes) >= 3:
        tentativas.append(f"{partes[0]}, {partes[-1]}")  # Ex: "Avenida Rodrigues da Fonseca, Porto Alegre - RS"

    for termo in tentativas:
        # 1. Tenta via Photon (Komoot)
        try:
            query = urllib.parse.quote(termo)
            host_photon = "https://" + "photon." + "komoot.io"
            url = f"{host_photon}/api/?q={query}&limit=1"
            req = urllib.request.Request(url, headers={"User-Agent": "PagMoto/2.1"})
            with urllib.request.urlopen(req, timeout=3.5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                features = data.get("features", [])
                if features:
                    lon, lat = features[0]["geometry"]["coordinates"]
                    return float(lat), float(lon)
        except Exception:
            pass

        # 2. Fallback via Nominatim (OpenStreetMap Oficial)
        try:
            query = urllib.parse.quote(termo)
            host_nom = "https://" + "nominatim." + "openstreetmap.org"
            url = f"{host_nom}/search?q={query}&format=json&limit=1"
            req = urllib.request.Request(url, headers={"User-Agent": "PagMotoApp/2.1 (contato@pagmoto.com.br)"})
            with urllib.request.urlopen(req, timeout=4.0) as resp:
                resultados = json.loads(resp.read().decode("utf-8"))
                if resultados:
                    return float(resultados[0]["lat"]), float(resultados[0]["lon"])
        except Exception as e:
            print(f"[PagMoto Geo] Aviso Nominatim: {e}")

    return None, None


def calcular_km_rota_real(lat_loja: float, lon_loja: float, lat_cli: float, lon_cli: float) -> float:
    """Calcula a distância real pelas ruas via OSRM com fallback."""
    try:
        host = "https://" + "router." + "project-osrm.org"
        url = f"{host}/route/v1/driving/{lon_loja},{lat_loja};{lon_cli},{lat_cli}?overview=false"
        req = urllib.request.Request(url, headers={"User-Agent": "PagMoto/2.1"})
        with urllib.request.urlopen(req, timeout=2.5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if data.get("code") == "Ok" and data.get("routes"):
                metros = float(data["routes"][0]["distance"])
                return round(metros / 1000.0, 2)
    except Exception as e:
        print(f"[PagMoto OSRM] Fallback matemático acionado: {e}")

    R = 6371.0
    dlat = radians(lat_cli - lat_loja)
    dlon = radians(lon_cli - lon_loja)
    a = sin(dlat / 2)**2 + cos(radians(lat_loja)) * cos(radians(lat_cli)) * sin(dlon / 2)**2
    return round(R * 2 * atan2(sqrt(a), sqrt(1 - a)) * 1.30, 2)


def identificar_faixa_por_km(faixas: list, km: float):
    """Encontra a FaixaTarifa ativa correspondente à quilometragem (ex: '0 a 4 km', '4.1 a 8 km')."""
    if km is None or not faixas:
        return None
    for f in faixas:
        nums = [float(n.replace(",", ".")) for n in re.findall(r"\d+(?:[.,]\d+)?", f.descricao or "")]
        if len(nums) >= 2:
            min_km, max_km = min(nums[0], nums[1]), max(nums[0], nums[1])
            if min_km <= km <= max_km:
                return f
        elif len(nums) == 1:
            if km <= nums[0]:
                return f
    # Se ultrapassar a maior faixa cadastrada, retorna a última faixa ativa (maior distância)
    return faixas[-1]


class AuthService:
    def __init__(self):
        self.repo = AuthRepository()

    def register(self, nome: str, email: str, nome_loja: str, password: str, confirmation: str):
        if not nome or not email or not nome_loja or not password:
            return {"success": False, "message": "Preencha todos os campos obrigatórios.", "status": 400}

        if password != confirmation:
            return {"success": False, "message": "As senhas não coincidem.", "status": 400}

        if len(password) < 6:
            return {"success": False, "message": "A senha deve ter pelo menos 6 caracteres.", "status": 400}

        if self.repo.get_usuario_by_email(email):
            return {"success": False, "message": "Este e-mail já está cadastrado.", "status": 400}

        senha_hash = generate_password_hash(password)
        usuario, loja = self.repo.criar_conta_com_loja_inicial(
            nome=nome,
            email=email,
            senha_hash=senha_hash,
            nome_loja=nome_loja
        )

        return {
            "success": True,
            "user_id": usuario.id,
            "loja_id": loja.id
        }

    def login(self, email: str, password: str):
        if not email or not password:
            return {"success": False, "message": "Informe e-mail e senha.", "status": 400}

        usuario = self.repo.get_usuario_by_email(email)
        if not usuario or not check_password_hash(usuario.senha_hash, password):
            return {"success": False, "message": "E-mail ou senha inválidos.", "status": 401}

        if not getattr(usuario, "ativo", True):
            return {"success": False, "message": "Seu acesso foi desativado pelo administrador da loja.", "status": 403}

        if getattr(usuario, "loja_vinculada_id", None):
            loja_op = Loja.query.get(usuario.loja_vinculada_id)
            if not loja_op or not loja_op.ativo:
                return {"success": False, "message": "A loja vinculada está inativa.", "status": 403}
            return {
                "success": True,
                "user_id": usuario.id,
                "loja_id": loja_op.id
            }

        lojas_ativas = [loja for loja in usuario.lojas if loja.ativo]
        loja_id = lojas_ativas[0].id if len(lojas_ativas) == 1 else None

        return {
            "success": True,
            "user_id": usuario.id,
            "loja_id": loja_id
        }

    def criar_nova_loja_usuario(self, user_id: int, nome_loja: str):
        usuario = self.repo.get_usuario_by_id(user_id)
        if not usuario or getattr(usuario, "cargo", "ADMIN") != "ADMIN":
            return {"success": False, "message": "Apenas administradores podem criar novas lojas."}
        if not nome_loja or not nome_loja.strip():
            return {"success": False, "message": "Informe o nome da nova loja."}
        loja = self.repo.criar_nova_loja(user_id, nome_loja)
        return {"success": True, "loja_id": loja.id}

    def atualizar_perfil(self, user_id: int, nome: str, email: str):
        usuario = self.repo.get_usuario_by_id(user_id)
        if not usuario:
            return {"success": False, "message": "Usuário não encontrado."}
        if not nome or not nome.strip() or not email or not email.strip():
            return {"success": False, "message": "Nome e e-mail são obrigatórios."}

        existente = self.repo.get_usuario_by_email(email)
        if existente and existente.id != usuario.id:
            return {"success": False, "message": "Este e-mail já está em uso por outra conta."}

        self.repo.atualizar_perfil(usuario, nome, email)
        return {"success": True, "message": "Dados do perfil atualizados com sucesso!"}

    def listar_operadores_loja(self, loja_id: int):
        from models import Usuario
        return Usuario.query.filter_by(loja_vinculada_id=loja_id).order_by(Usuario.nome.asc()).all()

    def cadastrar_operador_loja(self, admin_user_id: int, loja_id: int, nome: str, email: str, senha: str):
        from models import Usuario
        admin = self.repo.get_usuario_by_id(admin_user_id)
        if not admin or getattr(admin, "cargo", "ADMIN") != "ADMIN":
            return {"success": False, "message": "Apenas o administrador da loja pode adicionar operadores."}

        if not nome or not email or not senha:
            return {"success": False, "message": "Preencha nome, e-mail e senha do operador."}

        if len(senha) < 6:
            return {"success": False, "message": "A senha do operador deve ter no mínimo 6 caracteres."}

        if self.repo.get_usuario_by_email(email):
            return {"success": False, "message": "Este e-mail já está cadastrado no sistema."}

        operador = Usuario(
            nome=nome.strip(),
            email=email.strip().lower(),
            senha_hash=generate_password_hash(senha),
            loja_vinculada_id=loja_id,
            cargo="OPERADOR",
            ativo=True
        )
        db.session.add(operador)
        db.session.commit()
        return {"success": True, "message": f"Operador {nome.strip()} adicionado à loja com sucesso!"}

    def alternar_status_operador(self, admin_user_id: int, loja_id: int, operador_id: int):
        from models import Usuario
        admin = self.repo.get_usuario_by_id(admin_user_id)
        if not admin or getattr(admin, "cargo", "ADMIN") != "ADMIN":
            return {"success": False, "message": "Sem permissão para alterar operadores."}

        operador = Usuario.query.filter_by(id=operador_id, loja_vinculada_id=loja_id).first()
        if not operador:
            return {"success": False, "message": "Operador não encontrado nesta loja."}

        operador.ativo = not operador.ativo
        db.session.commit()
        status_txt = "ativado" if operador.ativo else "desativado"
        return {"success": True, "message": f"Acesso de {operador.nome} {status_txt}!"}

    def _enviar_email_recuperacao(self, destinatario: str, nome: str, link_recuperacao: str) -> bool:
        brevo_key = os.getenv("BREVO_API_KEY", "").strip()
        remetente = os.getenv("SMTP_USER", "suporte.pagmoto@gmail.com").strip()

        if not brevo_key:
            return False

        # Extrai a URL base (ex: https://onrender.com) para carregar a logo oficial
        fallback_host = "https://" + "pagmoto." + "onrender.com"
        base_url = link_recuperacao.split("/redefinir-senha/")[0] if "/redefinir-senha/" in link_recuperacao else fallback_host
        logo_url = f"{base_url}/static/images/Logopagmoto_branco.png"


        html_corpo = f"""
        <div style="font-family: Arial, sans-serif; max-width: 520px; margin: 0 auto; background-color: #f8f9fa; padding: 24px; border-radius: 12px;">
            <div style="background-color: #212529; padding: 22px; text-align: center; border-radius: 8px 8px 0 0;">
                <img src="{logo_url}" alt="PagMoto" height="54" style="height: 54px; max-width: 220px; width: auto; display: inline-block; border: 0;">
            </div>
            <div style="background-color: #ffffff; padding: 28px; border-radius: 0 0 8px 8px; border: 1px solid #e9ecef;">
                <h3 style="color: #212529; margin-top: 0;">Redefinição de senha</h3>
                <p style="color: #495057; font-size: 15px; line-height: 1.5;">
                    Olá, <strong>{nome}</strong>!
                </p>
                <p style="color: #495057; font-size: 15px; line-height: 1.5;">
                    Recebemos uma solicitação para criar uma nova senha na sua conta do <strong>PagMoto</strong>. Clique no botão abaixo para continuar:
                </p>
                <div style="text-align: center; margin: 28px 0;">
                    <a href="{link_recuperacao}" style="background-color: #0d6efd; color: #ffffff; text-decoration: none; padding: 12px 28px; border-radius: 6px; font-weight: bold; font-size: 15px; display: inline-block;">
                        Criar Nova Senha
                    </a>
                </div>
                <p style="color: #6c757d; font-size: 13px; line-height: 1.4;">
                    Este link é válido por <strong>1 hora</strong>. Se você não pediu essa alteração, pode ignorar este e-mail com segurança.
                </p>
                <hr style="border: none; border-top: 1px solid #e9ecef; margin: 20px 0;">
                <p style="color: #adb5bd; font-size: 12px; margin: 0; text-align: center;">
                    PagMoto • Gestão e Pagamento de Motoboys
                </p>
            </div>
        </div>
        """

        payload = json.dumps({
            "sender": {"name": "PagMoto", "email": remetente},
            "to": [{"email": destinatario, "name": nome}],
            "subject": "PagMoto - Redefinição de senha",
            "htmlContent": html_corpo
        }).encode("utf-8")

        url_api = "https://" + "api." + "brevo.com" + "/v3/smtp/email"
        req = urllib.request.Request(
            url_api,
            data=payload,
            headers={
                "accept": "application/json",
                "api-key": brevo_key,
                "content-type": "application/json",
                "User-Agent": "PagMoto/1.0"
            },
            method="POST"
        )
        
        with urllib.request.urlopen(req, timeout=8) as resp:
            return resp.status in (200, 201, 202)

    def solicitar_recuperacao_senha(self, email: str, base_url: str = ""):
        usuario = self.repo.get_usuario_by_email(email or "")
        if not usuario:
            return {
                "success": True,
                "message": "Se o e-mail estiver cadastrado, enviamos as instruções de recuperação.",
                "token": None,
                "link_debug": None
            }

        token = secrets.token_urlsafe(32)
        expira_em = datetime.utcnow() + timedelta(hours=1)
        self.repo.definir_reset_token(usuario, token, expira_em)
        link_recuperacao = f"{base_url}/redefinir-senha/{token}" if base_url else None

        email_enviado = False
        if link_recuperacao:
            try:
                email_enviado = self._enviar_email_recuperacao(usuario.email, usuario.nome, link_recuperacao)
            except Exception as e:
                print(f"[PagMoto SMTP] Falha ao enviar e-mail de recuperação: {e}")

        if email_enviado:
            return {
                "success": True,
                "message": "Enviamos um link de redefinição para o seu e-mail! Verifique sua caixa de entrada e spam.",
                "token": token,
                "link_debug": None,
                "email": usuario.email
            }

        return {
            "success": True,
            "message": "Se o e-mail estiver cadastrado, enviamos um link de redefinição para sua caixa de entrada e spam.",
            "token": token,
            "link_debug": None,
            "email": usuario.email
        }


    def redefinir_senha(self, token: str, nova_senha: str, confirmacao: str):
        usuario = self.repo.get_usuario_por_reset_token(token)
        if not usuario:
            return {"success": False, "message": "Link inválido ou expirado. Solicite um novo."}

        if not nova_senha or len(nova_senha) < 6:
            return {"success": False, "message": "A nova senha deve ter pelo menos 6 caracteres."}

        if nova_senha != confirmacao:
            return {"success": False, "message": "As senhas não coincidem."}

        self.repo.atualizar_senha(usuario, generate_password_hash(nova_senha))
        return {"success": True, "message": "Senha redefinida com sucesso! Já pode entrar."}

    def alterar_senha_logado(self, user_id: int, senha_atual: str, nova_senha: str, confirmacao: str):
        usuario = self.repo.get_usuario_by_id(user_id)
        if not usuario or not check_password_hash(usuario.senha_hash, senha_atual or ""):
            return {"success": False, "message": "A senha atual informada está incorreta."}

        if not nova_senha or len(nova_senha) < 6:
            return {"success": False, "message": "A nova senha deve ter pelo menos 6 caracteres."}

        if nova_senha != confirmacao:
            return {"success": False, "message": "As senhas não coincidem."}

        self.repo.atualizar_senha(usuario, generate_password_hash(nova_senha))
        return {"success": True, "message": "Senha alterada com sucesso!"}


class FechamentoService:
    def __init__(self):
        self.repo = FechamentoRepository()

    def _to_decimal(self, valor_str) -> Decimal:
        if valor_str is None or valor_str == "":
            return Decimal("0.00")
        limpo = str(valor_str).strip().replace("R$", "").replace(" ", "")
        if "," in limpo and "." in limpo:
            limpo = limpo.replace(".", "").replace(",", ".")
        elif "," in limpo:
            limpo = limpo.replace(",", ".")
        try:
            return Decimal(limpo).quantize(Decimal("0.01"))
        except Exception:
            return Decimal("0.00")

    def _normalizar_turno(self, loja: Loja, turno_str: str = None) -> str:
        if not loja or not loja.trabalha_turnos:
            return "UNICO"
        t = (turno_str or "").strip().upper()
        if t in ("DIA", "NOITE", "MADRUGADA"):
            return t
        return "DIA" if datetime.now().hour < 18 else "NOITE"

    def montar_planilha_dia(self, loja_id: int, data_str: str = None, turno_str: str = None):
        if data_str:
            try:
                data_ref = datetime.strptime(data_str, "%Y-%m-%d").date()
            except ValueError:
                data_ref = date.today()
        else:
            data_ref = date.today()

        loja = self.repo.get_loja_com_detalhes(loja_id)
        turno_ref = self._normalizar_turno(loja, turno_str)

        faixas = self.repo.get_faixas_ativas(loja_id)
        motoboys = self.repo.get_motoboys_ativos(loja_id)
        fechamento = self.repo.get_fechamento_por_data_e_turno(loja_id, data_ref, turno_ref)
        if not fechamento:
            loja.data_turno_ativo = data_ref
            loja.turno_ativo = turno_ref
            db.session.commit()

        entregas_turno = self.repo.listar_entregas_dia_turno(loja_id, data_ref, turno_ref)
        resumo_entregas_mb = {}
        for ent in entregas_turno:
            if ent.motoboy_id and ent.status_entrega in ("ATIVA", "CANCELADA_POS_SAIDA"):
                atual = resumo_entregas_mb.setdefault(ent.motoboy_id, {"qtd": 0, "valor": Decimal("0.00")})
                atual["qtd"] += 1
                atual["valor"] += Decimal(str(ent.valor_taxa or 0))

        if fechamento:
            recebimentos = fechamento.recebimentos
        else:
            recebimentos = RascunhoRecebimentoDinheiro.query.filter_by(
                loja_id=loja_id, data=data_ref, turno=turno_ref
            ).order_by(RascunhoRecebimentoDinheiro.id.asc()).all()

        retido_por_mb = {}
        for rec in recebimentos:
            if getattr(rec, "status", "CONFERIDO") != "CANCELADO" and getattr(rec, "retido_motoboy", False):
                retido_por_mb[rec.motoboy_id] = retido_por_mb.get(rec.motoboy_id, 0.0) + float(rec.valor or 0)

        rascunho_dict = {}
        rascunho_obs = ""
        if not fechamento:
            rascunho_obj = self.repo.get_rascunho_planilha(loja_id, data_ref, turno_ref)
            if rascunho_obj and rascunho_obj.dados_json:
                try:
                    payload_rasc = json.loads(rascunho_obj.dados_json)
                    rascunho_dict = payload_rasc.get("linhas", {})
                    rascunho_obs = payload_rasc.get("observacoes", "")
                except Exception:
                    rascunho_dict = {}

        acertos_existentes = {}
        if fechamento:
            for linha in fechamento.linhas:
                qtds = {item.faixa_tarifa_id: item.quantidade for item in linha.itens_faixa}
                acertos_existentes[linha.motoboy_id] = {
                    "encostada": float(linha.encostada),
                    "extra": float(linha.extra or 0.00),
                    "consumo": float(linha.consumo),
                    "motoboy_reteve": float(getattr(linha, "motoboy_reteve", 0.00) or 0.00),
                    "haver_anterior": float(linha.haver_anterior),
                    "qtd_entregas_avulsas": int(linha.qtd_entregas_avulsas or 0),
                    "valor_entregas_avulsas": float(linha.valor_entregas_avulsas or 0.00),
                    "total_a_pagar": float(linha.total_a_pagar),
                    "valor_pago": float(linha.valor_pago),
                    "forma_pagamento": linha.forma_pagamento,
                    "valor_pago_2": float(linha.valor_pago_2 or 0.00),
                    "forma_pagamento_2": linha.forma_pagamento_2 or "Dinheiro",
                    "novo_haver": float(linha.novo_haver),
                    "qtds": qtds
                }

        linhas_planilha = []
        for mb in motoboys:
            ent_mb = resumo_entregas_mb.get(mb.id, {"qtd": 0, "valor": Decimal("0.00")})
            val_retido_lista = round(retido_por_mb.get(mb.id, 0.0), 2)

            if mb.id in acertos_existentes:
                dados = acertos_existentes[mb.id]
            elif str(mb.id) in rascunho_dict:
                r_mb = rascunho_dict[str(mb.id)]
                haver_ant = self.repo.get_ultimo_haver_motoboy(mb.id, data_ref, turno_ref)
                qtds_raw = r_mb.get("qtds", {})
                qtds_int = {int(k): int(v or 0) for k, v in qtds_raw.items()}
                dados = {
                    "encostada": float(r_mb.get("encostada", loja.valor_encostada_padrao or 0.00)),
                    "extra": float(r_mb.get("extra", 0.00)),
                    "consumo": float(r_mb.get("consumo", 0.00)),
                    "motoboy_reteve": val_retido_lista,
                    "haver_anterior": haver_ant,
                    "qtd_entregas_avulsas": ent_mb["qtd"],
                    "valor_entregas_avulsas": float(ent_mb["valor"]),
                    "total_a_pagar": 0.00,
                    "valor_pago": float(r_mb.get("valor_pago", 0.00)),
                    "forma_pagamento": r_mb.get("forma_pagamento", "Pix"),
                    "valor_pago_2": float(r_mb.get("valor_pago_2", 0.00)),
                    "forma_pagamento_2": r_mb.get("forma_pagamento_2", "Dinheiro"),
                    "novo_haver": haver_ant,
                    "qtds": qtds_int
                }
            else:
                haver_ant = self.repo.get_ultimo_haver_motoboy(mb.id, data_ref, turno_ref)
                dados = {
                    "encostada": float(loja.valor_encostada_padrao or 0.00),
                    "extra": 0.00,
                    "consumo": 0.00,
                    "motoboy_reteve": val_retido_lista,
                    "haver_anterior": haver_ant,
                    "qtd_entregas_avulsas": ent_mb["qtd"],
                    "valor_entregas_avulsas": float(ent_mb["valor"]),
                    "total_a_pagar": 0.00,
                    "valor_pago": 0.00,
                    "forma_pagamento": "Pix",
                    "valor_pago_2": 0.00,
                    "forma_pagamento_2": "Dinheiro",
                    "novo_haver": haver_ant,
                    "qtds": {}
                }
            linhas_planilha.append({"motoboy": mb, **dados})

        observacoes = fechamento.observacoes if fechamento else rascunho_obs

        return {
            "loja": loja,
            "modo_calculo": loja.modo_calculo or "FAIXAS",
            "trabalha_turnos": bool(loja.trabalha_turnos),
            "turno_ref": turno_ref,
            "data_ref": data_ref.strftime("%Y-%m-%d"),
            "data_formatada": data_ref.strftime("%d/%m/%Y"),
            "valor_encostada_padrao": float(loja.valor_encostada_padrao or 0),
            "faixas": faixas,
            "linhas": linhas_planilha,
            "entregas_turno": entregas_turno,
            "recebimentos": recebimentos,
            "observacoes": observacoes,
            "ja_salvo": fechamento is not None
        }

    def sincronizar_rascunho_dinheiro(self, loja_id: int, data_str: str, turno_str: str = None, itens: list = None):
        loja = self.repo.get_loja_com_detalhes(loja_id)
        turno_ref = self._normalizar_turno(loja, turno_str)
        data_ref = datetime.strptime(data_str, "%Y-%m-%d").date() if data_str else date.today()
        itens = itens or []

        RascunhoRecebimentoDinheiro.query.filter_by(
            loja_id=loja_id, data=data_ref, turno=turno_ref, origem="MANUAL"
        ).delete()

        for item in itens:
            mb_id = item.get("motoboy_id")
            pedido = str(item.get("pedido", "")).strip()
            val_dec = self._to_decimal(item.get("valor"))
            origem = item.get("origem", "MANUAL")
            status = item.get("status", "PENDENTE")
            retido = bool(item.get("retido_motoboy", False))
            rasc_id = item.get("id")

            if origem == "MANUAL" and mb_id and (pedido or val_dec > 0):
                db.session.add(RascunhoRecebimentoDinheiro(
                    loja_id=loja_id,
                    data=data_ref,
                    turno=turno_ref,
                    motoboy_id=int(mb_id),
                    numero_pedido=pedido,
                    valor=val_dec,
                    retido_motoboy=retido,
                    origem="MANUAL",
                    status=status
                ))
            elif origem != "MANUAL" and rasc_id:
                rec_pdv = RascunhoRecebimentoDinheiro.query.filter_by(id=int(rasc_id), loja_id=loja_id).first()
                if rec_pdv:
                    rec_pdv.retido_motoboy = retido
                    if mb_id:
                        rec_pdv.motoboy_id = int(mb_id)
        db.session.commit()

    def sincronizar_rascunho_completo(self, loja_id: int, data_str: str, turno_str: str, payload_planilha: dict, itens_dinheiro: list):
        loja = self.repo.get_loja_com_detalhes(loja_id)
        data_ref = datetime.strptime(data_str, "%Y-%m-%d").date() if data_str else date.today()
        turno_ref = self._normalizar_turno(loja, turno_str)
        if self.repo.get_fechamento_por_data_e_turno(loja_id, data_ref, turno_ref):
            return {"ok": False, "bloqueado": True}


        dados_salvar = {
            "linhas": payload_planilha.get("linhas", {}),
            "observacoes": payload_planilha.get("observacoes", "")
        }
        self.repo.salvar_rascunho_planilha(
            loja_id, data_ref, turno_ref, json.dumps(dados_salvar, ensure_ascii=False)
        )
        self.sincronizar_rascunho_dinheiro(loja_id, data_str, turno_ref, itens_dinheiro)
        return {"ok": True}

    def adicionar_entrega_manual(self, loja_id: int, data_str: str, turno_str: str, motoboy_id: int, valor_str: str, numero_pedido: str = "", bairro: str = ""):
        loja = self.repo.get_loja_com_detalhes(loja_id)
        turno_ref = self._normalizar_turno(loja, turno_str)
        data_ref = datetime.strptime(data_str, "%Y-%m-%d").date() if data_str else date.today()
        valor_taxa = self._to_decimal(valor_str)

        if not motoboy_id:
            return {"success": False, "message": "Selecione um motoboy."}
        if valor_taxa <= Decimal("0.00"):
            return {"success": False, "message": "Informe o valor da entrega."}

        entrega = self.repo.adicionar_entrega_manual(
            loja_id=loja_id,
            motoboy_id=int(motoboy_id),
            data_ref=data_ref,
            turno=turno_ref,
            numero_pedido=(numero_pedido or "").strip() or None,
            valor_taxa=valor_taxa,
            bairro_ou_distancia=(bairro or "").strip() or None
        )
        return {"success": True, "entrega_id": entrega.id}

    def remover_entrega_manual(self, loja_id: int, entrega_id: int):
        ok = self.repo.remover_entrega_manual(loja_id, entrega_id)
        return {"success": ok}

    def sincronizar_pdv_motoboy(self, loja_id: int, data_str: str, turno_str: str, motoboy_id: int = None):
        loja = self.repo.get_loja_com_detalhes(loja_id)
        turno_ref = self._normalizar_turno(loja, turno_str)
        data_ref = datetime.strptime(data_str, "%Y-%m-%d").date() if data_str else date.today()

        entregas = self.repo.listar_entregas_dia_turno(loja_id, data_ref, turno_ref)
        if motoboy_id:
            entregas = [e for e in entregas if e.motoboy_id == int(motoboy_id)]

        query_din = RascunhoRecebimentoDinheiro.query.filter_by(
            loja_id=loja_id, data=data_ref, turno=turno_ref
        ).filter(RascunhoRecebimentoDinheiro.status != "CANCELADO")
        if motoboy_id:
            query_din = query_din.filter_by(motoboy_id=int(motoboy_id))

        recebimentos = query_din.all()
        faixas_ativas = self.repo.get_faixas_ativas(loja_id)

        resumo_entregas = {}
        faixas_por_mb = {}
        for ent in entregas:
            if ent.motoboy_id and ent.status_entrega in ("ATIVA", "CANCELADA_POS_SAIDA"):
                item = resumo_entregas.setdefault(ent.motoboy_id, {"qtd": 0, "valor": 0.0})
                item["qtd"] += 1
                item["valor"] = round(item["valor"] + float(ent.valor_taxa or 0), 2)

                if getattr(ent, "distancia_km", None) is not None and faixas_ativas:
                    faixa_match = identificar_faixa_por_km(faixas_ativas, float(ent.distancia_km))
                    if faixa_match:
                        mb_map = faixas_por_mb.setdefault(str(ent.motoboy_id), {})
                        f_key = str(faixa_match.id)
                        mb_map[f_key] = mb_map.get(f_key, 0) + 1

        lista_din = [
            {
                "id": r.id,
                "motoboy_id": r.motoboy_id,
                "numero_pedido": r.numero_pedido,
                "valor": float(r.valor or 0),
                "retido_motoboy": bool(r.retido_motoboy),
                "origem": r.origem
            }
            for r in recebimentos
        ]

        return {
            "success": True,
            "pdv_tipo": loja.pdv_tipo,
            "resumo_entregas": resumo_entregas,
            "faixas_por_mb": faixas_por_mb,
            "recebimentos_dinheiro": lista_din,
            "total_entregas_encontradas": len(entregas),
            "total_dinheiro_encontrado": len(lista_din)
        }

    def salvar_fechamento(self, loja_id: int, form_data):
        data_str = form_data.get("data_fechamento") or form_data.get("data")
        data_ref = datetime.strptime(data_str, "%Y-%m-%d").date()

        loja = self.repo.get_loja_com_detalhes(loja_id)
        turno_ref = self._normalizar_turno(loja, form_data.get("turno_fechamento") or form_data.get("turno"))
        valor_encostada_padrao = Decimal(str(loja.valor_encostada_padrao or 0))
        
        fechamento = self.repo.get_fechamento_por_data_e_turno(loja_id, data_ref, turno_ref)
        if fechamento:
            raise ValueError("Este fechamento já foi finalizado e não pode mais ser alterado.")

        fechamento = FechamentoDiario(loja_id=loja_id, data=data_ref, turno=turno_ref)
        db.session.add(fechamento)
        db.session.flush()

        fechamento.observacoes = form_data.get("observacoes", "").strip()

        rec_mbs = form_data.getlist("rec_motoboy_id[]")
        rec_pedidos = form_data.getlist("rec_numero_pedido[]") or form_data.getlist("rec_pedido[]")
        rec_valores = form_data.getlist("rec_valor[]")
        rec_origens = form_data.getlist("rec_origem[]")
        rec_status_list = form_data.getlist("rec_status[]")
        rec_retidos = form_data.getlist("rec_retido[]")

        retido_calculado_mb = {}
        for idx, (mb_id, pedido, val) in enumerate(zip(rec_mbs, rec_pedidos, rec_valores)):
            val_dec = self._to_decimal(val)
            origem = rec_origens[idx] if idx < len(rec_origens) and rec_origens[idx] else "MANUAL"
            status = rec_status_list[idx] if idx < len(rec_status_list) and rec_status_list[idx] else "PENDENTE"
            retido_flag = (status == "RETIDO") or (rec_retidos[idx] == "1" if idx < len(rec_retidos) else False)

            if mb_id and (pedido.strip() or val_dec > 0) and status != "CANCELADO":
                mb_int = int(mb_id)
                if retido_flag:
                    retido_calculado_mb[mb_int] = retido_calculado_mb.get(mb_int, Decimal("0.00")) + val_dec
                db.session.add(RecebimentoDinheiro(
                    fechamento_id=fechamento.id,
                    motoboy_id=mb_int,
                    numero_pedido=pedido.strip(),
                    valor=val_dec,
                    retido_motoboy=retido_flag,
                    origem=origem,
                    status=status
                ))

        faixas = self.repo.get_faixas_ativas(loja_id)
        motoboys = self.repo.get_motoboys_ativos(loja_id)

        entregas_turno = self.repo.listar_entregas_dia_turno(loja_id, data_ref, turno_ref)
        entregas_por_mb = {}
        for ent in entregas_turno:
            if ent.motoboy_id and ent.status_entrega in ("ATIVA", "CANCELADA_POS_SAIDA"):
                info = entregas_por_mb.setdefault(ent.motoboy_id, {"qtd": 0, "valor": Decimal("0.00")})
                info["qtd"] += 1
                info["valor"] += Decimal(str(ent.valor_taxa or 0))

        for mb in motoboys:
            encostada_raw = str(form_data.get(f"encostada_{mb.id}", "0")).strip().lower()
            if encostada_raw in ("sim", "1", "true"):
                encostada = valor_encostada_padrao
            else:
                encostada = self._to_decimal(encostada_raw)

            haver_anterior = Decimal(str(self.repo.get_ultimo_haver_motoboy(mb.id, data_ref, turno_ref)))

            extra = self._to_decimal(form_data.get(f"extra_{mb.id}"))
            consumo = self._to_decimal(form_data.get(f"consumo_{mb.id}"))
            motoboy_reteve = retido_calculado_mb.get(mb.id, self._to_decimal(form_data.get(f"motoboy_reteve_{mb.id}")))
            valor_pago = self._to_decimal(form_data.get(f"valor_pago_{mb.id}"))
            forma_pagamento = form_data.get(f"forma_pagamento_{mb.id}", "Pix")
            valor_pago_2 = self._to_decimal(form_data.get(f"valor_pago_2_{mb.id}"))
            forma_pagamento_2 = form_data.get(f"forma_pagamento_2_{mb.id}") if valor_pago_2 > 0 else None

            total_faixas = Decimal("0.00")
            itens_faixa = []

            if loja.modo_calculo == "FAIXAS":
                for f in faixas:
                    qtd = int(
                        form_data.get(f"qtd_{mb.id}_{f.id}")
                        or form_data.get(f"faixa_{mb.id}_{f.id}")
                        or 0
                    )
                    valor_unit = Decimal(str(f.valor))
                    total_faixas += valor_unit * qtd

                    itens_faixa.append(AcertoItemFaixa(
                        faixa_tarifa_id=f.id,
                        descricao_snapshot=f.descricao,
                        valor_unitario_snapshot=valor_unit,
                        quantidade=qtd
                    ))
                qtd_avulsas = 0
                val_avulsas = Decimal("0.00")
            else:
                info_avulsas = entregas_por_mb.get(mb.id, {"qtd": 0, "valor": Decimal("0.00")})
                if info_avulsas["qtd"] == 0:
                    qtd_avulsas = int(form_data.get(f"qtd_tele_{mb.id}") or 0)
                    val_avulsas = self._to_decimal(form_data.get(f"valor_tele_{mb.id}"))
                else:
                    qtd_avulsas = info_avulsas["qtd"]
                    val_avulsas = info_avulsas["valor"]

            total_entregas = total_faixas + val_avulsas
            total_a_pagar = total_entregas + encostada + extra + haver_anterior - consumo - motoboy_reteve
            novo_haver = total_a_pagar - (valor_pago + valor_pago_2)

            acerto = AcertoMotoboy(
                fechamento_id=fechamento.id,
                motoboy_id=mb.id,
                encostada=encostada,
                extra=extra,
                consumo=consumo,
                motoboy_reteve=motoboy_reteve,
                haver_anterior=haver_anterior,
                qtd_entregas_avulsas=qtd_avulsas,
                valor_entregas_avulsas=val_avulsas,
                total_a_pagar=total_a_pagar,
                valor_pago=valor_pago,
                forma_pagamento=forma_pagamento,
                valor_pago_2=valor_pago_2,
                forma_pagamento_2=forma_pagamento_2,
                novo_haver=novo_haver,
                itens_faixa=itens_faixa
            )
            db.session.add(acerto)

        RascunhoRecebimentoDinheiro.query.filter_by(loja_id=loja_id, data=data_ref, turno=turno_ref).delete()
        self.repo.limpar_rascunho_planilha(loja_id, data_ref, turno_ref)
        db.session.commit()
        return {"success": True, "data": data_str, "turno": turno_ref}

    def gerar_pdf_fechamento(self, loja_id: int, data_str: str = None, turno_str: str = None) -> bytes:
        dados = self.montar_planilha_dia(loja_id, data_str, turno_str)
        loja = dados["loja"]
        faixas = dados["faixas"] if dados["modo_calculo"] == "FAIXAS" else []
        linhas = dados["linhas"]
        recebimentos = dados["recebimentos"]
        turno_label = f" | Turno: {dados['turno_ref']}" if dados["trabalha_turnos"] else ""

        cnpj_texto = f" | CNPJ: {loja.cnpj}" if getattr(loja, "cnpj", None) else ""
        texto_rodape = f"PagMoto - {loja.nome}{cnpj_texto} | Documento gerado em {datetime.now().strftime('%d/%m/%Y %H:%M')}"

        class PDFComRodape(FPDF):
            def footer(self):
                self.set_y(-10)
                self.set_font("Helvetica", "I", 7.5)
                self.set_text_color(110, 110, 110)
                self.cell(0, 5, f"{texto_rodape}   -   Pagina {self.page_no()}/{{nb}}", align="C")

        pdf = PDFComRodape(orientation="L", unit="mm", format="A4")
        pdf.alias_nb_pages()
        pdf.set_auto_page_break(auto=True, margin=14)
        pdf.add_page()

        pdf.set_font("Helvetica", "B", 14)
        pdf.cell(0, 8, f"PagMoto - Fechamento ({loja.nome})", ln=True)
        pdf.set_font("Helvetica", "", 10)
        pdf.cell(0, 6, f"Data: {dados['data_formatada']}{turno_label} | Modo: {dados['modo_calculo']}", ln=True)
        pdf.ln(3)

        larg_nome = 30
        larg_faixa = min(15, int(68 / max(len(faixas), 1))) if faixas else 0
        larg_avulsa = 26 if not faixas else 0
        larg_enc = 16
        larg_ext = 15
        larg_cons = 16
        larg_ret = 17
        larg_hav_ant = 20
        larg_tot = 20
        larg_pago = 20
        larg_saldo = 28

        pdf.set_fill_color(33, 37, 41)
        pdf.set_text_color(255, 255, 255)
        pdf.set_font("Helvetica", "B", 7.5)

        pdf.cell(larg_nome, 7, "Motoboy", border=1, fill=True)
        if faixas:
            for f in faixas:
                pdf.cell(larg_faixa, 7, f.descricao[:9], border=1, align="C", fill=True)
        else:
            pdf.cell(larg_avulsa, 7, "Entregas", border=1, align="R", fill=True)

        pdf.cell(larg_enc, 7, "Encost.", border=1, align="R", fill=True)
        pdf.cell(larg_ext, 7, "Extra", border=1, align="R", fill=True)
        pdf.cell(larg_cons, 7, "Consumo", border=1, align="R", fill=True)
        pdf.cell(larg_ret, 7, "Reteve", border=1, align="R", fill=True)
        pdf.cell(larg_hav_ant, 7, "Saldo Ant.", border=1, align="R", fill=True)
        pdf.cell(larg_tot, 7, "Total Pagar", border=1, align="R", fill=True)
        pdf.cell(larg_pago, 7, "Valor Pago", border=1, align="R", fill=True)
        pdf.cell(larg_saldo, 7, "Saldo Final", border=1, align="C", fill=True, ln=True)

        pdf.set_text_color(0, 0, 0)
        pdf.set_font("Helvetica", "", 7.5)

        soma_pagar = 0.0
        soma_pago = 0.0

        for item in linhas:
            mb = item["motoboy"]
            qtds = item["qtds"]
            total_faixas = sum(float(f.valor) * qtds.get(f.id, 0) for f in faixas)
            val_avulsa_pdf = 0.0 if faixas else item.get("valor_entregas_avulsas", 0.0)
            total_entregas = total_faixas + val_avulsa_pdf
            reteve = item.get("motoboy_reteve", 0.0)
            total_pagar = total_entregas + item["encostada"] + item.get("extra", 0.0) + item["haver_anterior"] - item["consumo"] - reteve
            pago_total = item["valor_pago"] + item.get("valor_pago_2", 0.0)
            novo_haver = total_pagar - pago_total

            soma_pagar += total_pagar
            soma_pago += pago_total

            if novo_haver > 0.005:
                saldo_txt = f"Loja Deve: {novo_haver:.2f}"
            elif novo_haver < -0.005:
                saldo_txt = f"Moto Deve: {abs(novo_haver):.2f}"
            else:
                saldo_txt = "Quitado"

            pdf.cell(larg_nome, 6, mb.nome[:17], border=1)
            if faixas:
                for f in faixas:
                    pdf.cell(larg_faixa, 6, str(qtds.get(f.id, 0)), border=1, align="C")
            else:
                qtd_t = item.get('qtd_entregas_avulsas', 0)
                val_t = item.get('valor_entregas_avulsas', 0)
                label_t = "tele" if qtd_t == 1 else "teles"
                pdf.cell(larg_avulsa, 6, f"{qtd_t} {label_t} (R$ {val_t:.2f})", border=1, align="R")

            pdf.cell(larg_enc, 6, f"{item['encostada']:.2f}", border=1, align="R")
            pdf.cell(larg_ext, 6, f"{item.get('extra', 0):.2f}", border=1, align="R")
            pdf.cell(larg_cons, 6, f"{item['consumo']:.2f}", border=1, align="R")
            pdf.cell(larg_ret, 6, f"{reteve:.2f}", border=1, align="R")
            pdf.cell(larg_hav_ant, 6, f"{item['haver_anterior']:.2f}", border=1, align="R")
            pdf.set_font("Helvetica", "B", 7.5)
            pdf.cell(larg_tot, 6, f"{total_pagar:.2f}", border=1, align="R")
            pdf.set_font("Helvetica", "", 7.5)
            pdf.cell(larg_pago, 6, f"{pago_total:.2f}", border=1, align="R")
            pdf.cell(larg_saldo, 6, saldo_txt, border=1, align="C", ln=True)

        larg_meio = (larg_faixa * len(faixas)) if faixas else larg_avulsa
        larg_antes_totais = larg_nome + larg_meio + larg_enc + larg_ext + larg_cons + larg_ret + larg_hav_ant
        pdf.set_font("Helvetica", "B", 7.5)
        pdf.set_fill_color(240, 240, 240)
        pdf.cell(larg_antes_totais, 7, "TOTAIS DO TURNO (R$)", border=1, align="R", fill=True)
        pdf.cell(larg_tot, 7, f"{soma_pagar:.2f}", border=1, align="R", fill=True)
        pdf.cell(larg_pago, 7, f"{soma_pago:.2f}", border=1, align="R", fill=True)
        pdf.cell(larg_saldo, 7, "-", border=1, align="C", fill=True, ln=True)

        if recebimentos:
            pdf.ln(5)
            pdf.set_font("Helvetica", "B", 9)
            pdf.cell(0, 6, "Recebimentos em Dinheiro (Pedidos):", ln=True)
            pdf.set_font("Helvetica", "", 8)
            total_caixa = 0.0
            total_retido = 0.0
            for r in recebimentos:
                if getattr(r, "status", "CONFERIDO") == "CANCELADO":
                    continue
                val = float(r.valor)
                ret = getattr(r, "retido_motoboy", False)
                if ret:
                    total_retido += val
                    tag = "[RETIDO PELO MOTOBOY]"
                else:
                    total_caixa += val
                    tag = "[ENTREGAR NO CAIXA]"
                pdf.cell(0, 5, f"- {r.motoboy.nome} | Pedido: {r.numero_pedido} | R$ {val:.2f} {tag}", ln=True)
            pdf.set_font("Helvetica", "B", 8)
            pdf.cell(0, 6, f"Total a Recolher no Caixa: R$ {total_caixa:.2f} | Total Retido pelos Motoboys: R$ {total_retido:.2f}", ln=True)

        if dados["observacoes"]:
            pdf.ln(4)
            pdf.set_font("Helvetica", "B", 9)
            pdf.cell(0, 6, "Observacoes:", ln=True)
            pdf.set_font("Helvetica", "", 8)
            pdf.multi_cell(0, 5, dados["observacoes"])

        return bytes(pdf.output())



class MotoboyService:
    def __init__(self):
        self.repo = MotoboyRepository()

    def listar(self, loja_id: int):
        return self.repo.listar_todos_por_loja(loja_id)

    def cadastrar(self, loja_id: int, nome: str, telefone: str, chave_pix: str, codigo_externo_pdv: str = None):
        if not nome or not nome.strip():
            return {"success": False, "message": "O nome do motoboy é obrigatório."}
        self.repo.criar(loja_id, nome, telefone, chave_pix, codigo_externo_pdv)
        return {"success": True, "message": "Motoboy cadastrado com sucesso!"}

    def editar(self, loja_id: int, motoboy_id: int, nome: str, telefone: str, chave_pix: str, codigo_externo_pdv: str = None):
        motoboy = self.repo.get_by_id_e_loja(motoboy_id, loja_id)
        if not motoboy:
            return {"success": False, "message": "Motoboy não encontrado."}
        if not nome or not nome.strip():
            return {"success": False, "message": "O nome do motoboy é obrigatório."}
        self.repo.atualizar(motoboy, nome, telefone, chave_pix, codigo_externo_pdv)
        return {"success": True, "message": "Dados atualizados com sucesso!"}

    def alternar_ativo(self, loja_id: int, motoboy_id: int):
        motoboy = self.repo.get_by_id_e_loja(motoboy_id, loja_id)
        if not motoboy:
            return {"success": False, "message": "Motoboy não encontrado."}
        self.repo.alternar_status(motoboy)
        status_txt = "ativado" if motoboy.ativo else "desativado"
        return {"success": True, "message": f"Motoboy {status_txt} com sucesso!"}

    def _normalizar_telefone(self, telefone: str) -> str:
        if not telefone:
            return None
        digitos = re.sub(r"\D", "", telefone)
        if not digitos:
            return None
        if not digitos.startswith("55") and len(digitos) in (10, 11):
            digitos = "55" + digitos
        return digitos

    def renovar_link_acesso(self, loja_id: int, motoboy_id: int):
        motoboy = self.repo.get_by_id_e_loja(motoboy_id, loja_id)
        if not motoboy:
            return {"success": False, "message": "Motoboy não encontrado."}
        self.repo.regenerar_token(motoboy)
        return {"success": True, "message": f"Novo link gerado para {motoboy.nome}! O link antigo foi bloqueado."}


class ConfiguracaoService:
    def __init__(self):
        self.repo = ConfiguracaoRepository()

    def carregar_dados(self, loja_id: int):
        loja = self.repo.get_loja(loja_id)
        faixas = self.repo.listar_faixas_por_loja(loja_id)
        return {"loja": loja, "faixas": faixas}

    def carregar_dados_integracao(self, loja_id: int, base_url: str):
        loja = self.repo.get_loja(loja_id)
        if loja and not getattr(loja, "api_token_webhook", None):
            loja.api_token_webhook = secrets.token_urlsafe(24)
            db.session.commit()
        webhook_repo = WebhookRepository()
        logs = webhook_repo.listar_logs_loja(loja_id, limite=25)
        return {
            "loja": loja,
            "base_url": base_url,
            "logs": logs
        }

    def salvar_dados_loja(
        self,
        loja_id: int,
        nome: str,
        encostada_str: str,
        cnpj: str = None,
        endereco: str = None,
        modo_calculo: str = None,
        trabalha_turnos: bool = None,
        trabalha_madrugada: bool = None,
        reter_dinheiro_automatico: bool = None
    ):
        loja = self.repo.get_loja(loja_id)
        if not loja:
            return {"success": False, "message": "Loja não encontrada."}
        if not nome or not nome.strip():
            return {"success": False, "message": "O nome da loja é obrigatório."}

        valor_encostada = parse_decimal(encostada_str)
        if valor_encostada < Decimal("0.00"):
            return {"success": False, "message": "O valor da encostada não pode ser negativo."}

        if cnpj is not None:
            loja.cnpj = cnpj.strip() or None
        if endereco is not None:
            end_limpo = endereco.strip() or None
            if end_limpo != getattr(loja, "endereco", None) or (end_limpo and not getattr(loja, "latitude", None)):
                loja.endereco = end_limpo
                if end_limpo:
                    lat, lon = geocodificar_endereco(end_limpo)
                    loja.latitude = lat
                    loja.longitude = lon
                else:
                    loja.latitude = None
                    loja.longitude = None
        if trabalha_madrugada is not None:
            loja.trabalha_madrugada = bool(trabalha_madrugada)
        if reter_dinheiro_automatico is not None:
            loja.reter_dinheiro_automatico = bool(reter_dinheiro_automatico)

        self.repo.atualizar_loja(
            loja=loja,
            nome=nome,
            valor_encostada=valor_encostada,
            modo_calculo=modo_calculo,
            trabalha_turnos=trabalha_turnos
        )
        return {"success": True, "message": "Dados da loja atualizados com sucesso!"}

    def salvar_integracao_pdv(self, loja_id: int, pdv_tipo: str, pdv_id_loja: str, pdv_token_api: str):
        loja = self.repo.get_loja(loja_id)
        if not loja:
            return {"success": False, "message": "Loja não encontrada."}
        self.repo.atualizar_integracao_pdv(loja, pdv_tipo, pdv_id_loja, pdv_token_api)
        return {"success": True, "message": "Configurações de integração salvas com sucesso!"}

    def regenerar_token_webhook(self, loja_id: int):
        loja = self.repo.get_loja(loja_id)
        if not loja:
            return {"success": False, "message": "Loja não encontrada."}
        self.repo.regenerar_token_webhook(loja)
        return {"success": True, "message": "Novo token de webhook gerado com sucesso!"}

    def adicionar_faixa(self, loja_id: int, descricao: str, valor_str: str, ordem_str: str):
        if not descricao or not descricao.strip():
            return {"success": False, "message": "A descrição da faixa (ex: 0 a 6 km) é obrigatória."}

        valor = parse_decimal(valor_str)
        if valor <= Decimal("0.00"):
            return {"success": False, "message": "Informe um valor válido maior que zero."}

        ordem = parse_int(ordem_str) or 1
        self.repo.criar_faixa(loja_id, descricao, valor, ordem)
        return {"success": True, "message": "Nova faixa de KM adicionada!"}

    def editar_faixa(self, loja_id: int, faixa_id: int, descricao: str, valor_str: str, ordem_str: str):
        faixa = self.repo.get_faixa_por_id_e_loja(faixa_id, loja_id)
        if not faixa:
            return {"success": False, "message": "Faixa não encontrada."}
        if not descricao or not descricao.strip():
            return {"success": False, "message": "A descrição da faixa é obrigatória."}

        valor = parse_decimal(valor_str)
        if valor <= Decimal("0.00"):
            return {"success": False, "message": "Informe um valor válido maior que zero."}

        ordem = parse_int(ordem_str) or faixa.ordem
        self.repo.atualizar_faixa(faixa, descricao, valor, ordem)
        return {"success": True, "message": "Faixa atualizada com sucesso!"}

    def alternar_faixa(self, loja_id: int, faixa_id: int):
        faixa = self.repo.get_faixa_por_id_e_loja(faixa_id, loja_id)
        if not faixa:
            return {"success": False, "message": "Faixa não encontrada."}
        self.repo.alternar_status_faixa(faixa)
        status_txt = "ativada" if faixa.ativo else "desativada"
        return {"success": True, "message": f"Faixa {status_txt} com sucesso!"}


class HistoricoService:
    def __init__(self):
        self.repo = HistoricoRepository()

    def _parse_data(self, data_str: str):
        if not data_str:
            return None
        try:
            return datetime.strptime(data_str.strip(), "%Y-%m-%d").date()
        except ValueError:
            return None

    def obter_historico(self, loja_id: int, data_inicio_str: str = None, data_fim_str: str = None, motoboy_id_str: str = None):
        data_inicio = self._parse_data(data_inicio_str)
        data_fim = self._parse_data(data_fim_str)
        motoboy_id = parse_int(motoboy_id_str)

        motoboys = self.repo.listar_motoboys_loja(loja_id)
        motoboy_selecionado = None
        extrato_motoboy = []
        fechamentos_resumo = []

        total_geral_pago = Decimal("0.00")
        total_geral_haver = Decimal("0.00")
        total_geral_dinheiro = Decimal("0.00")

        if motoboy_id > 0:
            motoboy_selecionado = self.repo.get_motoboy_da_loja(motoboy_id, loja_id)
            if motoboy_selecionado:
                acertos = self.repo.listar_extrato_motoboy(loja_id, motoboy_id, data_inicio, data_fim)
                for ac in acertos:
                    qtd_entregas = sum(item.quantidade for item in ac.itens_faixa) + int(ac.qtd_entregas_avulsas or 0)
                    pago_total = Decimal(str(ac.valor_pago or 0)) + Decimal(str(ac.valor_pago_2 or 0))
                    extrato_motoboy.append({
                        "data": ac.fechamento.data,
                        "turno": ac.fechamento.turno,
                        "qtd_entregas": qtd_entregas,
                        "encostada": ac.encostada,
                        "extra": ac.extra or Decimal("0.00"),
                        "consumo": ac.consumo,
                        "haver_anterior": ac.haver_anterior,
                        "total_a_pagar": ac.total_a_pagar,
                        "valor_pago": pago_total,
                        "forma_pagamento": ac.forma_pagamento,
                        "novo_haver": ac.novo_haver
                    })
                    total_geral_pago += pago_total
                if acertos:
                    total_geral_haver = Decimal(str(acertos[0].novo_haver or 0))
        else:
            fechamentos = self.repo.listar_fechamentos(loja_id, data_inicio, data_fim)
            for fech in fechamentos:
                soma_pago = sum(
                    (Decimal(str(l.valor_pago or 0)) + Decimal(str(l.valor_pago_2 or 0)) for l in fech.linhas),
                    Decimal("0.00")
                )
                soma_haver = sum((Decimal(str(l.novo_haver or 0)) for l in fech.linhas), Decimal("0.00"))
                soma_dinheiro = sum(
                    (Decimal(str(r.valor or 0)) for r in fech.recebimentos if getattr(r, "status", "CONFERIDO") != "CANCELADO"),
                    Decimal("0.00")
                )
                total_entregas = sum(
                    sum(item.quantidade for item in l.itens_faixa) + int(l.qtd_entregas_avulsas or 0)
                    for l in fech.linhas
                )

                fechamentos_resumo.append({
                    "id": fech.id,
                    "data": fech.data,
                    "turno": fech.turno,
                    "qtd_motoboys": len(fech.linhas),
                    "total_entregas": total_entregas,
                    "total_pago": soma_pago,
                    "total_haver": soma_haver,
                    "total_dinheiro": soma_dinheiro,
                    "observacoes": fech.observacoes
                })

                total_geral_pago += soma_pago
                total_geral_haver += soma_haver
                total_geral_dinheiro += soma_dinheiro

        return {
            "motoboys": motoboys,
            "motoboy_selecionado": motoboy_selecionado,
            "extrato_motoboy": extrato_motoboy,
            "fechamentos": fechamentos_resumo,
            "filtros": {
                "data_inicio": data_inicio_str or "",
                "data_fim": data_fim_str or "",
                "motoboy_id": motoboy_id
            },
            "resumo": {
                "total_pago": total_geral_pago,
                "total_haver": total_geral_haver,
                "total_dinheiro": total_geral_dinheiro
            }
        }

    def obter_extrato_publico_motoboy(self, token: str):
        motoboy = self.repo.get_motoboy_por_token(token)
        if not motoboy:
            return None

        acertos = self.repo.listar_extrato_motoboy(motoboy.loja_id, motoboy.id)
        extrato = []
        total_pago = Decimal("0.00")

        for ac in acertos:
            itens_faixa_detalhe = [
                {
                    "descricao": item.descricao_snapshot,
                    "quantidade": int(item.quantidade or 0),
                    "valor_unitario": Decimal(str(item.valor_unitario_snapshot or 0)),
                    "subtotal": Decimal(str(item.quantidade or 0)) * Decimal(str(item.valor_unitario_snapshot or 0))
                }
                for item in ac.itens_faixa
                if int(item.quantidade or 0) > 0
            ]

            entregas_avulsas = EntregaTele.query.filter_by(
                loja_id=motoboy.loja_id,
                motoboy_id=motoboy.id,
                data=ac.fechamento.data,
                turno=ac.fechamento.turno
            ).filter(EntregaTele.status_entrega.in_(["ATIVA", "CANCELADA_POS_SAIDA"])).order_by(EntregaTele.id.asc()).all()

            entregas_detalhe = [
                {
                    "numero_pedido": e.numero_pedido or "Tele",
                    "bairro": e.bairro_ou_distancia or "",
                    "valor_taxa": Decimal(str(e.valor_taxa or 0))
                }
                for e in entregas_avulsas
            ]

            qtd_entregas = sum(i["quantidade"] for i in itens_faixa_detalhe) + int(ac.qtd_entregas_avulsas or 0)
            valor_entregas = sum((i["subtotal"] for i in itens_faixa_detalhe), Decimal("0.00")) + Decimal(str(ac.valor_entregas_avulsas or 0))
            pago_1 = Decimal(str(ac.valor_pago or 0))
            pago_2 = Decimal(str(ac.valor_pago_2 or 0))

            extrato.append({
                "id": ac.id,
                "data": ac.fechamento.data,
                "turno": ac.fechamento.turno,
                "qtd_entregas": qtd_entregas,
                "valor_entregas": valor_entregas,
                "itens_faixa": itens_faixa_detalhe,
                "entregas_detalhe": entregas_detalhe,
                "encostada": Decimal(str(ac.encostada or 0)),
                "extra": Decimal(str(ac.extra or 0)),
                "consumo": Decimal(str(ac.consumo or 0)),
                "motoboy_reteve": Decimal(str(getattr(ac, "motoboy_reteve", 0) or 0)),
                "haver_anterior": Decimal(str(ac.haver_anterior or 0)),
                "total_a_pagar": Decimal(str(ac.total_a_pagar or 0)),
                "valor_pago": pago_1,
                "forma_pagamento": ac.forma_pagamento or "Pix",
                "valor_pago_2": pago_2,
                "forma_pagamento_2": ac.forma_pagamento_2 or "",
                "novo_haver": Decimal(str(ac.novo_haver or 0))
            })
            total_pago += pago_1 + pago_2

        saldo_haver_atual = Decimal(str(acertos[0].novo_haver or 0)) if acertos else Decimal("0.00")

        return {
            "motoboy": motoboy,
            "loja": motoboy.loja,
            "extrato": extrato,
            "saldo_haver_atual": saldo_haver_atual,
            "total_pago_acumulado": total_pago
        }



class WebhookService:
    """
    Motor único de processamento de webhooks (Padrão Adapter) para Saipos,
    Anota AI, Cardápio Web, Menu Integrado e rota genérica.
    """
    def __init__(self):
        self.repo = WebhookRepository()

    def _to_decimal(self, valor) -> Decimal:
        if valor is None or valor == "":
            return Decimal("0.00")
        limpo = str(valor).strip().replace("R$", "").replace(" ", "")
        if "," in limpo and "." in limpo:
            limpo = limpo.replace(".", "").replace(",", ".")
        elif "," in limpo:
            limpo = limpo.replace(",", ".")
        try:
            return Decimal(limpo).quantize(Decimal("0.01"))
        except Exception:
            return Decimal("0.00")

    def _resolver_motoboy(self, loja_id: int, nome_ou_codigo: str):
        motoboys = (
            Motoboy.query
            .filter_by(loja_id=loja_id, ativo=True)
            .order_by(Motoboy.id.asc())
            .all()
        )
        if not motoboys:
            return None

        if nome_ou_codigo:
            encontrado = self.repo.localizar_motoboy_loja(loja_id, nome_ou_codigo)
            if encontrado:
                return encontrado

        # Garante que EntregaTele e RascunhoRecebimentoDinheiro sempre nasçam vinculados
        # mesmo quando a API de Logística envia o pedido sem o campo courier.
        return motoboys[0]

    def _turno_atual(self, loja: Loja) -> str:
        if not loja.trabalha_turnos:
            return "UNICO"
        return "DIA" if datetime.now().hour < 18 else "NOITE"

    def receber_webhook(self, pdv: str, token: str, payload: dict):
        pdv_upper = (pdv or "GENERICO").strip().upper()
        payload_str = json.dumps(payload, ensure_ascii=False) if isinstance(payload, dict) else str(payload)

        if pdv_upper == "SAIPOS":
            dados = self.adaptar_payload_saipos(payload)
        elif pdv_upper == "ANOTAAI":
            dados = self.adaptar_payload_anotaai(payload)
        elif pdv_upper == "CARDAPIOWEB":
            dados = self.adaptar_payload_cardapioweb(payload)
        elif pdv_upper == "MENUINTEGRADO":
            dados = self.adaptar_payload_menuintegrado(payload)
        else:
            dados = self.adaptar_payload_generico(payload)

        return self.processar_entrega_externa(token, pdv_upper, dados, payload_str)

    def processar_entrega_externa(self, token: str, pdv: str, dados_padronizados: dict, payload_bruto: str = ""):
        loja = self.repo.get_loja_por_token_webhook(token)
        if not loja or not loja.ativo:
            self.repo.registrar_log(
                loja_id=None, pdv=pdv, evento="AUTH", pedido_externo_id=None,
                status_processamento="ERRO", mensagem="Token de webhook inválido ou loja inativa.",
                payload_resumo=payload_bruto
            )
            return {"ok": False, "status": "token_invalido"}, 401

        pedido_externo_id = str(dados_padronizados.get("pedido_externo_id") or "").strip()
        numero_pedido = str(dados_padronizados.get("numero_pedido") or pedido_externo_id).strip()
        status_raw = str(dados_padronizados.get("status") or "").strip().upper()
        valor_taxa = self._to_decimal(dados_padronizados.get("valor_taxa"))
        pagamento_dinheiro = bool(dados_padronizados.get("pagamento_dinheiro", False))
        valor_dinheiro = self._to_decimal(dados_padronizados.get("valor_dinheiro"))
        entregador_nome = str(dados_padronizados.get("motoboy_nome") or "").strip()
        bairro = str(dados_padronizados.get("bairro") or "").strip()

        if not pedido_externo_id:
            self.repo.registrar_log(
                loja_id=loja.id, pdv=pdv, evento=status_raw, pedido_externo_id=None,
                status_processamento="IGNORADO", mensagem="Payload sem pedido_externo_id.",
                payload_resumo=payload_bruto
            )
            return {"ok": True, "status": "ignorado_sem_id"}, 200

        entrega_existente = self.repo.get_entrega_por_pedido_externo(loja.id, pedido_externo_id)
        rasc_dinheiro = self.repo.get_rascunho_dinheiro_por_pedido_externo(loja.id, pedido_externo_id)

        status_cancelados = {"CANCELADO", "CANCELED", "CANCELLED", "DEVOLVIDO", "REJEITADO"}
        status_despachados = {"DESPACHADO", "DISPATCHED", "ENTREGUE", "DELIVERED", "FINALIZADO", "FINISHED", "SAIU_PARA_ENTREGA"}

        if status_raw in status_cancelados:
            if not entrega_existente:
                self.repo.registrar_log(
                    loja_id=loja.id, pdv=pdv, evento=status_raw, pedido_externo_id=pedido_externo_id,
                    status_processamento="IGNORADO", mensagem="Pedido cancelado antes da saída.",
                    payload_resumo=payload_bruto
                )
                return {"ok": True, "status": "cancelado_antes_saida"}, 200

            entrega_existente.status_entrega = "CANCELADA_POS_SAIDA"
            if rasc_dinheiro:
                rasc_dinheiro.status = "CANCELADO"
            db.session.commit()

            self.repo.registrar_log(
                loja_id=loja.id, pdv=pdv, evento=status_raw, pedido_externo_id=pedido_externo_id,
                status_processamento="PROCESSADO", mensagem="Cancelado pós-saída: tele mantida, dinheiro cancelado.",
                payload_resumo=payload_bruto
            )
            return {"ok": True, "status": "cancelado_pos_saida"}, 200

        if status_raw and status_raw not in status_despachados:
            self.repo.registrar_log(
                loja_id=loja.id, pdv=pdv, evento=status_raw, pedido_externo_id=pedido_externo_id,
                status_processamento="IGNORADO", mensagem=f"Status intermediário ({status_raw}) aguardando despacho.",
                payload_resumo=payload_bruto
            )
            return {"ok": True, "status": "aguardando_despacho"}, 200

        motoboy = self._resolver_motoboy(loja.id, entregador_nome)
        if entrega_existente:
            if motoboy and entrega_existente.motoboy_id != motoboy.id:
                entrega_existente.motoboy_id = motoboy.id
                entrega_existente.nome_entregador_externo = entregador_nome or entrega_existente.nome_entregador_externo
                if rasc_dinheiro:
                    rasc_dinheiro.motoboy_id = motoboy.id
                db.session.commit()
                self.repo.registrar_log(
                    loja_id=loja.id, pdv=pdv, evento=status_raw or "UPDATE", pedido_externo_id=pedido_externo_id,
                    status_processamento="PROCESSADO", mensagem="Motoboy atualizado no pedido existente.",
                    payload_resumo=payload_bruto
                )
                return {"ok": True, "status": "motoboy_atualizado"}, 200

            self.repo.registrar_log(
                loja_id=loja.id, pdv=pdv, evento=status_raw or "DUPLICATE", pedido_externo_id=pedido_externo_id,
                status_processamento="DUPLICADO", mensagem="Evento duplicado ignorado com segurança.",
                payload_resumo=payload_bruto
            )
            return {"ok": True, "status": "ja_processado"}, 200

        if getattr(loja, "data_turno_ativo", None) and getattr(loja, "turno_ativo", None):
            data_hoje = loja.data_turno_ativo
            turno_atual = loja.turno_ativo if getattr(loja, "trabalha_turnos", True) else "UNICO"
        else:
            data_hoje = agora_brasil().date()
            turno_atual = "DIA" if getattr(loja, "trabalha_turnos", True) else "UNICO"
        
        distancia_km = None
        if getattr(loja, "latitude", None) and getattr(loja, "longitude", None):
            lat_cli = dados_padronizados.get("lat")
            lon_cli = dados_padronizados.get("lon")
            if (lat_cli is None or lon_cli is None) and dados_padronizados.get("endereco_cliente"):
                lat_cli, lon_cli = geocodificar_endereco(dados_padronizados["endereco_cliente"])
            if lat_cli is not None and lon_cli is not None:
                try:
                    distancia_km = calcular_km_rota_real(
                        float(loja.latitude), float(loja.longitude),
                        float(lat_cli), float(lon_cli)
                    )
                except Exception:
                    distancia_km = None

        nova_entrega = EntregaTele(
            loja_id=loja.id,
            motoboy_id=motoboy.id if motoboy else None,
            data=data_hoje,
            turno=turno_atual,
            numero_pedido=numero_pedido,
            pedido_externo_id=pedido_externo_id,
            origem=pdv,
            valor_taxa=valor_taxa,
            bairro_ou_distancia=bairro or None,
            nome_entregador_externo=entregador_nome or None,
            status_entrega="ATIVA",
            distancia_km=distancia_km
        )
        db.session.add(nova_entrega)

        if pagamento_dinheiro and valor_dinheiro > Decimal("0.00") and motoboy:
            db.session.add(RascunhoRecebimentoDinheiro(
                loja_id=loja.id,
                data=data_hoje,
                turno=turno_atual,
                motoboy_id=motoboy.id,
                numero_pedido=numero_pedido,
                valor=valor_dinheiro,
                retido_motoboy=bool(getattr(loja, "reter_dinheiro_automatico", False)),
                origem=pdv,
                pedido_externo_id=pedido_externo_id,
                status="PENDENTE"
            ))

        db.session.commit()

        self.repo.registrar_log(
            loja_id=loja.id, pdv=pdv, evento=status_raw or "DESPACHADO", pedido_externo_id=pedido_externo_id,
            status_processamento="PROCESSADO",
            mensagem=f"Entrega lançada ({motoboy.nome if motoboy else 'Sem motoboy vinculado'}).",
            payload_resumo=payload_bruto
        )
        return {"ok": True, "status": "processado"}, 200

    # --- ADAPTADORES LEVES POR PDV ---

    def adaptar_payload_saipos(self, payload: dict) -> dict:
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        delivery = data.get("delivery") or data.get("deliveryAddress") or data.get("delivery_address") or {}
        if not isinstance(delivery, dict):
            delivery = {}
        if isinstance(delivery.get("deliveryAddress"), dict):
            delivery = {**delivery, **delivery["deliveryAddress"]}

        coords = delivery.get("coordinates") or data.get("coordinates") or {}
        if not isinstance(coords, dict):
            coords = {}

        courier = (
            data.get("courier")
            or delivery.get("courier")
            or data.get("deliveryMan")
            or data.get("driver")
            or {}
        )
        if not isinstance(courier, dict):
            courier = {"name": str(courier)} if courier else {}

        metadata = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
        motoboy_nome = (
            courier.get("name")
            or courier.get("id")
            or courier.get("externalId")
            or data.get("courier_name")
            or data.get("courierName")
            or data.get("entregador")
            or metadata.get("courierName")
            or metadata.get("entregador")
            or ""
        )

        payments_raw = data.get("payments") if data.get("payments") is not None else payload.get("payments")
        payments = []
        if isinstance(payments_raw, dict):
            for chave in ("methods", "offlineMethod", "offlineMethods", "onlineMethod", "onlineMethods"):
                lista = payments_raw.get(chave)
                if isinstance(lista, list):
                    payments.extend(lista)
            if not payments:
                payments = [payments_raw]
        elif isinstance(payments_raw, list):
            payments = payments_raw
        elif isinstance(payments_raw, str):
            payments = [payments_raw]

        pagamento_dinheiro = False
        valor_dinheiro = Decimal("0.00")
        for pg in payments:
            if isinstance(pg, str):
                tipo = pg.upper()
                bruto = (
                    (payments_raw.get("pending") if isinstance(payments_raw, dict) else None)
                    or data.get("total_amount")
                    or (data.get("totalOrderPrice") or {}).get("value")
                    or data.get("total")
                    or payload.get("orderAmount")
                )
            elif isinstance(pg, dict):
                tipo = str(
                    pg.get("type")
                    or pg.get("method")
                    or pg.get("code")
                    or pg.get("description")
                    or ""
                ).upper()
                bruto = pg.get("amount") if pg.get("amount") is not None else pg.get("value")
                if isinstance(bruto, dict):
                    bruto = bruto.get("value")
                if bruto is None:
                    bruto = data.get("total_amount") or (data.get("totalOrderPrice") or {}).get("value")
            else:
                continue

            if "DINHEIRO" in tipo or "CASH" in tipo or "MONEY" in tipo:
                pagamento_dinheiro = True
                valor_dinheiro += self._to_decimal(bruto)

        taxa_raw = data.get("orderDeliveryFee")
        valor_taxa = (
            taxa_raw.get("value")
            if isinstance(taxa_raw, dict)
            else (data.get("delivery_fee") or delivery.get("fee") or data.get("taxa_entrega") or 0)
        )

        rua = delivery.get("street") or delivery.get("streetName") or data.get("street") or ""
        numero = delivery.get("number") or delivery.get("streetNumber") or data.get("number") or ""
        bairro = delivery.get("district") or delivery.get("neighborhood") or data.get("neighborhood") or ""
        cidade = delivery.get("city") or data.get("city") or ""
        uf = delivery.get("state") or data.get("state") or ""
        endereco_montado = delivery.get("formatted_address") or delivery.get("formattedAddress") or ""
        if not endereco_montado and rua:
            partes = [f"{rua}, {numero}".strip(", "), bairro, cidade, uf]
            endereco_montado = " - ".join([p for p in partes if p])

        return {
            "pedido_externo_id": data.get("order_id") or data.get("orderId") or data.get("id") or payload.get("order_id") or payload.get("orderId"),
            "numero_pedido": (
                data.get("orderDisplayId")
                or payload.get("orderDisplayId")
                or data.get("display_id")
                or data.get("displayId")
                or data.get("order_number")
                or data.get("order_id")
                or data.get("orderId")
                or data.get("id")
            ),
            "status": payload.get("event") or data.get("status") or payload.get("status") or "DESPACHADO",
            "valor_taxa": valor_taxa or 0,
            "motoboy_nome": str(motoboy_nome).strip(),
            "bairro": bairro,
            "pagamento_dinheiro": pagamento_dinheiro,
            "valor_dinheiro": valor_dinheiro,
            "lat": coords.get("latitude") or coords.get("lat") or delivery.get("latitude") or data.get("latitude"),
            "lon": coords.get("longitude") or coords.get("lng") or delivery.get("longitude") or data.get("longitude"),
            "endereco_cliente": endereco_montado,
        }


    def adaptar_payload_anotaai(self, payload: dict) -> dict:
        order = payload.get("order") if isinstance(payload.get("order"), dict) else payload
        motoboy_obj = order.get("motoboy") or order.get("deliveryMan") or {}
        address = order.get("address") or {}
        coords = address.get("coordinates") or {}
        pagamento = str(order.get("paymentMethod") or order.get("payment") or "").upper()
        eh_dinheiro = "DINHEIRO" in pagamento or "MONEY" in pagamento or "CASH" in pagamento
        return {
            "pedido_externo_id": order.get("_id") or order.get("id") or order.get("orderId"),
            "numero_pedido": order.get("shortReference") or order.get("numPedido") or order.get("_id"),
            "status": payload.get("event") or order.get("status") or "DESPACHADO",
            "valor_taxa": order.get("deliveryPrice") or order.get("deliveryFee") or 0,
            "motoboy_nome": motoboy_obj.get("name") if isinstance(motoboy_obj, dict) else str(motoboy_obj or ""),
            "bairro": address.get("neighborhood", ""),
            "pagamento_dinheiro": eh_dinheiro,
            "valor_dinheiro": order.get("total") or order.get("totalPrice") or 0,
            "lat": coords.get("lat") or coords.get("latitude") or address.get("latitude"),
            "lon": coords.get("lng") or coords.get("longitude") or address.get("longitude"),
            "endereco_cliente": address.get("formattedAddress") or address.get("street") or "",
        }

    def adaptar_payload_cardapioweb(self, payload: dict) -> dict:
        order = payload.get("order") if isinstance(payload.get("order"), dict) else payload
        motoboy_obj = order.get("deliveryman") or order.get("courier") or {}
        address = order.get("delivery_address") or {}
        pagamento = str(order.get("payment_method") or "").upper()
        eh_dinheiro = "DINHEIRO" in pagamento or "CASH" in pagamento
        return {
            "pedido_externo_id": order.get("id") or order.get("uuid"),
            "numero_pedido": order.get("display_id") or order.get("number") or order.get("id"),
            "status": payload.get("event") or order.get("status") or "DESPACHADO",
            "valor_taxa": order.get("delivery_fee") or 0,
            "motoboy_nome": motoboy_obj.get("name") if isinstance(motoboy_obj, dict) else str(motoboy_obj or ""),
            "bairro": address.get("neighborhood", ""),
            "pagamento_dinheiro": eh_dinheiro,
            "valor_dinheiro": order.get("total_amount") or order.get("total") or 0,
            "lat": address.get("latitude") or order.get("latitude"),
            "lon": address.get("longitude") or order.get("longitude"),
            "endereco_cliente": address.get("street") or address.get("formatted_address") or "",
        }

    def adaptar_payload_menuintegrado(self, payload: dict) -> dict:
        pedido = payload.get("pedido") if isinstance(payload.get("pedido"), dict) else payload
        entregador = pedido.get("entregador") or {}
        endereco = pedido.get("endereco") or {}
        forma_pg = str(pedido.get("forma_pagamento") or "").upper()
        eh_dinheiro = "DINHEIRO" in forma_pg
        return {
            "pedido_externo_id": pedido.get("id") or pedido.get("codigo"),
            "numero_pedido": pedido.get("numero") or pedido.get("codigo") or pedido.get("id"),
            "status": payload.get("evento") or pedido.get("status") or "DESPACHADO",
            "valor_taxa": pedido.get("valor_entrega") or pedido.get("taxa_entrega") or 0,
            "motoboy_nome": entregador.get("nome") if isinstance(entregador, dict) else str(entregador or ""),
            "bairro": endereco.get("bairro", ""),
            "pagamento_dinheiro": eh_dinheiro,
            "valor_dinheiro": pedido.get("valor_total") or 0,
            "lat": endereco.get("latitude") or pedido.get("latitude"),
            "lon": endereco.get("longitude") or pedido.get("longitude"),
            "endereco_cliente": endereco.get("logradouro") or endereco.get("endereco_completo") or "",
        }

    def adaptar_payload_generico(self, payload: dict) -> dict:
        return {
            "pedido_externo_id": payload.get("pedido_externo_id") or payload.get("pedido_id") or payload.get("id"),
            "numero_pedido": payload.get("numero_pedido") or payload.get("pedido_id") or payload.get("id"),
            "status": payload.get("status") or "DESPACHADO",
            "valor_taxa": payload.get("valor_taxa") or payload.get("taxa") or 0,
            "motoboy_nome": payload.get("motoboy_nome") or payload.get("motoboy") or "",
            "bairro": payload.get("bairro") or "",
            "pagamento_dinheiro": bool(payload.get("pagamento_dinheiro", False)),
            "valor_dinheiro": payload.get("valor_dinheiro") or 0,
            "lat": payload.get("latitude") or payload.get("lat"),
            "lon": payload.get("longitude") or payload.get("lon"),
            "endereco_cliente": payload.get("endereco_cliente") or payload.get("endereco") or "",
        }


class PagamentoService:
    PRECO_BASE = Decimal("89.90")
    PRECO_LOJA_EXTRA = Decimal("39.90")

    def calcular_mensalidade(self, usuario_id: int) -> dict:
        lojas_ativas = (
            Loja.query
            .filter_by(usuario_id=usuario_id, ativo=True)
            .order_by(Loja.id.asc())
            .all()
        )
        qtd_lojas = max(len(lojas_ativas), 1)
        extras = qtd_lojas - 1
        total = (self.PRECO_BASE + (self.PRECO_LOJA_EXTRA * extras)).quantize(Decimal("0.01"))
        return {
            "lojas": lojas_ativas,
            "qtd_lojas": qtd_lojas,
            "extras": extras,
            "total": total,
        }

    def criar_checkout_mensal(self, usuario_id: int, base_url: str) -> dict:
        access_token = os.getenv("MP_ACCESS_TOKEN", "").strip()
        if not access_token:
            return {"success": False, "message": "Pagamento online ainda não configurado."}

        usuario = Usuario.query.get(usuario_id)
        if not usuario:
            return {"success": False, "message": "Usuário não encontrado."}

        resumo = self.calcular_mensalidade(usuario_id)
        total_str = f"{resumo['total']:.2f}"

        registro = PagamentoAssinatura(
            usuario_id=usuario_id,
            tipo="MENSAL",
            qtd_lojas=resumo["qtd_lojas"],
            valor_esperado=resumo["total"],
            status="PENDENTE",
        )
        db.session.add(registro)
        db.session.commit()

        titulo = f"PagMoto Mensal ({resumo['qtd_lojas']} loja{'s' if resumo['qtd_lojas'] > 1 else ''})"
        payload = json.dumps({
            "type": "online",
            "processing_mode": "manual",
            "total_amount": total_str,
            "external_reference": str(registro.id),
            "payer": {"email": usuario.email},
            "items": [
                {
                    "title": titulo,
                    "unit_price": total_str,
                    "quantity": 1,
                }
            ],
            "config": {
                "online": {
                    "success_url": f"{base_url}/assinatura?status=aprovado",
                    "pending_url": f"{base_url}/assinatura?status=pendente",
                    "failure_url": f"{base_url}/assinatura?status=erro",
                    "auto_return": "approved",
                }
            },
        }).encode("utf-8")

        req = urllib.request.Request(
            "https://api.mercadopago.com/v1/orders",
            data=payload,
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
                "X-Idempotency-Key": f"pagmoto-assinatura-{registro.id}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                dados_mp = json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            print(f"[PagMoto MP] Erro ao criar order: {e}")
            return {"success": False, "message": "Não foi possível abrir o pagamento agora. Tente novamente."}

        link = dados_mp.get("checkout_url")
        if not link:
            return {"success": False, "message": "Resposta inválida do Mercado Pago."}
        return {"success": True, "url": link}

    def processar_webhook_mp(self, order_id: str) -> dict:
        access_token = os.getenv("MP_ACCESS_TOKEN", "").strip()
        order_id = str(order_id or "").strip()
        if not access_token or not order_id:
            return {"ok": True, "status": "ignorado"}

        if PagamentoAssinatura.query.filter_by(mp_payment_id=order_id).first():
            return {"ok": True, "status": "ja_processado"}

        host_mp = "https://" + "api." + "mercadopago.com"
        req = urllib.request.Request(
            f"{host_mp}/v1/orders/{urllib.parse.quote(order_id)}",
            headers={
                "Authorization": f"Bearer {access_token}",
                "Accept": "application/json",
            },
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                order = json.loads(resp.read().decode("utf-8"))
        except Exception:
            return {"ok": False, "status": "erro_consulta_mp"}

        if order.get("status") != "processed" or order.get("status_detail") not in (None, "", "accredited"):
            return {"ok": True, "status": f"status_{order.get('status')}"}

        ref = str(order.get("external_reference") or "").strip()
        if not ref.isdigit():
            return {"ok": True, "status": "sem_referencia"}

        registro = PagamentoAssinatura.query.get(int(ref))
        if not registro or registro.status == "APROVADO":
            return {"ok": True, "status": "ja_aprovado"}

        valor_pago = Decimal(str(order.get("total_paid_amount") or order.get("total_amount") or "0")).quantize(Decimal("0.01"))
        if valor_pago < registro.valor_esperado:
            registro.status = "VALOR_DIVERGENTE"
            registro.valor_pago = valor_pago
            registro.mp_payment_id = order_id
            db.session.commit()
            return {"ok": True, "status": "valor_divergente"}

        hoje = agora_brasil().date()
        lojas = Loja.query.filter_by(usuario_id=registro.usuario_id, ativo=True).all()
        for loja in lojas:
            base = (
                loja.vencimento_assinatura
                if (loja.vencimento_assinatura and loja.vencimento_assinatura > hoje)
                else hoje
            )
            loja.vencimento_assinatura = base + timedelta(days=30)

        registro.mp_payment_id = order_id
        registro.valor_pago = valor_pago
        registro.status = "APROVADO"
        registro.aprovado_em = datetime.utcnow()
        db.session.commit()
        return {"ok": True, "status": "aprovado"}

