from datetime import datetime
from decimal import Decimal
from typing import Any
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from . import models, modality_rules
from .config import settings
from .checklist import CHECKLIST_CONFIDENCES, CHECKLIST_STATES, master_items
from .finance import MaxPriceGoal, SaleAssumptions, ScenarioAssumptions, calculate_financial
from .risk_engine import RiskEngine
from .verdict_engine import VerdictEngine


def serialize(value):
    if isinstance(value, dict): return {k: serialize(v) for k, v in value.items()}
    if isinstance(value, list): return [serialize(v) for v in value]
    if isinstance(value, Decimal): return float(value)
    if isinstance(value, datetime): return value.isoformat()
    return value


# PostgreSQL INTEGER (int4) máximo. chunk_ids vêm da resposta do LLM e podem conter
# números que não são ids reais (ex.: o modelo às vezes cita um número presente no
# conteúdo do documento). Um valor fora do range de int4 quebra o db.get com
# "integer out of range". Aceitamos apenas inteiros positivos dentro do range: um
# id inexistente vira chunk=None (comportamento conservador, evidência não anexada),
# sem derrubar a análise.
_PG_INT4_MAX = 2147483647


def valid_chunk_ids(raw_ids) -> list[int]:
    """Filtra chunk_ids do LLM para inteiros positivos dentro do range do int4."""
    valid: list[int] = []
    for value in raw_ids or []:
        if not str(value).isdigit():
            continue
        number = int(value)
        if 0 < number <= _PG_INT4_MAX:
            valid.append(number)
    return valid


def ensure_checklist_master(db: Session) -> None:
    """Seed controlado: só cria chaves ausentes e nunca reativa/sobrescreve existentes."""
    # Idempotente e seguro sob concorrência: INSERT ... ON CONFLICT DO NOTHING em
    # ``canonical_key`` (UNIQUE). Duas requisições simultâneas num banco vazio não geram
    # IntegrityError/HTTP 500 nem itens duplicados; o perdedor simplesmente não insere.
    existing = {key for (key,) in db.execute(select(models.ChecklistItem.canonical_key))}
    missing = [definition for definition in master_items() if definition["canonical_key"] not in existing]
    if missing:
        from sqlalchemy.dialects.postgresql import insert as pg_insert
        db.execute(pg_insert(models.ChecklistItem.__table__).on_conflict_do_nothing(index_elements=["canonical_key"]), missing)
    db.flush()


def create_execution(db: Session, prop: models.Property, triggered_by: str = "MANUAL", analysis_version: int | None = None):
    ensure_checklist_master(db)
    # Busca a execução anterior direto no banco (a coleção do relacionamento
    # pode estar desatualizada quando execuções são inseridas por FK), garantindo
    # o vínculo previous_result_id do snapshot.
    previous = db.scalars(
        select(models.ChecklistExecution)
        .where(models.ChecklistExecution.property_id == prop.id)
        .order_by(models.ChecklistExecution.id.desc())
    ).first()
    execution = models.ChecklistExecution(property_id=prop.id, triggered_by=triggered_by, analysis_version=analysis_version)
    db.add(execution); db.flush()
    previous_by_item = {r.checklist_item_id: r for r in previous.results} if previous else {}
    items = db.scalars(select(models.ChecklistItem).where(models.ChecklistItem.active.is_(True)).order_by(models.ChecklistItem.priority, models.ChecklistItem.canonical_key)).all()
    modality = modality_rules.normalize_property_modality(getattr(prop, "modality", None))
    # Consulta no banco (a relationship em memória pode estar desatualizada logo após um upload).
    has_edital = db.scalar(select(models.Document.id).where(models.Document.property_id == prop.id,
                                                            func.upper(models.Document.document_type) == "EDITAL").limit(1)) is not None
    for item in items:
        old = previous_by_item.get(item.id)
        result = models.ChecklistResult(execution_id=execution.id, checklist_item_id=item.id, item_version=item.version, applicable=item.applicable, previous_result_id=old.id if old else None, state="PENDENTE", answer="", confidence="MEDIA")
        apply_modality_applicability(result, item.canonical_key, modality, has_edital=has_edital)
        db.add(result)
    db.flush()
    return execution


def apply_modality_applicability(result: models.ChecklistResult, canonical_key: str, modality: str, *, has_edital: bool = False) -> bool:
    """Aplica a regra de modalidade (a MESMA de ``/api/oportunidades/{id}/checklist-aplicavel``, ``modality_rules``).

    v2 (por finalidade do item): NAO_APLICAVEL só para etapa de leilão que a modalidade não tem; item CONDICIONAL ou
    com justificativa própria continua PENDENTE (nunca vira resposta) e registra a regra e o motivo em
    ``interpretation``. Em VENDA_DIRETA, o edital anexado volta a tornar EDITAL_LIDO aplicável. INDEFINIDO (leilão e
    legados) mantém tudo aplicável, sem anotação. Retorna True quando o item ficou NAO_APLICAVEL."""
    rule = modality_rules.item_rule(modality, canonical_key)
    applicability = rule["aplicabilidade"]
    if canonical_key == "EDITAL_LIDO" and has_edital and applicability == modality_rules.APPLICABILITY_NAO_APLICAVEL:
        applicability = modality_rules.APPLICABILITY_APLICAVEL
        rule = {**rule, "justificativa": "Há edital anexado ao imóvel: a leitura integral volta a ser exigida."}
    if applicability != modality_rules.APPLICABILITY_NAO_APLICAVEL:
        if rule["justificativa"]:
            prefix = "Aplicável sob condição" if applicability == modality_rules.APPLICABILITY_CONDICIONAL else "Aplicável"
            result.interpretation = f"{prefix} ({rule['regra']}): {rule['justificativa']}"
        return False
    result.applicable = False
    result.state = "NAO_APLICAVEL"
    result.answer = f"Não aplicável à modalidade {modality} (regra {modality_rules.MODALITY_RULESET_VERSION})." + (f" {rule['justificativa']}" if rule["justificativa"] else "")
    result.interpretation = f"Item não exigido pela modalidade do imóvel; não conta como pendência. Regra {rule['regra']}."
    result.resolution_origin = "REGRA_MODALIDADE"
    return True


def _execution_sort_key(execution: models.ChecklistExecution) -> tuple[int, int]:
    # analysis_version pode ser None; tratamos None como o menor possível para não
    # vencer uma execução versionada. id.desc() é o desempate defensivo (mesma versão).
    version = execution.analysis_version if execution.analysis_version is not None else -1
    return (version, execution.id or -1)


def latest_execution(prop: models.Property):
    """Retorna a ChecklistExecution mais recente de forma determinística.

    Antes usava next(iter(reversed(prop.checklist_executions))), que dependia da
    ordem incidental do relacionamento ORM e podia devolver uma execução antiga.
    Agora seleciona por maior analysis_version e, em empate, maior id.
    """
    executions = list(prop.checklist_executions or [])
    if not executions:
        return None
    return max(executions, key=_execution_sort_key)


def execution_for_version(prop: models.Property, analysis_version: int | None, db: Session | None = None):
    """Retorna a ChecklistExecution correspondente a uma analysis_version específica.

    Usado pelo Veredito para garantir que o cálculo use a execução da própria
    análise (não uma execução antiga/mais recente de outra versão). Em empate de
    versão, escolhe o maior id. Se não houver execução para a versão, cai para a
    execução mais recente (comportamento anterior seguro).

    IMPORTANTE (Task 73): quando `db` é fornecido, a seleção consulta o banco por
    property_id + analysis_version — a fonte de verdade. Isso é necessário porque
    `create_execution` insere a nova execução por FK (property_id) e NÃO a anexa à
    coleção `prop.checklist_executions`. Se essa coleção já foi carregada antes da
    criação, a execução recém-criada não aparece nela (a Session mantém a lista em
    memória sem re-consultar). No mesmo request (create_execution seguido de
    create_verdict) a consulta ao banco encontra deterministicamente a execução da
    versão corrente. Sem `db`, mantemos o caminho anterior sobre a relationship,
    preservando o comportamento dos demais chamadores.
    """
    if analysis_version is not None:
        if db is not None:
            found = db.scalars(
                select(models.ChecklistExecution)
                .where(
                    models.ChecklistExecution.property_id == prop.id,
                    models.ChecklistExecution.analysis_version == analysis_version,
                )
                .order_by(models.ChecklistExecution.id.desc())
            ).first()
            if found is not None:
                return found
        else:
            candidates = [e for e in (prop.checklist_executions or []) if e.analysis_version == analysis_version]
            if candidates:
                return max(candidates, key=lambda e: e.id or -1)
    return latest_execution(prop)


def latest_occupancy(prop: models.Property):
    return next(iter(reversed(prop.occupancy_analyses)), None)


def _build_finance_assumptions(raw: dict | None):
    """Constrói SaleAssumptions / MaxPriceGoal / cenários / valor de venda / prazo /
    carregamento mensal a partir das premissas persistidas em Auction (Task 3).

    Retorna um dict de kwargs a repassar a calculate_financial. Ausência de premissa
    é preservada como None (o motor trata como dado desconhecido, nunca zero)."""
    raw = raw or {}

    def _dec(v):
        return Decimal(str(v)) if v is not None and v != "" else None

    sale = SaleAssumptions(
        corretagem_pct=_dec(raw.get("corretagem_pct")),
        tributo_pct=_dec(raw.get("tributo_pct")),
        tax_base=raw.get("tax_base") or "GANHO",
    )
    goal = None
    if raw.get("goal_kind") and raw.get("goal_value") is not None:
        goal = MaxPriceGoal(kind=raw["goal_kind"], value=_dec(raw.get("goal_value")))
    scenarios = []
    for sc in raw.get("cenarios", []) or []:
        scenarios.append(ScenarioAssumptions(
            nome=sc.get("nome", "BASE"),
            valor_venda=_dec(sc.get("valor_venda")),
            reforma=_dec(sc.get("reforma")),
            desocupacao=_dec(sc.get("desocupacao")),
            carregamento=_dec(sc.get("carregamento")),
            prazo_meses=sc.get("prazo_meses"),
            justificativa=sc.get("justificativa", ""),
        ))
    return {
        "sale": sale,
        "goal": goal,
        "scenarios": scenarios or None,
        "market_value": _dec(raw.get("valor_venda_estimado")),
        "monthly_carrying": _dec(raw.get("carregamento_mensal")),
        "holding_months": int(raw["prazo_meses"]) if raw.get("prazo_meses") not in (None, "") else 0,
    }


