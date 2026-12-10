"""v1.0.15 — integridade dos débitos (auditoria da Fase 1, F1 a F7).

Dados fictícios. Uma só leitura de débito municipal (``viability.debt_exposure``: cadastro legado + Central de Débitos,
deduplicados, regra única de status) para Due Diligence, Resumo, Financeiro e aba Débitos; desconhecido nunca é zero;
consulta sem ocorrência ≠ consulta inexistente; campo vazio não vira dívida zero; condomínio não é IPTU.

Regressão do imóvel 7: imóvel em Fazenda Rio Grande/PR, com inscrição, sem débito registrado e sem consulta. O IPTU deve
continuar desconhecido em todas as telas até existir consulta ou informação válida.
"""
from __future__ import annotations

from decimal import Decimal

from backend.app import debts_service, models
from backend.app.viability import debt_exposure, verdict_finance
from tests.test_checklist_evidencias import _leilao, _prop
from tests.test_v2_venda_direta_integracao import _sem_chave, api  # noqa: F401 (fixtures)


def _imovel(db):
    debts_service.seed_all(db)
    prop = _prop(db)
    prop.city, prop.state, prop.inscription = "Fazenda Rio Grande", "PR", "00.00.000.0000"
    _leilao(db, prop)
    db.flush()
    return prop


def _muni(db) -> int:
    return db.query(models.Municipality).filter(models.Municipality.name == "Fazenda Rio Grande").one().id


def _telas(client, db, prop) -> dict:
    """O que cada tela mostra para o débito municipal do imóvel."""
    dd = client.get(f"/api/imoveis/{prop.id}/due-diligence").json()["frentes"]["PREFEITURA"]
    resumo = client.get(f"/api/imoveis/{prop.id}/iptu/situacao").json()
    debitos = client.get(f"/api/imoveis/{prop.id}/debitos/consolidacao").json()
    db.expire_all()
    fin = verdict_finance(db, prop)
    linha = next(c for c in fin["composicao_custos"] if c.get("chave") == "tributos_atraso")
    # Linha de custo completa (com a orientação ``observacao`` exibida no Financeiro) e a leitura única do débito.
    from backend.app.viability import _inputs
    custo = next(c for c in _inputs(db, prop)["costs"]["linhas"] if c.get("chave") == "tributos_atraso")
    exp = debt_exposure(db, prop)["tributos_atraso"]
    return {"dd": dd, "resumo": resumo, "debitos": debitos, "fin": fin, "linha": linha, "custo": custo, "exp": exp}


def _dec(value) -> Decimal | None:
    return None if value is None else Decimal(str(value))


def _consultar(client, prop, muni, **body):
    r = client.post(f"/api/imoveis/{prop.id}/debitos/consultar", json={"municipality_id": muni, **body})
    assert r.status_code == 201, r.text
    return r.json()


def _registrar_dd(client, prop, **body):
    return client.post(f"/api/imoveis/{prop.id}/due-diligence/prefeitura/debito", json=body)


# ------------------------------------------------------------------ regressão do imóvel 7 (5, 16, 17)

def test_imovel_7_sem_consulta_fica_desconhecido_em_todas_as_telas(api):
    client, db = api
    prop = _imovel(db)
    t = _telas(client, db, prop)
    # Due Diligence: desconhecido, nunca 0 / R$ 0,00.
    assert t["dd"]["status"] == "NAO_INICIADO" and t["dd"]["estado_debito"] == "NAO_CONSULTADO"
    assert t["dd"]["debitos_municipais"] is None and t["dd"]["total_em_aberto"] is None
    # Resumo: pendente de consulta, valor desconhecido.
    assert t["resumo"]["status"] == "PENDENTE_CONSULTA"
    assert t["resumo"]["debito_em_aberto"]["valor"] is None and t["resumo"]["debito_em_aberto"]["tipo"] == "DESCONHECIDO"
    # Aba Débitos: exposição desconhecida, nunca R$ 0,00.
    assert t["debitos"]["estado"] == "NAO_CONSULTADO" and t["debitos"]["exposicao_passivo_com_ressalva"] is None
    assert "desconhecida" in t["debitos"]["texto"]
    # Financeiro: linha pendente, fora da soma; o IPTU segue nas pendências (cálculo provisório).
    assert t["linha"]["valor"] is None
    assert any("IPTU" in p for p in t["fin"]["custos_pendentes"])


