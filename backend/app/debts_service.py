"""Central de Débitos/Despesas — serviço de domínio (Etapa A).

Determinístico, sem LLM e SEM consulta externa (coletores/scraping são etapas
futuras). Responsabilidades desta etapa:
  - seed idempotente do catálogo de tipos de débito e dos municípios de cobertura
    inicial (Curitiba, São José dos Pinhais, Fazenda Rio Grande, Assis) — como DADO,
    nunca em condicionais no backend;
  - normalização/validação de um ``PropertyDebt`` (separa original × atualizado;
    marca natureza/status/confiabilidade; ESTIMADO nunca vira CONFIRMADO);
  - consolidação por NATUREZA (totais separados; nunca soma naturezas diferentes),
    combinando o legado (``Debt``) com os débitos normalizados, SEM dupla contagem.

Não altera ``Debt``/``Cost`` nem ``build_finance``: a consolidação é LEITURA.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

import logging

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from . import models

ZERO = Decimal("0")
logger = logging.getLogger("radar.debitos")

# Catálogo inicial de tipos (seed idempotente; administrável depois). canonical_cost_key
# mapeia para finance.COST_KEYS quando impacta o financeiro.
DEBT_TYPE_SEED: tuple[dict[str, Any], ...] = (
    # Municipais
    {"code": "IPTU", "label": "IPTU", "group": "MUNICIPAL", "default_nature": "DIVIDA_EXISTENTE", "canonical_cost_key": "iptu"},
    {"code": "TAXA_MUNICIPAL", "label": "Taxa municipal", "group": "MUNICIPAL", "default_nature": "DIVIDA_EXISTENTE", "canonical_cost_key": "debitos"},
    {"code": "DIVIDA_ATIVA_MUNICIPAL", "label": "Dívida ativa municipal", "group": "MUNICIPAL", "default_nature": "DIVIDA_EXISTENTE", "canonical_cost_key": "debitos"},
    {"code": "OUTRO_DEBITO_MUNICIPAL", "label": "Outro débito municipal", "group": "MUNICIPAL", "default_nature": "DIVIDA_EXISTENTE", "canonical_cost_key": "debitos"},
    # Condomínio
    {"code": "COTA_CONDOMINIAL", "label": "Cota condominial", "group": "CONDOMINIO", "default_nature": "DIVIDA_EXISTENTE", "canonical_cost_key": "condominio"},
    {"code": "MULTA_CONDOMINIAL", "label": "Multa condominial", "group": "CONDOMINIO", "default_nature": "DIVIDA_EXISTENTE", "canonical_cost_key": "condominio"},
    {"code": "JUROS_CONDOMINIAIS", "label": "Juros condominiais", "group": "CONDOMINIO", "default_nature": "DIVIDA_EXISTENTE", "canonical_cost_key": "condominio"},
    {"code": "DESPESA_EXTRAORDINARIA", "label": "Despesa extraordinária", "group": "CONDOMINIO", "default_nature": "OBRIGACAO_POTENCIAL", "canonical_cost_key": "condominio"},
    # Concessionárias (por padrão dívida pessoal do ocupante; não do imóvel)
    {"code": "AGUA", "label": "Água", "group": "CONCESSIONARIA", "default_nature": "OBRIGACAO_POTENCIAL", "canonical_cost_key": None, "impacts_finance": False},
    {"code": "ENERGIA", "label": "Energia", "group": "CONCESSIONARIA", "default_nature": "OBRIGACAO_POTENCIAL", "canonical_cost_key": None, "impacts_finance": False},
    {"code": "GAS", "label": "Gás", "group": "CONCESSIONARIA", "default_nature": "OBRIGACAO_POTENCIAL", "canonical_cost_key": None, "impacts_finance": False},
    {"code": "OUTRA_CONCESSIONARIA", "label": "Outra concessionária", "group": "CONCESSIONARIA", "default_nature": "OBRIGACAO_POTENCIAL", "canonical_cost_key": None, "impacts_finance": False},
    # Aquisição/regularização (custo, não "dívida")
    {"code": "ITBI", "label": "ITBI", "group": "AQUISICAO_REGULARIZACAO", "default_nature": "CUSTO_AQUISICAO", "canonical_cost_key": "itbi"},
    {"code": "CARTORIO", "label": "Cartório", "group": "AQUISICAO_REGULARIZACAO", "default_nature": "CUSTO_AQUISICAO", "canonical_cost_key": "registro"},
    {"code": "REGISTRO", "label": "Registro", "group": "AQUISICAO_REGULARIZACAO", "default_nature": "CUSTO_AQUISICAO", "canonical_cost_key": "registro"},
    {"code": "AVERBACAO", "label": "Averbação", "group": "AQUISICAO_REGULARIZACAO", "default_nature": "CUSTO_AQUISICAO", "canonical_cost_key": "registro"},
    {"code": "REGULARIZACAO", "label": "Regularização", "group": "AQUISICAO_REGULARIZACAO", "default_nature": "CUSTO_AQUISICAO", "canonical_cost_key": "outros"},
    {"code": "REFORMA", "label": "Reforma", "group": "AQUISICAO_REGULARIZACAO", "default_nature": "CUSTO_AQUISICAO", "canonical_cost_key": "reforma"},
    {"code": "DESOCUPACAO", "label": "Desocupação", "group": "AQUISICAO_REGULARIZACAO", "default_nature": "CUSTO_AQUISICAO", "canonical_cost_key": "desocupacao"},
    {"code": "OUTRA_DESPESA", "label": "Outra despesa", "group": "AQUISICAO_REGULARIZACAO", "default_nature": "CUSTO_AQUISICAO", "canonical_cost_key": "outros"},
)

# Municípios de cobertura inicial (dado; nunca lista fixa em condicional de regra).
MUNICIPALITY_SEED: tuple[dict[str, Any], ...] = (
    {"name": "Curitiba", "state": "PR", "ibge_code": "4106902", "coverage_active": True},
    {"name": "São José dos Pinhais", "state": "PR", "ibge_code": "4125506", "coverage_active": True},
    {"name": "Fazenda Rio Grande", "state": "PR", "ibge_code": "4107652", "coverage_active": True},
    {"name": "Assis", "state": "SP", "ibge_code": "3504008", "coverage_active": True},
)


def seed_debt_types(db: Session) -> int:
    """Materializa o catálogo de tipos (upsert por code; idempotente). Retorna nº criados."""
    created = 0
    for row in DEBT_TYPE_SEED:
        exists = db.scalar(select(models.DebtType).where(models.DebtType.code == row["code"]))
        if exists is not None:
            continue
        db.add(models.DebtType(
            code=row["code"], label=row["label"], group=row["group"],
            default_nature=row.get("default_nature", "DIVIDA_EXISTENTE"),
            canonical_cost_key=row.get("canonical_cost_key"),
            impacts_finance=row.get("impacts_finance", True),
        ))
        created += 1
    db.flush()
    return created


def seed_municipalities(db: Session) -> int:
    """Cadastra os municípios de cobertura inicial (idempotente por name+state)."""
    created = 0
    for row in MUNICIPALITY_SEED:
        exists = db.scalar(
            select(models.Municipality).where(
                models.Municipality.name == row["name"], models.Municipality.state == row["state"]
            )
        )
        if exists is not None:
            continue
        db.add(models.Municipality(
            name=row["name"], state=row["state"], ibge_code=row.get("ibge_code"),
            coverage_active=row.get("coverage_active", False),
        ))
        created += 1
    db.flush()
    return created


def seed_all(db: Session) -> dict[str, int]:
    """Seed idempotente de catálogo + municípios + cobertura inicial (Etapa B) +
    parâmetros de negócio centralizados (Etapas C/D).

    A cobertura é semeada por último (depende de municípios e tipos existentes)."""
    from . import coverage_service, parameter_seeds  # import local evita ciclo de importação
    types = seed_debt_types(db)
    munis = seed_municipalities(db)
    coverage = coverage_service.seed_coverage(db)
    parameters = parameter_seeds.seed_parameters(db)
    # v1.0.12 (Fase F): fontes de IPTU dos 4 municípios e reclassificação da cobertura ainda não editada (portais sem automação).
    from . import municipal_iptu
    iptu = municipal_iptu.seed_iptu_sources(db)
    return {"debt_types": types, "municipalities": munis, "coverage": coverage, "parameters": parameters, **iptu}


def normalize_debt_payload(db: Session, data: dict[str, Any]) -> dict[str, Any]:
    """Valida e normaliza os campos de um PropertyDebt antes de persistir.

    Regras: tipo deve existir no catálogo; natureza default vem do tipo quando ausente;
    status/confiabilidade dentro do vocabulário; ESTIMADO ⇒ confiabilidade ESTIMADO (não
    OFICIAL); valor_atualizado nunca é inferido silenciosamente (fica None se ausente)."""
    code = data.get("debt_type_code")
    debt_type = db.scalar(select(models.DebtType).where(models.DebtType.code == code)) if code else None
    if debt_type is None:
        raise ValueError(f"Tipo de débito desconhecido: {code!r}. Cadastre em debt_types.")

    nature = (data.get("nature") or debt_type.default_nature).upper()
    if nature not in models.DEBT_NATURES:
        raise ValueError(f"Natureza inválida: {nature}")
    status = (data.get("status") or "PENDENTE").upper()
    if status not in models.DEBT_STATUSES:
        raise ValueError(f"Status inválido: {status}")
    reliability = (data.get("reliability") or "NAO_VERIFICADO").upper()
    if reliability not in models.DEBT_RELIABILITIES:
        raise ValueError(f"Confiabilidade inválida: {reliability}")
    # Invariante: um ESTIMADO não pode se apresentar como OFICIAL/DOCUMENTAL.
    if status == "ESTIMADO" and reliability in {"OFICIAL", "DOCUMENTAL"}:
        reliability = "ESTIMADO"

    out = dict(data)
    out["nature"] = nature
    out["status"] = status
    out["reliability"] = reliability
    # Coage valores monetários/data a tipos nativos: o fluxo de consulta (Etapa E)
    # pode trazê-los como texto; a consolidação soma Decimal (nunca str).
    for money in ("original_amount", "interest", "penalty", "correction", "updated_amount"):
        if out.get(money) is not None and not isinstance(out[money], Decimal):
            try:
                out[money] = Decimal(str(out[money]))
            except (InvalidOperation, ValueError) as exc:
                raise ValueError(f"Valor inválido para {money}: {out[money]!r}") from exc
    return out


def _amount_for_total(debt: "models.PropertyDebt") -> Decimal:
    """Valor a considerar no total: atualizado quando houver, senão original. Nunca soma
    os dois (evita dupla contagem do mesmo lançamento)."""
    if debt.updated_amount is not None:
        return debt.updated_amount
    if debt.original_amount is not None:
        return debt.original_amount
    return ZERO


# --- Duplicidade entre o cadastro legado (Debt) e a Central (PropertyDebt) — v1.0.12 ----------------------------------
# O mesmo débito pode ter sido registrado nos dois cadastros (tela de Dívidas, frente Prefeitura e Central de Débitos) ou duas
# vezes na Central (consulta assistida repetida). Regra determinística, só com dados objetivos:
#   - Central × Central: mesmo tipo e mesmo identificador externo; ou mesmo tipo, mesma competência/exercício e mesmo valor.
#   - Legado × Central: mesmo grupo (condomínio ou municipal), mesmo valor ao centavo e exercício compatível (igual ou ausente
#     em um dos lados). Fica o registro mais confiável (CONFIRMADO; em empate, o da Central).
#   - Legado × Legado: mesma categoria, mesmo valor e mesma data-base (datas ausentes não bastam: podem ser cotas distintas).
# O registro descartado continua listado em ``duplicidades`` (origem e id), nunca some.
CONDO_CODES = frozenset({"COTA_CONDOMINIAL", "MULTA_CONDOMINIAL", "JUROS_CONDOMINIAIS", "DESPESA_EXTRAORDINARIA"})
MUNICIPAL_CODES = frozenset({"IPTU", "TAXA_MUNICIPAL", "DIVIDA_ATIVA_MUNICIPAL", "OUTRO_DEBITO_MUNICIPAL"})


# --- Regra única de status do cadastro legado (Debt, status em texto livre) — v1.0.15 (F4) ------------------------------
# Usada pela Due Diligence, pelo Financeiro (viability.debt_exposure) e pela consolidação da aba Débitos:
#   - QUITADO, CANCELADO, PAGO: encerrado, nunca entra em aberto;
#   - ESTIMADO: estimativa, nunca dívida informada ou confirmada;
#   - CONTESTADO: dívida existente em discussão. Entra em aberto como INFORMADO (nunca CONFIRMADO, postura conservadora do
#     comprador) e gera pendência própria ("confirmar o desfecho da contestação");
#   - CONFIRMADO: dívida confirmada; INFORMADO, PENDENTE e demais: dívida informada.
# Débito legado sem valor (vazio ou zero) não é dívida apurada: fica fora da soma (desconhecido nunca é zero).
LEGACY_CLOSED_STATUSES = frozenset({"QUITADO", "CANCELADO", "PAGO"})
LEGACY_ESTIMATED_STATUS = "ESTIMADO"
LEGACY_DISPUTED_STATUS = "CONTESTADO"


def legacy_status(debt) -> str:
    return str(getattr(debt, "status", None) or "PENDENTE").upper()


def legacy_has_value(debt) -> bool:
    amount = getattr(debt, "amount", None)
    try:
        return amount is not None and Decimal(str(amount)) > ZERO
    except (InvalidOperation, ValueError):
        return False


# --- Estado do débito municipal (v1.0.15, F2 + Missão 1): FONTE ÚNICA para Due Diligence, Resumo (só IPTU), Financeiro e checklist ---
# Calculado POR TIPO (IPTU, taxa municipal, dívida ativa...) e depois agregado sobre os TIPOS RELEVANTES do município (matriz de
# cobertura no Admin; sem cobertura cadastrada, IPTU + taxa municipal + dívida ativa). O resultado de um tipo nunca vale pelos outros.
#
# Por tipo (``classify_municipal_type``), na ordem:
#   COM_DEBITO        há débito em aberto com valor desse tipo (mesma leitura do Financeiro: legado + Central, deduplicados);
#   SEM_OCORRENCIA    a consulta MAIS RECENTE desse tipo terminou sem débito em aberto (SEM_OCORRENCIA, ou CONCLUIDA sem nada em
#                     aberto) e nada registrado DEPOIS dela ficou sem apurar;
#   NAO_CONSULTADO    nenhuma consulta e nenhum registro desse tipo;
#   SOMENTE_ENCERRADOS nenhuma consulta; só registros pagos, quitados ou cancelados (não é resultado de consulta);
#   INCONCLUSIVO      todo o resto: consulta pendente/falha/não encontrado/parcial, estimativa, registro sem valor, consulta
#                     indisponível ou encerrado junto com consulta inconclusiva.
# Agregado (``aggregate_municipal_states``), sobre relevantes + tipos com consulta ou registro:
#   COM_DEBITO se algum tipo tem débito (``cobertura_completa`` diz se os demais foram apurados; senão o total é um mínimo);
#   SEM_OCORRENCIA só se TODOS os tipos estão SEM_OCORRENCIA; NAO_CONSULTADO se todos estão NAO_CONSULTADO;
#   SOMENTE_ENCERRADOS se só há NAO_CONSULTADO e SOMENTE_ENCERRADOS; INCONCLUSIVO no resto (inclui consulta parcial).
# "Sem ocorrência" é o que a fonte consultada respondeu; não é certidão negativa, e o Financeiro mantém o valor fora da soma.
MUNICIPAL_NAO_CONSULTADO, MUNICIPAL_SEM_OCORRENCIA, MUNICIPAL_COM_DEBITO, MUNICIPAL_INCONCLUSIVO, MUNICIPAL_SOMENTE_ENCERRADOS = (
    "NAO_CONSULTADO", "SEM_OCORRENCIA", "COM_DEBITO", "INCONCLUSIVO", "SOMENTE_ENCERRADOS")
MUNICIPAL_STATES = (MUNICIPAL_NAO_CONSULTADO, MUNICIPAL_SEM_OCORRENCIA, MUNICIPAL_COM_DEBITO, MUNICIPAL_INCONCLUSIVO,
                    MUNICIPAL_SOMENTE_ENCERRADOS)
DEFAULT_RELEVANT_MUNICIPAL_CODES = ("IPTU", "TAXA_MUNICIPAL", "DIVIDA_ATIVA_MUNICIPAL")
MUNICIPAL_TYPE_NAMES = {"IPTU": "IPTU", "TAXA_MUNICIPAL": "taxa municipal", "DIVIDA_ATIVA_MUNICIPAL": "dívida ativa municipal",
                        "OUTRO_DEBITO_MUNICIPAL": "outro débito municipal"}
# Consulta que encerra a apuração do tipo quando não deixou nada em aberto. Os demais status (REQUER_INTERVENCAO_MANUAL, ERRO,
# INDISPONIVEL, NAO_ENCONTRADO, PARCIAL...) nunca encerram: ausência de resultado não é ausência de débito.
CONCLUSIVE_QUERY_STATUSES = frozenset({"SEM_OCORRENCIA", "CONCLUIDA"})
_CENTRAL_CLOSED = frozenset({"QUITADO", "CANCELADO"})
_CENTRAL_UNAVAILABLE = frozenset({"INDISPONIVEL", "EM_VALIDACAO"})


def legacy_municipal_code(category: str | None) -> str | None:
    """Tipo da Central equivalente a um débito municipal do cadastro legado (categoria em texto livre). ``None`` = categoria não
    municipal. Categoria genérica ("tributo") vira OUTRO_DEBITO_MUNICIPAL."""
    text = str(category or "").upper()
    if legacy_group(category) != "MUNICIPAL":
        return None
    if "IPTU" in text:
        return "IPTU"
    if "ATIVA" in text:
        return "DIVIDA_ATIVA_MUNICIPAL"
    if "TAXA" in text:
        return "TAXA_MUNICIPAL"
    return "OUTRO_DEBITO_MUNICIPAL"


def municipal_type_names(codes) -> str:
    return ", ".join(MUNICIPAL_TYPE_NAMES.get(c, c) for c in codes)


def classify_municipal_type(*, has_open: bool, latest_query_status: str | None, has_blocking: bool, has_closed: bool) -> str:
    """Situação de UM tipo municipal a partir dos fatos (função pura; ver a matriz acima).

    ``has_blocking``: há estimativa, registro sem valor ou consulta indisponível desse tipo que a última consulta conclusiva NÃO
    superou (registrado depois dela, ou sem consulta conclusiva)."""
    if has_open:
        return MUNICIPAL_COM_DEBITO
    if latest_query_status in CONCLUSIVE_QUERY_STATUSES and not has_blocking:
        return MUNICIPAL_SEM_OCORRENCIA
    if latest_query_status is None and not has_blocking:
        return MUNICIPAL_SOMENTE_ENCERRADOS if has_closed else MUNICIPAL_NAO_CONSULTADO
    return MUNICIPAL_INCONCLUSIVO


def aggregate_municipal_states(per_type: dict[str, str], relevant) -> dict[str, Any]:
    """Estado agregado sobre os tipos relevantes + os que têm consulta ou registro (função pura)."""
    types = list(dict.fromkeys([*relevant, *[t for t, s in per_type.items() if s != MUNICIPAL_NAO_CONSULTADO]]))
    sits = {t: per_type.get(t, MUNICIPAL_NAO_CONSULTADO) for t in types}
    values = set(sits.values())
    if MUNICIPAL_COM_DEBITO in values:
        estado = MUNICIPAL_COM_DEBITO
    elif values == {MUNICIPAL_SEM_OCORRENCIA}:
        estado = MUNICIPAL_SEM_OCORRENCIA
    elif values <= {MUNICIPAL_NAO_CONSULTADO}:
        estado = MUNICIPAL_NAO_CONSULTADO
    elif values <= {MUNICIPAL_NAO_CONSULTADO, MUNICIPAL_SOMENTE_ENCERRADOS}:
        estado = MUNICIPAL_SOMENTE_ENCERRADOS
    else:
        estado = MUNICIPAL_INCONCLUSIVO
    apurados = {MUNICIPAL_SEM_OCORRENCIA, MUNICIPAL_COM_DEBITO}
    return {"estado": estado, "tipos": types, "situacao_por_tipo": sits,
            "tipos_pendentes": [t for t in types if sits[t] not in apurados],
            "cobertura_completa": bool(types) and all(sits[t] in apurados for t in types)}


def relevant_municipal_codes(db: Session, prop) -> list[str]:
    """Tipos municipais que precisam ser apurados para o imóvel: os da matriz de cobertura do município (Admin > Cobertura); sem
    cobertura cadastrada, IPTU + taxa municipal + dívida ativa (o mesmo conjunto semeado para os municípios atendidos)."""
    try:
        from .viability import municipality_id_for
        municipality_id = municipality_id_for(db, prop)
        if municipality_id is not None:
            rows = db.scalars(select(models.MunicipalityCoverage).where(models.MunicipalityCoverage.municipality_id == municipality_id,
                                                                        models.MunicipalityCoverage.active.is_(True))).all()
            codes = [r.debt_type_code for r in rows if isinstance(r, models.MunicipalityCoverage) and r.debt_type_code in MUNICIPAL_CODES]
            if codes:
                return [c for c in ("IPTU", "TAXA_MUNICIPAL", "DIVIDA_ATIVA_MUNICIPAL", "OUTRO_DEBITO_MUNICIPAL") if c in codes]
    except SQLAlchemyError:
        raise   # erro real de banco não vira "cobertura padrão" em silêncio
    except Exception as exc:  # noqa: BLE001 - sessão simplificada (testes com dublês): padrão
        logger.debug("cobertura municipal indisponível (%s): usando os tipos padrão", type(exc).__name__)
    return list(DEFAULT_RELEVANT_MUNICIPAL_CODES)


def _after(item_at, query) -> bool:
    """Registro posterior à consulta (sem data, por segurança, conta como posterior: não é coberto pela consulta)."""
    if query is None:
        return True
    q_at = getattr(query, "created_at", None)
    return item_at is None or q_at is None or item_at > q_at


def municipal_debt_state(db: Session, prop, exposure: dict[str, Any], codes=None, relevant=None) -> dict[str, Any]:
    """Estado do débito municipal do imóvel, por tipo e agregado (ver a matriz acima). Leitura.

    ``exposure``: linha ``tributos_atraso`` de ``viability.debt_exposure`` (débitos em aberto com valor, já deduplicados).
    ``codes``: tipos considerados (padrão: todos os municipais). ``relevant``: tipos que precisam ser apurados (padrão: cobertura
    do município). O Resumo usa ``codes = relevant = {"IPTU"}``."""
    property_id = getattr(prop, "id", prop)
    codes = set(codes or MUNICIPAL_CODES)
    relevant = [c for c in (relevant if relevant is not None else relevant_municipal_codes(db, prop)) if c in codes]
    queries = db.scalars(select(models.DebtQuery).where(models.DebtQuery.property_id == property_id,
                                                         models.DebtQuery.debt_type_code.in_(sorted(codes)))
                         .order_by(models.DebtQuery.id.desc())).all()
    latest: dict[str, Any] = {}
    for q in queries:   # mais recente de cada tipo
        latest.setdefault(str(q.debt_type_code).upper(), q)
    legacy_rows = [d for d in db.scalars(select(models.Debt).where(models.Debt.property_id == property_id)).all()
                   if legacy_municipal_code(d.category) in codes]
    central_rows = [d for d in db.scalars(select(models.PropertyDebt).where(models.PropertyDebt.property_id == property_id)).all()
                    if str(d.debt_type_code or "").upper() in codes]
    facts: dict[str, dict[str, Any]] = {}

    def fact(code: str) -> dict[str, Any]:
        return facts.setdefault(code, {"valor": None, "registros": 0, "abertos_em": [], "encerrados": 0, "pendentes": []})

    # Débitos em aberto com valor: exatamente os componentes da linha do Financeiro (sem segunda regra de soma).
    legacy_by_id, central_by_id = {d.id: d for d in legacy_rows}, {d.id: d for d in central_rows}
    for comp in exposure.get("componentes") or []:
        if comp.get("origem") == "Debt" and comp.get("id") in legacy_by_id:
            d = legacy_by_id[comp["id"]]
            code, created = legacy_municipal_code(d.category), d.created_at
        elif comp.get("origem") == "PropertyDebt" and comp.get("id") in central_by_id:
            d = central_by_id[comp["id"]]
            code, created = str(d.debt_type_code).upper(), d.created_at
        elif comp.get("origem") == "Cost" and "IPTU" in codes:
            code, created = "IPTU", None   # custo cadastrado de IPTU (sem dívida cadastrada)
        else:
            continue
        f = fact(code)
        f["valor"] = (f["valor"] or ZERO) + Decimal(str(comp.get("valor") or 0))
        f["registros"] += 1
        f["abertos_em"].append(created)
    # Encerrados e pendências (estimativa, sem valor, indisponível), por tipo.
    for d in legacy_rows:
        code, status = legacy_municipal_code(d.category), legacy_status(d)
        if status in LEGACY_CLOSED_STATUSES:
            fact(code)["encerrados"] += 1
        elif status == LEGACY_ESTIMATED_STATUS or not legacy_has_value(d):
            fact(code)["pendentes"].append(d.created_at)
    for d in central_rows:
        code = str(d.debt_type_code).upper()
        if d.status in _CENTRAL_CLOSED:
            fact(code)["encerrados"] += 1
        elif (d.status in _CENTRAL_UNAVAILABLE or d.status == "ESTIMADO" or d.nature == "ESTIMATIVA_OPERACIONAL"
              or not central_has_value(d)):
            if d.nature != "CUSTO_AQUISICAO":
                fact(code)["pendentes"].append(d.created_at)

    per_type: dict[str, str] = {}
    contradicoes: list[str] = []
    for code in sorted(set(facts) | set(latest)):
        f, q = fact(code), latest.get(code)
        conclusive = q if (q is not None and q.status in CONCLUSIVE_QUERY_STATUSES) else None
        blocking = any(_after(at, conclusive) for at in f["pendentes"])
        per_type[code] = classify_municipal_type(has_open=f["valor"] is not None, latest_query_status=q.status if q is not None else None,
                                                 has_blocking=blocking, has_closed=f["encerrados"] > 0)
        # Débito em aberto registrado ANTES da última consulta sem ocorrência do mesmo tipo: contradição a conferir (segue no cálculo).
        if q is not None and q.status == "SEM_OCORRENCIA" and any(at is not None and not _after(at, q) for at in f["abertos_em"]):
            contradicoes.append(code)
    agg = aggregate_municipal_states(per_type, relevant)
    por_tipo = {code: {"tipo": code, "nome": MUNICIPAL_TYPE_NAMES.get(code, code), "situacao": agg["situacao_por_tipo"][code],
                       "valor": fact(code)["valor"], "registros": fact(code)["registros"], "encerrados": fact(code)["encerrados"],
                       "relevante": code in relevant,
                       "consulta": ({"status": latest[code].status, "em": latest[code].completed_at} if code in latest else None)}
                for code in agg["tipos"]}
    return {**agg, "por_tipo": por_tipo, "relevantes": relevant, "contradicoes": contradicoes,
            "ultima_consulta": queries[0] if queries else None,
            "encerrados": sum(f["encerrados"] for f in facts.values()),
            "consultas": [{"tipo": code, "status": q.status, "em": q.completed_at} for code, q in sorted(latest.items())]}


def legacy_group(category: str | None) -> str | None:
    """Grupo do débito legado pela categoria (texto livre): condomínio tem precedência ("taxa condominial" não é tributo)."""
    text = str(category or "").upper()
    if "CONDOM" in text:
        return "CONDOMINIO"
    if any(token in text for token in ("IPTU", "TRIBUT", "TAXA", "DIVIDA ATIVA", "DÍVIDA ATIVA", "DIVIDA_ATIVA")):
        return "MUNICIPAL"
    return None


def _normalized_group(code: str | None) -> str | None:
    code = str(code or "").upper()
    return "CONDOMINIO" if code in CONDO_CODES else ("MUNICIPAL" if code in MUNICIPAL_CODES else None)


def _normalized_amount(debt) -> Decimal | None:
    value = getattr(debt, "updated_amount", None) if getattr(debt, "updated_amount", None) is not None else getattr(debt, "original_amount", None)
    return Decimal(str(value)).quantize(Decimal("0.01")) if value is not None else None


def _normalized_year(debt) -> int | None:
    if getattr(debt, "fiscal_year", None):
        return int(getattr(debt, "fiscal_year", None))
    if getattr(debt, "competence", None) and str(getattr(debt, "competence", None))[:4].isdigit():
        return int(str(getattr(debt, "competence", None))[:4])
    return getattr(debt, "reference_date", None).year if getattr(debt, "reference_date", None) else None


def central_has_value(debt) -> bool:
    """Débito da Central com valor apurado (atualizado ou original maior que zero). Valor ausente ou zero não é dívida de R$ 0:
    é valor não apurado (mesma regra do legado, ``legacy_has_value``)."""
    value = _normalized_amount(debt)
    return value is not None and value > ZERO


def is_real_debt(debt) -> bool:
    """Débito existente com valor (candidato à deduplicação): não quitado, não estimado, não custo, não consulta indisponível."""
    return (getattr(debt, "status", None) in ("CONFIRMADO", "INFORMADO", "PENDENTE") and getattr(debt, "nature", None) not in ("ESTIMATIVA_OPERACIONAL", "CUSTO_AQUISICAO")
            and central_has_value(debt))


def dedupe_debts(legacy: list, normalized: list) -> tuple[list, list, list[dict[str, Any]]]:
    """(legado mantido, Central mantida, duplicidades descartadas) — ver a regra acima. Leitura apenas."""
    duplicates: list[dict[str, Any]] = []
    kept_norm: list = []
    for debt in sorted(normalized, key=lambda d: getattr(d, "id", None) or 0):
        amount, year = _normalized_amount(debt), _normalized_year(debt)
        twin = None
        for other in kept_norm:
            if getattr(other, "debt_type_code", None) != getattr(debt, "debt_type_code", None):
                continue
            if getattr(debt, "external_id", None) and getattr(other, "external_id", None) and getattr(debt, "external_id", None) == getattr(other, "external_id", None):
                twin = other; break
            if amount is not None and amount == _normalized_amount(other) and year is not None and year == _normalized_year(other) \
                    and (getattr(debt, "competence", None) or None) == (getattr(other, "competence", None) or None):
                twin = other; break
        if twin is None:
            kept_norm.append(debt)
            continue
        keep, drop = (debt, twin) if (getattr(debt, "status", None) == "CONFIRMADO" and getattr(twin, "status", None) != "CONFIRMADO") else (twin, debt)
        if keep is debt:
            kept_norm[kept_norm.index(twin)] = debt
        duplicates.append({"descartado": f"PropertyDebt #{getattr(drop, "id", None)}", "mantido": f"PropertyDebt #{getattr(keep, "id", None)}",
                           "motivo": "mesmo débito registrado duas vezes na Central de Débitos", "valor": _normalized_amount(drop)})
    kept_legacy: list = []
    for debt in sorted(legacy, key=lambda d: getattr(d, "id", None) or 0):
        amount = Decimal(str(getattr(debt, "amount", None) or 0)).quantize(Decimal("0.01"))
        group = legacy_group(getattr(debt, "category", None))
        twin_legacy = next((o for o in kept_legacy if legacy_group(getattr(o, "category", None)) == group and str(getattr(o, "category", None) or "").upper() == str(getattr(debt, "category", None) or "").upper()
                            and Decimal(str(getattr(o, "amount", None) or 0)).quantize(Decimal("0.01")) == amount and getattr(debt, "reference_date", None) is not None
                            and getattr(o, "reference_date", None) == getattr(debt, "reference_date", None)), None)
        if twin_legacy is not None:
            duplicates.append({"descartado": f"Debt #{getattr(debt, "id", None)}", "mantido": f"Debt #{getattr(twin_legacy, "id", None)}",
                               "motivo": "mesmo débito registrado duas vezes no cadastro de dívidas", "valor": amount})
            continue
        year = getattr(debt, "reference_date", None).year if getattr(debt, "reference_date", None) else None
        # Missão 1: débito municipal só é o mesmo da Central quando o TIPO também bate (IPTU de R$ 850 e taxa municipal de R$ 850 do
        # mesmo exercício são dois débitos). Categoria legada genérica ("tributo") não identifica o tipo: vale só o grupo, como antes.
        code = legacy_municipal_code(getattr(debt, "category", None)) if group == "MUNICIPAL" else None
        same_type = (lambda n: True) if code in (None, "OUTRO_DEBITO_MUNICIPAL") else (
            lambda n: str(getattr(n, "debt_type_code", None) or "").upper() == code)
        twin = next((n for n in kept_norm if group is not None and _normalized_group(getattr(n, "debt_type_code", None)) == group and _normalized_amount(n) == amount
                     and same_type(n) and (year is None or _normalized_year(n) is None or year == _normalized_year(n))), None)
        if twin is None:
            kept_legacy.append(debt)
            continue
        if str(getattr(debt, "status", None) or "").upper() == "CONFIRMADO" and getattr(twin, "status", None) != "CONFIRMADO":
            kept_norm.remove(twin)
            kept_legacy.append(debt)
            duplicates.append({"descartado": f"PropertyDebt #{getattr(twin, "id", None)}", "mantido": f"Debt #{getattr(debt, "id", None)}",
                               "motivo": "mesmo débito no cadastro de dívidas (confirmado) e na Central de Débitos", "valor": amount})
        else:
            duplicates.append({"descartado": f"Debt #{getattr(debt, "id", None)}", "mantido": f"PropertyDebt #{getattr(twin, "id", None)}",
                               "motivo": "mesmo débito no cadastro de dívidas e na Central de Débitos", "valor": amount})
    return kept_legacy, kept_norm, duplicates


def consolidate(db: Session, property_id: int) -> dict[str, Any]:
    """Consolidação por NATUREZA (totais separados; nunca somados entre si).

    Combina o legado (``Debt``) com os débitos normalizados (``PropertyDebt``) SEM
    dupla contagem: o legado entra como 'confirmado/informado' conforme o status; os
    normalizados entram pela sua natureza. Estimativas NUNCA entram como passivo
    confirmado — vão para o total 'estimado' com ressalva.

    Totais expostos (naturezas diferentes, não somáveis automaticamente):
      - confirmados (dívidas existentes com status CONFIRMADO)
      - informados  (dívidas existentes com status INFORMADO/PENDENTE)
      - estimados   (nature=ESTIMATIVA_OPERACIONAL ou status=ESTIMADO)
      - despesas_previstas (nature=CUSTO_AQUISICAO)
      - nao_apurados (INDISPONIVEL/EM_VALIDACAO/sem valor)
    """
    normalized = db.scalars(select(models.PropertyDebt).where(models.PropertyDebt.property_id == property_id)).all()
    legacy = db.scalars(select(models.Debt).where(models.Debt.property_id == property_id)).all()
    queries = db.scalars(select(models.DebtQuery).where(models.DebtQuery.property_id == property_id)).all()
    # Custo de aquisição (ITBI, cartório...) é despesa prevista, não débito do imóvel: não decide o estado da exposição.
    has_records = bool(legacy or [d for d in normalized if d.nature != "CUSTO_AQUISICAO"])
    # Contestado nunca some: conta antes da deduplicação (o registro contestado pode ser o descartado como duplicidade).
    contestados = sum(1 for d in legacy if legacy_status(d) == LEGACY_DISPUTED_STATUS)
    # v1.0.12: o mesmo débito registrado no legado e na Central (ou duas vezes) entra uma vez só; o descartado fica listado.
    real_norm = [d for d in normalized if is_real_debt(d)]
    open_legacy = [d for d in legacy if legacy_status(d) not in LEGACY_CLOSED_STATUSES | {LEGACY_ESTIMATED_STATUS} and legacy_has_value(d)]
    kept_legacy, kept_norm, duplicidades = dedupe_debts(open_legacy, real_norm)
    dropped = {id(d) for d in real_norm if d not in kept_norm} | {id(d) for d in open_legacy if d not in kept_legacy}
    normalized = [d for d in normalized if id(d) not in dropped]
    legacy = [d for d in legacy if id(d) not in dropped]

    tot = {"confirmados": ZERO, "informados": ZERO, "estimados": ZERO, "despesas_previstas": ZERO, "nao_apurados": ZERO}
    counts = {k: 0 for k in tot}

    for d in normalized:
        valor = _amount_for_total(d)
        if d.status in {"QUITADO", "CANCELADO"}:
            continue
        if d.status in {"INDISPONIVEL", "EM_VALIDACAO"} or not central_has_value(d):
            tot["nao_apurados"] += ZERO; counts["nao_apurados"] += 1; continue
        if d.nature == "ESTIMATIVA_OPERACIONAL" or d.status == "ESTIMADO":
            tot["estimados"] += valor; counts["estimados"] += 1
        elif d.nature == "CUSTO_AQUISICAO":
            tot["despesas_previstas"] += valor; counts["despesas_previstas"] += 1
        elif d.status == "CONFIRMADO":
            tot["confirmados"] += valor; counts["confirmados"] += 1
        else:  # INFORMADO/PENDENTE e demais dívidas existentes
            tot["informados"] += valor; counts["informados"] += 1

    # Legado (Debt): entra sem dupla contagem (fonte distinta do PropertyDebt). Status
    # QUITADO fora; CONFIRMADO/PAGO? -> o Debt legado usa strings livres; mapeamos
    # conservadoramente: QUITADO/CANCELADO/PAGO fora; CONFIRMADO -> confirmados; resto -> informados.
    for d in legacy:
        status = legacy_status(d)
        if status in LEGACY_CLOSED_STATUSES:
            continue
        if not legacy_has_value(d):   # v1.0.15 (F3): sem valor não é dívida de R$ 0, é valor não apurado
            counts["nao_apurados"] += 1; continue
        valor = d.amount
        if status == LEGACY_ESTIMATED_STATUS:
            tot["estimados"] += valor; counts["estimados"] += 1
        elif status == "CONFIRMADO":
            tot["confirmados"] += valor; counts["confirmados"] += 1
        else:   # INFORMADO, PENDENTE, CONTESTADO (dívida em discussão: informada, nunca confirmada) e demais
            tot["informados"] += valor; counts["informados"] += 1

    # Exposição consolidada COM RESSALVA: soma apenas o que é passivo "real" (confirmado
    # + informado) e lista estimado/previsto/não apurado separadamente. Estimativa NUNCA
    # é apresentada como passivo confirmado.
    exposicao_passivo = tot["confirmados"] + tot["informados"]

    # v1.0.15 (F7): sem registro e sem consulta válida, a exposição é DESCONHECIDA (nunca R$ 0,00). Consulta sem ocorrência
    # vale só para o tipo consultado; os demais tipos continuam desconhecidos.
    # Consulta sem ocorrência vale só para o tipo consultado (a mais recente de cada tipo). Nenhum estado abaixo, exceto
    # COM_REGISTROS com débito de valor apurado, tem exposição numérica: desconhecido nunca é R$ 0,00 (Missão 1).
    latest_by_type: dict[str, Any] = {}
    for q in sorted(queries, key=lambda q: q.id, reverse=True):
        latest_by_type.setdefault(str(q.debt_type_code or "").upper(), q)
    # Mesma regra da Due Diligence: consulta conclusiva (sem ocorrência, ou concluída sem nada em aberto, já que os registros em
    # aberto são tratados antes) encerra o tipo consultado.
    sem_ocorrencia = sorted(code for code, q in latest_by_type.items() if q.status in CONCLUSIVE_QUERY_STATUSES)
    nomes = ", ".join(MUNICIPAL_TYPE_NAMES.get(c, c.replace("_", " ").lower()) for c in sem_ocorrencia)
    # Ajuste da revisão: registro encerrado (pago, quitado, cancelado) não é consulta. Só registros encerrados e nenhuma consulta
    # sem ocorrência: a exposição atual continua desconhecida.
    open_records = ([d for d in legacy if legacy_status(d) not in LEGACY_CLOSED_STATUSES]
                    + [d for d in normalized if d.status not in ("QUITADO", "CANCELADO") and d.nature != "CUSTO_AQUISICAO"])
    valued = counts["confirmados"] + counts["informados"] > 0
    if valued:
        estado = "COM_REGISTROS"
        texto = None
    elif open_records:
        estado = "INCONCLUSIVO"
        texto = ("Há débitos registrados, mas nenhum com valor apurado (estimativa, valor não informado ou consulta indisponível). "
                 "A exposição de passivo é desconhecida.")
        exposicao_passivo = None
    elif has_records and not sem_ocorrencia:
        estado = "SOMENTE_ENCERRADOS"
        texto = ("Só há débitos registrados como pagos, quitados ou cancelados, e nenhuma consulta sem ocorrência. Isso não é resultado "
                 "de consulta: a exposição de passivo atual é desconhecida.")
        exposicao_passivo = None
    elif sem_ocorrencia:
        estado = "SEM_OCORRENCIA"
        texto = (f"Sem débito na fonte consultada ({nomes}). Os tipos de débito não consultados (inclusive condomínio) continuam "
                 "desconhecidos: a exposição de passivo total é desconhecida.")
        exposicao_passivo = None
    else:
        estado = "INCONCLUSIVO" if queries else "NAO_CONSULTADO"
        texto = ("Há consulta registrada, mas sem resultado apurado. A exposição de passivo é desconhecida." if queries else
                 "Não existem débitos registrados nem consultas realizadas. A exposição de passivo é desconhecida.")
        exposicao_passivo = None

    return {
        "property_id": property_id,
        "estado": estado,
        "texto": texto,
        "consultas_sem_ocorrencia": sem_ocorrencia,
        "contestados": contestados,
        "totais": {k: v for k, v in tot.items()},
        "contagens": counts,
        "exposicao_passivo_com_ressalva": exposicao_passivo,
        "duplicidades": duplicidades,
        "ressalvas": [
            "Estimativas não entram como passivo confirmado.",
            "Totais de naturezas diferentes não são somados automaticamente.",
            "Valores não apurados exigem consulta/validação.",
            "A exposição soma só os débitos com valor registrados: tipos sem registro nem consulta continuam desconhecidos.",
        ],
    }
