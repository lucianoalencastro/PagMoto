from decimal import Decimal
from datetime import date, datetime, timedelta
import secrets
from sqlalchemy import and_, or_, func
from models import (
    db,
    Usuario,
    Loja,
    FaixaTarifa,
    Motoboy,
    FechamentoDiario,
    AcertoMotoboy,
    EntregaTele,
    RecebimentoDinheiro,
    RascunhoRecebimentoDinheiro,
    RascunhoPlanilha,
    WebhookLog
)


class AuthRepository:
    def get_usuario_by_id(self, user_id: int):
        return Usuario.query.get(user_id)

    def get_usuario_by_email(self, email: str):
        if not email:
            return None
        return Usuario.query.filter_by(email=email.strip().lower()).first()

    def get_usuario_por_reset_token(self, token: str):
        if not token:
            return None
        usuario = Usuario.query.filter_by(reset_token=token.strip()).first()
        if not usuario or not usuario.reset_token_expira_em:
            return None
        if datetime.utcnow() > usuario.reset_token_expira_em:
            return None
        return usuario

    def definir_reset_token(self, usuario: Usuario, token: str, expira_em: datetime):
        usuario.reset_token = token
        usuario.reset_token_expira_em = expira_em
        db.session.commit()

    def atualizar_senha(self, usuario: Usuario, nova_senha_hash: str):
        usuario.senha_hash = nova_senha_hash
        usuario.reset_token = None
        usuario.reset_token_expira_em = None
        db.session.commit()

    def atualizar_perfil(self, usuario: Usuario, nome: str, email: str):
        usuario.nome = nome.strip()
        usuario.email = email.strip().lower()
        db.session.commit()

    def criar_conta_com_loja_inicial(self, nome: str, email: str, senha_hash: str, nome_loja: str):
        novo_usuario = Usuario(
            nome=nome.strip(),
            email=email.strip().lower(),
            senha_hash=senha_hash,
            cargo='ADMIN',
            ativo=True
        )
        db.session.add(novo_usuario)
        db.session.flush()

        vencimento_teste = date.today() + timedelta(days=15)

        nova_loja = Loja(
            usuario_id=novo_usuario.id,
            nome=nome_loja.strip(),
            valor_encostada_padrao=0.00,
            ativo=True,
            vencimento_assinatura=vencimento_teste,
            modo_calculo='FAIXAS',
            trabalha_turnos=True,
            reter_dinheiro_automatico=False,
            api_token_webhook=secrets.token_urlsafe(24),
            pdv_tipo='MANUAL'
        )
        db.session.add(nova_loja)
        db.session.flush()

        faixas_iniciais = [
            FaixaTarifa(loja_id=nova_loja.id, descricao="0 a 4 km", valor=8.00, ordem=1),
            FaixaTarifa(loja_id=nova_loja.id, descricao="4 a 8 km", valor=10.00, ordem=2),
            FaixaTarifa(loja_id=nova_loja.id, descricao="8 a 12 km", valor=13.00, ordem=3),
        ]
        db.session.add_all(faixas_iniciais)
        db.session.commit()

        return novo_usuario, nova_loja

    def criar_nova_loja(self, usuario_id: int, nome_loja: str):
        vencimento_teste = date.today() + timedelta(days=15)
        nova_loja = Loja(
            usuario_id=usuario_id,
            nome=nome_loja.strip(),
            valor_encostada_padrao=0.00,
            ativo=True,
            vencimento_assinatura=vencimento_teste,
            modo_calculo='FAIXAS',
            trabalha_turnos=True,
            reter_dinheiro_automatico=False,
            api_token_webhook=secrets.token_urlsafe(24),
            pdv_tipo='MANUAL'
        )
        db.session.add(nova_loja)
        db.session.flush()

        faixas_iniciais = [
            FaixaTarifa(loja_id=nova_loja.id, descricao="0 a 4 km", valor=8.00, ordem=1),
            FaixaTarifa(loja_id=nova_loja.id, descricao="4 a 8 km", valor=10.00, ordem=2),
            FaixaTarifa(loja_id=nova_loja.id, descricao="8 a 12 km", valor=13.00, ordem=3),
        ]
        db.session.add_all(faixas_iniciais)
        db.session.commit()
        return nova_loja

    # --- Gestão de Equipe / Operadores da Loja ---
    def listar_operadores_loja(self, loja_id: int):
        return (
            Usuario.query
            .filter_by(loja_vinculada_id=loja_id)
            .order_by(Usuario.ativo.desc(), Usuario.nome.asc())
            .all()
        )

    def criar_operador_loja(self, loja_id: int, nome: str, email: str, senha_hash: str):
        operador = Usuario(
            nome=nome.strip(),
            email=email.strip().lower(),
            senha_hash=senha_hash,
            loja_vinculada_id=loja_id,
            cargo='OPERADOR',
            ativo=True
        )
        db.session.add(operador)
        db.session.commit()
        return operador

    def get_operador_da_loja(self, operador_id: int, loja_id: int):
        return Usuario.query.filter_by(id=operador_id, loja_vinculada_id=loja_id).first()

    def alternar_status_operador(self, operador: Usuario):
        operador.ativo = not operador.ativo
        db.session.commit()


