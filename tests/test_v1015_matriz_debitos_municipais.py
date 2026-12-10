"""v1.0.15 — Missão 1: matriz de estados do débito municipal (fonte única, por tipo, agregada sobre os tipos relevantes).

Dados fictícios. Consulta parcial nunca vira conclusão completa: IPTU sem ocorrência não diz nada sobre taxa municipal ou dívida
ativa. O Resumo trata só do IPTU; a Due Diligence trata do conjunto de obrigações municipais; a aba Débitos só mostra exposição
numérica quando há débito com valor; o Financeiro mantém fora da soma o que não tem valor.

Invariantes testados de forma exaustiva sobre as funções puras (``classify_municipal_type`` e ``aggregate_municipal_states``) e
por cenários cruzados nas telas.
"""
from __future__ import annotations

import itertools
from decimal import Decimal

import pytest

from backend.app import debts_service as ds, models
from backend.app.viability import debt_exposure
from tests.test_v1015_integridade_debitos import (_consultar, _dec, _envelhecer_consultas, _imovel, _muni, _registrar_dd,
                                                   _telas)
from tests.test_v2_venda_direta_integracao import _sem_chave, api  # noqa: F401 (fixtures)

STATUSES = (None, "SEM_OCORRENCIA", "CONCLUIDA", "REQUER_INTERVENCAO_MANUAL", "ERRO", "INDISPONIVEL", "NAO_ENCONTRADO", "PARCIAL",
            "PENDENTE")
APURADOS = {ds.MUNICIPAL_SEM_OCORRENCIA, ds.MUNICIPAL_COM_DEBITO}
TODOS = ("IPTU", "TAXA_MUNICIPAL", "DIVIDA_ATIVA_MUNICIPAL")


# ------------------------------------------------------------------ por tipo: todas as combinações

@pytest.mark.parametrize("has_open,status,blocking,closed", list(itertools.product((False, True), STATUSES, (False, True), (False, True))))
def test_classificacao_por_tipo_invariantes(has_open, status, blocking, closed):
    s = ds.classify_municipal_type(has_open=has_open, latest_query_status=status, has_blocking=blocking, has_closed=closed)
    assert s in ds.MUNICIPAL_STATES
    # Débito em aberto com valor sempre vence.
    assert (s == ds.MUNICIPAL_COM_DEBITO) == has_open
    # Sem ocorrência só com consulta conclusiva e nada pendente depois dela.
    if s == ds.MUNICIPAL_SEM_OCORRENCIA:
        assert status in ds.CONCLUSIVE_QUERY_STATUSES and not blocking and not has_open
    # Ausência de resultado não é ausência de débito: consulta não conclusiva nunca é sem ocorrência.
    if status is not None and status not in ds.CONCLUSIVE_QUERY_STATUSES and not has_open:
        assert s == ds.MUNICIPAL_INCONCLUSIVO
    # Encerrado nunca vira consulta: sem consulta, encerrado é SOMENTE_ENCERRADOS (ou INCONCLUSIVO com pendência), nunca sem ocorrência.
    if status is None and not has_open:
        assert s == (ds.MUNICIPAL_INCONCLUSIVO if blocking else ds.MUNICIPAL_SOMENTE_ENCERRADOS if closed else ds.MUNICIPAL_NAO_CONSULTADO)
    # "Não consultado" só quando não há nada: nem consulta, nem registro.
    if s == ds.MUNICIPAL_NAO_CONSULTADO:
        assert status is None and not blocking and not closed and not has_open


# ------------------------------------------------------------------ agregado: todas as combinações de 3 tipos relevantes + 1 extra

_AGG_CASES = list(itertools.product(ds.MUNICIPAL_STATES, repeat=3))