# ------------------------------------------------------------------ F1: uma leitura só (1, 2, 3, 4, 7)

def test_debito_da_central_aparece_na_due_diligence_com_o_mesmo_total_das_outras_telas(api):
    client, db = api
    prop = _imovel(db)
    _consultar(client, prop, _muni(db), debt_type_code="IPTU", itens=[{"updated_amount": "850.00", "competence": "2025"}])
    t = _telas(client, db, prop)
    assert t["dd"]["estado_debito"] == "COM_DEBITO" and t["dd"]["debitos_municipais"] == 1
    assert _dec(t["dd"]["total_em_aberto"]) == Decimal("850.00") and t["dd"]["debito_confirmado"] is False
    assert t["resumo"]["status"] == "CONSULTADO" and _dec(t["resumo"]["debito_em_aberto"]["valor"]) == Decimal("850.00")
    assert _dec(t["debitos"]["exposicao_passivo_com_ressalva"]) == Decimal("850.00")
    assert _dec(t["linha"]["valor"]) == Decimal("850.00")


def test_debito_registrado_pela_due_diligence_aparece_no_resumo_e_no_financeiro(api):
    client, db = api
    prop = _imovel(db)
    r = _registrar_dd(client, prop, category="IPTU", amount="1200.50", status="INFORMADO", source="Portal Prefeitura")
    assert r.status_code == 201, r.text
    t = _telas(client, db, prop)
    assert t["resumo"]["status"] == "CONSULTADO" and _dec(t["resumo"]["debito_em_aberto"]["valor"]) == Decimal("1200.50")
    assert t["resumo"]["debito_em_aberto"]["tipo"] == "DADO_MANUAL"
    assert any(l["origem"].startswith("cadastro de dívidas") for l in t["resumo"]["lancamentos"])
    assert _dec(t["dd"]["total_em_aberto"]) == Decimal("1200.50")
    assert _dec(t["debitos"]["exposicao_passivo_com_ressalva"]) == Decimal("1200.50")
    assert _dec(t["linha"]["valor"]) == Decimal("1200.50")


def test_mesmo_debito_no_legado_e_na_central_entra_uma_vez_em_todas_as_telas(api):
    client, db = api
    prop = _imovel(db)
    assert _registrar_dd(client, prop, category="IPTU", amount="850.00", reference_date="2025-01-10", status="INFORMADO").status_code == 201
    _consultar(client, prop, _muni(db), debt_type_code="IPTU", itens=[{"updated_amount": "850.00", "competence": "2025"}])
    t = _telas(client, db, prop)
    for valor in (t["dd"]["total_em_aberto"], t["resumo"]["debito_em_aberto"]["valor"], t["debitos"]["exposicao_passivo_com_ressalva"],
                  t["linha"]["valor"]):
        assert _dec(valor) == Decimal("850.00")
    assert t["debitos"]["duplicidades"]


# ------------------------------------------------------------------ F2: sem ocorrência ≠ nunca consultado (6)