class FechamentoRepository:
    def get_loja_com_detalhes(self, loja_id: int):
        return Loja.query.get(loja_id)

    def get_faixas_ativas(self, loja_id: int):
        return FaixaTarifa.query.filter_by(loja_id=loja_id, ativo=True).order_by(FaixaTarifa.ordem.asc()).all()

    def get_motoboys_ativos(self, loja_id: int):
        return Motoboy.query.filter_by(loja_id=loja_id, ativo=True).order_by(Motoboy.nome.asc()).all()

    def get_fechamento_por_data_e_turno(self, loja_id: int, data_ref: date, turno: str = 'UNICO'):
        return FechamentoDiario.query.filter_by(
            loja_id=loja_id,
            data=data_ref,
            turno=turno
        ).first()

    def get_ultimo_haver_motoboy(self, motoboy_id: int, data_ref: date, turno_atual: str = 'UNICO'):
        """
        Busca o saldo haver mais recente anterior ao fechamento atual,
        respeitando a ordem cronológica: DIA -> NOITE -> MADRUGADA -> próximo dia.
        (> 0 = Loja Deve Ant. | < 0 = Motoboy Deve Ant.)
        """
        from sqlalchemy import case

        query = (
            AcertoMotoboy.query
            .join(FechamentoDiario)
            .filter(AcertoMotoboy.motoboy_id == motoboy_id)
        )

        if turno_atual == 'MADRUGADA':
            query = query.filter(
                or_(
                    FechamentoDiario.data < data_ref,
                    and_(FechamentoDiario.data == data_ref, FechamentoDiario.turno.in_(['DIA', 'NOITE']))
                )
            )
        elif turno_atual == 'NOITE':
            query = query.filter(
                or_(
                    FechamentoDiario.data < data_ref,
                    and_(FechamentoDiario.data == data_ref, FechamentoDiario.turno == 'DIA')
                )
            )
        else:
            query = query.filter(FechamentoDiario.data < data_ref)

        ordem_turno = case(
            (FechamentoDiario.turno == 'MADRUGADA', 3),
            (FechamentoDiario.turno == 'NOITE', 2),
            (FechamentoDiario.turno == 'DIA', 1),
            else_=0
        )

        ultimo_acerto = (
            query
            .order_by(FechamentoDiario.data.desc(), ordem_turno.desc(), FechamentoDiario.id.desc())
            .first()
        )
        return float(ultimo_acerto.novo_haver) if ultimo_acerto else 0.00

    # --- Rascunho Automático da Planilha ---
    def get_rascunho_planilha(self, loja_id: int, data_ref: date, turno: str = 'UNICO'):
        return RascunhoPlanilha.query.filter_by(
            loja_id=loja_id,
            data=data_ref,
            turno=turno
        ).first()

    def salvar_rascunho_planilha(self, loja_id: int, data_ref: date, turno: str, dados_json: str):
        rascunho = self.get_rascunho_planilha(loja_id, data_ref, turno)
        if not rascunho:
            rascunho = RascunhoPlanilha(
                loja_id=loja_id,
                data=data_ref,
                turno=turno,
                dados_json=dados_json
            )
            db.session.add(rascunho)
        else:
            rascunho.dados_json = dados_json
            rascunho.atualizado_em = datetime.utcnow()
        db.session.commit()
        return rascunho

    def limpar_rascunho_planilha(self, loja_id: int, data_ref: date, turno: str = 'UNICO'):
        RascunhoPlanilha.query.filter_by(
            loja_id=loja_id,
            data=data_ref,
            turno=turno
        ).delete()

    # --- Entregas Individuais (Modo TELE_A_TELE / PDVs) ---
    def listar_entregas_dia_turno(self, loja_id: int, data_ref: date, turno: str = 'UNICO', motoboy_id: int = None):
        query = (
            EntregaTele.query
            .filter_by(loja_id=loja_id, data=data_ref, turno=turno)
            .filter(EntregaTele.status_entrega != 'CANCELADA')
        )
        if motoboy_id:
            query = query.filter(EntregaTele.motoboy_id == motoboy_id)
        return query.order_by(EntregaTele.id.asc()).all()

    def listar_entregas_turno(self, loja_id: int, data_ref: date, turno: str = 'UNICO'):
        return self.listar_entregas_dia_turno(loja_id, data_ref, turno)

    def get_resumo_entregas_por_motoboy(self, loja_id: int, data_ref: date, turno: str = 'UNICO'):
        entregas = self.listar_entregas_dia_turno(loja_id, data_ref, turno)
        resumo = {}
        for ent in entregas:
            if not ent.motoboy_id:
                continue
            if ent.motoboy_id not in resumo:
                resumo[ent.motoboy_id] = {"qtd": 0, "valor": 0.0}
            resumo[ent.motoboy_id]["qtd"] += 1
            resumo[ent.motoboy_id]["valor"] += float(ent.valor_taxa or 0)
        return resumo

    def criar_entrega_tele(
        self,
        loja_id: int,
        motoboy_id: int,
        data_ref: date,
        turno: str,
        numero_pedido: str,
        valor_taxa: Decimal,
        bairro_ou_distancia: str = None,
        origem: str = 'MANUAL'
    ):
        entrega = EntregaTele(
            loja_id=loja_id,
            motoboy_id=motoboy_id,
            data=data_ref,
            turno=turno,
            numero_pedido=numero_pedido.strip() if numero_pedido else None,
            origem=origem,
            valor_taxa=valor_taxa,
            bairro_ou_distancia=bairro_ou_distancia.strip() if bairro_ou_distancia else None,
            status_entrega='ATIVA'
        )
        db.session.add(entrega)
        db.session.commit()
        return entrega

    def adicionar_entrega_manual(
        self,
        loja_id: int,
        motoboy_id: int,
        data_ref: date,
        turno: str,
        numero_pedido: str,
        valor_taxa: Decimal,
        bairro_ou_distancia: str = None
    ):
        return self.criar_entrega_tele(
            loja_id=loja_id,
            motoboy_id=motoboy_id,
            data_ref=data_ref,
            turno=turno,
            numero_pedido=numero_pedido,
            valor_taxa=valor_taxa,
            bairro_ou_distancia=bairro_ou_distancia,
            origem='MANUAL'
        )

    def excluir_entrega_tele(self, loja_id: int, entrega_id: int):
        entrega = EntregaTele.query.filter_by(id=entrega_id, loja_id=loja_id).first()
        if entrega:
            db.session.delete(entrega)
            db.session.commit()
            return True
        return False

    def remover_entrega_manual(self, loja_id: int, entrega_id: int):
        return self.excluir_entrega_tele(loja_id, entrega_id)