@pytest.mark.parametrize("extra", ds.MUNICIPAL_STATES)
def test_agregado_invariantes_exaustivo(extra):
    for combo in _AGG_CASES:
        per_type = dict(zip(TODOS, combo))
        per_type["OUTRO_DEBITO_MUNICIPAL"] = extra   # tipo não relevante: só conta se tiver consulta ou registro
        agg = ds.aggregate_municipal_states(per_type, list(TODOS))
        considered = list(TODOS) + ([] if extra == ds.MUNICIPAL_NAO_CONSULTADO else ["OUTRO_DEBITO_MUNICIPAL"])
        sits = [per_type[t] for t in considered]
        ctx = (combo, extra, agg["estado"])
        assert agg["tipos"] == considered, ctx
        assert (agg["estado"] == ds.MUNICIPAL_COM_DEBITO) == (ds.MUNICIPAL_COM_DEBITO in sits), ctx
        assert (agg["estado"] == ds.MUNICIPAL_SEM_OCORRENCIA) == all(s == ds.MUNICIPAL_SEM_OCORRENCIA for s in sits), ctx
        assert (agg["estado"] == ds.MUNICIPAL_NAO_CONSULTADO) == all(s == ds.MUNICIPAL_NAO_CONSULTADO for s in sits), ctx
        # Nunca sem ocorrência com tipo relevante não consultado (nem inconclusivo, nem só encerrado).
        if any(s != ds.MUNICIPAL_SEM_OCORRENCIA for s in sits):
            assert agg["estado"] != ds.MUNICIPAL_SEM_OCORRENCIA, ctx
        assert agg["cobertura_completa"] == all(s in APURADOS for s in sits), ctx
        assert agg["tipos_pendentes"] == [t for t in considered if per_type[t] not in APURADOS], ctx
        if agg["estado"] == ds.MUNICIPAL_SOMENTE_ENCERRADOS:
            assert set(sits) <= {ds.MUNICIPAL_NAO_CONSULTADO, ds.MUNICIPAL_SOMENTE_ENCERRADOS}, ctx


def test_agregado_sem_tipos_e_nao_consultado_sem_cobertura():
    agg = ds.aggregate_municipal_states({}, [])
    assert agg["estado"] == ds.MUNICIPAL_NAO_CONSULTADO and agg["cobertura_completa"] is False and agg["tipos_pendentes"] == []


def test_um_tipo_sem_ocorrencia_nao_vale_pelos_outros():
    agg = ds.aggregate_municipal_states({"IPTU": ds.MUNICIPAL_SEM_OCORRENCIA}, list(TODOS))
    assert agg["estado"] == ds.MUNICIPAL_INCONCLUSIVO
    assert agg["tipos_pendentes"] == ["TAXA_MUNICIPAL", "DIVIDA_ATIVA_MUNICIPAL"] and agg["cobertura_completa"] is False


def test_categoria_legada_mapeia_tipo_municipal():
    assert ds.legacy_municipal_code("IPTU 2024") == "IPTU"
    assert ds.legacy_municipal_code("Taxa de lixo") == "TAXA_MUNICIPAL"
    assert ds.legacy_municipal_code("Dívida ativa municipal") == "DIVIDA_ATIVA_MUNICIPAL"
    assert ds.legacy_municipal_code("Tributo") == "OUTRO_DEBITO_MUNICIPAL"
    assert ds.legacy_municipal_code("CONDOMINIO") is None and ds.legacy_municipal_code(None) is None


# ------------------------------------------------------------------ cenários nas telas (casos confirmados na investigação)

def _por_tipo(t) -> dict[str, str]:
    return {s["tipo"]: s["situacao"] for s in t["dd"]["situacao_por_tipo"]}


def _invariantes_entre_telas(t):
    """Vale para qualquer cenário: as telas não se contradizem."""
    dd, resumo, debitos, linha = t["dd"], t["resumo"], t["debitos"], t["linha"]
    por_tipo = _por_tipo(t)
    if dd["estado_debito"] == "SEM_OCORRENCIA":
        assert dd["cobertura_completa"] and set(por_tipo.values()) == {"SEM_OCORRENCIA"}
        assert linha["valor"] is None   # sem ocorrência não é certidão negativa: continua fora da soma
    else:
        # Total da Due Diligence = dívida da leitura única do Financeiro (desconhecido = None nos dois).
        assert _dec(dd["total_em_aberto"]) == _dec(t["exp"]["valor"]), (dd["total_em_aberto"], t["exp"]["valor"])
    # Sem dívida de valor apurado, a linha do Financeiro só tem valor se for estimativa declarada (nunca zero silencioso).
    if t["exp"]["valor"] is None:
        assert linha["valor"] is None or t["exp"]["fonte"] == "ESTIMATIVA"
    assert t["exp"]["situacao_municipal"]["estado"] == dd["estado_debito"]   # fonte única: a DD lê o estado anexado à linha
    if dd["status"] == "CONSULTADO":
        assert dd["cobertura_completa"] is True
    if dd["estado_debito"] != "NAO_CONSULTADO" and dd["tipos_pendentes"]:
        assert any(p.startswith("Falta apurar") for p in dd["pendencias"])
    # Resumo (só IPTU): sem débito só com IPTU sem ocorrência; valor nunca maior que o total municipal.
    if resumo["sem_debito"]:
        assert por_tipo.get("IPTU") == "SEM_OCORRENCIA"
    if resumo["debito_em_aberto"]["valor"] is not None and not resumo["sem_debito"]:
        assert dd["total_em_aberto"] is not None and _dec(resumo["debito_em_aberto"]["valor"]) <= _dec(dd["total_em_aberto"])
    # Aba Débitos: exposição numérica só com débito de valor apurado; desconhecido nunca é R$ 0,00.
    if debitos["exposicao_passivo_com_ressalva"] is not None:
        assert debitos["contagens"]["confirmados"] + debitos["contagens"]["informados"] > 0
        assert _dec(debitos["exposicao_passivo_com_ressalva"]) > 0