def test_consulta_sem_ocorrencia_e_estado_proprio(api):
    client, db = api
    prop = _imovel(db)
    _consultar(client, prop, _muni(db), debt_type_code="IPTU", sem_ocorrencia=True)
    t = _telas(client, db, prop)
    # Missão 1: só o IPTU foi consultado. O Resumo (só IPTU) mostra sem débito; o débito municipal (Due Diligence) é parcial.
    assert t["dd"]["estado_debito"] == "INCONCLUSIVO" and t["dd"]["total_em_aberto"] is None
    assert t["dd"]["tipos_pendentes"] == ["TAXA_MUNICIPAL", "DIVIDA_ATIVA_MUNICIPAL"] and t["dd"]["cobertura_completa"] is False
    assert t["resumo"]["sem_debito"] is True and "sem débito em aberto na fonte consultada" in t["resumo"]["texto"]
    assert t["debitos"]["estado"] == "SEM_OCORRENCIA" and "Sem débito na fonte consultada (IPTU)" in t["debitos"]["texto"]
    assert t["debitos"]["exposicao_passivo_com_ressalva"] is None   # os demais tipos (e o condomínio) continuam desconhecidos
    # Todos os tipos municipais relevantes sem ocorrência: agora sim, sem ocorrência (e ainda fora da soma no Financeiro).
    for code in ("TAXA_MUNICIPAL", "DIVIDA_ATIVA_MUNICIPAL"):
        _consultar(client, prop, _muni(db), debt_type_code=code, sem_ocorrencia=True)
    t = _telas(client, db, prop)
    assert t["dd"]["estado_debito"] == "SEM_OCORRENCIA" and _dec(t["dd"]["total_em_aberto"]) == Decimal("0")
    assert t["dd"]["cobertura_completa"] is True and t["dd"]["tipos_pendentes"] == [] and t["dd"]["status"] == "CONSULTADO"
    assert t["linha"]["valor"] is None and "não é certidão negativa" in t["custo"]["observacao"]
    assert t["debitos"]["exposicao_passivo_com_ressalva"] is None


# ------------------------------------------------------------------ F3: campo vazio não vira dívida zero (8)

def test_valor_vazio_ou_zero_nao_grava_debito(api):
    client, db = api
    prop = _imovel(db)
    assert _registrar_dd(client, prop, category="IPTU", status="INFORMADO").status_code == 422
    assert _registrar_dd(client, prop, category="IPTU", amount="0", status="INFORMADO").status_code == 422
    assert _registrar_dd(client, prop, category="IPTU", amount="10", sem_debito=True).status_code == 422
    db.expire_all()
    assert db.query(models.Debt).filter(models.Debt.property_id == prop.id).count() == 0
    assert _telas(client, db, prop)["dd"]["estado_debito"] == "NAO_CONSULTADO"


def test_sem_debito_pela_due_diligence_registra_consulta_sem_criar_divida(api):
    client, db = api
    prop = _imovel(db)
    r = _registrar_dd(client, prop, category="IPTU", sem_debito=True, source="Portal Prefeitura")
    assert r.status_code == 201, r.text
    assert r.json()["divida"] is None and r.json()["consulta"]["status"] == "SEM_OCORRENCIA"
    db.expire_all()
    assert db.query(models.Debt).filter(models.Debt.property_id == prop.id).count() == 0
    t = _telas(client, db, prop)
    # Só o IPTU foi declarado sem débito: o Resumo (IPTU) mostra sem débito; a Due Diligence segue parcial.
    assert t["dd"]["estado_debito"] == "INCONCLUSIVO" and t["resumo"]["sem_debito"] is True
    assert t["dd"]["status"] == "CONCLUIDO_COM_PENDENCIAS" and any(p.startswith("Falta apurar") for p in t["dd"]["pendencias"])
    assert t["debitos"]["estado"] == "SEM_OCORRENCIA"


def test_debito_antigo_de_valor_zero_nao_tira_o_iptu_das_pendencias(api):
    client, db = api
    prop = _imovel(db)
    db.add(models.Debt(property_id=prop.id, category="IPTU", creditor="Prefeitura", amount=Decimal("0"), status="INFORMADO"))   # dado antigo
    db.flush()
    t = _telas(client, db, prop)
    assert t["linha"]["valor"] is None and any("IPTU" in p for p in t["fin"]["custos_pendentes"])
    assert t["dd"]["estado_debito"] == "INCONCLUSIVO" and t["dd"]["total_em_aberto"] is None
    assert any("sem valor" in p for p in t["dd"]["pendencias"])
    assert t["debitos"]["contagens"]["nao_apurados"] == 1 and _dec(t["debitos"]["totais"]["informados"]) == Decimal("0")