class MotoboyRepository:
    def listar_todos_por_loja(self, loja_id: int):
        return Motoboy.query.filter_by(loja_id=loja_id).order_by(Motoboy.ativo.desc(), Motoboy.nome.asc()).all()

    def get_by_id_e_loja(self, motoboy_id: int, loja_id: int):
        return Motoboy.query.filter_by(id=motoboy_id, loja_id=loja_id).first()

    def criar(self, loja_id: int, nome: str, telefone: str, chave_pix: str, codigo_externo_pdv: str = None):
        novo = Motoboy(
            loja_id=loja_id,
            nome=nome.strip(),
            telefone=telefone.strip() if telefone else None,
            chave_pix=chave_pix.strip() if chave_pix else None,
            codigo_externo_pdv=codigo_externo_pdv.strip() if codigo_externo_pdv else None,
            ativo=True
        )
        db.session.add(novo)
        db.session.commit()
        return novo

    def atualizar(self, motoboy: Motoboy, nome: str, telefone: str, chave_pix: str, codigo_externo_pdv: str = None):
        motoboy.nome = nome.strip()
        motoboy.telefone = telefone.strip() if telefone else None
        motoboy.chave_pix = chave_pix.strip() if chave_pix else None
        if codigo_externo_pdv is not None:
            motoboy.codigo_externo_pdv = codigo_externo_pdv.strip() or None
        db.session.commit()

    def alternar_status(self, motoboy: Motoboy):
        motoboy.ativo = not motoboy.ativo
        db.session.commit()

    def regenerar_token(self, motoboy: Motoboy):
        motoboy.token_acesso = secrets.token_urlsafe(24)
        db.session.commit()
        return motoboy.token_acesso