def test_caso1_iptu_sem_ocorrencia_e_apuracao_parcial(api):
    client, db = api
    prop = _imovel(db)
    _consultar(client, prop, _muni(db), debt_type_code="IPTU", sem_ocorrencia=True)
    t = _telas(client, db, prop)
    assert _por_tipo(t) == {"IPTU": "SEM_OCORRENCIA", "TAXA_MUNICIPAL": "NAO_CONSULTADO", "DIVIDA_ATIVA_MUNICIPAL": "NAO_CONSULTADO"}
    assert t["dd"]["estado_debito"] == "INCONCLUSIVO" and t["dd"]["total_em_aberto"] is None
    assert t["dd"]["status"] == "CONCLUIDO_COM_PENDENCIAS"
    assert any("Falta apurar: taxa municipal, dívida ativa municipal" in p for p in t["dd"]["pendencias"])
    assert t["resumo"]["sem_debito"] is True and t["resumo"]["status"] == "CONSULTADO"
    assert t["debitos"]["exposicao_passivo_com_ressalva"] is None and "inclusive condomínio" in t["debitos"]["texto"]
    assert t["linha"]["valor"] is None and "Apuração municipal parcial" in t["custo"]["observacao"]
    _invariantes_entre_telas(t)


def test_caso2_so_taxa_com_debito_nao_aparece_como_iptu(api):
    client, db = api
    prop = _imovel(db)
    _consultar(client, prop, _muni(db), debt_type_code="TAXA_MUNICIPAL", itens=[{"updated_amount": "300.00", "competence": "2025"}])
    t = _telas(client, db, prop)
    # Resumo: IPTU continua desconhecido; avisa da taxa sem somá-la ao IPTU.
    assert t["resumo"]["debito_em_aberto"]["valor"] is None and t["resumo"]["sem_debito"] is False
    assert t["resumo"]["status"] == "PENDENTE_CONSULTA" and "taxa municipal" in t["resumo"]["texto"]
    assert t["resumo"]["lancamentos"] == []
    # Due Diligence: com débito, mas cobertura incompleta (total é o mínimo conhecido).
    assert t["dd"]["estado_debito"] == "COM_DEBITO" and _dec(t["dd"]["total_em_aberto"]) == Decimal("300.00")
    assert t["dd"]["cobertura_completa"] is False and t["dd"]["status"] != "CONSULTADO"
    assert t["dd"]["tipos_pendentes"] == ["IPTU", "DIVIDA_ATIVA_MUNICIPAL"]
    assert any("mínimo conhecido" in p for p in t["dd"]["pendencias"])
    assert _dec(t["linha"]["valor"]) == Decimal("300.00")
    _invariantes_entre_telas(t)


def test_caso3_legado_de_valor_zero_nao_e_exposicao_zero(api):
    client, db = api
    prop = _imovel(db)
    db.add(models.Debt(property_id=prop.id, category="IPTU", creditor="Prefeitura", amount=Decimal("0"), status="INFORMADO")); db.flush()
    t = _telas(client, db, prop)
    assert t["debitos"]["estado"] == "INCONCLUSIVO" and t["debitos"]["exposicao_passivo_com_ressalva"] is None
    assert t["dd"]["estado_debito"] == "INCONCLUSIVO" and t["linha"]["valor"] is None
    _invariantes_entre_telas(t)