def current_auction(prop: models.Property):
    """Seleciona o leilão CORRENTE de forma determinística.

    Um imóvel pode ter mais de um Auction (cada POST /leilao cria um novo registro).
    A relationship ``prop.auctions`` NÃO possui ordenação explícita, então
    ``prop.auctions[-1]`` depende da ordem incidental da coleção ORM e pode variar
    entre sessões/requests — o que fazia premissas gravadas num leilão divergirem do
    leilão lido no cálculo (SPEC §44.2: não usar ordem incidental para estado atual).
    Selecionamos deterministicamente o maior ``id`` (registro mais recente)."""
    if not prop.auctions:
        return None
    return max(prop.auctions, key=lambda a: a.id)


def build_finance(prop: models.Property):
    auction = current_auction(prop)
    acquisition = auction.acquisition_value if auction and auction.acquisition_value is not None else (auction.bid_value if auction else None)
    costs = [{"category": c.category, "amount": c.amount} for c in prop.costs]
    comparables = [{"kind": c.kind, "price": c.price, "rent": c.rent, "area_m2": c.area_m2} for c in prop.comparables]
    debts = [{"amount": d.amount, "status": d.status} for d in prop.debts]
    occupancy = latest_occupancy(prop)
    occupancy_data = {"estimated_cost": occupancy.estimated_cost} if occupancy else {}
    # Premissas financeiras persistidas (Task 3): meta, corretagem, tributo, valor de
    # venda, prazo, carregamento mensal e cenários. Ausência => dado desconhecido.
    assumptions = _build_finance_assumptions(getattr(auction, "financial_assumptions", None) if auction else None)
    result = calculate_financial(
        bid=acquisition,
        appraisal=auction.appraisal_value if auction else None,
        costs=costs, comparables=comparables, debts=debts, occupancy=occupancy_data,
        area=prop.area_m2,
        commission_percent=auction.commission_percent if auction else None,
        commission_fixed=auction.commission_fixed if auction else None,
        **assumptions,
    )
    return harmonize_finance(prop, result)


def harmonize_finance(prop: models.Property, result: dict) -> dict:
    """Consistência financeira (v2): custo total, resultado, ROI, break-even, preço máximo, status dos custos e pendências do
    veredito vêm da MESMA composição e do MESMO cenário BASE da inteligência de mercado (``viability.verdict_finance``).

    O motor legado continua fornecendo os demais campos (desconto, aluguel, comissão detalhada, cenários informados pelo usuário).
    ``custos_informados`` reflete a composição única; o detalhamento legado de custos é recalculado a partir dela."""
    from sqlalchemy.orm import object_session
    from sqlalchemy.orm.exc import UnmappedInstanceError
    from .viability import verdict_finance
    try:
        db = object_session(prop)
    except UnmappedInstanceError:
        db = None   # objeto não persistido (testes com dublês): parâmetros do catálogo indisponíveis, usa os padrões declarados
    harmonized = verdict_finance(db, prop)
    legacy_breakdown = result.get("custos") or {}
    breakdown = {key: harmonized["custos"].get(key, Decimal("0")) for key in legacy_breakdown}
    breakdown.update({k: v for k, v in harmonized["custos"].items() if k not in breakdown})
    result.update({k: v for k, v in harmonized.items() if k != "custos"})
    result["custos"] = breakdown
    informed = {k: False for k in legacy_breakdown}
    for item in harmonized["composicao_custos"]:
        key = _legacy_cost_key(item["chave"])
        informed[key] = informed.get(key, False) or harmonized["custos_status"].get(item["chave"]) in ("INFORMADO", "ESTIMADO", "NAO_APLICAVEL")
    result["custos_informados"] = informed
    result["outros_custos"], result["dividas"], result["desocupacao"] = breakdown.get("outros"), breakdown.get("debitos"), breakdown.get("desocupacao")
    result["custos_informados"]["valor_mercado"] = harmonized["valor_mercado"] is not None
    result["custos_informados"]["aluguel_mensal"] = result.get("aluguel_mensal") is not None
    total = harmonized["custo_total"]
    rent = result.get("aluguel_mensal")
    result["yield_mensal"] = rent / total if rent is not None and total else None
    result["yield_anual"] = rent * Decimal("12") / total if rent is not None and total else None
    result["preco_m2"] = harmonized["valor_mercado"] / Decimal(str(prop.area_m2)) if harmonized["valor_mercado"] is not None and prop.area_m2 else None
    result["roi_estimado_percentual"] = harmonized["margem_percentual"]
    # Cenários do usuário: mesma composição, mesmo IR e mesmo preço máximo (parâmetros dele preservados em "premissas").
    if harmonized.get("cenarios_usuario"):
        result["cenarios"] = harmonized["cenarios_usuario"]
    # Cenário BASE automático (sem cenários do usuário) passa a refletir o mesmo cálculo.
    cenarios = result.get("cenarios") or []
    if cenarios and cenarios[0].get("cenario") == "BASE" and "observacao" in (cenarios[0].get("premissas") or {}):
        cenarios[0].update({"custo_total": total, "valor_mercado": harmonized["valor_mercado"], "resultado_liquido": harmonized["resultado_liquido"],
                            "margem_liquida": harmonized["margem_liquida"], "roi_operacao": harmonized["roi_operacao"], "pendencias": harmonized["pendencias"],
                            "premissas": {**cenarios[0]["premissas"], "valor_venda": harmonized["valor_mercado"]}})
    return result


def _legacy_cost_key(item_key: str) -> str:
    from .viability import _CHAVE_LEGADA
    return _CHAVE_LEGADA.get(item_key, "outros")



def record_event(db: Session, prop: models.Property, event_type: str, aggregate_type: str, aggregate_id: int | None, payload: dict, domains: list[str]):
    event = models.DomainEvent(property_id=prop.id, event_type=event_type, aggregate_type=aggregate_type, aggregate_id=aggregate_id, payload=payload, affected_domains=domains)
    db.add(event); db.flush(); return event


def record_history(db: Session, prop: models.Property, entity_type: str, entity_id: int, action: str, before: dict | None, after: dict | None, event_id: int | None = None, evidence_id: int | None = None):
    db.add(models.EntityHistory(property_id=prop.id, entity_type=entity_type, entity_id=entity_id, action=action, before_data=before, after_data=after, cause_event_id=event_id, evidence_id=evidence_id))


def impacted_domains(event_type: str) -> list[str]:
    return {"DOCUMENTO_ADICIONADO": ["documental", "juridico", "checklist"], "COMPARAVEL_ADICIONADO": ["mercado", "financeiro", "checklist"], "DIVIDA_ADICIONADA": ["financeiro", "checklist"], "PROCESSO_ADICIONADO": ["juridico", "checklist"], "OCUPACAO_ATUALIZADA": ["desocupacao", "financeiro", "checklist"]}.get(event_type, ["documental", "financeiro", "juridico", "mercado", "checklist"])


def create_analysis(db: Session, prop: models.Property, scope: str, domains: list[str], evidence_ids: list[int], changes: str, agents: list[str]):
    # Próxima versão calculada direto no banco (a coleção prop.analyses pode estar
    # desatualizada dentro da mesma sessão, gerando versões repetidas na reanálise
    # incremental). Preserva o contrato: 1ª análise = v1, 2ª = v2, incremental.
    last_version = db.scalars(
        select(models.Analysis.version)
        .where(models.Analysis.property_id == prop.id)
        .order_by(models.Analysis.version.desc())
    ).first()
    version = (last_version or 0) + 1
    analysis = models.Analysis(property_id=prop.id, version=version, scope=scope, affected_domains=domains, agents_executed=agents, evidence_ids=evidence_ids, changes=changes)
    db.add(analysis); db.flush(); return analysis


def recalculate_risks(db: Session, prop: models.Property, analysis_version: int):
    # Usa a execução do Checklist da própria versão (fonte de verdade no banco via
    # db), igual ao create_verdict. Antes usava latest_execution(prop), que lê a
    # relationship em memória e pode estar stale: create_execution insere a nova
    # execução por FK e não a anexa à coleção já carregada, fazendo o Risk Engine
    # avaliar uma execução antiga. Reutiliza a seleção da Task 73 (sem nova
    # estratégia nem duplicar a consulta).
    execution = execution_for_version(prop, analysis_version, db=db)
    candidates = RiskEngine().evaluate(
        property_id=prop.id,
        checklist_results=execution.results if execution else [],
    )
    persisted: list[models.Risk] = []
    for candidate in candidates:
        risk = models.Risk(
            property_id=prop.id,
            category=candidate.domain,
            description=f"[{candidate.risk_key}] {candidate.title}: {candidate.description}",
            severity=candidate.severity,
            status=candidate.status,
            impact=candidate.impact,
            confidence=candidate.confidence,
            origin=f"{candidate.origin}:{candidate.risk_key}",
            evidence_id=candidate.evidence_ids[0] if candidate.evidence_ids else None,
            analysis_version=analysis_version,
        )
        db.add(risk)
        persisted.append(risk)
    db.flush()
    return persisted


def build_verdict_decision(db: Session, prop: models.Property, analysis_version: int, evidence_ids: list[int] | None, automated_analysis_available: bool | None = None):
    """Constrói a VerdictDecision determinística de uma versão, sem persistir.

    Fonte de verdade: a ChecklistExecution da própria analysis_version (consultada
    no banco via db) e os Risks daquela versão. Não usa LLM. Extraído para poder
    ser reutilizado tanto pela criação (create_verdict) quanto pela reconciliação
    histórica idempotente (reconcile_verdict), sem duplicar a regra.
    """
    execution = execution_for_version(prop, analysis_version, db=db)
    risks = list(db.scalars(select(models.Risk).where(models.Risk.property_id == prop.id, models.Risk.analysis_version == analysis_version)).all())
    return VerdictEngine().evaluate(
        property_id=prop.id,
        analysis_version=analysis_version,
        risks=risks,
        checklist_results=execution.results if execution else [],
        evidence_ids=evidence_ids or [],
        financial=serialize(build_finance(prop)),
        automated_analysis_available=automated_analysis_available,
    )


def create_verdict(db: Session, prop: models.Property, analysis: models.Analysis, synthesis: dict | None = None, automated_analysis_available: bool | None = None):
    # Usa a execução do Checklist correspondente à versão desta análise, para o
    # Veredito não ser contaminado por uma execução de outra versão. Passamos `db`
    # para que a seleção consulte o banco (fonte de verdade) e encontre a execução
    # recém-criada no mesmo request, mesmo que a relationship esteja desatualizada.
    # ``automated_analysis_available``: a leitura automática dos documentos rodou? Só informa os
    # fundamentos do veredito (nunca é tratada como inviabilidade financeira).
    decision = build_verdict_decision(db, prop, analysis.version, analysis.evidence_ids, automated_analysis_available)
    verdict = models.Verdict(**decision.to_dict())
    db.add(verdict); db.flush(); return verdict