class ConfiguracaoRepository:
    def get_loja(self, loja_id: int):
        return Loja.query.get(loja_id)

    def atualizar_loja(
        self,
        loja: Loja,
        nome: str,
        valor_encostada: Decimal,
        modo_calculo: str = None,
        trabalha_turnos: bool = None,
        reter_dinheiro_automatico: bool = None
    ):
        loja.nome = nome.strip()
        loja.valor_encostada_padrao = valor_encostada
        if modo_calculo in ('FAIXAS', 'TELE_A_TELE'):
            loja.modo_calculo = modo_calculo
        if trabalha_turnos is not None:
            loja.trabalha_turnos = bool(trabalha_turnos)
        if reter_dinheiro_automatico is not None:
            loja.reter_dinheiro_automatico = bool(reter_dinheiro_automatico)
        db.session.commit()

    def atualizar_integracao_pdv(
        self,
        loja: Loja,
        pdv_tipo: str,
        pdv_id_loja: str = None,
        pdv_token_api: str = None
    ):
        loja.pdv_tipo = pdv_tipo.strip().upper() if pdv_tipo else 'MANUAL'
        loja.pdv_id_loja = pdv_id_loja.strip() if pdv_id_loja else None
        if pdv_token_api is not None and pdv_token_api.strip():
            loja.pdv_token_api = pdv_token_api.strip()
        if not loja.api_token_webhook:
            loja.api_token_webhook = secrets.token_urlsafe(24)
        db.session.commit()

    def regenerar_token_webhook(self, loja: Loja):
        loja.api_token_webhook = secrets.token_urlsafe(24)
        db.session.commit()
        return loja.api_token_webhook

    def listar_faixas_por_loja(self, loja_id: int):
        return FaixaTarifa.query.filter_by(loja_id=loja_id).order_by(
            FaixaTarifa.ativo.desc(),
            FaixaTarifa.ordem.asc(),
            FaixaTarifa.id.asc()
        ).all()

    def get_faixa_por_id_e_loja(self, faixa_id: int, loja_id: int):
        return FaixaTarifa.query.filter_by(id=faixa_id, loja_id=loja_id).first()

    def criar_faixa(self, loja_id: int, descricao: str, valor: Decimal, ordem: int):
        nova = FaixaTarifa(
            loja_id=loja_id,
            descricao=descricao.strip(),
            valor=valor,
            ordem=ordem,
            ativo=True
        )
        db.session.add(nova)
        db.session.commit()
        return nova

    def atualizar_faixa(self, faixa: FaixaTarifa, descricao: str, valor: Decimal, ordem: int):
        faixa.descricao = descricao.strip()
        faixa.valor = valor
        faixa.ordem = ordem
        db.session.commit()

    def alternar_status_faixa(self, faixa: FaixaTarifa):
        faixa.ativo = not faixa.ativo
        db.session.commit()