@pytest.mark.parametrize("valor", [None, Decimal("0")])
def test_caso5_debito_da_central_sem_valor_e_inconclusivo(api, valor):
    client, db = api
    prop = _imovel(db)
    db.add(models.PropertyDebt(property_id=prop.id, debt_type_code="IPTU", status="INFORMADO", original_amount=valor,
                               updated_amount=valor, origin="teste")); db.flush()
    t = _telas(client, db, prop)
    assert t["dd"]["estado_debito"] == "INCONCLUSIVO" and t["dd"]["total_em_aberto"] is None   # antes: NAO_CONSULTADO
    assert any("sem valor" in p for p in t["dd"]["pendencias"])
    assert t["debitos"]["estado"] == "INCONCLUSIVO" and t["debitos"]["exposicao_passivo_com_ressalva"] is None   # antes: R$ 0,00
    assert t["debitos"]["contagens"]["nao_apurados"] == 1
    assert t["linha"]["valor"] is None and t["resumo"]["debito_em_aberto"]["valor"] is None
    _invariantes_entre_telas(t)


def test_caso4_iptu_no_legado_e_taxa_na_central_de_mesmo_valor_sao_dois_debitos(api):
    client, db = api
    prop = _imovel(db)
    assert _registrar_dd(client, prop, category="IPTU", amount="850.00", reference_date="2025-01-10", status="INFORMADO").status_code == 201
    _consultar(client, prop, _muni(db), debt_type_code="TAXA_MUNICIPAL", itens=[{"updated_amount": "850.00", "competence": "2025"}])
    t = _telas(client, db, prop)
    for valor in (t["dd"]["total_em_aberto"], t["linha"]["valor"], t["debitos"]["exposicao_passivo_com_ressalva"]):
        assert _dec(valor) == Decimal("1700.00")   # antes: 850 (deduplicados por engano)
    assert not t["debitos"]["duplicidades"]
    assert _dec(t["resumo"]["debito_em_aberto"]["valor"]) == Decimal("850.00")   # Resumo: só o IPTU
    assert _por_tipo(t)["IPTU"] == "COM_DEBITO" and _por_tipo(t)["TAXA_MUNICIPAL"] == "COM_DEBITO"
    _invariantes_entre_telas(t)


def test_categoria_legada_generica_continua_deduplicando_com_a_central(api):
    client, db = api
    prop = _imovel(db)
    db.add(models.Debt(property_id=prop.id, category="Tributos", creditor="Prefeitura", amount=Decimal("850.00"), status="INFORMADO")); db.flush()
    _consultar(client, prop, _muni(db), debt_type_code="IPTU", itens=[{"updated_amount": "850.00", "competence": "2025"}])
    t = _telas(client, db, prop)
    assert _dec(t["linha"]["valor"]) == Decimal("850.00") and _dec(t["dd"]["total_em_aberto"]) == Decimal("850.00")
    _invariantes_entre_telas(t)


def test_todos_os_tipos_sem_ocorrencia_e_sem_ocorrencia_completa(api):
    client, db = api
    prop = _imovel(db)
    for code in TODOS:
        _consultar(client, prop, _muni(db), debt_type_code=code, sem_ocorrencia=True)
    t = _telas(client, db, prop)
    assert t["dd"]["estado_debito"] == "SEM_OCORRENCIA" and t["dd"]["cobertura_completa"] is True and t["dd"]["status"] == "CONSULTADO"
    assert not any(p.startswith("Falta apurar") for p in t["dd"]["pendencias"])
    assert "não é certidão negativa" in t["custo"]["observacao"]
    _invariantes_entre_telas(t)


def test_cobertura_do_municipio_define_os_tipos_relevantes(api):
    client, db = api
    prop = _imovel(db)
    muni = _muni(db)
    for row in db.query(models.MunicipalityCoverage).filter(models.MunicipalityCoverage.municipality_id == muni).all():
        row.active = row.debt_type_code == "IPTU"   # município que só cobra IPTU
    db.flush()
    _consultar(client, prop, muni, debt_type_code="IPTU", sem_ocorrencia=True)
    t = _telas(client, db, prop)
    assert t["dd"]["estado_debito"] == "SEM_OCORRENCIA" and t["dd"]["cobertura_completa"] is True
    assert list(_por_tipo(t)) == ["IPTU"]
    # Tipo fora da cobertura, mas com registro, passa a contar.
    db.add(models.PropertyDebt(property_id=prop.id, debt_type_code="TAXA_MUNICIPAL", status="INFORMADO", origin="teste")); db.flush()
    t = _telas(client, db, prop)
    assert t["dd"]["estado_debito"] == "INCONCLUSIVO" and _por_tipo(t)["TAXA_MUNICIPAL"] == "INCONCLUSIVO"
    _invariantes_entre_telas(t)