def resolve_cited_chunk(db: Session, raw_chunk_ids, property_id: int, allowed_chunk_ids=None):
    """Resolve o ``chunk_id`` citado pelo LLM — que é entrada NÃO CONFIÁVEL — com isolamento por imóvel.

    Só devolve (chunk, versão) se o chunk pertence a um documento DO MESMO imóvel e, quando o conjunto
    recuperado pelo RAG é conhecido, se foi de fato recuperado para esta análise. Um chunk de outro
    imóvel (alucinação ou prompt injection) é descartado: nunca vira Evidence nem entra em
    ``documents_considered``. Retorna ``(None, None)`` quando a citação não é válida.
    """
    for chunk_id in valid_chunk_ids(raw_chunk_ids):
        if allowed_chunk_ids and chunk_id not in allowed_chunk_ids:
            continue
        chunk = db.get(models.DocumentChunk, chunk_id)
        if chunk is None:
            continue
        version = db.get(models.DocumentVersion, chunk.document_version_id)
        document = version.document if version is not None else None
        if document is None or document.property_id != property_id:
            continue
        return chunk, version
    return None, None


def is_unavailability_notice(result: dict, finding: dict) -> bool:
    """Finding de "ausência" produzido quando o agente NÃO executou (sem chave, orçamento, provider fora).

    Critério estrito: o agente declarou ``llm_used=False`` E o finding é ``kind="ausencia"`` sem chunk citado.
    Resultados sem a chave ``llm_used`` (legado/testes) são tratados como executados.
    """
    return result.get("llm_used", True) is False and finding.get("kind") == "ausencia" and not finding.get("chunk_ids")


# Itens que ``resolve_checklist_from_data`` responde por cálculo sobre dados cadastrados. A IA não os altera (v1.0.4):
# na 1ª execução real o agente marcou LANCE_MENOR_50_AVALIACAO como CONFIRMADO com lance de 60% da avaliação —
# "confirmou" os valores, não a pergunta. O cálculo determinístico é a fonte correta para esses itens.
DETERMINISTIC_CHECKLIST_KEYS = frozenset({"LANCE_MENOR_50_AVALIACAO", "PRAZO_DOIS_ANOS", "COMPARAVEIS_SUFFICIENTES"})


def resolve_checklist_from_data(db: Session, prop: models.Property, execution: models.ChecklistExecution | None) -> list[str]:
    """Resolve itens PENDENTES do checklist que os DADOS JÁ CADASTRADOS respondem sozinhos (sem IA).

    Só age quando os dados necessários existem; nunca supõe valor ausente e nunca sobrescreve item que
    já saiu de PENDENTE (decisão de agente ou do usuário prevalece). Retorna as chaves resolvidas.
    """
    if not execution:
        return []
    by_key = {result.item.canonical_key: result for result in execution.results if result.item is not None}
    resolved: list[str] = []

    def apply(key: str, state: str, answer: str) -> None:
        result = by_key.get(key)
        if result is None or result.state != "PENDENTE" or not result.applicable:
            return
        result.state = state
        result.answer = answer
        result.confidence = "MEDIA"
        result.interpretation = "Resolvido automaticamente a partir dos dados cadastrados (cálculo determinístico; não houve leitura de documento)."
        result.resolution_origin = "REGRA_DETERMINISTICA"
        resolved.append(key)

    auction = current_auction(prop)
    if auction is not None:
        segunda = auction.second_auction_value
        avaliacao = auction.appraisal_value
        if segunda not in (None, 0) and avaliacao not in (None, 0):
            ratio = Decimal(str(segunda)) / Decimal(str(avaliacao))
            texto = f"2º leilão por R$ {Decimal(str(segunda)):,.2f} sobre avaliação de R$ {Decimal(str(avaliacao)):,.2f} = {ratio * 100:.1f}% da avaliação.".replace(",", "X").replace(".", ",").replace("X", ".")
            if ratio < Decimal("0.5"):
                apply("LANCE_MENOR_50_AVALIACAO", "ATENCAO", "Sim. " + texto + " Abaixo de 50%: avaliar risco de questionamento por preço vil.")
            else:
                apply("LANCE_MENOR_50_AVALIACAO", "NAO_IDENTIFICADO", "Não. " + texto)
        prazo = (auction.financial_assumptions or {}).get("prazo_meses")
        if prazo not in (None, ""):
            meses = int(prazo)
            if meses >= 24:
                apply("PRAZO_DOIS_ANOS", "ATENCAO", f"Sim. Prazo projetado de {meses} meses até a venda (≥ 24 meses).")
            else:
                apply("PRAZO_DOIS_ANOS", "NAO_IDENTIFICADO", f"Não. Prazo projetado de {meses} meses até a venda (< 24 meses).")
    # Item 15 sem edital: as condições oficiais da venda (limites de responsabilidade informados nas premissas, com origem)
    # tornam o item INCONCLUSIVO com a regra descrita; só o documento das condições anexado o confirmaria.
    if auction is not None:
        caixa = (auction.financial_assumptions or {}).get("condicoes_caixa") or {}
        cond, trib = caixa.get("condominio_limite_pct_avaliacao"), caixa.get("tributos_limite_pct_avaliacao")
        result = by_key.get("RESPONSABILIDADE_DEBITOS")
        if (cond not in (None, "") or trib not in (None, "")) and result is not None and result.applicable and result.state == "PENDENTE":
            partes = []
            if cond not in (None, ""):
                partes.append(f"condomínio em atraso por conta do comprador até {Decimal(str(cond)) * 100:.0f}% da avaliação (excedente com o vendedor)")
            if trib not in (None, ""):
                partes.append(f"IPTU/tributos por conta do comprador se até {Decimal(str(trib)) * 100:.0f}% da avaliação (acima disso, com o vendedor)")
            origem = caixa.get("origem") or "origem não declarada"
            result.state = "EM_ANALISE"
            result.confidence = "MEDIA"
            result.interpretation = (f"INCONCLUSIVO: condições da venda informadas nas premissas ({origem}): " + "; ".join(partes)
                                     + ". Anexar o edital ou as condições oficiais da venda para confirmar.")
            resolved.append("RESPONSABILIDADE_DEBITOS")
    vendas = sum(1 for c in prop.comparables if str(c.kind or "").upper() == "VENDA")
    alugueis = sum(1 for c in prop.comparables if str(c.kind or "").upper() == "ALUGUEL")
    if vendas >= 7 and alugueis >= 7:
        # Só a resposta POSITIVA é conclusiva: poucos comparáveis cadastrados não provam que não existam.
        apply("COMPARAVEIS_SUFFICIENTES", "CONFIRMADO", f"Sim. {vendas} comparáveis de venda e {alugueis} de aluguel cadastrados.")
    if resolved:
        db.flush()
    return resolved


_AGENT_CATEGORY = {"documental": "DOCUMENTAL", "document_agent": "DOCUMENTAL", "document": "DOCUMENTAL",
                   "juridico": "JURIDICO", "jurídico": "JURIDICO", "legal": "JURIDICO", "legal_agent": "JURIDICO"}
# Origem quando a informação NÃO tem citação de documento válida (o snapshot que o agente recebe é cadastro ou cálculo).
_SOURCE_ORIGIN = {"cadastro": "CADASTRO", "calculo": "CALCULO", "inferencia": "INFERENCIA_IA", "documento": "INFERENCIA_IA"}
_AGENT_DEFAULT_ORIGIN = {"financeiro": "CALCULO", "mercado": "CALCULO"}


def locate_cited_chunk(db: Session, finding: dict, property_id: int, allowed_chunk_ids=None):
    """Chunk que contém o trecho literal citado (v1.0.4).

    O modelo às vezes cita o chunk_id errado com o trecho certo (1ª execução real: trecho do edital no chunk 3 citado
    como chunk 4; finding com chunk_ids [1, 3] e trecho do 3). Procura o trecho primeiro nos chunks citados e depois
    nos demais chunks recuperados PARA ESTA ANÁLISE — sempre do mesmo imóvel (``resolve_cited_chunk``). Exige ao menos
    um chunk citado válido do imóvel: finding que só cita chunk de outro imóvel continua descartado.
    Retorna ``(chunk, version)`` ou ``(None, None)``.
    """
    from .citations import excerpt_in_text
    cited = valid_chunk_ids(finding.get("chunk_ids", []))
    first = None
    for chunk_id in cited:
        chunk, version = resolve_cited_chunk(db, [chunk_id], property_id, allowed_chunk_ids)
        if chunk is None:
            continue
        if first is None:
            first = (chunk, version)
        excerpt = finding.get("evidence_excerpt")
        if not excerpt or excerpt_in_text(excerpt, chunk.content):
            return chunk, version
    if first is None:
        return None, None
    excerpt = finding.get("evidence_excerpt")
    if excerpt and allowed_chunk_ids:
        for chunk_id in sorted(set(allowed_chunk_ids) - set(cited)):
            chunk, version = resolve_cited_chunk(db, [chunk_id], property_id, allowed_chunk_ids)
            if chunk is not None and excerpt_in_text(excerpt, chunk.content):
                return chunk, version
    return first


def checklist_forbidden_texts(execution: models.ChecklistExecution | None) -> list[str]:
    """Perguntas do checklist: nunca são trecho literal de documento."""
    if not execution:
        return []
    return [result.item.question for result in execution.results if result.item is not None and result.item.question]


def classify_finding_source(db: Session, prop: models.Property, agent_name: str, finding: dict, allowed_chunk_ids, forbidden: list[str]):
    """Decide a ORIGEM da informação e a força da citação, sem confiar no que o modelo declarou.

    Retorna ``(origin, chunk, version, assessment)``. Só há origem DOCUMENTO quando o chunk citado é do imóvel,
    foi recuperado para esta análise e a citação é FORTE ou MODERADA (ver app/citations.py). Citação fraca ou
    inválida nunca é apresentada como prova: a afirmação fica registrada como inferência (com a força avaliada),
    e dados do snapshot (cadastro/cálculo) ficam com a sua origem real, sem documento.
    """
    from .citations import assess_citation
    statement = finding.get("statement") or finding.get("descricao") or ""
    declared = str(finding.get("source") or "").lower()
    chunk, version = locate_cited_chunk(db, finding, prop.id, allowed_chunk_ids)
    assessment = None
    if chunk is not None and version is not None and declared not in ("cadastro", "calculo"):
        assessment = assess_citation(statement, chunk.content, finding.get("evidence_excerpt"), forbidden)
        if assessment.is_proof:
            return "DOCUMENTO", chunk, version, assessment
    if declared in _SOURCE_ORIGIN:
        origin = _SOURCE_ORIGIN[declared]
    elif finding.get("kind") in ("interpretacao", "hipotese"):
        origin = "INFERENCIA_IA"
    else:
        origin = _AGENT_DEFAULT_ORIGIN.get(agent_name.lower(), "INFERENCIA_IA")
    return origin, None, None, assessment