class HistoricoRepository:
    def listar_fechamentos(self, loja_id: int, data_inicio: date = None, data_fim: date = None):
        query = FechamentoDiario.query.filter_by(loja_id=loja_id)
        if data_inicio:
            query = query.filter(FechamentoDiario.data >= data_inicio)
        if data_fim:
            query = query.filter(FechamentoDiario.data <= data_fim)
        return query.order_by(FechamentoDiario.data.desc(), FechamentoDiario.id.desc()).all()

    def listar_extrato_motoboy(self, loja_id: int, motoboy_id: int, data_inicio: date = None, data_fim: date = None):
        query = (
            AcertoMotoboy.query
            .join(FechamentoDiario)
            .filter(
                FechamentoDiario.loja_id == loja_id,
                AcertoMotoboy.motoboy_id == motoboy_id
            )
        )
        if data_inicio:
            query = query.filter(FechamentoDiario.data >= data_inicio)
        if data_fim:
            query = query.filter(FechamentoDiario.data <= data_fim)
        return query.order_by(FechamentoDiario.data.desc(), FechamentoDiario.id.desc()).all()

    def get_motoboy_da_loja(self, motoboy_id: int, loja_id: int):
        return Motoboy.query.filter_by(id=motoboy_id, loja_id=loja_id).first()

    def listar_motoboys_loja(self, loja_id: int):
        return Motoboy.query.filter_by(loja_id=loja_id).order_by(Motoboy.nome.asc()).all()

    def get_motoboy_por_token(self, token: str):
        if not token:
            return None
        return Motoboy.query.filter_by(token_acesso=token.strip(), ativo=True).first()


class WebhookRepository:
    def get_loja_por_token_webhook(self, token: str):
        if not token:
            return None
        return Loja.query.filter_by(api_token_webhook=token.strip(), ativo=True).first()

    def get_entrega_por_pedido_externo(self, loja_id: int, pedido_externo_id: str):
        if not pedido_externo_id:
            return None
        return EntregaTele.query.filter_by(
            loja_id=loja_id,
            pedido_externo_id=str(pedido_externo_id).strip()
        ).first()

    def get_rascunho_dinheiro_por_pedido_externo(self, loja_id: int, pedido_externo_id: str):
        if not pedido_externo_id:
            return None
        return RascunhoRecebimentoDinheiro.query.filter_by(
            loja_id=loja_id,
            pedido_externo_id=str(pedido_externo_id).strip()
        ).first()

    def get_rascunho_dinheiro_por_pedido(self, loja_id: int, pedido_externo_id: str):
        return self.get_rascunho_dinheiro_por_pedido_externo(loja_id, pedido_externo_id)

    def localizar_motoboy_loja(self, loja_id: int, nome_ou_codigo: str):
        """
        Tenta vincular o entregador enviado pelo PDV primeiro pelo codigo_externo_pdv
        e depois pelo nome (case-insensitive).
        """
        if not nome_ou_codigo:
            return None
        termo = str(nome_ou_codigo).strip().lower()
        motoboys = Motoboy.query.filter_by(loja_id=loja_id, ativo=True).all()

        for mb in motoboys:
            if mb.codigo_externo_pdv and mb.codigo_externo_pdv.strip().lower() == termo:
                return mb

        for mb in motoboys:
            if mb.nome.strip().lower() == termo:
                return mb

        for mb in motoboys:
            if termo in mb.nome.strip().lower() or mb.nome.strip().lower() in termo:
                return mb

        return None

    def registrar_log(
        self,
        loja_id: int,
        pdv: str,
        evento: str,
        pedido_externo_id: str,
        status_processamento: str,
        mensagem: str,
        payload_resumo: str = None
    ):
        log = WebhookLog(
            loja_id=loja_id,
            pdv=pdv,
            evento=evento,
            pedido_externo_id=str(pedido_externo_id) if pedido_externo_id else None,
            status_processamento=status_processamento,
            mensagem=mensagem[:255] if mensagem else None,
            payload_resumo=payload_resumo[:2000] if payload_resumo else None
        )
        db.session.add(log)
        db.session.commit()
        return log

    def listar_logs_loja(self, loja_id: int, limite: int = 30):
        return (
            WebhookLog.query
            .filter_by(loja_id=loja_id)
            .order_by(WebhookLog.id.desc())
            .limit(limite)
            .all()
        )