# ------------------------------------------------------------------ F4: status (9, 10, 11, 12, 13)

def test_pago_cancelado_e_quitado_nao_entram_em_aberto_e_nao_viram_consulta_sem_ocorrencia(api):
    """Cruzado 6: débito encerrado sem consulta oficial não é apresentado como consulta sem ocorrência."""
    client, db = api
    for status in ("PAGO", "CANCELADO", "QUITADO"):
        prop = _imovel(db)
        if status == "QUITADO":   # QUITADO vem do cadastro de dívidas (não é opção do formulário da Due Diligence)
            db.add(models.Debt(property_id=prop.id, category="IPTU", creditor="Prefeitura", amount=Decimal("500"), status="QUITADO")); db.flush()
        else:
            assert _registrar_dd(client, prop, category="IPTU", amount="500", status=status).status_code == 201
        t = _telas(client, db, prop)
        # Nada em aberto, mas o débito atual continua desconhecido: não houve consulta.
        assert t["dd"]["estado_debito"] == "SOMENTE_ENCERRADOS" and t["dd"]["total_em_aberto"] is None, status
        assert t["dd"]["registros_encerrados"] == 1 and t["dd"]["consultas_por_tipo"] == [], status
        assert t["dd"]["status"] != "CONSULTADO", status
        assert t["linha"]["valor"] is None, status
        assert t["resumo"]["sem_debito"] is False and t["resumo"]["status"] == "PENDENTE_CONSULTA", status
        assert t["resumo"]["debito_em_aberto"]["valor"] is None and "não substitui a consulta" in t["resumo"]["texto"], status
        assert t["debitos"]["estado"] == "SOMENTE_ENCERRADOS" and t["debitos"]["exposicao_passivo_com_ressalva"] is None, status
        db.expire_all()
        assert db.query(models.DebtQuery).filter(models.DebtQuery.property_id == prop.id).count() == 0, status


def test_debito_encerrado_com_consulta_sem_ocorrencia_e_sem_ocorrencia_de_verdade(api):
    client, db = api
    prop = _imovel(db)
    assert _registrar_dd(client, prop, category="IPTU", amount="500", status="PAGO").status_code == 201
    for code in ("IPTU", "TAXA_MUNICIPAL", "DIVIDA_ATIVA_MUNICIPAL"):
        _consultar(client, prop, _muni(db), debt_type_code=code, sem_ocorrencia=True)
    t = _telas(client, db, prop)
    assert t["dd"]["estado_debito"] == "SEM_OCORRENCIA" and t["resumo"]["sem_debito"] is True
    assert t["debitos"]["estado"] == "SEM_OCORRENCIA" and t["debitos"]["exposicao_passivo_com_ressalva"] is None


def test_estimado_continua_estimativa(api):
    client, db = api
    prop = _imovel(db)
    assert _registrar_dd(client, prop, category="IPTU", amount="500", status="ESTIMADO").status_code == 201
    t = _telas(client, db, prop)
    assert t["dd"]["estado_debito"] == "INCONCLUSIVO" and t["dd"]["total_em_aberto"] is None
    assert _dec(t["dd"]["estimativa"]["valor"]) == Decimal("500.00")
    assert t["resumo"]["debito_em_aberto"]["valor"] is None
    # Só estimativa: exposição desconhecida (antes R$ 0,00), a estimativa fica no seu total.
    assert _dec(t["debitos"]["totais"]["estimados"]) == Decimal("500") and t["debitos"]["exposicao_passivo_com_ressalva"] is None
    assert t["debitos"]["estado"] == "INCONCLUSIVO"
    db.expire_all()
    assert debt_exposure(db, prop)["tributos_atraso"]["fonte"] == "ESTIMATIVA"