def _rejected_statement_evidence(db: Session, prop: models.Property, analysis: models.Analysis, category: str, agent_name: str, review) -> models.Evidence:
    """Afirmação de agente que contraria a matrícula/cadastro (v1.0.7): fica registrada como inferência de BAIXA
    confiança com a regra aplicada e a afirmação original (auditoria), sem documento e sem mudar o checklist."""
    evidence = models.Evidence(property_id=prop.id, document_version_id=None, chunk_id=None, category=category, fact=review.statement,
                               interpretation=None, hypothesis=f"Afirmação do agente não aceita ({review.rule}): {review.rejected}"[:2000],
                               confidence="BAIXA", page=None, section=None, source_excerpt=None, origin="INFERENCIA_IA", strength=None, agent=agent_name)
    db.add(evidence); db.flush()
    db.add(models.EvidenceLink(evidence_id=evidence.id, target_type="Analysis", target_id=analysis.id, relation="MENCIONA"))
    return evidence


def persist_agent_findings(db: Session, prop: models.Property, analysis: models.Analysis, execution: models.ChecklistExecution, agent_results: list[dict], registry=None) -> list[int]:
    """Converte findings estruturados em evidências rastreáveis e atualiza o checklist da execução.

    v1.0.4: toda citação é validada contra o conteúdo do chunk (``classify_finding_source``). Evidência com
    documento só existe com citação FORTE/MODERADA e trecho literal da fonte; o restante fica com a origem real
    (CADASTRO, CALCULO ou INFERENCIA_IA), sem documento e sem "trecho literal". O checklist só muda de estado com
    evidência documental válida.

    v1.0.7: afirmações sobre ônus, áreas e titularidade são conferidas contra a cadeia registral (``registry``,
    ver app/registry_chain.py) e o cadastro; as que contrariam (ex.: "não possui ônus" com alienação fiduciária
    registrada, área total apresentada como privativa) viram inferência rejeitada. Itens NAO_APLICAVEL pela
    modalidade nunca são alterados por agente.
    """
    from .evidence import normalize_documentary_evidence
    from .registry_chain import review_statement
    evidence_ids: list[int] = []
    document_ids: set[int] = set()
    result_by_key = {result.item.canonical_key: result for result in execution.results} if execution else {}
    forbidden = checklist_forbidden_texts(execution)
    for result in agent_results:
        agent_name = result.get("agent", "IA")
        allowed = set(valid_chunk_ids(result.get("retrieved_chunk_ids") or []))
        if agent_name.lower() in {"checklist", "checklist_agent"}:
            evidence_ids.extend(persist_checklist_agent_findings(db, prop, analysis, execution, result.get("facts", []), allowed_chunk_ids=allowed))
            continue
        category = _AGENT_CATEGORY.get(agent_name.lower(), agent_name.upper())
        is_documental = category == "DOCUMENTAL"
        for finding in result.get("facts", []):
            statement = finding.get("statement") or finding.get("descricao")
            if not statement:
                continue
            if is_unavailability_notice(result, finding):
                # "LLM não configurada", orçamento atingido etc.: é um AVISO de que o agente não rodou,
                # não um fato sobre o imóvel. Nunca vira Evidence (nem conta para o veredito).
                continue
            review = review_statement(statement, registry, getattr(prop, "area_m2", None), getattr(prop, "private_area_m2", None))
            if review.statement:
                evidence_ids.append(_rejected_statement_evidence(db, prop, analysis, category, agent_name, review).id)
                continue
            if is_documental and not resolve_cited_chunk(db, finding.get("chunk_ids", []), prop.id, allowed)[0]:
                # Agente documental sem documento do imóvel citado: não há fato documental a registrar.
                continue
            origin, chunk, version, assessment = classify_finding_source(db, prop, agent_name, finding, allowed, forbidden)
            strength = assessment.strength if assessment else None
            if origin == "DOCUMENTO":
                evidence = normalize_documentary_evidence(db=db, property_id=prop.id, document_version_id=version.id, chunk_id=chunk.id, category=category, fact=statement, confidence=finding.get("confidence", "MEDIA"), page=chunk.page, section=chunk.section or finding.get("section"), source_excerpt=assessment.excerpt, target_type="Analysis", target_id=analysis.id, origin=origin, strength=strength, agent=agent_name)
                document_ids.add(version.document_id)
            else:
                kind = finding.get("kind")
                # Sem documento: nenhuma página/seção/trecho "literal" (não há fonte documental a apontar).
                evidence = models.Evidence(property_id=prop.id, document_version_id=None, chunk_id=None, category=category, fact=statement, interpretation=statement if kind == "interpretacao" else None, hypothesis=statement if kind == "hipotese" else None, confidence=finding.get("confidence", "MEDIA") if origin != "INFERENCIA_IA" else "BAIXA", page=None, section=None, source_excerpt=None, origin=origin, strength=strength, agent=agent_name)
                db.add(evidence); db.flush()
                db.add(models.EvidenceLink(evidence_id=evidence.id, target_type="Analysis", target_id=analysis.id, relation="SUSTENTA" if origin != "INFERENCIA_IA" else "MENCIONA"))
            evidence_ids.append(evidence.id)
            checklist_key = finding.get("checklist_key")
            if checklist_key and checklist_key in result_by_key and origin == "DOCUMENTO" and checklist_key not in DETERMINISTIC_CHECKLIST_KEYS and result_by_key[checklist_key].applicable is not False:
                checklist_result = result_by_key[checklist_key]
                new_state = finding.get("checklist_state") or checklist_result.state
                checklist_result.state = new_state
                checklist_result.answer = statement
                checklist_result.confidence = finding.get("confidence", checklist_result.confidence)
                checklist_result.interpretation = statement
                if new_state not in ("PENDENTE", "EM_ANALISE"):
                    checklist_result.resolution_origin = "DOCUMENTO"
                db.add(models.ChecklistEvidence(checklist_result_id=checklist_result.id, evidence_id=evidence.id))
    analysis.evidence_ids = sorted(set((analysis.evidence_ids or []) + evidence_ids))
    analysis.documents_considered = sorted(set((analysis.documents_considered or []) + list(document_ids)))
    db.flush()
    return evidence_ids


def resolve_checklist_from_registry(db: Session, execution, registry, evidence_by_kind: dict[str, list[int]], *, prop=None, analysis=None,
                                    evidence_by_fact: dict[int, int] | None = None, created_evidence: list[int] | None = None) -> list[str]:
    """Itens de SITUAÇÃO REGISTRAL que a cadeia registral comprova pelo trecho da matrícula (v2, sem IA).

    - CONSOLIDACAO_REGISTRADA: registro da alienação fiduciária E averbação da consolidação, ambos com trecho lido →
      CONFIRMADO, com as duas evidências vinculadas. Só a alienação, sem consolidação no texto lido → INCONCLUSIVO
      (o vendedor pode não ser o proprietário; nunca vira "sim").
    - Demais itens de situação registral e do procedimento de origem (01 a 05, 07, 08, 10, 11, 12, 16): regra
      ``evidencias-v1`` em ``checklist_evidence.resolve_registry_items`` (v1.0.11). Penhora/indisponibilidade só vira
      "sem restrição identificada" com a matrícula lida em sequência contínua de atos; nunca é garantia de inexistência.
    Só toca item aplicável ainda PENDENTE/INCONCLUSIVO; decisão de agente ou do usuário prevalece."""
    if not execution or registry is None or registry.is_empty():
        return []
    from .registry_chain import ALIENACAO_FIDUCIARIA, CONSOLIDACAO
    by_key = {r.item.canonical_key: r for r in execution.results if r.item is not None}
    resolved: list[str] = []

    def apply(key: str, state: str, answer: str, interpretation: str, evidence_ids: list[int], confidence: str = "MEDIA") -> None:
        result = by_key.get(key)
        if result is None or not result.applicable or result.state not in ("PENDENTE", "EM_ANALISE"):
            return
        result.state, result.answer, result.interpretation, result.confidence = state, answer, interpretation, confidence
        if state not in ("PENDENTE", "EM_ANALISE"):
            result.resolution_origin = "REGRA_DETERMINISTICA"
        for evidence_id in evidence_ids:
            db.add(models.ChecklistEvidence(checklist_result_id=result.id, evidence_id=evidence_id))
        resolved.append(key)

    af, cons = registry.fiduciary, registry.consolidation
    if af is not None and af.chunk_id is not None and cons is not None and cons.chunk_id is not None and cons.position > af.position:
        apply("CONSOLIDACAO_REGISTRADA", "CONFIRMADO",
              f"Sim. Alienação fiduciária registrada ({af.act or 'ato não identificado'}"
              + (f", credor {af.value}" if af.value else "") + f") e consolidação da propriedade averbada ({cons.act or 'ato não identificado'})"
              + (f" em nome de {cons.value}" if cons.value else "") + ".",
              "Lido da cadeia registral da matrícula (regra determinística, trechos vinculados). A consolidação não equivale a baixa "
              "da alienação nem prova ausência de outros ônus.",
              evidence_by_kind.get(ALIENACAO_FIDUCIARIA, []) + evidence_by_kind.get(CONSOLIDACAO, []))
    elif af is not None and af.chunk_id is not None and cons is None:
        apply("CONSOLIDACAO_REGISTRADA", "EM_ANALISE",
              "", f"INCONCLUSIVO: alienação fiduciária registrada ({af.act or 'ato não identificado'}), mas a averbação da consolidação "
              "não foi identificada no texto lido. Sem ela o vendedor pode não ser o proprietário: conferir a matrícula atualizada.",
              evidence_by_kind.get(ALIENACAO_FIDUCIARIA, []), confidence="BAIXA")
    if resolved:
        db.flush()
    if prop is not None:
        from .checklist_evidence import resolve_registry_items
        resolved += resolve_registry_items(db, prop, analysis, execution, registry, evidence_by_fact or {}, created_evidence)
    return resolved


