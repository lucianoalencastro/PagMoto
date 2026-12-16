from datetime import datetime, date
from flask_sqlalchemy import SQLAlchemy
import secrets

db = SQLAlchemy()


class Usuario(db.Model):
    __tablename__ = 'usuarios'
    id = db.Column(db.Integer, primary_key=True)
    nome = db.Column(db.String(100), nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False)
    senha_hash = db.Column(db.String(255), nullable=False)
    criado_em = db.Column(db.DateTime, default=datetime.utcnow)

    # Controle de equipe / operadores vinculados à mesma loja
    loja_vinculada_id = db.Column(db.Integer, db.ForeignKey('lojas.id', use_alter=True, name='fk_usuario_loja_vinculada'), nullable=True)
    cargo = db.Column(db.String(20), nullable=False, default='ADMIN')  # 'ADMIN' (Dono) ou 'OPERADOR' (Caixa/Gerente)
    ativo = db.Column(db.Boolean, nullable=False, default=True)

    # Recuperação de senha
    reset_token = db.Column(db.String(100), unique=True, nullable=True)
    reset_token_expira_em = db.Column(db.DateTime, nullable=True)

    lojas = db.relationship('Loja', backref='dono', foreign_keys='Loja.usuario_id', lazy=True)
    loja_operacao = db.relationship('Loja', foreign_keys=[loja_vinculada_id], post_update=True, lazy=True)


class Loja(db.Model):
    __tablename__ = 'lojas'
    id = db.Column(db.Integer, primary_key=True)
    usuario_id = db.Column(db.Integer, db.ForeignKey('usuarios.id'), nullable=False)
    nome = db.Column(db.String(100), nullable=False)
    cnpj = db.Column(db.String(20), nullable=True)
    endereco = db.Column(db.String(255), nullable=True)
    latitude = db.Column(db.Float, nullable=True)
    longitude = db.Column(db.Float, nullable=True)
    valor_encostada_padrao = db.Column(db.Numeric(10, 2), default=0.00)
    ativo = db.Column(db.Boolean, default=True)
    vencimento_assinatura = db.Column(db.Date, nullable=True)

    # Configurações operacionais (Faixas vs Tele a Tele e Turnos)
    modo_calculo = db.Column(db.String(20), nullable=False, default='FAIXAS')  # 'FAIXAS' ou 'TELE_A_TELE'
    trabalha_turnos = db.Column(db.Boolean, nullable=False, default=True)      # True = Dia/Noite | False = Turno Único
    trabalha_madrugada = db.Column(db.Boolean, nullable=False, default=False)
    data_turno_ativo = db.Column(db.Date, nullable=True)
    turno_ativo = db.Column(db.String(20), nullable=True)

    reter_dinheiro_automatico = db.Column(db.Boolean, nullable=False, default=False)  # True = Pedidos em dinheiro já abatem no motoboy

    # Integração PDV e Webhooks (Saipos, Anota AI, Cardápio Web, etc.)
    api_token_webhook = db.Column(db.String(64), unique=True, nullable=True, default=lambda: secrets.token_urlsafe(24))
    pdv_tipo = db.Column(db.String(30), nullable=False, default='MANUAL')      # 'MANUAL', 'SAIPOS', 'ANOTAAI', 'CARDAPIOWEB'
    pdv_id_loja = db.Column(db.String(80), nullable=True)                      # Ex: ID 100420 na Saipos
    pdv_token_api = db.Column(db.String(255), nullable=True)                   # Token/Chave do PDV quando necessário

    faixas = db.relationship('FaixaTarifa', backref='loja', lazy=True)
    motoboys = db.relationship('Motoboy', backref='loja', lazy=True)
    fechamentos = db.relationship('FechamentoDiario', backref='loja', lazy=True)
    entregas = db.relationship('EntregaTele', backref='loja', lazy=True)
    webhook_logs = db.relationship('WebhookLog', backref='loja', lazy=True)


class FaixaTarifa(db.Model):
    __tablename__ = 'faixas_tarifas'
    id = db.Column(db.Integer, primary_key=True)
    loja_id = db.Column(db.Integer, db.ForeignKey('lojas.id'), nullable=False)
    descricao = db.Column(db.String(80), nullable=False)  # Ex: "0 a 4 km"
    valor = db.Column(db.Numeric(10, 2), nullable=False)  # Ex: 10.00
    ordem = db.Column(db.Integer, default=1)
    ativo = db.Column(db.Boolean, default=True)


class Motoboy(db.Model):
    __tablename__ = 'motoboys'
    id = db.Column(db.Integer, primary_key=True)
    loja_id = db.Column(db.Integer, db.ForeignKey('lojas.id'), nullable=False)
    nome = db.Column(db.String(100), nullable=False)
    telefone = db.Column(db.String(30), nullable=True)
    chave_pix = db.Column(db.String(150), nullable=True)
    token_acesso = db.Column(db.String(64), unique=True, nullable=False, default=lambda: secrets.token_urlsafe(24))
    ativo = db.Column(db.Boolean, default=True)

    # Identificador externo opcional (ex: nome ou ID do entregador na Saipos para vínculo exato)
    codigo_externo_pdv = db.Column(db.String(80), nullable=True)

    acertos = db.relationship('AcertoMotoboy', backref='motoboy', lazy=True)
    entregas = db.relationship('EntregaTele', backref='motoboy', lazy=True)