def test_contestado_e_divida_informada_nunca_confirmada_com_pendencia(api):
    client, db = api
    prop = _imovel(db)
    assert _registrar_dd(client, prop, category="IPTU", amount="300", status="CONTESTADO").status_code == 201
    t = _telas(client, db, prop)
    assert t["dd"]["estado_debito"] == "COM_DEBITO" and _dec(t["dd"]["total_em_aberto"]) == Decimal("300")
    assert t["dd"]["debito_confirmado"] is False and any("contestad" in p for p in t["dd"]["pendencias"])
    assert _dec(t["linha"]["valor"]) == Decimal("300") and t["debitos"]["contestados"] == 1
    assert _dec(t["debitos"]["totais"]["informados"]) == Decimal("300") and _dec(t["debitos"]["totais"]["confirmados"]) == Decimal("0")


# ------------------------------------------------------------------ F5 e F6: condomínio não é IPTU (14, 15)

def test_debito_de_condominio_nao_aparece_como_iptu(api):
    client, db = api
    prop = _imovel(db)
    assert _registrar_dd(client, prop, category="CONDOMINIO", amount="900", status="INFORMADO").status_code == 422
    # Dado antigo: condomínio gravado pela Prefeitura com credor "Prefeitura". A categoria decide a natureza, não o credor.
    db.add(models.Debt(property_id=prop.id, category="CONDOMINIO", creditor="Prefeitura", amount=Decimal("900"), status="INFORMADO"))
    db.flush()
    t = _telas(client, db, prop)
    assert t["dd"]["estado_debito"] == "NAO_CONSULTADO" and t["dd"]["total_em_aberto"] is None
    assert t["resumo"]["debito_em_aberto"]["valor"] is None and t["linha"]["valor"] is None
    db.expire_all()
    assert _dec(debt_exposure(db, prop)["condominio_atraso"]["valor"]) == Decimal("900")


def test_consulta_de_condominio_nao_marca_prefeitura_nem_iptu(api):
    client, db = api
    prop = _imovel(db)
    _consultar(client, prop, _muni(db), debt_type_code="COTA_CONDOMINIAL", itens=[{"updated_amount": "1500.00", "competence": "2025-01"}])
    db.expire_all()
    assert db.query(models.DueDiligenceFront).filter(models.DueDiligenceFront.property_id == prop.id,
                                                     models.DueDiligenceFront.frente == "PREFEITURA").count() == 0
    t = _telas(client, db, prop)
    assert t["dd"]["status"] == "NAO_INICIADO" and t["dd"]["estado_debito"] == "NAO_CONSULTADO"
    assert t["resumo"]["status"] == "PENDENTE_CONSULTA" and t["linha"]["valor"] is None
    # A consulta de condomínio continua na Central: a aba Débitos tem o registro.
    assert t["debitos"]["estado"] == "COM_REGISTROS"
    # Consulta de IPTU continua marcando a frente Prefeitura.
    _consultar(client, prop, _muni(db), debt_type_code="IPTU", sem_ocorrencia=True)
    t = _telas(client, db, prop)
    assert t["dd"]["status"] == "CONCLUIDO_COM_PENDENCIAS"   # consultou só o IPTU: falta taxa e dívida ativa
    assert t["dd"]["situacao_por_tipo"][0]["tipo"] == "IPTU" and t["dd"]["situacao_por_tipo"][0]["situacao"] == "SEM_OCORRENCIA"


# ------------------------------------------------------------------ revisão da PR #12: testes cruzados

def _envelhecer_consultas(db, prop, dias: int):
    """Simula consulta feita em outra data (só no banco descartável do teste)."""
    from datetime import datetime, timedelta
    quando = datetime.utcnow() - timedelta(days=dias)
    for q in db.query(models.DebtQuery).filter(models.DebtQuery.property_id == prop.id).all():
        q.created_at = q.requested_at = q.completed_at = quando
    db.flush()