def persist_registry_findings(db: Session, prop: models.Property, analysis: models.Analysis, registry, execution=None) -> list[int]:
    """Registra as conclusões determinísticas da cadeia registral (v1.0.7) como evidências da análise.

    Cada conclusão sobre titularidade, alienação fiduciária, consolidação, cancelamentos, ônus e áreas aponta para
    o trecho da matrícula que a sustenta (origem DOCUMENTO; força FORTE quando o trecho está literal no chunk).
    Conclusão sem trecho a citar (ex.: titularidade inconclusiva) fica como REGRA_DETERMINISTICA, sem documento.
    O cadastro nunca é alterado: divergências viram evidência."""
    if registry is None or registry.is_empty() or registry.document_version_id is None:
        return []
    from .citations import FORTE, MODERADA, ORIGEM_REGRA, excerpt_in_text
    from .evidence import normalize_documentary_evidence
    from .registry_chain import conclusions
    version = db.get(models.DocumentVersion, registry.document_version_id)
    if version is None or version.document is None or version.document.property_id != prop.id:
        return []
    evidence_ids: list[int] = []
    evidence_by_kind: dict[str, list[int]] = {}
    evidence_by_fact: dict[int, int] = {}
    for item in conclusions(registry, prop.area_m2, prop.private_area_m2):
        fact = item["fact"]
        if fact is not None and fact.chunk_id is not None:
            strength = FORTE if excerpt_in_text(fact.excerpt, registry.chunk_texts.get(fact.chunk_id, "")) else MODERADA
            evidence = normalize_documentary_evidence(db=db, property_id=prop.id, document_version_id=version.id, chunk_id=fact.chunk_id, category=item["category"], fact=item["text"],
                                                      confidence="ALTA" if strength == FORTE else "MEDIA", page=fact.page, section=fact.section, source_excerpt=fact.excerpt,
                                                      target_type="Analysis", target_id=analysis.id, origin="DOCUMENTO", strength=strength, agent="cadeia_registral")
        else:
            evidence = models.Evidence(property_id=prop.id, document_version_id=None, chunk_id=None, category=item["category"], fact=item["text"], confidence="MEDIA",
                                       page=None, section=None, source_excerpt=None, origin=ORIGEM_REGRA, strength=None, agent="cadeia_registral")
            db.add(evidence); db.flush()
            db.add(models.EvidenceLink(evidence_id=evidence.id, target_type="Analysis", target_id=analysis.id, relation="MENCIONA"))
        evidence_ids.append(evidence.id)
        # Só fatos com trecho da matrícula sustentam resposta de checklist (evidência DOCUMENTO).
        if fact is not None and fact.chunk_id is not None and not item["text"].startswith("Situação de ônus"):
            evidence_by_kind.setdefault(fact.kind, []).append(evidence.id)
            evidence_by_fact.setdefault(id(fact), evidence.id)
    analysis.evidence_ids = sorted(set((analysis.evidence_ids or []) + evidence_ids))
    analysis.documents_considered = sorted(set((analysis.documents_considered or []) + [version.document_id]))
    db.flush()
    created: list[int] = []
    resolve_checklist_from_registry(db, execution, registry, evidence_by_kind, prop=prop, analysis=analysis, evidence_by_fact=evidence_by_fact,
                                    created_evidence=created)
    if created:   # evidências de "não localizado" criadas pela regra do checklist também são da análise
        evidence_ids += created
        analysis.evidence_ids = sorted(set((analysis.evidence_ids or []) + created))
    return evidence_ids


def persist_checklist_agent_findings(db: Session, prop: models.Property, analysis: models.Analysis, execution: models.ChecklistExecution, facts: list[dict], allowed_chunk_ids=None) -> list[int]:
    """Valida e aplica somente findings do Checklist Agent em uma nova execução."""
    if not execution:
        return []
    results_by_key = {result.item.canonical_key: result for result in execution.results}
    forbidden = checklist_forbidden_texts(execution)
    evidence_ids: list[int] = []
    document_ids: set[int] = set()
    for finding in facts:
        checklist_key = finding.get("checklist_key")
        state = finding.get("checklist_state")
        statement = (finding.get("statement") or "").strip()
        confidence = finding.get("confidence", "MEDIA")
        if not checklist_key or checklist_key not in results_by_key or not state or not statement:
            continue
        if checklist_key in DETERMINISTIC_CHECKLIST_KEYS:
            continue   # respondido pelo cálculo sobre os dados cadastrados, nunca pela IA
        if state not in CHECKLIST_STATES or confidence not in CHECKLIST_CONFIDENCES:
            continue
        checklist_result = results_by_key[checklist_key]
        if state == "NAO_APLICAVEL" and checklist_result.applicable:
            continue
        if state != "NAO_APLICAVEL" and not checklist_result.applicable:
            continue
        chunk, version = locate_cited_chunk(db, finding, prop.id, allowed_chunk_ids)
        if not chunk or not version:
            continue
        # v1.0.4: o item só muda de estado com citação FORTE/MODERADA; a pergunta do checklist (ou qualquer outra)
        # nunca vale como trecho literal. Sem evidência suficiente o item permanece como está (pendente).
        from .citations import assess_citation
        assessment = assess_citation(statement, chunk.content, finding.get("evidence_excerpt"), forbidden)
        if not assessment.is_proof:
            # v1.0.7: houve tentativa com documento do imóvel, mas a citação não sustenta a resposta. O item fica
            # INCONCLUSIVO (estado EM_ANALISE) com a justificativa, sem evidência anexada e sem resposta aceita.
            if checklist_result.state == "PENDENTE" and state not in ("PENDENTE", "EM_ANALISE"):
                checklist_result.state = "EM_ANALISE"
                checklist_result.interpretation = (f"INCONCLUSIVO: o agente propôs {state}, mas a citação não sustenta a resposta "
                                                   f"(força {assessment.strength}). Requer leitura humana do documento.")
            continue
        document_ids.add(version.document_id)
        from .evidence import normalize_documentary_evidence
        evidence = normalize_documentary_evidence(
            db=db,
            property_id=prop.id,
            document_version_id=version.id,
            chunk_id=chunk.id,
            category="CHECKLIST",
            fact=statement,
            confidence=confidence,
            page=chunk.page,
            section=chunk.section or finding.get("section"),
            source_excerpt=assessment.excerpt,
            target_type="Analysis",
            target_id=analysis.id,
            origin="DOCUMENTO",
            strength=assessment.strength,
            agent="checklist",
        )
        evidence_ids.append(evidence.id)
        if state in ("PENDENTE", "EM_ANALISE") and checklist_result.state not in ("PENDENTE", "EM_ANALISE"):
            # Nunca devolve à pendência um item já resolvido (regra determinística, outro agente ou usuário):
            # a evidência fica vinculada, o estado e a resposta são preservados.
            db.add(models.ChecklistEvidence(checklist_result_id=checklist_result.id, evidence_id=evidence.id))
            continue
        checklist_result.state = state
        checklist_result.answer = statement
        checklist_result.confidence = confidence
        checklist_result.interpretation = statement if finding.get("kind") == "interpretacao" else checklist_result.interpretation
        checklist_result.risk = finding.get("risk") or checklist_result.risk
        # Origem da RESOLUÇÃO só quando o item sai de pendente; evidência de item que segue pendente fica só vinculada.
        if state not in ("PENDENTE", "EM_ANALISE"):
            checklist_result.resolution_origin = "DOCUMENTO"
        db.add(models.ChecklistEvidence(checklist_result_id=checklist_result.id, evidence_id=evidence.id))
    analysis.evidence_ids = sorted(set((analysis.evidence_ids or []) + evidence_ids))
    analysis.documents_considered = sorted(set((analysis.documents_considered or []) + list(document_ids)))
    db.flush()
    return evidence_ids


def persist_llm_runs(db: Session, prop: models.Property, analysis: models.Analysis, runs: list[dict]) -> list[models.LLMRun]:
    """Persiste exatamente um registro por chamada real ou tentativa rastreada."""
    from .ai.costs import calculate_cost, resolve_pricing
    persisted: list[models.LLMRun] = []
    for run in runs:
        provider = run.get("provider") or "desconhecido"
        model = run.get("model") or "desconhecido"
        pricing = resolve_pricing(db, provider, model)
        costs = calculate_cost(run.get("input_tokens"), run.get("output_tokens"), pricing)
        llm_run = models.LLMRun(property_id=prop.id, analysis_id=analysis.id if analysis else None, agent=run.get("agent", "desconhecido"), provider=provider, model=model, input_tokens=run.get("input_tokens"), output_tokens=run.get("output_tokens"), total_tokens=run.get("total_tokens"), input_cost=costs["input_cost"], output_cost=costs["output_cost"], total_cost=costs["total_cost"], input_price_per_1m=pricing.input_price_per_1m if pricing else None, output_price_per_1m=pricing.output_price_per_1m if pricing else None, retrieved_chunk_ids=run.get("retrieved_chunk_ids", []), duration_ms=run.get("duration_ms"), request_id=run.get("request_id"), status=run.get("status", "CONCLUIDO"), error_type=run.get("error_type"), error_message=run.get("error_message"))
        db.add(llm_run); persisted.append(llm_run)
    db.flush()
    return persisted


def aggregate_llm_usage(runs: list[models.LLMRun]) -> dict:
    input_tokens = sum((run.input_tokens or 0 for run in runs), 0)
    output_tokens = sum((run.output_tokens or 0 for run in runs), 0)
    total_cost = sum((run.total_cost or Decimal("0") for run in runs), Decimal("0"))
    known_input = any(run.input_tokens is not None for run in runs)
    known_output = any(run.output_tokens is not None for run in runs)
    return {"input_tokens": input_tokens if known_input else None, "output_tokens": output_tokens if known_output else None, "total_tokens": (input_tokens + output_tokens) if known_input and known_output else None, "total_cost": total_cost if any(run.total_cost is not None for run in runs) else None, "runs": len(runs), "successful_runs": len([run for run in runs if run.status == "CONCLUIDO"]), "error_runs": len([run for run in runs if run.status not in {"CONCLUIDO", "IGNORADO"}])}


def checklist_item_snapshot(item: models.ChecklistItem) -> dict:
    return serialize({"id": item.id, "canonical_key": item.canonical_key, "question": item.question, "description": item.description, "category": item.category, "domain": item.domain or [], "origin": item.origin, "priority": item.priority, "required": item.required, "applicable": item.applicable, "active": item.active, "version": item.version, "expected_evidence": item.expected_evidence or [], "potential_impact": item.potential_impact, "related_rules": item.related_rules or [], "agents": item.agents or [], "risk_categories": item.risk_categories or [], "created_at": item.created_at, "updated_at": item.updated_at})