class FechamentoDiario(db.Model):
    __tablename__ = 'fechamentos_diarios'
    id = db.Column(db.Integer, primary_key=True)
    loja_id = db.Column(db.Integer, db.ForeignKey('lojas.id'), nullable=False)
    data = db.Column(db.Date, nullable=False, default=date.today)
    turno = db.Column(db.String(20), nullable=False, default='UNICO')  # 'UNICO', 'DIA', 'NOITE'
    observacoes = db.Column(db.Text, nullable=True)
    criado_em = db.Column(db.DateTime, default=datetime.utcnow)

    __table_args__ = (
        db.UniqueConstraint('loja_id', 'data', 'turno', name='uq_loja_data_turno'),
    )
    linhas = db.relationship('AcertoMotoboy', backref='fechamento', cascade='all, delete-orphan', lazy=True)
    recebimentos = db.relationship('RecebimentoDinheiro', backref='fechamento', cascade='all, delete-orphan', lazy=True)


class AcertoMotoboy(db.Model):
    __tablename__ = 'acertos_motoboys'
    id = db.Column(db.Integer, primary_key=True)
    fechamento_id = db.Column(db.Integer, db.ForeignKey('fechamentos_diarios.id'), nullable=False)
    motoboy_id = db.Column(db.Integer, db.ForeignKey('motoboys.id'), nullable=False)

    encostada = db.Column(db.Numeric(10, 2), default=0.00)
    extra = db.Column(db.Numeric(10, 2), default=0.00)
    consumo = db.Column(db.Numeric(10, 2), default=0.00)
    motoboy_reteve = db.Column(db.Numeric(10, 2), default=0.00)  # Dinheiro de pedidos que ficou com o motoboy
    haver_anterior = db.Column(db.Numeric(10, 2), default=0.00)  # >0 = Loja Deve Ant. | <0 = Motoboy Deve Ant.

    # Soma das entregas individuais (modo TELE_A_TELE ou integradas via PDV)
    qtd_entregas_avulsas = db.Column(db.Integer, default=0)
    valor_entregas_avulsas = db.Column(db.Numeric(10, 2), default=0.00)

    total_a_pagar = db.Column(db.Numeric(10, 2), default=0.00)
    valor_pago = db.Column(db.Numeric(10, 2), default=0.00)
    forma_pagamento = db.Column(db.String(50), default='Pix')
    valor_pago_2 = db.Column(db.Numeric(10, 2), default=0.00)
    forma_pagamento_2 = db.Column(db.String(50), nullable=True)
    novo_haver = db.Column(db.Numeric(10, 2), default=0.00)      # >0 = Loja Deve | <0 = Motoboy Deve

    itens_faixa = db.relationship('AcertoItemFaixa', backref='acerto', cascade='all, delete-orphan', lazy=True)


class AcertoItemFaixa(db.Model):
    __tablename__ = 'acerto_itens_faixas'
    id = db.Column(db.Integer, primary_key=True)
    acerto_id = db.Column(db.Integer, db.ForeignKey('acertos_motoboys.id'), nullable=False)
    faixa_tarifa_id = db.Column(db.Integer, db.ForeignKey('faixas_tarifas.id'), nullable=True)

    descricao_snapshot = db.Column(db.String(80), nullable=False)
    valor_unitario_snapshot = db.Column(db.Numeric(10, 2), nullable=False)
    quantidade = db.Column(db.Integer, default=0)


class EntregaTele(db.Model):
    """
    Registra entregas individuais (lançadas manualmente no modo TELE_A_TELE
    ou recebidas automaticamente via Webhook/API de PDVs como Saipos).
    """
    __tablename__ = 'entregas_tele'
    id = db.Column(db.Integer, primary_key=True)
    loja_id = db.Column(db.Integer, db.ForeignKey('lojas.id'), nullable=False)
    motoboy_id = db.Column(db.Integer, db.ForeignKey('motoboys.id'), nullable=True)
    data = db.Column(db.Date, nullable=False, default=date.today)
    turno = db.Column(db.String(20), nullable=False, default='UNICO')  # 'UNICO', 'DIA', 'NOITE'

    numero_pedido = db.Column(db.String(60), nullable=True)
    pedido_externo_id = db.Column(db.String(100), nullable=True)       # ID único no PDV para idempotência
    origem = db.Column(db.String(30), nullable=False, default='MANUAL')  # 'MANUAL', 'SAIPOS', 'ANOTAAI', etc.

    valor_taxa = db.Column(db.Numeric(10, 2), nullable=False, default=0.00)
    distancia_km = db.Column(db.Float, nullable=True)
    bairro_ou_distancia = db.Column(db.String(100), nullable=True)
    nome_entregador_externo = db.Column(db.String(100), nullable=True)

    # 'ATIVA' | 'CANCELADA_POS_SAIDA' (motoboy recebe) | 'CANCELADA' (ignorada)
    status_entrega = db.Column(db.String(30), nullable=False, default='ATIVA')
    criado_em = db.Column(db.DateTime, default=datetime.utcnow)

    __table_args__ = (
        db.UniqueConstraint('loja_id', 'pedido_externo_id', name='uq_entrega_loja_pedido_externo'),
    )