def test_cruzado_1_iptu_pago_e_condominio_em_aberto(api):
    client, db = api
    prop = _imovel(db)
    assert _registrar_dd(client, prop, category="IPTU", amount="500", status="PAGO").status_code == 201
    db.add(models.Debt(property_id=prop.id, category="CONDOMINIO", creditor="Condomínio", amount=Decimal("900"), status="INFORMADO")); db.flush()
    t = _telas(client, db, prop)
    assert t["dd"]["estado_debito"] == "SOMENTE_ENCERRADOS" and t["dd"]["total_em_aberto"] is None   # o condomínio não vira IPTU
    assert t["resumo"]["debito_em_aberto"]["valor"] is None and t["resumo"]["registros_encerrados"] == 1
    assert t["linha"]["valor"] is None
    assert t["debitos"]["estado"] == "COM_REGISTROS" and _dec(t["debitos"]["exposicao_passivo_com_ressalva"]) == Decimal("900")
    db.expire_all()
    assert _dec(debt_exposure(db, prop)["condominio_atraso"]["valor"]) == Decimal("900")


def test_cruzado_2_iptu_em_aberto_e_condominio_contestado(api):
    client, db = api
    prop = _imovel(db)
    assert _registrar_dd(client, prop, category="IPTU", amount="500", status="INFORMADO").status_code == 201
    db.add(models.Debt(property_id=prop.id, category="CONDOMINIO", creditor="Condomínio", amount=Decimal("900"), status="CONTESTADO")); db.flush()
    t = _telas(client, db, prop)
    assert _dec(t["dd"]["total_em_aberto"]) == Decimal("500") and not any("contestad" in p for p in t["dd"]["pendencias"])
    db.expire_all()
    exp = debt_exposure(db, prop)
    assert exp["tributos_atraso"]["contestados"] == 0 and exp["condominio_atraso"]["contestados"] == 1
    assert _dec(exp["condominio_atraso"]["valor"]) == Decimal("900")
    assert t["debitos"]["contestados"] == 1 and _dec(t["debitos"]["totais"]["informados"]) == Decimal("1400")


def test_cruzado_2b_iptu_contestado_e_condominio_em_aberto(api):
    client, db = api
    prop = _imovel(db)
    assert _registrar_dd(client, prop, category="IPTU", amount="300", status="CONTESTADO").status_code == 201
    db.add(models.Debt(property_id=prop.id, category="CONDOMINIO", creditor="Condomínio", amount=Decimal("900"), status="INFORMADO")); db.flush()
    db.expire_all()
    exp = debt_exposure(db, prop)
    assert exp["tributos_atraso"]["contestados"] == 1 and exp["condominio_atraso"]["contestados"] == 0


def test_cruzado_3_consulta_sem_ocorrencia_seguida_de_debito(api):
    client, db = api
    prop = _imovel(db)
    _consultar(client, prop, _muni(db), debt_type_code="IPTU", sem_ocorrencia=True)
    _envelhecer_consultas(db, prop, 30)
    assert _registrar_dd(client, prop, category="IPTU", amount="400", status="INFORMADO").status_code == 201
    t = _telas(client, db, prop)
    # O débito é posterior à consulta: vale o débito, sem acusar contradição.
    assert t["dd"]["estado_debito"] == "COM_DEBITO" and _dec(t["dd"]["total_em_aberto"]) == Decimal("400")
    assert not any("dê baixa" in p for p in t["dd"]["pendencias"])
    assert t["resumo"]["status"] == "CONSULTADO" and _dec(t["resumo"]["debito_em_aberto"]["valor"]) == Decimal("400")
    assert t["resumo"]["sem_debito"] is False and "dê baixa" not in t["resumo"]["texto"]
    assert _dec(t["linha"]["valor"]) == Decimal("400")
    # Ao contrário (débito antes, consulta sem ocorrência depois): contradição a conferir, valor segue no cálculo.
    outro = _imovel(db)
    assert _registrar_dd(client, outro, category="IPTU", amount="400", status="INFORMADO").status_code == 201
    _consultar(client, outro, _muni(db), debt_type_code="IPTU", sem_ocorrencia=True)
    t2 = _telas(client, db, outro)
    assert any("dê baixa" in p for p in t2["dd"]["pendencias"]) and "dê baixa" in t2["resumo"]["texto"]
    assert _dec(t2["linha"]["valor"]) == Decimal("400")