def test_consulta_antiga_e_registro_sem_valor_mais_novo_na_central(api):
    client, db = api
    prop = _imovel(db)
    for code in TODOS:
        _consultar(client, prop, _muni(db), debt_type_code=code, sem_ocorrencia=True)
    _envelhecer_consultas(db, prop, 30)
    db.add(models.PropertyDebt(property_id=prop.id, debt_type_code="IPTU", status="INFORMADO", origin="teste")); db.flush()
    t = _telas(client, db, prop)
    assert _por_tipo(t)["IPTU"] == "INCONCLUSIVO" and t["dd"]["estado_debito"] == "INCONCLUSIVO"
    assert t["resumo"]["sem_debito"] is False and t["dd"]["status"] != "CONSULTADO"
    _invariantes_entre_telas(t)


def test_consulta_com_debito_depois_quitado_nao_fica_em_aberto(api):
    client, db = api
    prop = _imovel(db)
    _consultar(client, prop, _muni(db), debt_type_code="IPTU", itens=[{"updated_amount": "850.00", "competence": "2025"}])
    db.expire_all()
    for d in db.query(models.PropertyDebt).filter(models.PropertyDebt.property_id == prop.id).all():
        d.status = "QUITADO"
    db.flush()
    t = _telas(client, db, prop)
    assert _por_tipo(t)["IPTU"] == "SEM_OCORRENCIA"   # consulta concluída, nada em aberto
    assert t["dd"]["estado_debito"] == "INCONCLUSIVO" and t["linha"]["valor"] is None   # taxa e dívida ativa seguem sem apurar
    assert t["debitos"]["exposicao_passivo_com_ressalva"] is None
    _invariantes_entre_telas(t)


def test_condominio_contestado_nao_contamina_o_municipal(api):
    client, db = api
    prop = _imovel(db)
    for code in TODOS:
        _consultar(client, prop, _muni(db), debt_type_code=code, sem_ocorrencia=True)
    db.add(models.Debt(property_id=prop.id, category="CONDOMINIO", creditor="Condomínio", amount=Decimal("900"), status="CONTESTADO")); db.flush()
    t = _telas(client, db, prop)
    assert t["dd"]["estado_debito"] == "SEM_OCORRENCIA" and not any("contestad" in p for p in t["dd"]["pendencias"])
    assert t["resumo"]["sem_debito"] is True
    # O contestado não some: segue no condomínio e na aba Débitos.
    assert t["debitos"]["contestados"] == 1 and _dec(t["debitos"]["exposicao_passivo_com_ressalva"]) == Decimal("900")
    db.expire_all()
    exp = debt_exposure(db, prop)
    assert exp["condominio_atraso"]["contestados"] == 1 and exp["tributos_atraso"]["contestados"] == 0
    _invariantes_entre_telas(t)


def test_iptu_contestado_nao_some_e_nao_e_confirmado(api):
    client, db = api
    prop = _imovel(db)
    assert _registrar_dd(client, prop, category="IPTU", amount="300", status="CONTESTADO").status_code == 201
    t = _telas(client, db, prop)
    assert _por_tipo(t)["IPTU"] == "COM_DEBITO" and t["dd"]["debito_confirmado"] is False
    assert _dec(t["resumo"]["debito_em_aberto"]["valor"]) == Decimal("300") and _dec(t["linha"]["valor"]) == Decimal("300")
    _invariantes_entre_telas(t)


def test_duplicados_nao_aumentam_o_passivo(api):
    client, db = api
    prop = _imovel(db)
    for _ in range(2):   # mesmo débito duas vezes no cadastro legado
        db.add(models.Debt(property_id=prop.id, category="IPTU", creditor="Prefeitura", amount=Decimal("850.00"),
                           reference_date=__import__("datetime").date(2025, 1, 10), status="INFORMADO"))
    db.flush()
    _consultar(client, prop, _muni(db), debt_type_code="IPTU", itens=[{"updated_amount": "850.00", "competence": "2025"}])
    t = _telas(client, db, prop)
    for valor in (t["dd"]["total_em_aberto"], t["resumo"]["debito_em_aberto"]["valor"], t["linha"]["valor"],
                  t["debitos"]["exposicao_passivo_com_ressalva"]):
        assert _dec(valor) == Decimal("850.00")
    _invariantes_entre_telas(t)