class RecebimentoDinheiro(db.Model):
    __tablename__ = 'recebimentos_dinheiro'
    id = db.Column(db.Integer, primary_key=True)
    fechamento_id = db.Column(db.Integer, db.ForeignKey('fechamentos_diarios.id'), nullable=False)
    motoboy_id = db.Column(db.Integer, db.ForeignKey('motoboys.id'), nullable=False)
    numero_pedido = db.Column(db.String(50), nullable=False)
    valor = db.Column(db.Numeric(10, 2), nullable=False)
    retido_motoboy = db.Column(db.Boolean, nullable=False, default=False)  # True = Ficou com o motoboy (abate no acerto)

    origem = db.Column(db.String(30), nullable=False, default='MANUAL')   # 'MANUAL', 'SAIPOS', etc.
    pedido_externo_id = db.Column(db.String(100), nullable=True)
    status = db.Column(db.String(20), nullable=False, default='CONFERIDO')  # 'PENDENTE', 'CONFERIDO', 'CANCELADO'

    motoboy = db.relationship('Motoboy')


class RascunhoRecebimentoDinheiro(db.Model):
    __tablename__ = 'rascunhos_recebimentos_dinheiro'
    id = db.Column(db.Integer, primary_key=True)
    loja_id = db.Column(db.Integer, db.ForeignKey('lojas.id'), nullable=False)
    data = db.Column(db.Date, nullable=False, default=date.today)
    turno = db.Column(db.String(20), nullable=False, default='UNICO')
    motoboy_id = db.Column(db.Integer, db.ForeignKey('motoboys.id'), nullable=False)
    numero_pedido = db.Column(db.String(50), nullable=False)
    valor = db.Column(db.Numeric(10, 2), nullable=False)
    retido_motoboy = db.Column(db.Boolean, nullable=False, default=False)

    origem = db.Column(db.String(30), nullable=False, default='MANUAL')
    pedido_externo_id = db.Column(db.String(100), nullable=True)
    status = db.Column(db.String(20), nullable=False, default='PENDENTE')  # 'PENDENTE', 'CONFERIDO', 'CANCELADO'

    motoboy = db.relationship('Motoboy')


class RascunhoPlanilha(db.Model):
    """
    Salva automaticamente o progresso digitado na planilha do dia/turno
    antes do fechamento definitivo ser clicado.
    """
    __tablename__ = 'rascunhos_planilha'
    id = db.Column(db.Integer, primary_key=True)
    loja_id = db.Column(db.Integer, db.ForeignKey('lojas.id'), nullable=False)
    data = db.Column(db.Date, nullable=False, default=date.today)
    turno = db.Column(db.String(20), nullable=False, default='UNICO')
    dados_json = db.Column(db.Text, nullable=False)  # Armazena JSON completo das linhas e observações
    atualizado_em = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        db.UniqueConstraint('loja_id', 'data', 'turno', name='uq_rascunho_loja_data_turno'),
    )


class WebhookLog(db.Model):
    """
    Auditoria de eventos recebidos dos PDVs (Saipos, Anota AI, Cardápio Web, Menu Integrado)
    para rastreamento, debug e homologação técnica.
    """
    __tablename__ = 'webhook_logs'
    id = db.Column(db.Integer, primary_key=True)
    loja_id = db.Column(db.Integer, db.ForeignKey('lojas.id'), nullable=True)
    pdv = db.Column(db.String(30), nullable=False)
    evento = db.Column(db.String(60), nullable=True)
    pedido_externo_id = db.Column(db.String(100), nullable=True)
    status_processamento = db.Column(db.String(40), nullable=False)  # 'PROCESSADO', 'DUPLICADO', 'IGNORADO', 'ERRO'
    mensagem = db.Column(db.String(255), nullable=True)
    payload_resumo = db.Column(db.Text, nullable=True)
    criado_em = db.Column(db.DateTime, default=datetime.utcnow)


class PagamentoAssinatura(db.Model):
    __tablename__ = 'pagamentos_assinatura'
    id = db.Column(db.Integer, primary_key=True)
    usuario_id = db.Column(db.Integer, db.ForeignKey('usuarios.id'), nullable=False)
    mp_payment_id = db.Column(db.String(64), unique=True, nullable=True)
    tipo = db.Column(db.String(30), nullable=False, default='MENSAL')
    qtd_lojas = db.Column(db.Integer, nullable=False, default=1)
    valor_esperado = db.Column(db.Numeric(10, 2), nullable=False)
    valor_pago = db.Column(db.Numeric(10, 2), nullable=True)
    status = db.Column(db.String(30), nullable=False, default='PENDENTE')
    criado_em = db.Column(db.DateTime, default=datetime.utcnow)
    aprovado_em = db.Column(db.DateTime, nullable=True)