def record_checklist_event(db: Session, item: models.ChecklistItem, event_type: str, payload: dict):
    event = models.DomainEvent(property_id=None, event_type=event_type, aggregate_type="ChecklistItem", aggregate_id=item.id, payload=payload, affected_domains=item.domain or ["CHECKLIST"])
    db.add(event); db.flush(); return event


def record_checklist_history(db: Session, item: models.ChecklistItem, action: str, before: dict | None, after: dict | None, event_id: int | None = None):
    db.add(models.EntityHistory(property_id=None, entity_type="ChecklistItem", entity_id=item.id, action=action, before_data=before, after_data=after, cause_event_id=event_id))


def record_global_event(db: Session, event_type: str, aggregate_type: str, aggregate_id: int | None, payload: dict, domains: list[str]):
    """Evento de domínio NÃO atrelado a um imóvel (ex.: leiloeiro/portal — TASK 75.2).
    property_id=None. NUNCA incluir segredos no payload."""
    event = models.DomainEvent(property_id=None, event_type=event_type, aggregate_type=aggregate_type, aggregate_id=aggregate_id, payload=payload, affected_domains=domains)
    db.add(event); db.flush(); return event


def record_global_history(db: Session, entity_type: str, entity_id: int, action: str, before: dict | None, after: dict | None, event_id: int | None = None):
    """Histórico de alteração NÃO atrelado a um imóvel (property_id=None). before/after
    NUNCA contêm segredos (ex.: credencial de portal → apenas has_secret)."""
    db.add(models.EntityHistory(property_id=None, entity_type=entity_type, entity_id=entity_id, action=action, before_data=before, after_data=after, cause_event_id=event_id))


def create_checklist_item(db: Session, data: dict) -> models.ChecklistItem:
    item = models.ChecklistItem(**data, version=1)
    db.add(item); db.flush()
    event = record_checklist_event(db, item, "CHECKLIST_REGRA_CRIADA", checklist_item_snapshot(item))
    record_checklist_history(db, item, "CREATE", None, checklist_item_snapshot(item), event.id)
    return item


def update_checklist_item(db: Session, item: models.ChecklistItem, changes: dict) -> models.ChecklistItem:
    before = checklist_item_snapshot(item)
    relevant = {key: value for key, value in changes.items() if value is not None}
    changed = any(getattr(item, key) != value for key, value in relevant.items())
    if not changed:
        return item
    for key, value in relevant.items():
        setattr(item, key, value)
    item.version += 1
    db.flush()
    event_type = "CHECKLIST_REGRA_ATIVADA" if changes.get("active") is True else ("CHECKLIST_REGRA_DESATIVADA" if changes.get("active") is False else "CHECKLIST_REGRA_ATUALIZADA")
    event = record_checklist_event(db, item, event_type, {"before": before, "after": checklist_item_snapshot(item)})
    record_checklist_history(db, item, "ACTIVATE" if event_type.endswith("ATIVADA") else ("DEACTIVATE" if event_type.endswith("DESATIVADA") else "UPDATE"), before, checklist_item_snapshot(item), event.id)
    return item


# Códigos de severidade de risco por "peso" para escolher o risco jurídico principal.
_RISK_SEVERITY_ORDER = {"CRITICA": 4, "ALTA": 3, "MEDIA": 2, "BAIXA": 1}


def juridical_overview(db: Session, prop: models.Property) -> dict[str, Any]:
    """Visão jurídica LEGÍVEL para o dossiê/veredito (determinística, sem LLM).

    Distingue explicitamente EVIDÊNCIA/CORRELAÇÃO/SITUAÇÃO: nunca apresenta uma
    hipótese como fato. A situação do imóvel permanece NÃO CONFIRMADA salvo
    confirmação manual (checklist CONFIRMADO). Impacto financeiro = NÃO QUANTIFICADO.
    """
    processos = list(prop.processes or [])
    relevantes = [p for p in processos if (p.correlation_level or "").upper() in {"ALTA", "MEDIA"}]

    execution = latest_execution(prop)
    pendencias: list[str] = []
    confirmados: list[str] = []
    if execution:
        for res in execution.results:
            item = res.item
            if item is None or str(item.category or "").upper() != "JURIDICO":
                continue
            estado = (res.state or "").upper()
            if estado in {"PENDENTE", "EM_ANALISE", "ATENCAO", "RISCO_IDENTIFICADO"}:
                pendencias.append(item.question)
            elif estado == "CONFIRMADO":
                confirmados.append(item.question)

    # Riscos jurídicos persistidos (categoria juridico).
    riscos = [r for r in (prop.risks or []) if str(r.category or "").lower() == "juridico"]
    risco_principal = None
    if riscos:
        risco_principal = max(riscos, key=lambda r: _RISK_SEVERITY_ORDER.get((r.severity or "").upper(), 0))

    # Correlação predominante entre os processos relevantes (maior nível observado).
    correlacao = "NAO_CONFIRMADA"
    for nivel in ("ALTA", "MEDIA", "BAIXA"):
        if any((p.correlation_level or "").upper() == nivel for p in processos):
            correlacao = nivel
            break

    return {
        "processos_encontrados": len(processos),
        "processos_relevantes": len(relevantes),
        "pendencias": pendencias,
        "confirmados": confirmados,
        "correlacao": correlacao,
        # A situação do imóvel só é CONFIRMADA por validação manual/documental.
        "situacao_imovel": "CONFIRMADA" if confirmados and not pendencias else "NAO_CONFIRMADA",
        "risco_principal": (
            {
                "descricao": risco_principal.description,
                "severidade": risco_principal.severity,
                "confianca": risco_principal.confidence,
                "evidencia_id": risco_principal.evidence_id,
            }
            if risco_principal is not None else None
        ),
        "impacto_financeiro": "NAO_QUANTIFICADO",
        "diligencia_recomendada": (
            "Validar matrícula atualizada e documentação processual."
            if pendencias or relevantes else None
        ),
    }


# ============================================================================
# PÓS-ARREMATAÇÃO — helpers de serviço (determinísticos, sem LLM).
# ============================================================================

# As 16 etapas operacionais do fluxo (SPEC §3). São SUGESTÕES configuráveis: cada
# imóvel pode marcar uma etapa como NAO_APLICAVEL (nem toda etapa é obrigatória).
POST_AUCTION_DEFAULT_STAGES: list[tuple[str, str]] = [
    ("ANALISE_DECISAO", "Análise e decisão de investimento"),
    ("ARREMATACAO", "Arrematação"),
    ("PAGAMENTO_LANCE_COMISSAO", "Pagamento do lance e comissão"),
    ("ITBI_TRIBUTOS", "Recolhimento de ITBI e tributos"),
    ("REGISTRO_AQUISICAO", "Registro da aquisição e atualização da matrícula"),
    ("IDENTIFICACAO_OCUPANTE", "Identificação e contato com o ocupante"),
    ("DESOCUPACAO_AMIGAVEL", "Tentativa de desocupação amigável"),
    ("NOTIFICACAO_EXTRAJUDICIAL", "Preparação e envio de notificação extrajudicial"),
    ("DESOCUPACAO_VOLUNTARIA", "Desocupação voluntária ou acordo"),
    ("CONTRATACAO_CONSULTORIA", "Contratação de consultoria (quando aplicável)"),
    ("ACAO_JUDICIAL_IMISSAO", "Ação judicial de imissão na posse"),
    ("REGISTRO_CUSTAS_PROCESSUAIS", "Registro de custas, honorários e despesas processuais"),
    ("IMISSAO_POSSE", "Imissão na posse e confirmação da entrega"),
    ("VISTORIA_REFORMA", "Vistoria, reforma e regularização complementar"),
    ("PREPARACAO_VENDA_LOCACAO", "Preparação para venda ou locação"),
    ("ENCERRAMENTO", "Encerramento operacional e consolidação do resultado"),
]


def get_post_auction(db: Session, property_id: int) -> "models.PostAuction | None":
    return db.scalar(select(models.PostAuction).where(models.PostAuction.property_id == property_id))


def seed_default_stages(db: Session, property_id: int) -> list["models.PostAuctionStage"]:
    """Cria as etapas padrão para um imóvel recém-ativado (idempotente: só cria as
    chaves ausentes, nunca sobrescreve etapas já existentes)."""
    existing = {s.stage_key for s in db.scalars(select(models.PostAuctionStage).where(models.PostAuctionStage.property_id == property_id)).all()}
    created: list[models.PostAuctionStage] = []
    for order, (key, title) in enumerate(POST_AUCTION_DEFAULT_STAGES):
        if key in existing:
            continue
        stage = models.PostAuctionStage(property_id=property_id, stage_key=key, title=title, sort_order=order, status="PENDENTE")
        db.add(stage)
        created.append(stage)
    db.flush()
    return created