def test_cruzado_4_debito_antigo_sem_valor_e_consulta_sem_ocorrencia(api):
    client, db = api
    prop = _imovel(db)
    db.add(models.Debt(property_id=prop.id, category="IPTU", creditor="Prefeitura", amount=Decimal("0"), status="INFORMADO")); db.flush()
    _consultar(client, prop, _muni(db), debt_type_code="IPTU", sem_ocorrencia=True)   # consulta depois do registro sem valor
    t = _telas(client, db, prop)
    # O IPTU fica sem ocorrência (a consulta cobre o registro anterior); o municipal segue parcial (taxa e dívida ativa).
    por_tipo = {s["tipo"]: s["situacao"] for s in t["dd"]["situacao_por_tipo"]}
    assert por_tipo["IPTU"] == "SEM_OCORRENCIA" and t["dd"]["estado_debito"] == "INCONCLUSIVO"
    assert any("sem valor" in p for p in t["dd"]["pendencias"])
    assert t["resumo"]["sem_debito"] is True and t["linha"]["valor"] is None
    # Registro sem valor DEPOIS da consulta: a consulta não o cobre, o resultado fica inconclusivo.
    outro = _imovel(db)
    _consultar(client, outro, _muni(db), debt_type_code="IPTU", sem_ocorrencia=True)
    _envelhecer_consultas(db, outro, 10)
    db.add(models.Debt(property_id=outro.id, category="IPTU", creditor="Prefeitura", amount=Decimal("0"), status="INFORMADO")); db.flush()
    t2 = _telas(client, db, outro)
    assert t2["dd"]["estado_debito"] == "INCONCLUSIVO" and t2["dd"]["total_em_aberto"] is None
    assert t2["resumo"]["sem_debito"] is False and t2["resumo"]["debito_em_aberto"]["valor"] is None
    assert any("IPTU" in p for p in t2["fin"]["custos_pendentes"])


def test_cruzado_5_iptu_e_taxa_consultados_em_datas_diferentes(api):
    client, db = api
    # IPTU com débito consultado há 60 dias; taxa municipal sem ocorrência hoje: a taxa não contradiz o IPTU.
    prop = _imovel(db)   # semeia o catálogo de municípios antes de buscar o município
    muni = _muni(db)
    _consultar(client, prop, muni, debt_type_code="IPTU", itens=[{"updated_amount": "850.00", "competence": "2025"}])
    _envelhecer_consultas(db, prop, 60)
    _consultar(client, prop, muni, debt_type_code="TAXA_MUNICIPAL", sem_ocorrencia=True)
    t = _telas(client, db, prop)
    assert t["dd"]["estado_debito"] == "COM_DEBITO" and _dec(t["dd"]["total_em_aberto"]) == Decimal("850.00")
    assert not any("dê baixa" in p for p in t["dd"]["pendencias"])
    assert {(c["tipo"], c["status"]) for c in t["dd"]["consultas_por_tipo"]} == {("IPTU", "CONCLUIDA"), ("TAXA_MUNICIPAL", "SEM_OCORRENCIA")}
    assert t["resumo"]["status"] == "CONSULTADO" and "dê baixa" not in t["resumo"]["texto"]
    assert _dec(t["linha"]["valor"]) == Decimal("850.00")
    # IPTU sem ocorrência há 60 dias; taxa municipal aguardando resultado hoje: o débito municipal fica inconclusivo, o IPTU segue
    # sem ocorrência no Resumo (que trata só do IPTU).
    outro = _imovel(db)
    _consultar(client, outro, muni, debt_type_code="IPTU", sem_ocorrencia=True)
    _envelhecer_consultas(db, outro, 60)
    _consultar(client, outro, muni, debt_type_code="TAXA_MUNICIPAL")
    t2 = _telas(client, db, outro)
    assert t2["dd"]["estado_debito"] == "INCONCLUSIVO" and t2["dd"]["total_em_aberto"] is None
    assert t2["resumo"]["sem_debito"] is True