def test_contestado_descartado_como_duplicidade_continua_contado(api):
    client, db = api
    prop = _imovel(db)
    assert _registrar_dd(client, prop, category="IPTU", amount="850.00", reference_date="2025-01-10", status="CONTESTADO").status_code == 201
    _consultar(client, prop, _muni(db), debt_type_code="IPTU", itens=[{"updated_amount": "850.00", "competence": "2025"}])
    t = _telas(client, db, prop)
    assert _dec(t["debitos"]["exposicao_passivo_com_ressalva"]) == Decimal("850.00") and t["debitos"]["duplicidades"]
    assert t["debitos"]["contestados"] == 1 and t["exp"]["contestados"] == 1   # o contestado não some na deduplicação
    assert any("contestad" in p for p in t["dd"]["pendencias"])
    _invariantes_entre_telas(t)


def test_custo_de_aquisicao_nao_decide_o_estado_da_aba_debitos(api):
    client, db = api
    prop = _imovel(db)
    db.add(models.PropertyDebt(property_id=prop.id, debt_type_code="ITBI", nature="CUSTO_AQUISICAO", status="INFORMADO",
                               updated_amount=Decimal("4000"), origin="teste")); db.flush()
    t = _telas(client, db, prop)
    assert t["debitos"]["estado"] == "NAO_CONSULTADO" and t["debitos"]["exposicao_passivo_com_ressalva"] is None
    assert _dec(t["debitos"]["totais"]["despesas_previstas"]) == Decimal("4000")
    for code in TODOS:
        _consultar(client, prop, _muni(db), debt_type_code=code, sem_ocorrencia=True)
    t = _telas(client, db, prop)
    assert t["debitos"]["estado"] == "SEM_OCORRENCIA" and t["dd"]["estado_debito"] == "SEM_OCORRENCIA"
    _invariantes_entre_telas(t)


def test_consulta_concluida_e_quitada_e_igual_na_aba_debitos_e_na_due_diligence(api):
    client, db = api
    prop = _imovel(db)
    _consultar(client, prop, _muni(db), debt_type_code="IPTU", itens=[{"updated_amount": "850.00", "competence": "2025"}])
    db.expire_all()
    for d in db.query(models.PropertyDebt).filter(models.PropertyDebt.property_id == prop.id).all():
        d.status = "QUITADO"
    db.flush()
    t = _telas(client, db, prop)
    assert _por_tipo(t)["IPTU"] == "SEM_OCORRENCIA"
    assert t["debitos"]["estado"] == "SEM_OCORRENCIA" and t["debitos"]["consultas_sem_ocorrencia"] == ["IPTU"]
    assert t["debitos"]["exposicao_passivo_com_ressalva"] is None


@pytest.mark.parametrize("cenario", ["vazio", "so_encerrado", "estimado", "pendente", "falha", "parcial_com_debito"])
def test_invariantes_entre_telas_por_cenario(api, cenario):
    client, db = api
    prop = _imovel(db)
    muni = _muni(db)
    if cenario == "so_encerrado":
        assert _registrar_dd(client, prop, category="IPTU", amount="500", status="PAGO").status_code == 201
    elif cenario == "estimado":
        assert _registrar_dd(client, prop, category="IPTU", amount="500", status="ESTIMADO").status_code == 201
    elif cenario == "pendente":
        _consultar(client, prop, muni, debt_type_code="IPTU")
    elif cenario == "falha":
        db.add(models.DebtQuery(property_id=prop.id, debt_type_code="IPTU", status="ERRO", municipality_id=muni)); db.flush()
    elif cenario == "parcial_com_debito":
        _consultar(client, prop, muni, debt_type_code="IPTU", itens=[{"updated_amount": "850.00", "competence": "2025"}])
        _consultar(client, prop, muni, debt_type_code="TAXA_MUNICIPAL", sem_ocorrencia=True)
    t = _telas(client, db, prop)
    _invariantes_entre_telas(t)
    if cenario == "vazio":
        assert t["dd"]["estado_debito"] == "NAO_CONSULTADO"
    elif cenario == "so_encerrado":
        assert t["dd"]["estado_debito"] == "SOMENTE_ENCERRADOS"
    elif cenario == "parcial_com_debito":
        assert t["dd"]["estado_debito"] == "COM_DEBITO" and t["dd"]["tipos_pendentes"] == ["DIVIDA_ATIVA_MUNICIPAL"]
    else:
        assert t["dd"]["estado_debito"] == "INCONCLUSIVO"