def post_auction_cost_summary(db: Session, property_id: int) -> dict[str, Any]:
    """Consolidação financeira determinística do pós-arrematação.

    Preserva a distinção ESTIMATIVA x OBRIGAÇÃO x PAGO e NUNCA sobrescreve o
    financeiro histórico da análise (build_finance permanece a fonte da análise
    inicial). Considera apenas os custos pós-arrematação (tabela própria):
      - previsto_total   = soma dos planned_amount (exceto CANCELADO);
      - realizado_total  = soma dos actual_amount dos itens PAGOS;
      - pendente_total   = soma do que falta pagar (previsto de PREVISTO/PENDENTE/CONTESTADO
                           ainda não pago);
      - variacao         = realizado_total - previsto_total (só itens já pagos).
    Combina com o orçamento inicial congelado (PostAuction.initial_budget) e o
    custo total da análise para expor o custo acumulado do investimento.

    Lucro/ROI usam a MESMA definição do Financeiro (resultado líquido =
    valor de venda - custo de saída - custo total), lendo o custo de saída de
    build_finance. Assim o ROI do pós-arrematação é consistente com o roi_operacao
    do Financeiro quando ainda não há custos de execução lançados."""
    ZERO = Decimal("0")
    costs = db.scalars(select(models.PostAuctionCost).where(models.PostAuctionCost.property_id == property_id)).all()
    pa = get_post_auction(db, property_id)

    previsto_total = ZERO
    realizado_total = ZERO
    pendente_total = ZERO
    for c in costs:
        status = (c.status or "PREVISTO").upper()
        planned = c.planned_amount if c.planned_amount is not None else ZERO
        actual = c.actual_amount if c.actual_amount is not None else ZERO
        if status == "CANCELADO":
            continue
        if status != "CANCELADO":
            previsto_total += planned
        if status == "PAGO":
            realizado_total += actual
        else:
            # Ainda não pago: o que falta é o previsto (ou o realizado já lançado,
            # se maior) deste item; preserva a obrigação pendente.
            restante = planned - actual
            pendente_total += restante if restante > ZERO else ZERO

    initial_budget = pa.initial_budget if pa and pa.initial_budget is not None else None
    expected_sale = pa.expected_sale_value if pa and pa.expected_sale_value is not None else None

    # Custo total acumulado do investimento = base da análise (custo inicial, se
    # congelado) + realizado pós-arrematação. Não mistura com previsto para não
    # inflar o pago. Quando não há orçamento inicial, usa só o pós-arrematação.
    base = initial_budget if initial_budget is not None else ZERO
    custo_acumulado = base + realizado_total

    # Variação entre previsto e realizado (apenas itens já pagos têm realizado).
    variacao = realizado_total - previsto_total

    # Custo de saída da operação (corretagem + tributo da venda). REUSO do motor
    # determinístico: lido de build_finance (NÃO recalculado aqui), para que o
    # lucro/ROI do pós-arrematação usem a MESMA definição do Financeiro (resultado
    # líquido = V - custo_saida - custo_total), evitando ROIs divergentes para o
    # mesmo imóvel. build_finance permanece a fonte, intacto.
    custo_saida = ZERO
    prop = db.get(models.Property, property_id)
    if prop is not None:
        fin = build_finance(prop)
        cs = fin.get("custo_saida")
        if cs is not None:
            custo_saida = cs if isinstance(cs, Decimal) else Decimal(str(cs))

    lucro = None
    roi = None
    if expected_sale is not None and custo_acumulado > ZERO:
        # Alinhado ao Financeiro: lucro = venda - custo de saída - custo acumulado.
        lucro = expected_sale - custo_saida - custo_acumulado
        roi = lucro / custo_acumulado

    return {
        "ativado": pa is not None,
        "status": pa.status if pa else None,
        "orcamento_inicial": initial_budget,
        "valor_venda_estimado": expected_sale,
        "custo_saida_estimado": custo_saida,
        "previsto_total": previsto_total,
        "realizado_total": realizado_total,
        "pendente_total": pendente_total,
        "variacao_previsto_realizado": variacao,
        "custo_total_acumulado": custo_acumulado,
        "lucro_estimado": lucro,
        "roi_estimado": roi,
        "qtd_custos": len(costs),
    }


# ============================================================================
# DUE DILIGENCE INTEGRADA — serviço (determinístico; sem LLM). Reusa os aggregates
# existentes (PropertyRegistration, LegalProcess, Debt, Evidence, PropertyLocation)
# e a linha do tempo (record_event/record_history). A ausência de resultado NUNCA
# vira "sem risco" (SPEC §9). Integrações externas sem credencial => NAO_CONFIGURADO
# (nunca simula sucesso).
# ============================================================================

# Critérios do checklist de localização (SPEC §7.4). Lista canônica, extensível.
LOCATION_CHECKLIST_CRITERIA: tuple[tuple[str, str], ...] = (
    ("acesso_viario", "Acesso viário"),
    ("pavimentacao", "Pavimentação e condição aparente da rua"),
    ("transporte_publico", "Transporte público"),
    ("comercio_servicos", "Comércio e serviços"),
    ("escolas_saude", "Escolas e saúde"),
    ("infraestrutura_entorno", "Infraestrutura do entorno"),
    ("vizinhanca", "Características aparentes da vizinhança"),
    ("facilidade_acesso", "Facilidade de acesso"),
    ("atratividade_locacao", "Atratividade para locação"),
    ("atratividade_revenda", "Atratividade para revenda"),
    ("fatores_liquidez", "Fatores que possam afetar liquidez"),
)
_VALID_LOCATION_RATINGS = {"BOM", "REGULAR", "RUIM", "NAO_VERIFICADO"}


def get_due_diligence_front(db: Session, property_id: int, frente: str) -> "models.DueDiligenceFront | None":
    return db.scalar(
        select(models.DueDiligenceFront).where(
            models.DueDiligenceFront.property_id == property_id,
            models.DueDiligenceFront.frente == frente,
        )
    )


def upsert_due_diligence_front(
    db: Session,
    prop: "models.Property",
    frente: str,
    *,
    status: str,
    source: str | None = None,
    mode: str | None = None,
    summary: str | None = None,
    pendencias: list[str] | None = None,
    findings_count: int | None = None,
    consulted: bool = False,
    emit_event: bool = True,
) -> "models.DueDiligenceFront":
    """Cria/atualiza o estado de uma frente (idempotente por property+frente) e
    registra o evento/histórico na linha do tempo existente. Preserva o controle de
    revisão humana (não zera `reviewed` automaticamente)."""
    front = get_due_diligence_front(db, prop.id, frente)
    before = None
    if front is None:
        front = models.DueDiligenceFront(property_id=prop.id, frente=frente, status="NAO_INICIADO")
        db.add(front)
        db.flush()
    else:
        before = {"status": front.status, "findings_count": front.findings_count, "source": front.source}
    front.status = status
    if source is not None:
        front.source = source
    if mode is not None:
        front.mode = mode
    if summary is not None:
        front.summary = summary
    if pendencias is not None:
        front.pendencias = pendencias
    if findings_count is not None:
        front.findings_count = findings_count
    if consulted:
        front.last_consulted_at = datetime.utcnow()
    db.flush()
    if emit_event:
        after = {"status": front.status, "findings_count": front.findings_count, "source": front.source}
        event = record_event(db, prop, "DILIGENCIA_FRENTE_ATUALIZADA", "DueDiligenceFront", front.id,
                             {"frente": frente, "status": status}, ["documental", "juridico", "financeiro", "checklist"])
        record_history(db, prop, "DueDiligenceFront", front.id, "UPDATE" if before else "CREATE", before, after, event.id)
    return front


def get_property_location(db: Session, property_id: int) -> "models.PropertyLocation | None":
    return db.scalar(select(models.PropertyLocation).where(models.PropertyLocation.property_id == property_id))


def ensure_property_location(db: Session, prop: "models.Property") -> "models.PropertyLocation":
    loc = get_property_location(db, prop.id)
    if loc is None:
        loc = models.PropertyLocation(property_id=prop.id)
        db.add(loc)
        db.flush()
    return loc


def _full_address(prop: "models.Property") -> str:
    parts = [prop.address, prop.neighborhood, prop.city, prop.state]
    return ", ".join(p for p in parts if p)


def location_out(db: Session, prop: "models.Property") -> dict[str, Any]:
    """Visão da frente Localização (coordenadas, links, checklist, status de integração)."""
    from .geocoding_client import maps_link, street_view_link
    loc = get_property_location(db, prop.id)
    address = _full_address(prop)
    # Links externos SEMPRE disponíveis (não dependem de API key).
    lat = float(loc.latitude) if loc and loc.latitude is not None else None
    lng = float(loc.longitude) if loc and loc.longitude is not None else None
    maps_url = (loc.maps_url if loc and loc.maps_url else None) or maps_link(address=address, latitude=lat, longitude=lng)
    sv_url = (loc.street_view_url if loc and loc.street_view_url else None) or street_view_link(address=address, latitude=lat, longitude=lng)
    integration = "CONFIGURADO" if settings.google_maps_api_key else "NAO_CONFIGURADO"
    checklist = dict(loc.location_checklist) if loc and loc.location_checklist else {}
    criteria = [
        {"key": key, "label": label, "rating": checklist.get(key, "NAO_VERIFICADO")}
        for key, label in LOCATION_CHECKLIST_CRITERIA
    ]
    return {
        "property_id": prop.id,
        "endereco": address,
        "normalized_address": loc.normalized_address if loc else None,
        "latitude": lat,
        "longitude": lng,
        "geocode_precision": loc.geocode_precision if loc else None,
        "geocode_source": loc.geocode_source if loc else None,
        "geocoded_at": loc.geocoded_at if loc else None,
        "coordinates_confirmed": bool(loc.coordinates_confirmed) if loc else False,
        "maps_url": maps_url,
        "street_view_url": sv_url,
        "location_checklist": criteria,
        "observations": loc.observations if loc else None,
        "inspected_at": loc.inspected_at if loc else None,
        "integracao_maps": integration,
    }


def validate_location_checklist(checklist: dict[str, str] | None) -> dict[str, str]:
    """Mantém só critérios conhecidos e ratings válidos (defensivo)."""
    if not checklist:
        return {}
    known = {key for key, _ in LOCATION_CHECKLIST_CRITERIA}
    return {k: v for k, v in checklist.items() if k in known and v in _VALID_LOCATION_RATINGS}


def _front_summary_matricula(db: Session, prop: "models.Property") -> dict[str, Any]:
    """Resumo determinístico da frente Matrícula/ônus a partir do que já existe
    (PropertyRegistration + Evidences categoria MATRICULA/JURIDICO vinculadas)."""
    registration = db.scalar(
        select(models.PropertyRegistration)
        .where(models.PropertyRegistration.property_id == prop.id)
        .order_by(models.PropertyRegistration.created_at.desc())
    )
    front = get_due_diligence_front(db, prop.id, "MATRICULA")
    if registration is None:
        status = front.status if front else "NAO_INICIADO"
        return {"frente": "MATRICULA", "status": status if front else "NAO_INICIADO",
                "titular": None, "matricula": None, "fonte": "Registro de Imóveis (RI Digital) — importação manual" if settings.registro_imoveis_base_url is None else None,
                "integracao": "NAO_CONFIGURADO" if settings.registro_imoveis_base_url is None else "CONFIGURADO",
                "ultima_consulta": front.last_consulted_at if front else None,
                "pendencias": ["Matrícula atualizada não importada/consultada."],
                "achados": 0, "revisado": bool(front.reviewed) if front else False}
    from .registry_timeline import holder_summary
    holder = holder_summary(db, prop.id, registration.holder)
    return {"frente": "MATRICULA",
            "status": front.status if front else "CONSULTADO",
            # Auditoria v6: titular atual pela sequência de atos; o gravado no cadastro só vale quando não há cadeia legível.
            "titular": holder["titular_atual"] or (None if holder["divergencia_cadastro"] else registration.holder),
            "titularidade": holder,
            "matricula": registration.registration_number,
            "cartorio": registration.registry_office,
            "comarca": registration.comarca,
            "integracao": "NAO_CONFIGURADO" if settings.registro_imoveis_base_url is None else "CONFIGURADO",
            "ultima_consulta": (front.last_consulted_at if front else None) or registration.created_at,
            "pendencias": (front.pendencias if front and front.pendencias else []),
            "achados": 1, "revisado": bool(front.reviewed) if front else False}


def _front_summary_judicial(db: Session, prop: "models.Property") -> dict[str, Any]:
    processes = db.scalars(select(models.LegalProcess).where(models.LegalProcess.property_id == prop.id)).all()
    relevantes = [p for p in processes if (p.correlation_level or "").upper() in {"ALTA", "MEDIA"}]
    homonimos = [p for p in processes if (p.correlation_level or "").upper() == "BAIXA"]
    front = get_due_diligence_front(db, prop.id, "JUDICIAL")
    integ = "CONFIGURADO"  # Judicial API já integrada (consumidor HTTP)
    status = front.status if front else ("CONSULTADO" if processes else "NAO_INICIADO")
    pend = list(front.pendencias) if front and front.pendencias else []
    if homonimos:
        pend.append(f"{len(homonimos)} processo(s) com correlação BAIXA (possível homônimo) — revisar.")
    return {"frente": "JUDICIAL", "status": status, "integracao": integ,
            "processos": len(processes), "relevantes": len(relevantes), "homonimos": len(homonimos),
            "ultima_consulta": front.last_consulted_at if front else None,
            "pendencias": pend, "achados": len(processes),
            "revisado": bool(front.reviewed) if front else False}


def _front_summary_prefeitura(db: Session, prop: "models.Property") -> dict[str, Any]:
    """Frente Prefeitura/IPTU. O valor vem da MESMA leitura do Financeiro (``viability.debt_exposure``, linha de IPTU e tributos:
    cadastro legado + Central de Débitos, deduplicados, com a regra única de status). Sem registro nem consulta, quantidade e
    total são ``None`` (desconhecido), nunca zero."""
    from .debts_service import (MUNICIPAL_COM_DEBITO as DD_DEBITO_COM_DEBITO, MUNICIPAL_NAO_CONSULTADO, MUNICIPAL_SEM_OCORRENCIA as DD_DEBITO_SEM_OCORRENCIA,
                                MUNICIPAL_TYPE_NAMES, municipal_debt_state, municipal_type_names)
    from .viability import FONTE_CONFIRMADO, debt_exposure
    exposure = debt_exposure(db, prop).get("tributos_atraso") or {}
    # Missão 1: o estado vem do MESMO cálculo anexado à linha do Financeiro (fonte única); só recalcula se a linha não o trouxe.
    state = exposure.get("situacao_municipal") or municipal_debt_state(db, prop, exposure)
    estado = state["estado"]
    total = exposure.get("valor")
    front = get_due_diligence_front(db, prop.id, "PREFEITURA")
    integ = "NAO_CONFIGURADO" if settings.prefeitura_api_base_url is None else "CONFIGURADO"
    pend = list(front.pendencias) if front and front.pendencias else []
    # Consulta parcial nunca vira conclusão completa: o resultado de um tipo não vale para os outros.
    if estado != MUNICIPAL_NAO_CONSULTADO and state.get("tipos_pendentes"):
        pend.append("Falta apurar: " + municipal_type_names(state["tipos_pendentes"]) + ". O resultado de um tipo não vale para os outros"
                    + (" (o total em aberto é o mínimo conhecido)." if estado == DD_DEBITO_COM_DEBITO else "."))
    componentes = exposure.get("componentes") or []
    nao_confirmados = [c for c in componentes if str(c.get("status") or "").upper() != "CONFIRMADO"]
    if nao_confirmados:
        pend.append(f"{len(nao_confirmados)} débito(s) municipal(is) não confirmado(s) na fonte.")
    if exposure.get("contestados"):
        pend.append(f"{exposure['contestados']} débito(s) municipal(is) contestado(s): confirme o desfecho da contestação.")
    if exposure.get("sem_valor"):
        pend.append(f"{exposure['sem_valor']} débito(s) municipal(is) registrado(s) sem valor: informe o valor consultado.")
    for code in state["contradicoes"]:   # por tipo: consulta de taxa sem ocorrência não contradiz IPTU em aberto
        nome = MUNICIPAL_TYPE_NAMES.get(code, "débito municipal")
        pend.append(f"A consulta mais recente de {nome} não encontrou débito, mas há débito de {nome} registrado antes dela: confira e dê "
                    "baixa se já foi pago.")
    estimativa = exposure.get("estimativa")
    registros = exposure.get("registros") or 0
    status = front.status if front else ("CONSULTADO" if estado in (DD_DEBITO_COM_DEBITO, DD_DEBITO_SEM_OCORRENCIA) else "NAO_INICIADO")
    # Selo da frente: "Consultado" só com todos os tipos relevantes apurados; consulta parcial aparece como concluída com pendências.
    if status == "CONSULTADO" and not state.get("cobertura_completa"):
        status = "CONCLUIDO_COM_PENDENCIAS"
    return {"frente": "PREFEITURA", "status": status, "integracao": integ,
            "estado_debito": estado,
            "debitos_municipais": registros if estado == DD_DEBITO_COM_DEBITO else (0 if estado == DD_DEBITO_SEM_OCORRENCIA else None),
            "total_em_aberto": total if estado == DD_DEBITO_COM_DEBITO else (Decimal("0") if estado == DD_DEBITO_SEM_OCORRENCIA else None),
            "debito_confirmado": exposure.get("fonte") == FONTE_CONFIRMADO if total is not None else None,
            "origem_valor": exposure.get("origem") if total is not None else None,
            "estimativa": ({"valor": estimativa.get("base"), "origem": estimativa.get("origem")} if estimativa and total is None else None),
            # Origem da informação (revisão da PR #12): consultas registradas por tipo e registros encerrados (que não são consulta).
            "consultas_por_tipo": state["consultas"], "registros_encerrados": state["encerrados"],
            # Missão 1: situação por tipo relevante (IPTU, taxa, dívida ativa) e o que falta apurar.
            "situacao_por_tipo": [{k: v for k, v in t.items()} for t in state["por_tipo"].values()],
            "tipos_pendentes": state["tipos_pendentes"], "cobertura_completa": state["cobertura_completa"],
            "ultima_consulta": front.last_consulted_at if front else None,
            "pendencias": pend, "achados": registros if estado == DD_DEBITO_COM_DEBITO else 0,
            "revisado": bool(front.reviewed) if front else False}


def _front_summary_localizacao(db: Session, prop: "models.Property") -> dict[str, Any]:
    loc = get_property_location(db, prop.id)
    front = get_due_diligence_front(db, prop.id, "LOCALIZACAO")
    integ = "CONFIGURADO" if settings.google_maps_api_key else "NAO_CONFIGURADO"
    geocoded = bool(loc and loc.latitude is not None and loc.longitude is not None)
    confirmed = bool(loc and loc.coordinates_confirmed)
    pend = list(front.pendencias) if front and front.pendencias else []
    if not geocoded:
        pend.append("Coordenadas não geocodificadas/confirmadas.")
    elif not confirmed:
        pend.append("Ponto no mapa ainda não confirmado como a unidade.")
    status = front.status if front else ("CONSULTADO" if geocoded else "NAO_INICIADO")
    return {"frente": "LOCALIZACAO", "status": status, "integracao": integ,
            "geocodificado": geocoded, "coordenadas_confirmadas": confirmed,
            "ultima_consulta": (front.last_consulted_at if front else None) or (loc.geocoded_at if loc else None),
            "pendencias": pend, "achados": 1 if geocoded else 0,
            "revisado": bool(front.reviewed) if front else False}


def due_diligence_overview(db: Session, prop: "models.Property") -> dict[str, Any]:
    """Visão consolidada das 4 frentes (orquestrador). Reusa os aggregates; não
    dispara consultas (só leitura). Expõe status, fonte, achados e pendências por
    frente, para o dossiê distinguir consultado × sem ocorrência × não consultado ×
    não configurado × falhou × necessita revisão."""
    return {
        "property_id": prop.id,
        "frentes": {
            "MATRICULA": _front_summary_matricula(db, prop),
            "JUDICIAL": _front_summary_judicial(db, prop),
            "PREFEITURA": _front_summary_prefeitura(db, prop),
            "LOCALIZACAO": _front_summary_localizacao(db, prop),
        },
        "localizacao": location_out(db, prop),
    }


# Mapa frente → canonical_key do Checklist Mestre que recebe a diligência pendente.
# Reutiliza itens existentes (checklist.py). Nunca cria conclusão jurídica.
_DD_CHECKLIST_KEYS = {
    "MATRICULA": "CONSOLIDACAO_REGISTRADA",     # registros/averbações da matrícula
    "JUDICIAL": "ACAO_QUESTIONAMENTO",          # ações que questionam o leilão/execução
    "PREFEITURA": "RESPONSABILIDADE_DEBITOS",   # IPTU/condomínio em atraso
    "LOCALIZACAO": "REGIAO_SERVICOS",           # região/serviços/acesso
}
_DD_CHECKLIST_MANUAL_STATES = {"CONFIRMADO", "NAO_APLICAVEL", "RISCO_IDENTIFICADO"}


def reflect_due_diligence_signals(db: Session, prop: "models.Property", frente: str, pendencias: list[str], evidence: "models.Evidence | None" = None) -> bool:
    """Reflete uma pendência de due diligence como NECESSIDADE DE DILIGÊNCIA (ATENCAO)
    no item de checklist correspondente da execução CORRENTE — sem LLM e sem criar
    nova versão de análise. Reusa o padrão do judicial_integration (nunca CONFIRMADO;
    preserva estados manuais). A ausência de resultado não vira "sem risco".

    Retorna True se marcou o item (para o chamador acionar recálculo de risco/veredito
    da versão corrente, se desejar)."""
    if not pendencias:
        return False
    target_key = _DD_CHECKLIST_KEYS.get(frente)
    if not target_key:
        return False
    execution = latest_execution(prop)
    if execution is None:
        return False
    for res in execution.results:
        item = res.item
        if item is None or item.canonical_key != target_key:
            continue
        if res.state in _DD_CHECKLIST_MANUAL_STATES:
            return False
        res.state = "ATENCAO"
        res.risk = "; ".join(pendencias)[:2000]
        if not (res.answer or "").strip():
            res.answer = "Diligência recomendada a partir da investigação de due diligence."
        db.flush()
        if evidence is not None:
            exists = db.scalar(
                select(models.ChecklistEvidence).where(
                    models.ChecklistEvidence.checklist_result_id == res.id,
                    models.ChecklistEvidence.evidence_id == evidence.id,
                )
            )
            if exists is None:
                db.add(models.ChecklistEvidence(checklist_result_id=res.id, evidence_id=evidence.id))
                db.flush()
        return True
    return False
