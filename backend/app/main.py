from typing import Literal
from datetime import date, datetime
from decimal import Decimal
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import inspect as sa_inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from .config import settings
from .database import get_db
from .logging_config import configure_logging, get_logger
from . import modality_rules, models, schemas, secrets_crypto
from .parameters import parameter_snapshot
from .ai.agents import ChecklistAgent, DocumentAgent, FinancialAgent, LegalAgent, MarketAgent
from .ai.gateway import build_gateway, sanitize_error
from .ai.analysis_status import consolidate_status, is_running as is_analysis_running, runs_for_status
from .ai.orchestrator import AnalysisOrchestrator
from .documents.pipeline import DocumentPipeline
from .documents.readiness import property_documents_summary, version_processing
from .extraction import extract_document, persist_extraction
from .incremental import IncrementalAnalysisService
from .judicial_client import JudicialApiError, JudicialApiUnavailable
from .judicial_integration import JudicialIntegrationService
from .market import calculate_market
from .rag.service import RAGService
from .rag.retriever import RetrieverFilters
from . import legal_service
from .checklist import (EVIDENCE_TYPE_LABELS, RESULT_LABELS, RESULTADO_CONFIRMADO, RESULTADO_NAO_APLICAVEL, checklist_outcome, evidence_type,
                        standard_justification, standard_status)
from .services import (aggregate_llm_usage, build_finance, current_auction, checklist_item_snapshot, create_analysis, create_checklist_item, create_execution, create_verdict, ensure_checklist_master, impacted_domains, juridical_overview, latest_execution, latest_occupancy, persist_agent_findings, persist_checklist_agent_findings, persist_llm_runs, recalculate_risks, record_event, record_history, record_checklist_event, record_checklist_history, record_global_event, record_global_history, serialize, update_checklist_item, get_post_auction, seed_default_stages, post_auction_cost_summary, due_diligence_overview, location_out, ensure_property_location, get_property_location, validate_location_checklist, upsert_due_diligence_front, get_due_diligence_front, reflect_due_diligence_signals)

from .https_guard import HttpsGuardMiddleware
from .privacy import redact_pii
from .locks import operation_lock
from .request_context import CorrelationIdMiddleware, get_correlation_id, public_error
from .security import security_gate
from .upload_security import read_limited, sanitize_filename, validate_upload

configure_logging()
log = get_logger("api")
# Segurança (default-deny): TODAS as rotas passam por ``security_gate`` — só /health e o
# login são públicos; o restante exige JWT + permissão (ver security.py).
app = FastAPI(title=settings.app_name, version="0.2.0", dependencies=[Depends(security_gate)])
app.add_middleware(HttpsGuardMiddleware)  # mais interno: respostas 426/HSTS também passam por CORS e X-Request-ID
app.add_middleware(CORSMiddleware, allow_origins=settings.cors_origins_list, allow_credentials=True, allow_methods=["*"], allow_headers=["*"])
app.add_middleware(CorrelationIdMiddleware)  # mais externo: todo response (inclusive preflight/CORS) leva X-Request-ID


@app.exception_handler(Exception)
async def _unhandled_exception(request: Request, exc: Exception) -> JSONResponse:
    """Erro inesperado: detalhe técnico (sanitizado) só no log; o cliente recebe uma
    mensagem genérica e o código de referência para suporte."""
    cid = get_correlation_id()
    log.error("erro nao tratado ref=%s metodo=%s caminho=%s tipo=%s", cid, request.method, request.url.path, type(exc).__name__, exc_info=exc)
    return JSONResponse(status_code=500, content={"detail": f"Erro interno. Informe o código de referência ao suporte. (ref: {cid})"}, headers={"X-Request-ID": cid})


@app.exception_handler(RequestValidationError)
async def _validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    """422 sem eco do valor enviado (``input``): evita devolver senhas/trechos de documentos."""
    errors = [{"loc": list(err.get("loc", ())), "msg": str(err.get("msg", "")), "type": str(err.get("type", ""))} for err in exc.errors()]
    return JSONResponse(status_code=422, content={"detail": errors})

# M0 — modularização gradual da API em routers por domínio. Cada router preserva
# EXATAMENTE os paths/métodos/respostas originais (ver tests/contract/test_openapi_contract.py).
from .routers import health as health_router  # noqa: E402
from .routers import hubs as hubs_router  # noqa: E402
from .routers import legal_central as legal_central_router  # noqa: E402
from .routers import market as market_router  # noqa: E402
from .routers.deps import ensure_evidence_of_property, property_or_404  # noqa: E402  (fonte única; reusado abaixo)
from .routers.market import get_market  # noqa: E402,F401  (compat: testes importam get_market de main)
from .routers import admin as admin_router  # noqa: E402
from .routers import debts as debts_router  # noqa: E402
from .routers import auth as auth_router  # noqa: E402
from .routers import opportunities as opportunities_router  # noqa: E402
from .routers import dashboard as dashboard_router  # noqa: E402
from .routers import monitoring as monitoring_router  # noqa: E402
from .routers import document_files as document_files_router  # noqa: E402
app.include_router(health_router.router)
app.include_router(hubs_router.router)
app.include_router(legal_central_router.router)
app.include_router(market_router.router)
app.include_router(admin_router.router)
app.include_router(debts_router.router)
app.include_router(auth_router.router)
app.include_router(opportunities_router.router)
app.include_router(dashboard_router.router)
app.include_router(monitoring_router.router)
app.include_router(document_files_router.router)
from .routers import investment as investment_router  # noqa: E402
app.include_router(investment_router.router)


@app.on_event("startup")
def _bootstrap_admin_on_startup() -> None:
    """Cria o 1º administrador SOMENTE se o ambiente fornecer e-mail+senha de bootstrap
    e ainda não houver usuários (idempotente). Sem env => nenhum usuário/senha padrão.
    Falha silenciosa (log) para nunca impedir a subida do app em dev/teste."""
    from .database import SessionLocal
    from . import auth as _auth
    try:
        db = SessionLocal()
        try:
            if _auth.ensure_bootstrap_admin(db):
                db.commit()
        finally:
            db.close()
    except Exception as exc:  # pragma: no cover - resiliência de startup
        log.warning("bootstrap admin ignorado: %s", type(exc).__name__)

ANALYSIS_DOMAINS = ("documental", "juridico", "financeiro", "mercado", "checklist")


class AnalyzeRequest(BaseModel):
    """Corpo opcional de ``POST /api/imoveis/{id}/analisar`` (``{}`` ou ausente = análise completa)."""
    domains: list[str] | None = Field(
        default=None, max_length=len(ANALYSIS_DOMAINS),
        description="Domínios a analisar. Valores permitidos: documental, juridico, financeiro, mercado, checklist. "
                    "No máximo 5 itens (duplicatas são ignoradas). Vazio ou ausente = todos. Valor desconhecido ou mais de 5 itens => 422.",
        examples=[["juridico", "mercado"]],
    )
    query: str = Field(
        default="", max_length=500,
        description="Foco opcional da análise (consulta ao RAG). No máximo 500 caracteres; acima disso => 422.",
        examples=["riscos de ocupação e dívidas condominiais"],
    )


def _normalize_domains(domains: list[str] | None) -> list[str]:
    """Domínios de análise válidos, sem duplicatas (ordem preservada). Valor inválido => 422:
    evita disparar chamadas LLM por nomes inesperados e limita o custo por requisição."""
    if not domains:
        return list(ANALYSIS_DOMAINS)
    unknown = [d for d in domains if d not in ANALYSIS_DOMAINS]
    if unknown:
        raise HTTPException(422, f"Domínio de análise inválido. Use: {', '.join(ANALYSIS_DOMAINS)}.")
    return list(dict.fromkeys(domains))


@app.get("/api/imoveis")
def list_properties(db: Session = Depends(get_db)):
    return db.scalars(select(models.Property).order_by(models.Property.updated_at.desc())).all()

@app.post("/api/imoveis", response_model=schemas.PropertyOut)
def create_property(data: schemas.PropertyCreate, db: Session = Depends(get_db)):
    prop = models.Property(**data.model_dump()); db.add(prop); db.flush(); ensure_checklist_master(db); create_execution(db, prop, "CADASTRO"); record_event(db, prop, "IMOVEL_CADASTRADO", "Property", prop.id, data.model_dump(mode="json"), ["documental", "financeiro", "juridico", "mercado", "checklist"]); db.commit(); db.refresh(prop); return prop

@app.patch("/api/imoveis/{property_id}", response_model=schemas.PropertyOut)
def update_property(property_id: int, data: schemas.PropertyUpdate, db: Session = Depends(get_db)):
    """Edita dados CADASTRAIS do imóvel (TASK 75.2). Histórico before/after + evento
    com domínios afetados. NÃO cria análise nem executa LLM; a reanálise incremental
    só é acionada pela regra de impacto existente (endpoint /reanalisar)."""
    prop = property_or_404(db, property_id)
    before = _snapshot(prop, PROPERTY_FIELDS)
    changes = data.model_dump(exclude_unset=True)
    _apply_updates(prop, changes)
    db.flush()
    after = _snapshot(prop, PROPERTY_FIELDS)
    event = record_event(db, prop, "IMOVEL_ATUALIZADO", "Property", prop.id, {"changes": list(changes.keys())}, ["documental", "financeiro", "juridico", "mercado", "checklist"])
    record_history(db, prop, "Property", prop.id, "UPDATE", before, after, event.id)
    db.commit(); db.refresh(prop)
    return prop

@app.post("/api/imoveis/completo", status_code=201)
def create_property_full(data: schemas.PropertyFullCreate, db: Session = Depends(get_db)):
    """Cadastro completo e transacional: imóvel + leilão + edital + matrícula + fontes.

    Reutiliza os modelos existentes. Tudo grava numa única transação (um único
    commit ao final); se qualquer etapa falhar, nada é persistido. Documentos e
    análise LLM NÃO fazem parte deste fluxo (upload e análise são etapas próprias).
    """
    log.info("cadastro completo iniciado: titulo=%r cidade=%s/%s tipo=%s leilao=%s edital=%s matricula=%s fontes=%d",
             data.imovel.title, data.imovel.city, data.imovel.state, data.imovel.property_type,
             data.leilao is not None, data.edital is not None, data.matricula is not None, len(data.fontes))
    prop = models.Property(**data.imovel.model_dump()); db.add(prop); db.flush()
    ensure_checklist_master(db); create_execution(db, prop, "CADASTRO")
    record_event(db, prop, "IMOVEL_CADASTRADO", "Property", prop.id, data.imovel.model_dump(mode="json"), ["documental", "financeiro", "juridico", "mercado", "checklist"])

    if data.leilao is not None:
        leilao = data.leilao.model_dump()
        # Colunas NOT NULL com default 0: nunca gravar None. Se não vier o lance,
        # usa o valor do 2º leilão (lance efetivo); se não vier a avaliação, usa
        # o valor do 1º leilão (avaliação = 1ª praça na prática da Caixa).
        if leilao.get("bid_value") is None:
            leilao["bid_value"] = leilao.get("second_auction_value") or 0
        if leilao.get("appraisal_value") is None:
            leilao["appraisal_value"] = leilao.get("first_auction_value") or 0
        auction = models.Auction(property_id=prop.id, **leilao); db.add(auction); db.flush()
        event = record_event(db, prop, "LEILAO_ATUALIZADO", "Auction", auction.id, data.leilao.model_dump(mode="json"), ["financeiro", "checklist"])
        record_history(db, prop, "Auction", auction.id, "CREATE", None, data.leilao.model_dump(mode="json"), event.id)

    if data.edital is not None:
        notice = models.AuctionNotice(property_id=prop.id, **data.edital.model_dump()); db.add(notice); db.flush()
        event = record_event(db, prop, "EDITAL_CADASTRADO", "AuctionNotice", notice.id, data.edital.model_dump(mode="json"), ["documental", "juridico", "financeiro", "checklist"])
        record_history(db, prop, "AuctionNotice", notice.id, "CREATE", None, data.edital.model_dump(mode="json"), event.id)

    if data.matricula is not None:
        registration = models.PropertyRegistration(property_id=prop.id, **data.matricula.model_dump()); db.add(registration); db.flush()
        event = record_event(db, prop, "MATRICULA_CADASTRADA", "PropertyRegistration", registration.id, data.matricula.model_dump(mode="json"), ["juridico", "checklist"])
        record_history(db, prop, "PropertyRegistration", registration.id, "CREATE", None, data.matricula.model_dump(mode="json"), event.id)

    for source_data in data.fontes:
        source = models.PropertySource(property_id=prop.id, **source_data.model_dump()); db.add(source); db.flush()
        event = record_event(db, prop, "FONTE_CADASTRADA", "PropertySource", source.id, source_data.model_dump(mode="json"), ["documental"])
        record_history(db, prop, "PropertySource", source.id, "CREATE", None, source_data.model_dump(mode="json"), event.id)

    db.commit(); db.refresh(prop)
    log.info("cadastro completo concluido: property_id=%s status=%s fontes=%d", prop.id, prop.status, len(data.fontes))
    return {"id": prop.id, "status": prop.status}

PROPERTY_SOURCE_FIELDS = ["source_type", "url", "description", "origin"]

@app.get("/api/imoveis/{property_id}/fontes", response_model=list[schemas.PropertySourceOut])
def list_sources(property_id: int, db: Session = Depends(get_db)):
    property_or_404(db, property_id)
    return db.scalars(select(models.PropertySource).where(models.PropertySource.property_id == property_id).order_by(models.PropertySource.created_at)).all()

@app.get("/api/imoveis/{property_id}/fontes/historico")
def list_sources_history(property_id: int, db: Session = Depends(get_db)):
    """Histórico de alterações das fontes do imóvel (TASK 75.2.1)."""
    property_or_404(db, property_id)
    history = db.scalars(select(models.EntityHistory).where(models.EntityHistory.property_id == property_id, models.EntityHistory.entity_type == "PropertySource").order_by(models.EntityHistory.created_at)).all()
    return {"property_id": property_id, "alteracoes": history}

@app.post("/api/imoveis/{property_id}/fontes", response_model=schemas.PropertySourceOut, status_code=201)
def add_source(property_id: int, data: schemas.PropertySourceCreate, db: Session = Depends(get_db)):
    prop = property_or_404(db, property_id)
    source = models.PropertySource(property_id=property_id, **data.model_dump()); db.add(source); db.flush()
    event = record_event(db, prop, "FONTE_CADASTRADA", "PropertySource", source.id, data.model_dump(mode="json"), ["documental"])
    record_history(db, prop, "PropertySource", source.id, "CREATE", None, data.model_dump(mode="json"), event.id)
    db.commit(); db.refresh(source)
    return source

@app.patch("/api/imoveis/{property_id}/fontes/{source_id}", response_model=schemas.PropertySourceOut)
def update_source(property_id: int, source_id: int, data: schemas.PropertySourceUpdate, db: Session = Depends(get_db)):
    """Edita uma fonte do imóvel (TASK 75.2.1). Histórico before/after + evento.
    Preserva created_at e o ID. Não cria análise."""
    prop = property_or_404(db, property_id)
    source = db.get(models.PropertySource, source_id)
    if not source or source.property_id != property_id:
        raise HTTPException(404, "Fonte não encontrada para o imóvel")
    before = _snapshot(source, PROPERTY_SOURCE_FIELDS)
    changes = data.model_dump(exclude_unset=True)
    _apply_updates(source, changes)
    db.flush()
    after = _snapshot(source, PROPERTY_SOURCE_FIELDS)
    event = record_event(db, prop, "FONTE_ATUALIZADA", "PropertySource", source.id, {"changes": list(changes.keys())}, ["documental"])
    record_history(db, prop, "PropertySource", source.id, "UPDATE", before, after, event.id)
    db.commit(); db.refresh(source)
    return source

@app.delete("/api/imoveis/{property_id}/fontes/{source_id}")
def delete_source(property_id: int, source_id: int, db: Session = Depends(get_db)):
    """Exclui uma fonte do imóvel (dado cadastral). Preserva histórico + evento.
    Não apaga histórico/eventos anteriores. Não cria análise."""
    prop = property_or_404(db, property_id)
    source = db.get(models.PropertySource, source_id)
    if not source or source.property_id != property_id:
        raise HTTPException(404, "Fonte não encontrada para o imóvel")
    before = _snapshot(source, PROPERTY_SOURCE_FIELDS)
    event = record_event(db, prop, "FONTE_REMOVIDA", "PropertySource", source.id, before, ["documental"])
    record_history(db, prop, "PropertySource", source.id, "DELETE", before, None, event.id)
    db.delete(source); db.commit()
    return {"property_id": property_id, "removido": source_id, "evento_id": event.id}

@app.get("/api/checklist")
def list_checklist(active: bool | None = None, origin: str | None = None, domain: str | None = None, category: str | None = None, priority: int | None = None, required: bool | None = None, db: Session = Depends(get_db)):
    ensure_checklist_master(db)
    db.commit()
    items = db.scalars(select(models.ChecklistItem).order_by(models.ChecklistItem.priority, models.ChecklistItem.canonical_key)).all()
    filtered = [item for item in items if (active is None or item.active == active) and (origin is None or item.origin == origin) and (domain is None or domain in (item.domain or [])) and (category is None or item.category == category) and (priority is None or item.priority == priority) and (required is None or item.required == required)]
    return [checklist_item_snapshot(item) for item in filtered]

@app.get("/api/checklist/{item_id}")
def get_checklist_item(item_id: int, db: Session = Depends(get_db)):
    item = db.get(models.ChecklistItem, item_id)
    if not item: raise HTTPException(404, "Regra do Checklist Mestre não encontrada")
    return checklist_item_snapshot(item)

@app.post("/api/checklist", status_code=201)
def create_checklist_rule(data: schemas.ChecklistItemCreate, db: Session = Depends(get_db)):
    try:
        item = create_checklist_item(db, data.model_dump()); db.commit(); db.refresh(item); return checklist_item_snapshot(item)
    except IntegrityError:
        db.rollback(); raise HTTPException(409, "canonical_key já existe no Checklist Mestre")

@app.patch("/api/checklist/{item_id}")
def patch_checklist_rule(item_id: int, data: schemas.ChecklistItemPatch, db: Session = Depends(get_db)):
    item = db.get(models.ChecklistItem, item_id)
    if not item: raise HTTPException(404, "Regra do Checklist Mestre não encontrada")
    item = update_checklist_item(db, item, data.model_dump(exclude_unset=True)); db.commit(); db.refresh(item); return checklist_item_snapshot(item)

@app.post("/api/checklist/{item_id}/ativar")
def activate_checklist_rule(item_id: int, db: Session = Depends(get_db)):
    item = db.get(models.ChecklistItem, item_id)
    if not item: raise HTTPException(404, "Regra do Checklist Mestre não encontrada")
    item = update_checklist_item(db, item, {"active": True}); db.commit(); db.refresh(item); return checklist_item_snapshot(item)

@app.post("/api/checklist/{item_id}/desativar")
def deactivate_checklist_rule(item_id: int, db: Session = Depends(get_db)):
    item = db.get(models.ChecklistItem, item_id)
    if not item: raise HTTPException(404, "Regra do Checklist Mestre não encontrada")
    item = update_checklist_item(db, item, {"active": False}); db.commit(); db.refresh(item); return checklist_item_snapshot(item)

@app.get("/api/checklist/{item_id}/historico")
def checklist_rule_history(item_id: int, db: Session = Depends(get_db)):
    if not db.get(models.ChecklistItem, item_id): raise HTTPException(404, "Regra do Checklist Mestre não encontrada")
    return db.scalars(select(models.EntityHistory).where(models.EntityHistory.entity_type == "ChecklistItem", models.EntityHistory.entity_id == item_id).order_by(models.EntityHistory.created_at)).all()

def _checklist_guidance(result: models.ChecklistResult, modality: str | None) -> dict:
    """Campos de leitura do item (v1.0.11, aditivos): pergunta adequada à modalidade, resultado para o investidor, o que fazer
    e de onde a resposta precisa vir. Tudo derivado do que está gravado: análises anteriores ganham os mesmos campos."""
    key = result.item.canonical_key
    purpose = modality_rules.ITEM_PURPOSE.get(key, {})
    outcome = checklist_outcome(result.state, result.applicable)
    resolved = outcome in (RESULTADO_CONFIRMADO, RESULTADO_NAO_APLICAVEL)
    return {"question": modality_rules.item_question(modality, key, result.item.question), "pergunta_catalogo": result.item.question,
            "resultado": outcome, "resultado_label": RESULT_LABELS[outcome], "grupo": purpose.get("grupo"),
            "acao_recomendada": None if resolved else (purpose.get("acao") or None), "fonte_necessaria": purpose.get("fonte") or None,
            **_checklist_priority_fields(key, resolved)}


def _checklist_priority_fields(key: str, resolved: bool) -> dict:
    """v1.0.14: prioridade P0–P3, explicação simples, próxima ação e responsável (checklist_priority), aditivos ao contrato."""
    from .checklist_priority import PRIORIDADE, PRIORITY_LABELS, P3, _RESPONSAVEL
    from .risk_presenter import CATALOGO
    spec = CATALOGO.get(key, {})
    priority = PRIORIDADE.get(key, P3)
    return {"prioridade": priority, "prioridade_label": PRIORITY_LABELS[priority], "explicacao": spec.get("significado"),
            "proxima_acao": None if resolved else ((spec.get("acoes") or [None])[0]),
            "responsavel": _RESPONSAVEL.get(spec.get("categoria", ""), "Investidor")}


@app.get("/api/imoveis/{property_id}/checklist")
def property_checklist(property_id: int, db: Session = Depends(get_db)):
    prop = property_or_404(db, property_id)
    executions = db.scalars(select(models.ChecklistExecution).where(models.ChecklistExecution.property_id == prop.id).order_by(models.ChecklistExecution.created_at)).all()
    return [{"id": execution.id, "analysis_version": execution.analysis_version, "triggered_by": execution.triggered_by, "created_at": execution.created_at, "results": [{"id": result.id, "checklist_item_id": result.checklist_item_id, "canonical_key": result.item.canonical_key, "item_version": result.item_version, "applicable": result.applicable, "state": result.state, "status_padrao": standard_status(result.state, result.applicable), "justificativa": standard_justification(result.state, result.applicable, result.answer, result.interpretation), "evidence_ids": sorted(link.evidence_id for link in result.evidence_links), "answer": result.answer, "confidence": result.confidence, "interpretation": result.interpretation, "risk": result.risk, "previous_result_id": result.previous_result_id, "resolution_origin": result.resolution_origin, **_checklist_guidance(result, prop.modality)} for result in execution.results]} for execution in executions]


@app.get("/api/imoveis/{property_id}/checklist/{result_id}/evidencias")
def checklist_result_evidences(property_id: int, result_id: int, db: Session = Depends(get_db)):
    """Evidências de um item do checklist (v1.0.11): documento, página, trecho original, tipo, confiança, agente ou regra e data.

    O texto da conclusão nunca substitui o trecho do documento: ``source_excerpt`` é o trecho gravado (ou o do chunk)."""
    property_or_404(db, property_id)
    result = db.get(models.ChecklistResult, result_id)
    if result is None or result.execution is None or result.execution.property_id != property_id:
        raise HTTPException(404, "Item do checklist não encontrado para o imóvel")
    ids = sorted(link.evidence_id for link in result.evidence_links)
    view = verdict_evidences_view(db, ids)
    for item in view:
        evidence = db.get(models.Evidence, item["id"])
        kind = evidence_type(evidence.origin, evidence.category, evidence.document_version_id is not None)
        item["tipo_evidencia"] = kind
        item["tipo_evidencia_label"] = EVIDENCE_TYPE_LABELS[kind]
        item["created_at"] = evidence.created_at
    return {"checklist_result_id": result.id, "canonical_key": result.item.canonical_key, "analysis_version": result.execution.analysis_version,
            "state": result.state, "resultado": checklist_outcome(result.state, result.applicable), "evidencias": view}

@app.get("/api/imoveis/{property_id}/checklist/historico")
def property_checklist_history(property_id: int, db: Session = Depends(get_db)):
    property_or_404(db, property_id)
    return db.scalars(select(models.ChecklistExecution).where(models.ChecklistExecution.property_id == property_id).order_by(models.ChecklistExecution.created_at)).all()

@app.get("/api/imoveis/{property_id}/financeiro")
def get_financial(property_id: int, db: Session = Depends(get_db)):
    prop = property_or_404(db, property_id)
    current = build_finance(prop)
    history = db.scalars(select(models.FinancialAnalysis).where(models.FinancialAnalysis.property_id == property_id).order_by(models.FinancialAnalysis.analysis_version)).all()
    latest = history[-1] if history else None
    auction = current_auction(prop)
    premissas = auction.financial_assumptions if auction else None
    return {"property_id": property_id, "analysis_version": latest.analysis_version if latest else None, "premissas": premissas, "financeiro": serialize(current), "historico": [{"id": item.id, "analysis_version": item.analysis_version, "inputs": item.inputs, "outputs": item.outputs, "created_at": item.created_at} for item in history]}


@app.get("/api/imoveis/{property_id}/financeiro/premissas")
def get_finance_assumptions(property_id: int, db: Session = Depends(get_db)):
    prop = property_or_404(db, property_id)
    auction = current_auction(prop)
    return {"property_id": property_id, "premissas": (auction.financial_assumptions if auction else None)}


@app.put("/api/imoveis/{property_id}/financeiro/premissas")
def set_finance_assumptions(property_id: int, data: schemas.FinanceAssumptions, db: Session = Depends(get_db)):
    """Informa/atualiza as premissas financeiras correntes do imóvel (Task 3).

    Persiste no leilão corrente (reutiliza Auction). Validação de negativos/limites
    é feita pelo schema. As premissas ficam recuperáveis ao reabrir o imóvel e são
    aplicadas na próxima análise (o histórico anterior não é alterado)."""
    prop = property_or_404(db, property_id)
    auction = current_auction(prop)
    if auction is None:
        # Sem leilão cadastrado, cria um mínimo para ancorar as premissas.
        auction = models.Auction(property_id=property_id)
        db.add(auction); db.flush()
    before = auction.financial_assumptions
    auction.financial_assumptions = data.model_dump(mode="json")
    db.flush()
    event = record_event(db, prop, "PREMISSAS_FINANCEIRAS_ATUALIZADAS", "Auction", auction.id, auction.financial_assumptions, ["financeiro", "checklist"])
    record_history(db, prop, "Auction", auction.id, "UPDATE", {"financial_assumptions": before}, {"financial_assumptions": auction.financial_assumptions}, event.id)
    db.commit()
    return {"property_id": property_id, "premissas": auction.financial_assumptions, "financeiro": serialize(build_finance(prop))}

@app.post("/api/imoveis/{property_id}/financeiro/analisar")
def analyze_financial(property_id: int, db: Session = Depends(get_db)):
    prop = property_or_404(db, property_id)
    current = build_finance(prop)
    latest = db.scalar(select(models.FinancialAnalysis).where(models.FinancialAnalysis.property_id == property_id).order_by(models.FinancialAnalysis.analysis_version.desc()))
    version = (latest.analysis_version + 1) if latest else 1
    auction = current_auction(prop)
    # Snapshot das premissas usadas nesta versão (preserva o histórico de premissas).
    # Inclui o snapshot dos PARÂMETROS de negócio efetivamente resolvidos (Etapa D):
    # uma alteração administrativa futura NÃO altera esta análise (imutabilidade).
    inputs = {
        "auction_id": auction.id if auction else None,
        "cost_ids": [cost.id for cost in prop.costs],
        "debt_ids": [debt.id for debt in prop.debts],
        "comparable_ids": [comparable.id for comparable in prop.comparables],
        "premissas": (auction.financial_assumptions if auction else None),
        "parametros": parameter_snapshot(db),
    }
    analysis = models.FinancialAnalysis(property_id=property_id, analysis_version=version, inputs=inputs, outputs=serialize(current))
    db.add(analysis); db.commit()
    return {"property_id": property_id, "analysis_version": version, "premissas": inputs["premissas"], "parametros": inputs["parametros"], "financeiro": serialize(current)}

# /api/imoveis/{property_id}/mercado → routers/market.py (M0)

@app.post("/api/imoveis/{property_id}/ocupacao")
def create_occupancy(property_id: int, data: schemas.OccupancyCreate, db: Session = Depends(get_db)):
    prop = property_or_404(db, property_id)
    ensure_evidence_of_property(db, property_id, data.evidence_id)
    fields = data.model_dump(exclude={"verificacao"})
    if data.verificacao is not None and fields.get("evidence_id") is None:
        # Verificação informada pelo usuário: fonte, data, observação e responsável ficam numa Evidence vinculada (sem coluna nova).
        from .occupancy_service import verification_evidence
        fields["evidence_id"] = verification_evidence(db, prop, data.status, data.verificacao).id
    occupancy = models.OccupancyAnalysis(property_id=property_id, **fields)
    db.add(occupancy); db.flush()
    payload = data.model_dump(mode="json")
    event = record_event(db, prop, "OCUPACAO_ATUALIZADA", "OccupancyAnalysis", occupancy.id, payload, ["desocupacao", "financeiro", "checklist"])
    record_history(db, prop, "OccupancyAnalysis", occupancy.id, "CREATE", None, payload, event.id, data.evidence_id)
    db.commit(); db.refresh(occupancy)
    return occupancy

@app.get("/api/imoveis/{property_id}/ocupacao")
def get_occupancy(property_id: int, db: Session = Depends(get_db)):
    prop = property_or_404(db, property_id)
    history = db.scalars(select(models.OccupancyAnalysis).where(models.OccupancyAnalysis.property_id == property_id).order_by(models.OccupancyAnalysis.created_at)).all()
    from .occupancy_service import STATUS_LABELS, verification_of
    def snapshot(item):
        return {"id": item.id, "property_id": item.property_id, "status": item.status, "status_label": STATUS_LABELS.get(str(item.status or "").upper(), item.status),
                "occupant_profile": item.occupant_profile, "estimated_cost": item.estimated_cost, "estimated_months": item.estimated_months,
                "evidence_id": item.evidence_id, "verificacao": verification_of(db, item), "created_at": item.created_at, "updated_at": item.updated_at}
    return {"property_id": property_id, "situacao_atual": snapshot(history[-1]) if history else None, "ultimo_registro": snapshot(history[-1]) if history else None, "historico": [snapshot(item) for item in history]}

@app.get("/api/imoveis/{property_id}/ocupacao/possiveis-ocupantes")
def possible_occupants(property_id: int, db: Session = Depends(get_db)):
    """Pessoas identificadas nos documentos do imóvel (v1.0.12). Sugestão: não confirma ocupação; o checklist e o financeiro
    usam só o registro de ocupação confirmado pelo usuário. Rota autenticada pelo portão global; sem CPF."""
    property_or_404(db, property_id)
    from .occupancy_service import possible_occupants as _possible
    return serialize(_possible(db, property_id))

@app.post("/api/imoveis/{property_id}/matricula")
def create_registration(property_id: int, data: schemas.RegistrationCreate, db: Session = Depends(get_db)):
    prop = property_or_404(db, property_id)
    ensure_evidence_of_property(db, property_id, data.evidence_id)
    item = models.PropertyRegistration(property_id=property_id, **data.model_dump())
    db.add(item); db.flush(); payload = data.model_dump(mode="json")
    event = record_event(db, prop, "MATRICULA_CADASTRADA", "PropertyRegistration", item.id, payload, ["juridico", "checklist"])
    record_history(db, prop, "PropertyRegistration", item.id, "CREATE", None, payload, event.id, data.evidence_id)
    db.commit(); db.refresh(item); return item

@app.get("/api/imoveis/{property_id}/matricula")
def list_registrations(property_id: int, db: Session = Depends(get_db)):
    prop = property_or_404(db, property_id)
    records = db.scalars(select(models.PropertyRegistration).where(models.PropertyRegistration.property_id == property_id).order_by(models.PropertyRegistration.created_at)).all()
    history = db.scalars(select(models.EntityHistory).where(models.EntityHistory.property_id == property_id, models.EntityHistory.entity_type == "PropertyRegistration").order_by(models.EntityHistory.created_at)).all()
    # Auditoria v6: titular atual pela sequência de atos da matrícula (o campo gravado pode ser do proprietário anterior).
    from .registry_timeline import holder_summary
    return {"property_id": prop.id, "atual": records[-1] if records else None, "historico": records, "alteracoes": history,
            "titularidade": holder_summary(db, property_id, records[-1].holder if records else None)}

@app.get("/api/imoveis/{property_id}/matricula/linha-do-tempo")
def registry_timeline(property_id: int, db: Session = Depends(get_db)):
    """Linha do tempo da matrícula (v1.0.12): atos com data, tipo, partes, valor, construtora e conclusão de obra, calculada dos
    trechos já armazenados (sem reprocessar nem gravar). Rota autenticada pelo portão global; nomes sem CPF."""
    property_or_404(db, property_id)
    from .registry_timeline import timeline_for_property
    return serialize(timeline_for_property(db, property_id))

@app.patch("/api/imoveis/{property_id}/matricula/{registration_id}")
def update_registration(property_id: int, registration_id: int, data: schemas.RegistrationUpdate, db: Session = Depends(get_db)):
    """Edita os metadados cadastrais da matrícula (TASK 75.2). Histórico before/after
    + evento. Documentos anexos NÃO são sobrescritos (versionamento documental à parte)."""
    prop = property_or_404(db, property_id)
    item = db.get(models.PropertyRegistration, registration_id)
    if not item or item.property_id != property_id:
        raise HTTPException(404, "Matrícula não encontrada para o imóvel")
    before = _snapshot(item, REGISTRATION_FIELDS)
    changes = data.model_dump(exclude_unset=True)
    _apply_updates(item, changes)
    db.flush()
    after = _snapshot(item, REGISTRATION_FIELDS)
    event = record_event(db, prop, "MATRICULA_ATUALIZADA", "PropertyRegistration", item.id, {"changes": list(changes.keys())}, ["juridico", "checklist"])
    record_history(db, prop, "PropertyRegistration", item.id, "UPDATE", before, after, event.id)
    db.commit(); db.refresh(item)
    return {"matricula": item, "evento_id": event.id}

@app.post("/api/imoveis/{property_id}/edital")
def create_notice(property_id: int, data: schemas.AuctionNoticeCreate, db: Session = Depends(get_db)):
    prop = property_or_404(db, property_id)
    ensure_evidence_of_property(db, property_id, data.evidence_id)
    item = models.AuctionNotice(property_id=property_id, **data.model_dump())
    db.add(item); db.flush(); payload = data.model_dump(mode="json")
    event = record_event(db, prop, "EDITAL_CADASTRADO", "AuctionNotice", item.id, payload, ["documental", "juridico", "financeiro", "checklist"])
    record_history(db, prop, "AuctionNotice", item.id, "CREATE", None, payload, event.id, data.evidence_id)
    db.commit(); db.refresh(item); return item

@app.get("/api/imoveis/{property_id}/edital")
def list_notices(property_id: int, db: Session = Depends(get_db)):
    prop = property_or_404(db, property_id)
    records = db.scalars(select(models.AuctionNotice).where(models.AuctionNotice.property_id == property_id).order_by(models.AuctionNotice.created_at)).all()
    history = db.scalars(select(models.EntityHistory).where(models.EntityHistory.property_id == property_id, models.EntityHistory.entity_type == "AuctionNotice").order_by(models.EntityHistory.created_at)).all()
    return {"property_id": prop.id, "atual": records[-1] if records else None, "historico": records, "alteracoes": history}

@app.patch("/api/imoveis/{property_id}/edital/{notice_id}")
def update_notice(property_id: int, notice_id: int, data: schemas.AuctionNoticeUpdate, db: Session = Depends(get_db)):
    """Edita os metadados cadastrais do edital (TASK 75.2). Histórico before/after +
    evento. O documento original NÃO é sobrescrito (versionamento documental à parte)."""
    prop = property_or_404(db, property_id)
    item = db.get(models.AuctionNotice, notice_id)
    if not item or item.property_id != property_id:
        raise HTTPException(404, "Edital não encontrado para o imóvel")
    before = _snapshot(item, NOTICE_FIELDS)
    changes = data.model_dump(exclude_unset=True)
    _apply_updates(item, changes)
    db.flush()
    after = _snapshot(item, NOTICE_FIELDS)
    event = record_event(db, prop, "EDITAL_ATUALIZADO", "AuctionNotice", item.id, {"changes": list(changes.keys())}, ["documental", "juridico", "financeiro", "checklist"])
    record_history(db, prop, "AuctionNotice", item.id, "UPDATE", before, after, event.id)
    db.commit(); db.refresh(item)
    return {"edital": item, "evento_id": event.id}

@app.post("/api/imoveis/{property_id}/documentos/{document_version_id}/extrair", dependencies=[Depends(operation_lock("extrair", "property_id", "document_version_id"))])
def extract_document_endpoint(property_id: int, document_version_id: int, data: schemas.DocumentExtractionRequest, db: Session = Depends(get_db)):
    prop = property_or_404(db, property_id)
    try:
        result = extract_document(db, property_id, document_version_id, data.document_type)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    chunk_ids = [chunk["chunk_id"] for chunk in result.chunks]
    # Uma linha em llm_runs por chamada cobrada (inclui a resposta truncada que motivou a única nova tentativa).
    calls = list(getattr(result, "previous_calls", []) or []) + [result.call]
    runs = persist_llm_runs(db, prop, None, [dict(call.to_dict(), agent="extracao_documental", retrieved_chunk_ids=chunk_ids) for call in calls])
    runs = runs[-1:] if runs else runs
    if not result.success:
        db.commit()
        # "status" mantém o contrato anterior (status da chamada); "status_extracao" diferencia ausência legítima
        # (NAO_ENCONTRADO), extração sem comprovação (INCONCLUSIVA), documento sem texto (SEM_TEXTO) e falha (ERRO).
        return {"status": result.call.status, "status_extracao": result.extraction_status, "erro": result.call.error_message, "campos": result.field_status, "llm_run_id": runs[0].id if runs else None, "document_version_id": document_version_id}
    record, evidence_ids = persist_extraction(db, prop, result)
    db.commit(); db.refresh(record)
    return {"status": "PROCESSADO", "status_extracao": result.extraction_status, "campos": result.field_status, "document_type": data.document_type, "document_version_id": document_version_id, "registro_id": record.id, "evidence_ids": evidence_ids, "llm_run_id": runs[0].id if runs else None, "dados": record}

@app.get("/api/imoveis/{property_id}/documentos/{document_version_id}/extracao")
def get_document_extraction(property_id: int, document_version_id: int, db: Session = Depends(get_db)):
    prop = property_or_404(db, property_id)
    version = db.get(models.DocumentVersion, document_version_id)
    if not version or version.document.property_id != property_id: raise HTTPException(404, "DocumentVersion não pertence ao imóvel")
    registrations = db.scalars(select(models.PropertyRegistration).where(models.PropertyRegistration.property_id == property_id, models.PropertyRegistration.document_version_id == document_version_id).order_by(models.PropertyRegistration.created_at)).all()
    notices = db.scalars(select(models.AuctionNotice).where(models.AuctionNotice.property_id == property_id, models.AuctionNotice.document_version_id == document_version_id).order_by(models.AuctionNotice.created_at)).all()
    evidence = db.scalars(select(models.Evidence).where(models.Evidence.property_id == property_id, models.Evidence.document_version_id == document_version_id).order_by(models.Evidence.created_at)).all()
    return {"property_id": prop.id, "document_version_id": document_version_id, "matriculas": registrations, "editais": notices, "evidencias": evidence}

@app.post("/api/imoveis/{property_id}/analises/{analysis_id}/agents/documental", dependencies=[Depends(operation_lock("agente-documental", "property_id", "analysis_id"))])
def run_document_agent(property_id: int, analysis_id: int, db: Session = Depends(get_db)):
    prop = property_or_404(db, property_id)
    analysis = db.get(models.Analysis, analysis_id)
    if not analysis or analysis.property_id != property_id: raise HTTPException(404, "Análise não encontrada para este imóvel")
    retrieval = RAGService(db).retrieve_context("fatos documentais matrícula edital", property_id, filters=RetrieverFilters(property_id=property_id, category="documental"), broad=True)
    try:
        gateway = build_gateway()
    except RuntimeError as exc:
        gateway = None
    result = DocumentAgent(db, gateway).run(property_id, retrieval.context, retrieval.chunk_ids)
    run_data = dict(result.llm_call.to_dict(), agent="documental", retrieved_chunk_ids=retrieval.chunk_ids) if result.llm_call else {"agent": "documental", "status": "ERRO", "error_message": "Chamada não criada", "retrieved_chunk_ids": retrieval.chunk_ids}
    runs = persist_llm_runs(db, prop, analysis, [run_data])
    if not result.llm_call or result.llm_call.status != "CONCLUIDO":
        db.commit()
        return {"status": result.llm_call.status if result.llm_call else "ERRO", "erro": result.llm_call.error_message if result.llm_call else "Chamada não criada", "llm_run_id": runs[0].id if runs else None, "analysis_id": analysis_id, "chunks_recuperados": retrieval.chunk_ids}
    execution = latest_execution(prop)
    evidence_ids = persist_agent_findings(db, prop, analysis, execution, [result.to_dict()])
    analysis.agents_executed = sorted(set((analysis.agents_executed or []) + ["documental"]))
    db.commit()
    return {"status": "CONCLUIDO", "analysis_id": analysis_id, "agente": "documental", "findings": result.facts, "evidence_ids": evidence_ids, "llm_run_id": runs[0].id if runs else None, "chunks_recuperados": retrieval.chunk_ids}

@app.post("/api/imoveis/{property_id}/analises/{analysis_id}/agents/juridico", dependencies=[Depends(operation_lock("agente-juridico", "property_id", "analysis_id"))])
def run_legal_agent(property_id: int, analysis_id: int, db: Session = Depends(get_db)):
    prop = property_or_404(db, property_id)
    analysis = db.get(models.Analysis, analysis_id)
    if not analysis or analysis.property_id != property_id:
        raise HTTPException(404, "Análise não encontrada para este imóvel")
    retrieval = RAGService(db).retrieve_context(
        "matrícula edital processos consolidação registros averbações",
        property_id,
        filters=RetrieverFilters(property_id=property_id, category="juridico"),
        broad=True,
    )
    try:
        gateway = build_gateway()
    except (RuntimeError, ValueError):
        gateway = None
    result = LegalAgent(db, gateway).run(property_id, retrieval.context, retrieval.chunk_ids)
    run_data = dict(result.llm_call.to_dict(), agent="juridico", retrieved_chunk_ids=retrieval.chunk_ids) if result.llm_call else {"agent": "juridico", "status": "ERRO", "error_message": "Chamada não criada", "retrieved_chunk_ids": retrieval.chunk_ids}
    runs = persist_llm_runs(db, prop, analysis, [run_data])
    if not result.llm_call or result.llm_call.status != "CONCLUIDO":
        db.commit()
        return {"status": result.llm_call.status if result.llm_call else "ERRO", "erro": result.llm_call.error_message if result.llm_call else "Chamada não criada", "llm_run_id": runs[0].id if runs else None, "analysis_id": analysis_id, "chunks_recuperados": retrieval.chunk_ids}
    execution = latest_execution(prop)
    evidence_ids = persist_agent_findings(db, prop, analysis, execution, [result.to_dict()])
    analysis.agents_executed = sorted(set((analysis.agents_executed or []) + ["juridico"]))
    db.commit()
    return {"status": "CONCLUIDO", "analysis_id": analysis_id, "agente": "juridico", "findings": result.facts, "evidence_ids": evidence_ids, "llm_run_id": runs[0].id if runs else None, "chunks_recuperados": retrieval.chunk_ids}

@app.post("/api/imoveis/{property_id}/analises/{analysis_id}/agents/financeiro", dependencies=[Depends(operation_lock("agente-financeiro", "property_id", "analysis_id"))])
def run_financial_agent(property_id: int, analysis_id: int, db: Session = Depends(get_db)):
    prop = property_or_404(db, property_id)
    analysis = db.get(models.Analysis, analysis_id)
    if not analysis or analysis.property_id != property_id:
        raise HTTPException(404, "Análise não encontrada para este imóvel")

    current = build_finance(prop)
    latest = db.scalar(select(models.FinancialAnalysis).where(models.FinancialAnalysis.property_id == property_id).order_by(models.FinancialAnalysis.analysis_version.desc()))
    financial_version = (latest.analysis_version + 1) if latest else 1
    financial_inputs = {"auction_id": prop.auctions[-1].id if prop.auctions else None, "cost_ids": [cost.id for cost in prop.costs], "debt_ids": [debt.id for debt in prop.debts], "comparable_ids": [comparable.id for comparable in prop.comparables]}
    financial_record = models.FinancialAnalysis(property_id=property_id, analysis_version=financial_version, inputs=financial_inputs, outputs=serialize(current))
    db.add(financial_record); db.flush()

    retrieval = RAGService(db).retrieve_context(
        "custos dívidas aquisição desconto margem aluguel yield valor de mercado financeiro",
        property_id,
        filters=RetrieverFilters(property_id=property_id, category="financeiro"),
        broad=True,
    )
    try:
        gateway = build_gateway()
    except (RuntimeError, ValueError):
        gateway = None
    result = FinancialAgent(db, gateway).run(property_id, retrieval.context, retrieval.chunk_ids, serialize(current))
    run_data = dict(result.llm_call.to_dict(), agent="financeiro", retrieved_chunk_ids=retrieval.chunk_ids) if result.llm_call else {"agent": "financeiro", "status": "ERRO", "error_message": "Chamada não criada", "retrieved_chunk_ids": retrieval.chunk_ids}
    runs = persist_llm_runs(db, prop, analysis, [run_data])
    if not result.llm_call or result.llm_call.status != "CONCLUIDO":
        db.commit()
        return {"status": result.llm_call.status if result.llm_call else "ERRO", "erro": result.llm_call.error_message if result.llm_call else "Chamada não criada", "llm_run_id": runs[0].id if runs else None, "analysis_id": analysis_id, "financial_analysis_id": financial_record.id, "financeiro": serialize(current), "chunks_recuperados": retrieval.chunk_ids}
    execution = latest_execution(prop)
    evidence_ids = persist_agent_findings(db, prop, analysis, execution, [result.to_dict()])
    analysis.agents_executed = sorted(set((analysis.agents_executed or []) + ["financeiro"]))
    db.commit()
    return {"status": "CONCLUIDO", "analysis_id": analysis_id, "agente": "financeiro", "financial_analysis_id": financial_record.id, "financeiro": serialize(current), "findings": result.facts, "evidence_ids": evidence_ids, "llm_run_id": runs[0].id if runs else None, "chunks_recuperados": retrieval.chunk_ids}

@app.post("/api/imoveis/{property_id}/analises/{analysis_id}/agents/mercado", dependencies=[Depends(operation_lock("agente-mercado", "property_id", "analysis_id"))])
def run_market_agent(property_id: int, analysis_id: int, db: Session = Depends(get_db)):
    prop = property_or_404(db, property_id)
    analysis = db.get(models.Analysis, analysis_id)
    if not analysis or analysis.property_id != property_id:
        raise HTTPException(404, "Análise não encontrada para este imóvel")
    comparables = [{"kind": item.kind, "price": item.price, "rent": item.rent, "area_m2": item.area_m2} for item in prop.comparables]
    current = calculate_market(comparables)
    retrieval = RAGService(db).retrieve_context(
        "comparáveis preço médio mediano preço por metro quadrado aluguel mercado região liquidez",
        property_id,
        filters=RetrieverFilters(property_id=property_id, category="mercado"),
        broad=True,
    )
    try:
        gateway = build_gateway()
    except (RuntimeError, ValueError):
        gateway = None
    result = MarketAgent(db, gateway).run(property_id, retrieval.context, retrieval.chunk_ids, serialize(current))
    run_data = dict(result.llm_call.to_dict(), agent="mercado", retrieved_chunk_ids=retrieval.chunk_ids) if result.llm_call else {"agent": "mercado", "status": "ERRO", "error_message": "Chamada não criada", "retrieved_chunk_ids": retrieval.chunk_ids}
    runs = persist_llm_runs(db, prop, analysis, [run_data])
    if not result.llm_call or result.llm_call.status != "CONCLUIDO":
        db.commit()
        return {"status": result.llm_call.status if result.llm_call else "ERRO", "erro": result.llm_call.error_message if result.llm_call else "Chamada não criada", "llm_run_id": runs[0].id if runs else None, "analysis_id": analysis_id, "mercado": serialize(current), "chunks_recuperados": retrieval.chunk_ids}
    execution = latest_execution(prop)
    evidence_ids = persist_agent_findings(db, prop, analysis, execution, [result.to_dict()])
    analysis.agents_executed = sorted(set((analysis.agents_executed or []) + ["mercado"]))
    db.commit()
    return {"status": "CONCLUIDO", "analysis_id": analysis_id, "agente": "mercado", "mercado": serialize(current), "findings": result.facts, "evidence_ids": evidence_ids, "llm_run_id": runs[0].id if runs else None, "chunks_recuperados": retrieval.chunk_ids}

@app.post("/api/imoveis/{property_id}/analises/{analysis_id}/agents/checklist", dependencies=[Depends(operation_lock("agente-checklist", "property_id", "analysis_id"))])
def run_checklist_agent(property_id: int, analysis_id: int, db: Session = Depends(get_db)):
    prop = property_or_404(db, property_id)
    analysis = db.get(models.Analysis, analysis_id)
    if not analysis or analysis.property_id != property_id:
        raise HTTPException(404, "Análise não encontrada para este imóvel")
    current_execution = latest_execution(prop)
    checklist_items = [
        {
            "canonical_key": result.item.canonical_key,
            "question": result.item.question,
            "category": result.item.category,
            "active": result.item.active,
            "applicable": result.applicable,
            "item_version": result.item_version,
        }
        for result in (current_execution.results if current_execution else [])
    ]
    retrieval = RAGService(db).retrieve_context(
        "evidências matrícula edital processos documentos checklist regra pergunta",
        property_id,
        filters=RetrieverFilters(property_id=property_id, category="checklist"),
        broad=True,
    )
    try:
        gateway = build_gateway()
    except (RuntimeError, ValueError):
        gateway = None
    result = ChecklistAgent(db, gateway).run(property_id, retrieval.context, retrieval.chunk_ids, checklist_items)
    run_data = dict(result.llm_call.to_dict(), agent="checklist", retrieved_chunk_ids=retrieval.chunk_ids) if result.llm_call else {"agent": "checklist", "status": "ERRO", "error_message": "Chamada não criada", "retrieved_chunk_ids": retrieval.chunk_ids}
    runs = persist_llm_runs(db, prop, analysis, [run_data])
    if not result.llm_call or result.llm_call.status != "CONCLUIDO":
        db.commit()
        return {"status": result.llm_call.status if result.llm_call else "ERRO", "erro": result.llm_call.error_message if result.llm_call else "Chamada não criada", "llm_run_id": runs[0].id if runs else None, "analysis_id": analysis_id, "chunks_recuperados": retrieval.chunk_ids}
    execution = create_execution(db, prop, "AGENTE_CHECKLIST", analysis.version)
    evidence_ids = persist_checklist_agent_findings(db, prop, analysis, execution, result.facts)
    analysis.agents_executed = sorted(set((analysis.agents_executed or []) + ["checklist"]))
    db.commit()
    checklist = [{"id": item.id, "checklist_item_id": item.checklist_item_id, "state": item.state, "answer": item.answer, "confidence": item.confidence, "interpretation": item.interpretation, "previous_result_id": item.previous_result_id} for item in execution.results]
    return {"status": "CONCLUIDO", "analysis_id": analysis_id, "agente": "checklist", "execution_id": execution.id, "checklist": checklist, "findings": result.facts, "evidence_ids": evidence_ids, "llm_run_id": runs[0].id if runs else None, "chunks_recuperados": retrieval.chunk_ids}

def verdict_evidences_view(db: Session, evidence_ids: list[int] | None) -> list[dict]:
    """Monta uma visão legível das evidências do veredito para a UI.

    Para cada evidence_id, resolve documento/versão/tipo (via DocumentVersion→Document)
    e expõe apenas os campos que realmente existem — nunca inventa informação. Mantém
    o id para rastreabilidade; campos ausentes (page/section/source_excerpt/etc.) são
    simplesmente omitidos.
    """
    view: list[dict] = []
    for evidence_id in evidence_ids or []:
        evidence = db.get(models.Evidence, evidence_id)
        if not evidence:
            continue
        item: dict = {"id": evidence.id, "category": evidence.category}
        version = evidence.document_version
        document = version.document if version else None
        if document is not None:
            item["documento"] = document.name
            item["document_type"] = document.document_type
        if version is not None:
            item["version"] = version.version
            item["document_version_id"] = version.id
        for field in ("page", "section", "fact", "source_excerpt", "interpretation", "hypothesis", "confidence", "chunk_id", "origin", "strength", "agent"):
            value = getattr(evidence, field, None)
            if value is not None and value != "":
                item[field] = value
        # Trecho LITERAL do documento citado: o excerto gravado ou, na falta dele, o próprio chunk.
        if "source_excerpt" not in item and evidence.chunk_id is not None:
            chunk = db.get(models.DocumentChunk, evidence.chunk_id)
            if chunk is not None and chunk.content:
                item["source_excerpt"] = chunk.content[:1000]
                if "page" not in item and chunk.page is not None:
                    item["page"] = chunk.page
                if "section" not in item and chunk.section:
                    item["section"] = chunk.section
        item["tem_trecho_documento"] = evidence.chunk_id is not None and bool(item.get("source_excerpt"))
        # Apresentação protege dados pessoais: CPF, RG, e-mail, telefone e dados bancários mascarados
        # (o documento original no armazenamento não é alterado).
        for field in ("fact", "source_excerpt", "interpretation", "hypothesis"):
            if isinstance(item.get(field), str):
                item[field] = redact_pii(item[field], force=True)
        view.append(item)
    return view


@app.get("/api/imoveis/{property_id}")
def get_property(property_id: int, db: Session = Depends(get_db)):
    prop = property_or_404(db, property_id); execution = latest_execution(prop)
    # Veredito mais recente por analysis_version (não depende da ordem incidental do
    # relacionamento ORM). id.desc() é desempate defensivo para mesma versão.
    latest = db.scalar(select(models.Verdict).where(models.Verdict.property_id == property_id).order_by(models.Verdict.analysis_version.desc(), models.Verdict.id.desc()))
    veredito_evidencias = verdict_evidences_view(db, latest.evidence_ids if latest else [])
    juridico = juridical_overview(db, prop)
    checklist = [{"id": r.id, "item_number": r.item.priority, "canonical_key": r.item.canonical_key, "question": r.item.question, "description": r.item.description, "category": r.item.category, "domain": r.item.domain, "origin": r.item.origin, "active": r.item.active, "applicable": r.applicable, "required": r.item.required, "item_version": r.item_version, "state": r.state, "status_padrao": standard_status(r.state, r.applicable), "justificativa": standard_justification(r.state, r.applicable, r.answer, r.interpretation), "answer": r.answer, "confidence": r.confidence, "interpretation": r.interpretation, "risk": r.risk, "resolution_origin": r.resolution_origin, "evidence_ids": sorted(link.evidence_id for link in r.evidence_links), **_checklist_guidance(r, prop.modality)} for r in (execution.results if execution else [])]
    return {"imovel": _property_columns(prop), "leilao": prop.auctions[-1] if prop.auctions else None, "edital": prop.notices[-1] if prop.notices else None, "matricula": prop.registrations[-1] if prop.registrations else None, "fontes": sorted(prop.sources, key=lambda s: s.id), "documentos": [{"id": d.id, "name": d.name, "document_type": d.document_type, "status": d.status, "source": d.source, "versions": [{"id": v.id, "version": v.version, "hash": v.content_hash, "status": v.status} for v in d.versions]} for d in prop.documents], "evidencias": [masked_evidence(e) for e in prop.evidences], "processos": prop.processes, "custos": prop.costs, "dividas": prop.debts, "comparaveis": prop.comparables, "checklist": checklist, "riscos": prop.risks, "analises": sorted(prop.analyses, key=lambda a: a.version), "eventos": prop.events, "veredito": latest, "veredito_evidencias": veredito_evidencias, "juridico": juridico, "financeiro": serialize(build_finance(prop)), "analise_em_processamento": _analysis_running_safe(db, property_id), "analise_ultima": _last_analysis_state(prop), "confronto_documental": _document_comparison_view(prop)}


def _property_columns(prop: models.Property) -> dict:
    """Só as colunas do imóvel. Devolver o objeto ORM fazia o jsonable_encoder serializar todo relacionamento já
    carregado na requisição (documentos, chunks com texto bruto e embedding, caminho de armazenamento, evidências sem
    máscara): vazamento de dados e HTTP 500 quando os chunks tinham embedding (1ª execução real v1.0.4)."""
    return {attr.key: getattr(prop, attr.key) for attr in sa_inspect(prop).mapper.column_attrs}


def _document_comparison_view(prop: models.Property) -> list[dict]:
    """Confronto matrícula × edital (determinístico, sem IA); trechos mascarados para exibição."""
    from .document_comparison import compare_documents
    rows = compare_documents(prop)
    for row in rows:
        for side in ("matricula", "edital"):
            if row.get(side) and isinstance(row[side].get("trecho"), str):
                row[side]["trecho"] = redact_pii(row[side]["trecho"], force=True)
    return rows


def _analysis_running_safe(db: Session, property_id: int) -> bool:
    """Há análise em andamento? (lock advisory retido). Indicador opcional: nunca derruba a leitura do imóvel."""
    try:
        return is_analysis_running(db, property_id)
    except Exception:
        return False


def _last_analysis_state(prop: models.Property) -> dict | None:
    """Status honesto da última análise finalizada (persistido em ``token_usage``); ``legado`` se anterior à correção."""
    last = max(prop.analyses, key=lambda a: a.version, default=None)
    if last is None:
        return None
    usage = last.token_usage or {}
    return {"versao": last.version, "status": usage.get("status") or "legado", "mensagem": usage.get("status_mensagem"), "avisos": usage.get("avisos", [])}

# ============================================================================
# TASK 75.2 — Helpers de CRUD cadastral com histórico/evento.
# Convenção: dado cadastral/factual é editável e gera EntityHistory (before/after)
# + DomainEvent (com domínios afetados). NÃO cria análise automaticamente. O
# resultado financeiro é SEMPRE recalculado pelo motor determinístico (nunca
# editado à mão). Nenhum segredo (ex.: credencial de portal) entra em before/after.
# ============================================================================
def _snapshot(obj, fields: list[str]) -> dict:
    """Snapshot JSON-serializável dos campos cadastrais de um registro ORM."""
    out: dict = {}
    for f in fields:
        v = getattr(obj, f, None)
        if isinstance(v, Decimal):
            v = str(v)
        elif isinstance(v, (date, datetime)):
            v = v.isoformat()
        out[f] = v
    return out


COST_FIELDS = ["category", "description", "amount", "recurring"]
DEBT_FIELDS = ["category", "creditor", "amount", "reference_date", "status", "evidence_id"]
COMPARABLE_FIELDS = ["kind", "price", "rent", "area_m2", "source", "url", "price_type", "collected_at", "listing_date", "address", "neighborhood", "city",
                     "state", "property_type", "bedrooms", "parking_spots", "condition", "condo_fee", "iptu", "area_basis", "distance_km", "listing_ref",
                     "notes", "excluded", "exclusion_reason"]
PROCESS_FIELDS = ["number", "court", "comarca", "nature", "subject", "status", "polo_active", "polo_passive", "distribution_date", "observations", "source", "impact"]
REGISTRATION_FIELDS = ["registration_number", "registry_office", "comarca", "consultation_date", "holder", "observations", "document_version_id"]
NOTICE_FIELDS = ["identifier", "item", "notice_date", "auction_stage", "appraisal_value", "minimum_value", "auction_date", "auctioneer", "observations"]
PROPERTY_FIELDS = ["title", "address", "city", "state", "property_type", "neighborhood", "area_m2", "private_area_m2", "bedrooms", "parking_spots", "description", "origin", "origin_property_code", "inscription", "modality", "system", "status"]
AUCTION_FIELDS = ["auction_date", "auction_stage", "appraisal_value", "bid_value", "first_auction_date", "first_auction_value", "second_auction_date", "second_auction_value", "acquisition_value", "commission_percent", "commission_fixed", "auctioneer", "notice_url"]
AUCTIONEER_FIELDS = ["name", "document", "company", "registration", "phone", "email", "website", "address", "observations", "status"]
# PORTAL: `secret` JAMAIS entra no snapshot. Só `has_secret` representa a credencial.
PORTAL_FIELDS = ["portal", "url", "username", "access_type", "two_factor_enabled", "observations", "status"]
AUCTIONEER_DOC_FIELDS = ["doc_type", "name", "file_path", "version", "observations"]


def _apply_updates(obj, changes: dict) -> None:
    for key, value in changes.items():
        setattr(obj, key, value)


@app.post("/api/imoveis/{property_id}/leilao")
def add_auction(property_id: int, data: schemas.AuctionCreate, db: Session = Depends(get_db)):
    prop = property_or_404(db, property_id); auction = models.Auction(property_id=property_id, **data.model_dump()); db.add(auction); db.flush(); event = record_event(db, prop, "LEILAO_ATUALIZADO", "Auction", auction.id, data.model_dump(mode="json"), ["financeiro", "checklist"]); record_history(db, prop, "Auction", auction.id, "CREATE", None, data.model_dump(mode="json"), event.id); db.commit(); return auction

@app.patch("/api/imoveis/{property_id}/leilao/{auction_id}")
def update_auction(property_id: int, auction_id: int, data: schemas.AuctionUpdate, db: Session = Depends(get_db)):
    """Edita dados cadastrais do leilão (TASK 75.2). Gera histórico before/after e
    evento LEILAO_ATUALIZADO com domínios afetados. NÃO cria análise nem LLM; o
    financeiro é recalculado pelo motor determinístico e devolvido na resposta."""
    prop = property_or_404(db, property_id)
    auction = db.get(models.Auction, auction_id)
    if not auction or auction.property_id != property_id:
        raise HTTPException(404, "Leilão não encontrado para o imóvel")
    before = _snapshot(auction, AUCTION_FIELDS)
    changes = data.model_dump(exclude_unset=True)
    _apply_updates(auction, changes)
    db.flush()
    after = _snapshot(auction, AUCTION_FIELDS)
    event = record_event(db, prop, "LEILAO_ATUALIZADO", "Auction", auction.id, {"changes": list(changes.keys())}, ["financeiro", "checklist"])
    record_history(db, prop, "Auction", auction.id, "UPDATE", before, after, event.id)
    db.commit(); db.refresh(auction)
    return {"leilao": auction, "financeiro": serialize(build_finance(prop)), "evento_id": event.id}

@app.post("/api/imoveis/{property_id}/custos")
def add_cost(property_id: int, data: schemas.CostCreate, db: Session = Depends(get_db)):
    prop = property_or_404(db, property_id)
    item = models.Cost(property_id=property_id, **data.model_dump())
    db.add(item); db.flush()
    payload = data.model_dump(mode="json")
    event = record_event(db, prop, "CUSTO_ADICIONADO", "Cost", item.id, payload, ["financeiro", "checklist"])
    record_history(db, prop, "Cost", item.id, "CREATE", None, payload, event.id)
    db.commit(); db.refresh(item)
    return item

@app.get("/api/imoveis/{property_id}/custos")
def list_costs(property_id: int, db: Session = Depends(get_db)):
    prop = property_or_404(db, property_id)
    costs = db.scalars(select(models.Cost).where(models.Cost.property_id == property_id).order_by(models.Cost.created_at)).all()
    history = db.scalars(select(models.EntityHistory).where(models.EntityHistory.property_id == property_id, models.EntityHistory.entity_type == "Cost").order_by(models.EntityHistory.created_at)).all()
    return {"property_id": prop.id, "custos": costs, "historico": history}

@app.patch("/api/imoveis/{property_id}/custos/{cost_id}")
def update_cost(property_id: int, cost_id: int, data: schemas.CostUpdate, db: Session = Depends(get_db)):
    """Edita um custo (TASK 75.2). Histórico before/after + evento; recalcula o
    financeiro (pendências, preço máximo, definitivo/provisório). Não cria análise."""
    prop = property_or_404(db, property_id)
    item = db.get(models.Cost, cost_id)
    if not item or item.property_id != property_id:
        raise HTTPException(404, "Custo não encontrado para o imóvel")
    before = _snapshot(item, COST_FIELDS)
    changes = data.model_dump(exclude_unset=True)
    _apply_updates(item, changes)
    db.flush()
    after = _snapshot(item, COST_FIELDS)
    event = record_event(db, prop, "CUSTO_ATUALIZADO", "Cost", item.id, {"changes": list(changes.keys())}, ["financeiro", "checklist"])
    record_history(db, prop, "Cost", item.id, "UPDATE", before, after, event.id)
    db.commit(); db.refresh(item)
    return {"custo": item, "financeiro": serialize(build_finance(prop)), "evento_id": event.id}

@app.delete("/api/imoveis/{property_id}/custos/{cost_id}")
def delete_cost(property_id: int, cost_id: int, db: Session = Depends(get_db)):
    """Exclui um custo (dado cadastral, pode ser excluído). Preserva histórico
    (DELETE em EntityHistory) + evento e recalcula o financeiro."""
    prop = property_or_404(db, property_id)
    item = db.get(models.Cost, cost_id)
    if not item or item.property_id != property_id:
        raise HTTPException(404, "Custo não encontrado para o imóvel")
    before = _snapshot(item, COST_FIELDS)
    event = record_event(db, prop, "CUSTO_REMOVIDO", "Cost", item.id, before, ["financeiro", "checklist"])
    record_history(db, prop, "Cost", item.id, "DELETE", before, None, event.id)
    db.delete(item); db.commit()
    return {"property_id": property_id, "removido": cost_id, "financeiro": serialize(build_finance(prop)), "evento_id": event.id}

@app.post("/api/imoveis/{property_id}/dividas")
def add_debt(property_id: int, data: schemas.DebtCreate, db: Session = Depends(get_db)):
    prop = property_or_404(db, property_id)
    ensure_evidence_of_property(db, property_id, data.evidence_id)
    item = models.Debt(property_id=property_id, **data.model_dump())
    db.add(item); db.flush()
    payload = data.model_dump(mode="json")
    event = record_event(db, prop, "DIVIDA_ADICIONADA", "Debt", item.id, payload, ["financeiro", "checklist"])
    record_history(db, prop, "Debt", item.id, "CREATE", None, payload, event.id, data.evidence_id)
    db.commit(); db.refresh(item)
    return item

@app.get("/api/imoveis/{property_id}/dividas")
def list_debts(property_id: int, db: Session = Depends(get_db)):
    prop = property_or_404(db, property_id)
    debts = db.scalars(select(models.Debt).where(models.Debt.property_id == property_id).order_by(models.Debt.created_at)).all()
    history = db.scalars(select(models.EntityHistory).where(models.EntityHistory.property_id == property_id, models.EntityHistory.entity_type == "Debt").order_by(models.EntityHistory.created_at)).all()
    return {"property_id": prop.id, "dividas": debts, "historico": history}

@app.patch("/api/imoveis/{property_id}/dividas/{debt_id}")
def update_debt(property_id: int, debt_id: int, data: schemas.DebtUpdate, db: Session = Depends(get_db)):
    """Edita uma dívida (TASK 75.2). Histórico before/after + evento; recalcula o
    financeiro/pendências. Não cria análise automaticamente."""
    prop = property_or_404(db, property_id)
    item = db.get(models.Debt, debt_id)
    if not item or item.property_id != property_id:
        raise HTTPException(404, "Dívida não encontrada para o imóvel")
    before = _snapshot(item, DEBT_FIELDS)
    changes = data.model_dump(exclude_unset=True)
    ensure_evidence_of_property(db, property_id, changes.get("evidence_id"))
    _apply_updates(item, changes)
    db.flush()
    after = _snapshot(item, DEBT_FIELDS)
    event = record_event(db, prop, "DIVIDA_ATUALIZADA", "Debt", item.id, {"changes": list(changes.keys())}, ["financeiro", "checklist"])
    record_history(db, prop, "Debt", item.id, "UPDATE", before, after, event.id)
    db.commit(); db.refresh(item)
    return {"divida": item, "financeiro": serialize(build_finance(prop)), "evento_id": event.id}

@app.delete("/api/imoveis/{property_id}/dividas/{debt_id}")
def delete_debt(property_id: int, debt_id: int, db: Session = Depends(get_db)):
    """Exclui uma dívida (dado cadastral). Preserva histórico + evento e recalcula."""
    prop = property_or_404(db, property_id)
    item = db.get(models.Debt, debt_id)
    if not item or item.property_id != property_id:
        raise HTTPException(404, "Dívida não encontrada para o imóvel")
    before = _snapshot(item, DEBT_FIELDS)
    event = record_event(db, prop, "DIVIDA_REMOVIDA", "Debt", item.id, before, ["financeiro", "checklist"])
    record_history(db, prop, "Debt", item.id, "DELETE", before, None, event.id)
    db.delete(item); db.commit()
    return {"property_id": property_id, "removido": debt_id, "financeiro": serialize(build_finance(prop)), "evento_id": event.id}

@app.post("/api/imoveis/{property_id}/comparaveis")
def add_comparable(property_id: int, data: schemas.ComparableCreate, db: Session = Depends(get_db)):
    prop = property_or_404(db, property_id)
    item = models.MarketComparable(property_id=property_id, **data.model_dump())
    db.add(item); db.flush()
    payload = data.model_dump(mode="json")
    # TASK 75.2: comparável passa a registrar EntityHistory (antes só havia evento).
    event = record_event(db, prop, "COMPARAVEL_ADICIONADO", "MarketComparable", item.id, payload, impacted_domains("COMPARAVEL_ADICIONADO"))
    record_history(db, prop, "MarketComparable", item.id, "CREATE", None, payload, event.id)
    db.commit(); db.refresh(item)
    return item

@app.get("/api/imoveis/{property_id}/comparaveis")
def list_comparables(property_id: int, db: Session = Depends(get_db)):
    """Lista comparáveis + histórico de alterações (TASK 75.2)."""
    prop = property_or_404(db, property_id)
    comparables = db.scalars(select(models.MarketComparable).where(models.MarketComparable.property_id == property_id).order_by(models.MarketComparable.created_at)).all()
    history = db.scalars(select(models.EntityHistory).where(models.EntityHistory.property_id == property_id, models.EntityHistory.entity_type == "MarketComparable").order_by(models.EntityHistory.created_at)).all()
    return {"property_id": prop.id, "comparaveis": comparables, "historico": history}

@app.patch("/api/imoveis/{property_id}/comparaveis/{comparable_id}")
def update_comparable(property_id: int, comparable_id: int, data: schemas.ComparableUpdate, db: Session = Depends(get_db)):
    """Edita um comparável (TASK 75.2). Histórico before/after + evento; recalcula a
    visão de mercado e o financeiro. Não altera análises históricas."""
    prop = property_or_404(db, property_id)
    item = db.get(models.MarketComparable, comparable_id)
    if not item or item.property_id != property_id:
        raise HTTPException(404, "Comparável não encontrado para o imóvel")
    before = _snapshot(item, COMPARABLE_FIELDS)
    changes = data.model_dump(exclude_unset=True)
    _apply_updates(item, changes)
    db.flush()
    after = _snapshot(item, COMPARABLE_FIELDS)
    event = record_event(db, prop, "COMPARAVEL_ATUALIZADO", "MarketComparable", item.id, {"changes": list(changes.keys())}, ["mercado", "financeiro"])
    record_history(db, prop, "MarketComparable", item.id, "UPDATE", before, after, event.id)
    db.commit(); db.refresh(item)
    comparables = [{"kind": c.kind, "price": c.price, "rent": c.rent, "area_m2": c.area_m2} for c in prop.comparables]
    return {"comparavel": item, "mercado": calculate_market(comparables), "financeiro": serialize(build_finance(prop)), "evento_id": event.id}

@app.delete("/api/imoveis/{property_id}/comparaveis/{comparable_id}")
def delete_comparable(property_id: int, comparable_id: int, db: Session = Depends(get_db)):
    """Exclui um comparável (dado cadastral). Preserva histórico + evento e recalcula."""
    prop = property_or_404(db, property_id)
    item = db.get(models.MarketComparable, comparable_id)
    if not item or item.property_id != property_id:
        raise HTTPException(404, "Comparável não encontrado para o imóvel")
    before = _snapshot(item, COMPARABLE_FIELDS)
    event = record_event(db, prop, "COMPARAVEL_REMOVIDO", "MarketComparable", item.id, before, ["mercado", "financeiro"])
    record_history(db, prop, "MarketComparable", item.id, "DELETE", before, None, event.id)
    db.delete(item); db.commit()
    comparables = [{"kind": c.kind, "price": c.price, "rent": c.rent, "area_m2": c.area_m2} for c in prop.comparables]
    return {"property_id": property_id, "removido": comparable_id, "mercado": calculate_market(comparables), "evento_id": event.id}

@app.post("/api/imoveis/{property_id}/processos")
def add_process(property_id: int, data: schemas.ProcessCreate, db: Session = Depends(get_db)):
    prop = property_or_404(db, property_id)
    ensure_evidence_of_property(db, property_id, data.evidence_id)
    item = models.LegalProcess(property_id=property_id, **data.model_dump())
    db.add(item); db.flush()
    payload = data.model_dump(mode="json")
    event = record_event(db, prop, "PROCESSO_ADICIONADO", "LegalProcess", item.id, payload, ["juridico", "checklist", "financeiro"])
    record_history(db, prop, "LegalProcess", item.id, "CREATE", None, payload, event.id, data.evidence_id)
    db.commit(); db.refresh(item)
    return item

@app.get("/api/imoveis/{property_id}/processos")
def list_processes(property_id: int, db: Session = Depends(get_db)):
    prop = property_or_404(db, property_id)
    processes = db.scalars(select(models.LegalProcess).where(models.LegalProcess.property_id == property_id).order_by(models.LegalProcess.created_at)).all()
    history = db.scalars(select(models.EntityHistory).where(models.EntityHistory.property_id == property_id, models.EntityHistory.entity_type == "LegalProcess").order_by(models.EntityHistory.created_at)).all()
    return {"property_id": prop.id, "processos": processes, "historico": history}

@app.patch("/api/imoveis/{property_id}/processos/{process_id}")
def update_process(property_id: int, process_id: int, data: schemas.ProcessUpdate, db: Session = Depends(get_db)):
    """Edita os dados CADASTRAIS de um processo (TASK 75.2). Histórico before/after +
    evento. NÃO edita movimentações (append-only) nem a correlação determinística
    (link_origin/correlation_level permanecem geridos pelo fluxo jurídico)."""
    prop = property_or_404(db, property_id)
    item = db.get(models.LegalProcess, process_id)
    if not item or item.property_id != property_id:
        raise HTTPException(404, "Processo não encontrado para o imóvel")
    before = _snapshot(item, PROCESS_FIELDS)
    changes = data.model_dump(exclude_unset=True)
    _apply_updates(item, changes)
    db.flush()
    after = _snapshot(item, PROCESS_FIELDS)
    event = record_event(db, prop, "PROCESSO_ATUALIZADO", "LegalProcess", item.id, {"changes": list(changes.keys())}, ["juridico", "checklist"])
    record_history(db, prop, "LegalProcess", item.id, "UPDATE", before, after, event.id)
    db.commit(); db.refresh(item)
    return {"processo": item, "evento_id": event.id}

@app.post("/api/imoveis/{property_id}/processos/{process_id}/movimentacoes")
def add_process_movement(property_id: int, process_id: int, data: schemas.ProcessMovementCreate, db: Session = Depends(get_db)):
    """Adiciona uma movimentação processual (APPEND-ONLY — TASK 75.2 §8/§D). Um novo
    andamento é SEMPRE um novo registro; movimentações não são editadas/sobrescritas."""
    prop = property_or_404(db, property_id)
    process = db.get(models.LegalProcess, process_id)
    if not process or process.property_id != property_id:
        raise HTTPException(404, "Processo não encontrado para o imóvel")
    movement = models.ProcessMovement(process_id=process_id, **data.model_dump())
    db.add(movement); db.flush()
    payload = {"process_id": process_id, **data.model_dump(mode="json")}
    event = record_event(db, prop, "MOVIMENTACAO_PROCESSUAL_ADICIONADA", "ProcessMovement", movement.id, payload, ["juridico", "checklist"])
    record_history(db, prop, "ProcessMovement", movement.id, "CREATE", None, payload, event.id)
    db.commit(); db.refresh(movement)
    return {"process_id": process_id, "movimentacao": {"id": movement.id, "movement_date": movement.movement_date, "description": movement.description, "source": movement.source}, "evento_id": event.id}


class JudicialConsultRequest(BaseModel):
    """Critérios opcionais para a consulta judicial. Quando omitidos, o número do
    processo pode ser informado explicitamente; CPF/CNPJ NÃO são presumidos."""
    process_number: str | None = None
    cpf: str | None = None
    cnpj: str | None = None
    name: str | None = None
    uf: str | None = None
    tribunals: list[str] | None = None
    justice_types: list[str] | None = None


@app.post("/api/imoveis/{property_id}/processos/consultar", dependencies=[Depends(operation_lock("consulta-judicial", "property_id"))])
def consult_judicial(property_id: int, request: JudicialConsultRequest | None = None, db: Session = Depends(get_db)):
    """Consulta a Judicial API (DataJud) e persiste processos/sinais no imóvel.

    Integração HTTP (Entrega 3): não duplica provider/orchestrator/signals. A
    indisponibilidade/timeout da Judicial API NÃO interrompe o restante das
    análises — retorna 200 com ``disponivel=false`` para degradação graciosa.
    """
    prop = property_or_404(db, property_id)
    request = request or JudicialConsultRequest()
    # Monta critérios com os dados disponíveis/autorizados. Não presume CPF/CNPJ:
    # só envia o que o usuário forneceu explicitamente na requisição.
    criteria = {
        "process_number": request.process_number,
        "cpf": request.cpf,
        "cnpj": request.cnpj,
        "name": request.name,
        "uf": request.uf or prop.state,
        "tribunals": request.tribunals or [],
        "justice_types": request.justice_types or [],
    }
    if not any([criteria["process_number"], criteria["cpf"], criteria["cnpj"], criteria["name"]]):
        raise HTTPException(400, "Informe ao menos um critério de pesquisa (número do processo, CPF, CNPJ ou nome).")

    service = JudicialIntegrationService(db)
    try:
        result = service.consult_for_property(prop, criteria)
    except JudicialApiUnavailable as exc:
        # Degradação graciosa: não bloqueia as demais análises do imóvel.
        db.rollback()
        log.warning("consulta judicial indisponivel: property_id=%s motivo=%s", property_id, str(exc)[:200])
        return {"property_id": prop.id, "disponivel": False, "status": "INDISPONIVEL", "mensagem": "Judicial API indisponível; a análise do imóvel não foi interrompida.", "processos_criados": 0, "processos_atualizados": 0, "sinais_criados": 0}
    except JudicialApiError as exc:
        db.rollback()
        log.warning("consulta judicial rejeitada: property_id=%s erro=%s", property_id, str(exc)[:200])
        public_error(502, "Falha ao consultar a Judicial API. Tente novamente mais tarde.", exc, context=f"consultar-judicial property_id={property_id}")

    db.commit()
    log.info("consulta judicial concluida: property_id=%s status=%s criados=%d atualizados=%d sinais=%d",
             property_id, result.status, result.processes_created, result.processes_updated, result.signals_created)
    return {
        "property_id": prop.id,
        "disponivel": True,
        "search_id": result.search_id,
        "status": result.status,
        "processos_criados": result.processes_created,
        "processos_atualizados": result.processes_updated,
        "processos_relevantes": result.processes_relevant,
        "sinais_criados": result.signals_created,
        "fontes": result.sources,
        "avisos": result.warnings,
        "reanalise": result.reanalyze,
    }


class JudicialLinkRequest(BaseModel):
    """Classificação manual do vínculo processo×imóvel (item 7 da task)."""
    link_origin: Literal["MANUAL", "VALIDADA", "NAO_CONFIRMADA"] = "MANUAL"
    observacao: str | None = None


@app.post("/api/imoveis/{property_id}/juridico/processos/{process_id}/vincular")
def link_judicial_process(property_id: int, process_id: int, data: JudicialLinkRequest | None = None, db: Session = Depends(get_db)):
    """Vincula/valida manualmente um processo ao imóvel, registrando a origem do
    vínculo (MANUAL/VALIDADA/NAO_CONFIRMADA). Preserva a correlação determinística
    já calculada (não a sobrescreve) e emite evento para a reanálise incremental."""
    prop = property_or_404(db, property_id)
    process = db.get(models.LegalProcess, process_id)
    if not process or process.property_id != property_id:
        raise HTTPException(404, "Processo não encontrado para o imóvel")
    data = data or JudicialLinkRequest()
    before = {"link_origin": process.link_origin, "observations": process.observations}
    process.link_origin = data.link_origin
    if data.observacao:
        process.observations = data.observacao
    db.flush()
    payload = {"process_id": process.id, "link_origin": process.link_origin, "correlation_level": process.correlation_level}
    event = record_event(db, prop, "PROCESSO_VINCULADO", "LegalProcess", process.id, payload, ["juridico", "checklist"])
    record_history(db, prop, "LegalProcess", process.id, "UPDATE", before, payload, event.id)
    db.commit(); db.refresh(process)
    return {"property_id": prop.id, "processo": process, "evento_id": event.id}


@app.get("/api/imoveis/{property_id}/juridico/riscos")
def list_juridical_risks(property_id: int, db: Session = Depends(get_db)):
    """Riscos jurídicos persistidos do imóvel (categoria juridico), legíveis."""
    property_or_404(db, property_id)
    risks = db.scalars(select(models.Risk).where(models.Risk.property_id == property_id).order_by(models.Risk.analysis_version, models.Risk.id)).all()
    juridicos = [r for r in risks if str(r.category or "").lower() == "juridico"]
    return {"property_id": property_id, "riscos": juridicos}


@app.get("/api/imoveis/{property_id}/juridico/evidencias")
def list_juridical_evidences(property_id: int, db: Session = Depends(get_db)):
    """Evidências jurídicas (category=JURIDICO) com rastreabilidade legível."""
    property_or_404(db, property_id)
    evidences = db.scalars(select(models.Evidence).where(models.Evidence.property_id == property_id, models.Evidence.category == "JURIDICO").order_by(models.Evidence.id)).all()
    return {"property_id": property_id, "evidencias": [
        {"id": e.id, "fato": e.fact, "interpretacao": e.interpretation, "hipotese": e.hypothesis, "confianca": e.confidence, "origem": e.source_excerpt}
        for e in evidences
    ]}

@app.patch("/api/imoveis/{property_id}/checklist/{item_id}")
def update_checklist(property_id: int, item_id: int, data: schemas.ChecklistUpdate, db: Session = Depends(get_db)):
    prop = property_or_404(db, property_id); execution = latest_execution(prop); result = db.get(models.ChecklistResult, item_id)
    if not result or not execution or result.execution_id != execution.id: raise HTTPException(404, "Resultado do Checklist Mestre não encontrado")
    before = {"state": result.state, "answer": result.answer, "confidence": result.confidence}; result.state, result.answer, result.confidence, result.interpretation, result.risk = data.state, data.answer, data.confidence, data.interpretation, data.risk; db.flush(); event = record_event(db, prop, "CHECKLIST_ATUALIZADO", "ChecklistResult", result.id, data.model_dump(), ["checklist", "financeiro", "juridico"]); record_history(db, prop, "ChecklistResult", result.id, "UPDATE", before, data.model_dump(), event.id); db.commit(); db.refresh(result); return result

def document_or_404(db: Session, document_id: int) -> models.Document:
    document = db.get(models.Document, document_id)
    if not document: raise HTTPException(404, "Documento não encontrado")
    return document


def document_snapshot(document: models.Document) -> dict:
    return {"id": document.id, "property_id": document.property_id, "name": document.name, "document_type": document.document_type, "source": document.source, "status": document.status, "created_at": document.created_at, "updated_at": document.updated_at, "versions": [{"id": version.id, "version": version.version, "content_hash": version.content_hash, "extraction_metadata": _public_extraction_metadata(version.extraction_metadata), "status": version.status, "processamento": _version_processing(version), "created_at": version.created_at, "updated_at": version.updated_at} for version in document.versions]}


def _public_extraction_metadata(meta: dict | None) -> dict:
    """Metadados de extração SEM detalhes internos (caminhos do servidor, mensagens brutas de erro)."""
    hidden = {"fallback_reason", "ocr_error", "embedding_last_error", "embedding_lease_owner"}
    return {k: v for k, v in (meta or {}).items() if k not in hidden and not k.startswith("embedding_lease")}


def _version_processing(version: models.DocumentVersion) -> dict | None:
    """Etapas de processamento/prontidão da versão (None fora de uma sessão de banco, ex.: testes com fakes)."""
    from sqlalchemy.orm import object_session
    session = object_session(version)
    if session is None:
        return None
    try:
        return version_processing(session, version)
    except Exception:
        log.warning("prontidao do documento indisponivel: version_id=%s", getattr(version, "id", "?"))
        return None


async def process_document_upload(document: models.Document, file: UploadFile, db: Session):
    # Validação ANTES de tocar no pipeline/storage: tamanho (lido em partes), vazio, nome
    # seguro, MIME e assinatura real do conteúdo. Rejeições (400/413/415) não deixam
    # registro persistido: a exceção sai antes de qualquer commit.
    content = await read_limited(file)
    safe_name = validate_upload(file.filename, getattr(file, "content_type", None), content)
    try:
        log.info("upload de documento: document_id=%s property_id=%s tipo=%s arquivo=%r bytes=%d",
                 document.id, document.property_id, document.document_type, safe_name, len(content))
        version = DocumentPipeline(db).ingest(document, content, safe_name)
        log.info("upload processado: document_id=%s version=%s status=%s", document.id, version.version, version.status)
        return version
    except ValueError as exc:
        document.status = "ERRO"; db.commit()
        log.warning("upload rejeitado (validacao): document_id=%s erro=%s", document.id, sanitize_error(str(exc)))
        raise HTTPException(400, "Documento inválido ou em formato não suportado.") from exc
    except HTTPException:
        raise
    except Exception as exc:
        document.status = "ERRO"; db.commit()
        log.exception("falha ao processar documento: document_id=%s tipo=%s", document.id, type(exc).__name__)
        public_error(422, "Não foi possível processar o documento. Verifique se o arquivo não está protegido ou corrompido.", exc, context=f"upload document_id={document.id}")


@app.post("/api/imoveis/{property_id}/documentos")
async def upload_document(property_id: int, file: UploadFile = File(...), document_type: str | None = Form(None), source: str | None = Form(None), db: Session = Depends(get_db)):
    prop = property_or_404(db, property_id)
    filename = file.filename or "documento"
    document = models.Document(property_id=property_id, name=filename, document_type=document_type or "Outro", source=source or "Upload manual")
    db.add(document); db.flush()
    version = await process_document_upload(document, file, db)
    payload = {"document_id": document.id, "version": version.version, "hash": version.content_hash}
    event = record_event(db, prop, "DOCUMENTO_ADICIONADO", "DocumentVersion", version.id, payload, ["documental", "juridico", "checklist"])
    record_history(db, prop, "DocumentVersion", version.id, "CREATE", None, payload, event.id)
    db.commit(); db.refresh(document)
    return document_snapshot(document)

@app.get("/api/imoveis/{property_id}/documentos")
def list_documents(property_id: int, db: Session = Depends(get_db)):
    property_or_404(db, property_id)
    documents = db.scalars(select(models.Document).where(models.Document.property_id == property_id).order_by(models.Document.created_at)).all()
    from .document_status import for_property as document_situation
    try:
        situation = serialize(document_situation(db, db.get(models.Property, property_id)))
    except Exception:  # noqa: BLE001 - a situação é complementar: nunca derruba a lista de documentos
        log.exception("situacao documental falhou: property_id=%s", property_id)
        situation = None
    return {"property_id": property_id, "documentos": [document_snapshot(document) for document in documents], "situacao_documental": situation}

@app.post("/api/documentos/{document_id}/versoes")
async def add_document_version(document_id: int, file: UploadFile = File(...), document_type: str | None = Form(None), source: str | None = Form(None), db: Session = Depends(get_db)):
    document = document_or_404(db, document_id)
    prop = property_or_404(db, document.property_id)
    if document_type is not None: document.document_type = document_type
    if source is not None: document.source = source
    version = await process_document_upload(document, file, db)
    payload = {"document_id": document.id, "version": version.version, "hash": version.content_hash}
    event = record_event(db, prop, "DOCUMENTO_VERSAO_ADICIONADA", "DocumentVersion", version.id, payload, ["documental", "juridico", "checklist"])
    record_history(db, prop, "DocumentVersion", version.id, "CREATE", None, payload, event.id)
    db.commit(); db.refresh(document)
    return document_snapshot(document)

@app.post("/api/imoveis/{property_id}/evidencias")
def create_evidence(property_id: int, data: schemas.EvidenceCreate, db: Session = Depends(get_db)):
    prop = property_or_404(db, property_id)
    if data.document_version_id is not None:
        version = db.get(models.DocumentVersion, data.document_version_id)
        if not version or version.document.property_id != property_id: raise HTTPException(400, "DocumentVersion não pertence ao imóvel")
    if data.chunk_id is not None:
        chunk = db.get(models.DocumentChunk, data.chunk_id)
        if not chunk or chunk.document_version.document.property_id != property_id: raise HTTPException(400, "DocumentChunk não pertence ao imóvel")
        if data.document_version_id is not None and chunk.document_version_id != data.document_version_id: raise HTTPException(400, "DocumentChunk não pertence à DocumentVersion informada")
    evidence = models.Evidence(property_id=property_id, **data.model_dump())
    db.add(evidence); db.flush(); payload = data.model_dump(mode="json")
    event = record_event(db, prop, "EVIDENCIA_REGISTRADA", "Evidence", evidence.id, payload, ["checklist", "juridico", "documental"])
    record_history(db, prop, "Evidence", evidence.id, "CREATE", None, payload, event.id, evidence.id)
    db.commit(); db.refresh(evidence); return evidence

@app.get("/api/imoveis/{property_id}/evidencias")
def list_evidence(property_id: int, db: Session = Depends(get_db)):
    property_or_404(db, property_id)
    return [masked_evidence(e) for e in db.scalars(select(models.Evidence).where(models.Evidence.property_id == property_id).order_by(models.Evidence.created_at.desc())).all()]

@app.get("/api/imoveis/{property_id}/evidencias/{evidence_id}")
def get_evidence(property_id: int, evidence_id: int, db: Session = Depends(get_db)):
    property_or_404(db, property_id)
    evidence = db.get(models.Evidence, evidence_id)
    if not evidence or evidence.property_id != property_id: raise HTTPException(404, "Evidência não encontrada")
    chunk = db.get(models.DocumentChunk, evidence.chunk_id) if evidence.chunk_id else None
    return {"evidencia": masked_evidence(evidence), "document_version": masked_version(evidence.document_version), "chunk": masked_chunk(chunk), "links": evidence.links}


def masked_version(version: models.DocumentVersion | None) -> dict | None:
    """Versão do documento para resposta: texto normalizado mascarado; caminhos internos do servidor omitidos
    (mesma regra de ``document_snapshot``) e metadados de extração sem detalhes internos."""
    if version is None:
        return None
    hidden = {"original_path", "normalized_path"}
    data = {column.name: getattr(version, column.name) for column in models.DocumentVersion.__table__.columns if column.name not in hidden}
    if isinstance(data.get("normalized_markdown"), str):
        data["normalized_markdown"] = redact_pii(data["normalized_markdown"], force=True)
    data["extraction_metadata"] = _public_extraction_metadata(data.get("extraction_metadata"))
    return data


_EVIDENCE_TEXT_FIELDS = ("fact", "interpretation", "hypothesis", "source_excerpt")


def masked_evidence(evidence: models.Evidence) -> dict:
    """Evidência para RESPOSTA de API: mesmas colunas, com CPF/RG/e-mail/telefone/dados bancários mascarados
    nos campos de texto. Documento, versão, chunk, página, seção e o restante do trecho literal são mantidos
    (rastreabilidade). Trabalha numa cópia: o registro no banco não é alterado."""
    data = {column.name: getattr(evidence, column.name) for column in models.Evidence.__table__.columns}
    for field in _EVIDENCE_TEXT_FIELDS:
        if isinstance(data.get(field), str):
            data[field] = redact_pii(data[field], force=True)
    return data


def masked_chunk(chunk: models.DocumentChunk | None) -> dict | None:
    """Chunk citado, com o conteúdo mascarado. O vetor de embedding não é devolvido (não é informação de leitura)."""
    if chunk is None:
        return None
    data = {column.name: getattr(chunk, column.name) for column in models.DocumentChunk.__table__.columns if column.name != "embedding"}
    if isinstance(data.get("content"), str):
        data["content"] = redact_pii(data["content"], force=True)
    return data

@app.post("/api/imoveis/{property_id}/evidencias/{evidence_id}/links")
def link_evidence(property_id: int, evidence_id: int, data: schemas.EvidenceLinkCreate, db: Session = Depends(get_db)):
    prop = property_or_404(db, property_id)
    evidence = db.get(models.Evidence, evidence_id)
    if not evidence or evidence.property_id != property_id: raise HTTPException(404, "Evidência não encontrada")
    link = models.EvidenceLink(evidence_id=evidence_id, target_type=data.target_type, target_id=data.target_id, relation=data.relation)
    db.add(link); db.flush(); payload = data.model_dump(mode="json") | {"evidence_id": evidence_id}
    event = record_event(db, prop, "EVIDENCIA_VINCULADA", "EvidenceLink", link.id, payload, ["checklist", "juridico", "documental", "financeiro"])
    record_history(db, prop, "EvidenceLink", link.id, "CREATE", None, payload, event.id, evidence_id)
    db.commit(); db.refresh(link); return link

@app.post("/api/imoveis/{property_id}/analisar", dependencies=[Depends(operation_lock("analise", "property_id", message="Já existe uma análise em andamento para este imóvel. Aguarde a conclusão."))],
          responses={401: {"description": "Sem autenticação."}, 403: {"description": "Sem a permissão analysis:write."},
                     404: {"description": "Imóvel não encontrado."}, 409: {"description": "Já existe uma análise em andamento para o imóvel."},
                     422: {"description": "Corpo inválido: domínio desconhecido, mais de 5 domínios ou query com mais de 500 caracteres."},
                     429: {"description": "Limite de operações críticas (por minuto ou simultâneas) excedido."}})
def analyze(property_id: int, request: AnalyzeRequest | None = None, db: Session = Depends(get_db)):
    """Executa uma nova versão de análise (pode acionar LLM). Corpo opcional; veja ``AnalyzeRequest`` para os limites."""
    prop = property_or_404(db, property_id)
    request = request or AnalyzeRequest()
    domains = _normalize_domains(request.domains)
    analysis = create_analysis(db, prop, ",".join(domains), domains, [], f"Domínios afetados: {', '.join(domains)}", [])
    execution = create_execution(db, prop, "REANALISE_INCREMENTAL", analysis.version)
    log.info("analise iniciada: property_id=%s versao=%s dominios=%s", property_id, analysis.version, domains)
    try:
        orchestration = AnalysisOrchestrator(db).run(property_id, domains, request.query, analysis_id=analysis.id)
    except Exception as exc:
        db.rollback()
        log.exception("analise falhou na orquestracao: property_id=%s versao=%s tipo=%s", property_id, analysis.version, type(exc).__name__)
        public_error(502, "Não foi possível concluir a análise agora. Tente novamente em instantes.", exc, context=f"analisar property_id={property_id}")
    agents = [item["agent"] for item in orchestration.get("agent_results", [])]
    analysis.agents_executed = agents
    analysis.model = orchestration.get("model")
    analysis.prompt_version = "radar-analysis-v1"
    analysis.token_usage = {"llm_used": orchestration.get("llm_used", False), "chunks_retrieved": len(orchestration.get("retrieved_chunk_ids", []))}
    execution.analysis_version = analysis.version
    from .registry_chain import registry_for_property
    from .services import persist_registry_findings
    registry = registry_for_property(db, prop.id)
    evidence_ids = persist_agent_findings(db, prop, analysis, execution, orchestration.get("agent_results", []), registry)
    evidence_ids += persist_registry_findings(db, prop, analysis, registry, execution)
    llm_runs = persist_llm_runs(db, prop, analysis, orchestration.get("llm_runs", []))
    analysis.token_usage = {**analysis.token_usage, **serialize(aggregate_llm_usage(llm_runs))}
    # Status HONESTO: calculado das chamadas reais dos agentes e da prontidão dos documentos
    # (antes era sempre "concluida", mesmo com todos os agentes falhando).
    status_info = consolidate_status(runs_for_status(orchestration), property_documents_summary(db, property_id))
    analysis.token_usage = {**analysis.token_usage, "status": status_info["status"], "status_codigo": status_info["codigo"], "status_mensagem": status_info["mensagem"], "avisos": status_info["avisos"]}
    # v1.0.14: pesquisa automática (venda, aluguel, condomínio, portal do IPTU) antes do cálculo, quando há provedor configurado.
    # Falha da pesquisa nunca derruba a análise (savepoint); sem provedor é no-op.
    try:
        from .market_research import run_if_configured
        with db.begin_nested():
            research = run_if_configured(db, prop)
        if research is not None:
            log.info("pesquisa automatica: property_id=%s status=%s comparaveis=%d", property_id, research["status"], len(research["comparaveis_criados"]))
    except Exception:  # noqa: BLE001
        log.exception("pesquisa automatica falhou: property_id=%s", property_id)
    finance = build_finance(prop)
    db.add(models.FinancialAnalysis(property_id=prop.id, analysis_version=analysis.version, inputs={"domains": domains, "chunks": orchestration.get("retrieved_chunk_ids", [])}, outputs=serialize(finance)))
    # Itens do checklist que os dados cadastrados já respondem (ex.: 2º leilão x avaliação) deixam de ser
    # pendência sem depender de IA; só itens ainda PENDENTES são tocados.
    from .services import resolve_checklist_from_data
    resolve_checklist_from_data(db, prop, execution)
    # Condições da venda, ocupação, localização, mercado e premissas respondem os itens que podem responder (evidencias-v1);
    # os que seguem em aberto recebem justificativa própria.
    from .checklist_evidence import resolve_checklist_evidence
    checklist_evidence_ids = resolve_checklist_evidence(db, prop, analysis, execution, registry)
    if checklist_evidence_ids:
        evidence_ids += checklist_evidence_ids
        analysis.evidence_ids = sorted(set((analysis.evidence_ids or []) + checklist_evidence_ids))
    recalculate_risks(db, prop, analysis.version)
    verdict = create_verdict(db, prop, analysis, orchestration.get("verdict"), automated_analysis_available=bool(status_info.get("ia_disponivel")))
    db.commit()
    log.info("analise finalizada: property_id=%s versao=%s status=%s codigo=%s agentes=%s agentes_ok=%d llm_usada=%s modelo=%s chunks=%d evidencias=%d veredito=%s",
             property_id, analysis.version, status_info["status"], status_info["codigo"], agents, status_info["agentes_ok"], orchestration.get("llm_used", False), analysis.model,
             len(orchestration.get("retrieved_chunk_ids", [])), len(evidence_ids), verdict.overall)
    return {"versao": analysis.version, "agentes": agents, "llm_usada": orchestration.get("llm_used", False), "modelo": analysis.model, "chunks_recuperados": orchestration.get("retrieved_chunk_ids", []), "evidencias": evidence_ids, "llm_usage": analysis.token_usage, "financeiro": serialize(verdict.financial), "veredito": verdict.overall, "status": status_info["status"], "status_detalhe": {k: status_info[k] for k in ("codigo", "mensagem", "avisos", "agentes", "agentes_ok", "agentes_total", "ia_disponivel", "documentos_prontos", "documentos_total")}}


@app.get("/api/imoveis/{property_id}/historico")
def history(property_id: int, db: Session = Depends(get_db)):
    property_or_404(db, property_id); return {"eventos": db.scalars(select(models.DomainEvent).where(models.DomainEvent.property_id == property_id).order_by(models.DomainEvent.created_at.desc())).all(), "alteracoes": db.scalars(select(models.EntityHistory).where(models.EntityHistory.property_id == property_id).order_by(models.EntityHistory.created_at.desc())).all(), "analises": db.scalars(select(models.Analysis).where(models.Analysis.property_id == property_id).order_by(models.Analysis.version.desc())).all()}


@app.post("/api/imoveis/{property_id}/eventos/{event_id}/reanalisar", dependencies=[Depends(operation_lock("analise", "property_id", message="Já existe uma análise em andamento para este imóvel. Aguarde a conclusão."))])
def reanalyze_from_event(property_id: int, event_id: int, db: Session = Depends(get_db)):
    """Gatilho operacional da reanálise incremental.

    Apenas valida o imóvel e o evento e delega ao IncrementalAnalysisService
    existente (que decide, via ImpactAnalyzer, se há reanálise e trata o
    commit/rollback). Não duplica a lógica de reanálise.
    """
    property_or_404(db, property_id)
    event = db.get(models.DomainEvent, event_id)
    if not event or event.property_id != property_id:
        raise HTTPException(404, "Evento não encontrado para o imóvel")
    log.info("reanalise incremental solicitada: property_id=%s event_id=%s tipo=%s", property_id, event_id, event.event_type)
    try:
        result = IncrementalAnalysisService(db).run_for_event(event)
    except Exception as exc:
        log.exception("reanalise incremental falhou: property_id=%s event_id=%s tipo=%s", property_id, event_id, type(exc).__name__)
        public_error(502, "Não foi possível concluir a reanálise agora. Tente novamente em instantes.", exc, context=f"reanalisar property_id={property_id} event_id={event_id}")
    log.info("reanalise incremental concluida: property_id=%s event_id=%s status=%s analise_executada=%s versao=%s",
             property_id, event_id, result.get("status"), result.get("analise_executada"), result.get("versao"))
    return result


# ============================================================================
# LEILOEIROS (TASK 75) — cadastro, portais/acessos, documentos e associação.
# Regra de segurança: `secret` do portal NUNCA é retornado em listagens/leituras
# comuns (apenas via endpoint dedicado e auditável). Nunca vai a log/LLM/RAG.
# ============================================================================
def _auctioneer_out(a: models.Auctioneer, with_children: bool = False) -> dict:
    base = {
        "id": a.id, "name": a.name, "document": a.document, "company": a.company,
        "registration": a.registration, "phone": a.phone, "email": a.email,
        "website": a.website, "address": a.address, "observations": a.observations,
        "status": a.status, "created_at": a.created_at, "updated_at": a.updated_at,
    }
    if with_children:
        base["portais"] = [_portal_out(p) for p in a.portals]
        base["documentos"] = [_auctioneer_doc_out(d) for d in a.documents]
    return base


def _portal_out(p: models.PortalAccess) -> dict:
    # NUNCA inclui `secret`. Apenas sinaliza se há credencial salva.
    return {
        "id": p.id, "auctioneer_id": p.auctioneer_id, "portal": p.portal, "url": p.url,
        "username": p.username, "access_type": p.access_type,
        "two_factor_enabled": p.two_factor_enabled, "observations": p.observations,
        "status": p.status, "last_validated_at": p.last_validated_at,
        "has_secret": bool(p.secret),
    }


def _auctioneer_doc_out(d: models.AuctioneerDocument) -> dict:
    return {"id": d.id, "auctioneer_id": d.auctioneer_id, "doc_type": d.doc_type, "name": d.name,
            "file_path": d.file_path, "version": d.version, "observations": d.observations, "created_at": d.created_at}


def _portal_history_snapshot(p: models.PortalAccess) -> dict:
    """Snapshot do portal para EntityHistory/evento. NUNCA inclui `secret` —
    apenas `has_secret` representa a existência da credencial (TASK 75.1/75.2)."""
    snap = _snapshot(p, PORTAL_FIELDS)
    snap["has_secret"] = bool(p.secret)
    return snap


def auctioneer_or_404(db: Session, auctioneer_id: int) -> models.Auctioneer:
    a = db.get(models.Auctioneer, auctioneer_id)
    if not a:
        raise HTTPException(404, "Leiloeiro não encontrado")
    return a


@app.get("/api/leiloeiros")
def list_auctioneers(db: Session = Depends(get_db)):
    rows = db.scalars(select(models.Auctioneer).order_by(models.Auctioneer.name)).all()
    return [_auctioneer_out(a, with_children=True) for a in rows]


@app.post("/api/leiloeiros", status_code=201)
def create_auctioneer(data: schemas.AuctioneerCreate, db: Session = Depends(get_db)):
    a = models.Auctioneer(**data.model_dump())
    db.add(a); db.flush()
    # TASK 75.2: leiloeiro passa a registrar evento + histórico (sem imóvel associado).
    event = record_global_event(db, "LEILOEIRO_CADASTRADO", "Auctioneer", a.id, data.model_dump(mode="json"), ["leiloeiros"])
    record_global_history(db, "Auctioneer", a.id, "CREATE", None, _snapshot(a, AUCTIONEER_FIELDS), event.id)
    db.commit(); db.refresh(a)
    return _auctioneer_out(a, with_children=True)


@app.get("/api/leiloeiros/{auctioneer_id}")
def get_auctioneer(auctioneer_id: int, db: Session = Depends(get_db)):
    return _auctioneer_out(auctioneer_or_404(db, auctioneer_id), with_children=True)


@app.get("/api/leiloeiros/{auctioneer_id}/historico")
def auctioneer_history(auctioneer_id: int, db: Session = Depends(get_db)):
    """Histórico de alterações do leiloeiro, portais e documentos (sem segredos).

    As ids de portais/documentos são resolvidas a partir dos DomainEvents do
    leiloeiro (que PERSISTEM mesmo após a exclusão do filho) + os filhos atuais —
    assim o histórico de uma exclusão continua visível (TASK 75.2.1)."""
    auctioneer_or_404(db, auctioneer_id)
    portal_ids: set[int] = {p.id for p in db.scalars(select(models.PortalAccess).where(models.PortalAccess.auctioneer_id == auctioneer_id)).all()}
    doc_ids: set[int] = {d.id for d in db.scalars(select(models.AuctioneerDocument).where(models.AuctioneerDocument.auctioneer_id == auctioneer_id)).all()}
    # Eventos globais que referenciam este leiloeiro no payload (persistem pós-delete).
    events = db.scalars(select(models.DomainEvent).where(models.DomainEvent.property_id.is_(None))).all()
    for ev in events:
        if (ev.payload or {}).get("auctioneer_id") != auctioneer_id:
            continue
        if ev.aggregate_type == "PortalAccess" and ev.aggregate_id is not None:
            portal_ids.add(ev.aggregate_id)
        elif ev.aggregate_type == "AuctioneerDocument" and ev.aggregate_id is not None:
            doc_ids.add(ev.aggregate_id)
    rows = db.scalars(
        select(models.EntityHistory)
        .where(models.EntityHistory.property_id.is_(None))
        .order_by(models.EntityHistory.created_at)
    ).all()
    hist = [h for h in rows if (h.entity_type == "Auctioneer" and h.entity_id == auctioneer_id)
            or (h.entity_type == "PortalAccess" and h.entity_id in portal_ids)
            or (h.entity_type == "AuctioneerDocument" and h.entity_id in doc_ids)]
    return {"auctioneer_id": auctioneer_id, "alteracoes": hist}


@app.patch("/api/leiloeiros/{auctioneer_id}")
def update_auctioneer(auctioneer_id: int, data: schemas.AuctioneerUpdate, db: Session = Depends(get_db)):
    a = auctioneer_or_404(db, auctioneer_id)
    before = _snapshot(a, AUCTIONEER_FIELDS)
    changes = data.model_dump(exclude_unset=True)
    _apply_updates(a, changes)
    db.flush()
    after = _snapshot(a, AUCTIONEER_FIELDS)
    event = record_global_event(db, "LEILOEIRO_ATUALIZADO", "Auctioneer", a.id, {"changes": list(changes.keys())}, ["leiloeiros"])
    record_global_history(db, "Auctioneer", a.id, "UPDATE", before, after, event.id)
    db.commit(); db.refresh(a)
    return _auctioneer_out(a, with_children=True)


@app.delete("/api/leiloeiros/{auctioneer_id}")
def delete_auctioneer(auctioneer_id: int, db: Session = Depends(get_db)):
    """Exclui um leiloeiro e seus portais/documentos (cascade). Registra histórico/
    evento sem segredos. Se estiver associado a algum leilão, a associação é
    desfeita (auctions.auctioneer_id → None), preservando o texto histórico."""
    a = auctioneer_or_404(db, auctioneer_id)
    linked = db.scalars(select(models.Auction).where(models.Auction.auctioneer_id == auctioneer_id)).all()
    for auction in linked:
        auction.auctioneer_id = None  # preserva o texto `auctioneer` (histórico)
    before = _snapshot(a, AUCTIONEER_FIELDS)
    event = record_global_event(db, "LEILOEIRO_REMOVIDO", "Auctioneer", a.id, before | {"leiloes_desvinculados": [x.id for x in linked]}, ["leiloeiros"])
    record_global_history(db, "Auctioneer", a.id, "DELETE", before, None, event.id)
    db.delete(a); db.commit()
    return {"removido": auctioneer_id, "leiloes_desvinculados": [x.id for x in linked]}


@app.post("/api/leiloeiros/{auctioneer_id}/portais", status_code=201)
def add_portal_access(auctioneer_id: int, data: schemas.PortalAccessCreate, db: Session = Depends(get_db)):
    auctioneer_or_404(db, auctioneer_id)
    payload = data.model_dump()
    plaintext = payload.pop("secret", None)
    # TASK 75.1: a credencial é CIFRADA antes de persistir (nunca texto puro).
    # Falha-fechada: sem chave configurada, recusa salvar a credencial.
    if plaintext:
        if not secrets_crypto.is_configured():
            raise HTTPException(503, "Armazenamento de credenciais indisponível: PORTAL_SECRET_KEY não configurada.")
        payload["secret"] = secrets_crypto.encrypt_secret(plaintext)
    else:
        payload["secret"] = None
    portal = models.PortalAccess(auctioneer_id=auctioneer_id, **payload)
    db.add(portal); db.flush()
    # TASK 75.2: histórico/evento SEM segredo (apenas has_secret).
    snap = _portal_history_snapshot(portal)
    event = record_global_event(db, "PORTAL_ADICIONADO", "PortalAccess", portal.id, snap | {"auctioneer_id": auctioneer_id}, ["leiloeiros"])
    record_global_history(db, "PortalAccess", portal.id, "CREATE", None, snap, event.id)
    db.commit(); db.refresh(portal)
    # Resposta NÃO inclui o secret (apenas has_secret).
    return _portal_out(portal)


@app.patch("/api/leiloeiros/{auctioneer_id}/portais/{portal_id}")
def update_portal_access(auctioneer_id: int, portal_id: int, data: schemas.PortalAccessUpdate, db: Session = Depends(get_db)):
    """Edita dados NÃO secretos do portal (e, opcionalmente, troca a credencial —
    sempre cifrada). A resposta nunca inclui o secret. O histórico NUNCA grava o
    valor da credencial: before/after usam apenas has_secret (TASK 75.1/75.2)."""
    auctioneer_or_404(db, auctioneer_id)
    portal = db.get(models.PortalAccess, portal_id)
    if not portal or portal.auctioneer_id != auctioneer_id:
        raise HTTPException(404, "Portal/acesso não encontrado")
    before = _portal_history_snapshot(portal)
    fields = data.model_dump(exclude_unset=True)
    secret_changed = False
    if "secret" in fields:
        plaintext = fields.pop("secret")
        if plaintext:
            if not secrets_crypto.is_configured():
                raise HTTPException(503, "Armazenamento de credenciais indisponível: PORTAL_SECRET_KEY não configurada.")
            portal.secret = secrets_crypto.encrypt_secret(plaintext)
            secret_changed = True
        else:
            portal.secret = None
            secret_changed = True
    for key, value in fields.items():
        setattr(portal, key, value)
    db.flush()
    after = _portal_history_snapshot(portal)
    event = record_global_event(db, "PORTAL_ATUALIZADO", "PortalAccess", portal.id, {"auctioneer_id": auctioneer_id, "changes": list(fields.keys()), "credencial_alterada": secret_changed}, ["leiloeiros"])
    record_global_history(db, "PortalAccess", portal.id, "UPDATE", before, after, event.id)
    db.commit(); db.refresh(portal)
    return _portal_out(portal)


@app.delete("/api/leiloeiros/{auctioneer_id}/portais/{portal_id}")
def delete_portal_access(auctioneer_id: int, portal_id: int, db: Session = Depends(get_db)):
    """Exclui um portal/acesso. Histórico/evento SEM segredo (só has_secret)."""
    auctioneer_or_404(db, auctioneer_id)
    portal = db.get(models.PortalAccess, portal_id)
    if not portal or portal.auctioneer_id != auctioneer_id:
        raise HTTPException(404, "Portal/acesso não encontrado")
    before = _portal_history_snapshot(portal)
    event = record_global_event(db, "PORTAL_REMOVIDO", "PortalAccess", portal.id, before | {"auctioneer_id": auctioneer_id}, ["leiloeiros"])
    record_global_history(db, "PortalAccess", portal.id, "DELETE", before, None, event.id)
    db.delete(portal); db.commit()
    return {"removido": portal_id, "auctioneer_id": auctioneer_id}


@app.get("/api/leiloeiros/{auctioneer_id}/portais/{portal_id}/credencial")
def reveal_portal_secret(auctioneer_id: int, portal_id: int, x_portal_admin_token: str | None = Header(default=None), db: Session = Depends(get_db)):
    """Endpoint DEDICADO, PROTEGIDO e auditável para recuperar a credencial.

    TASK 75.1: a senha só sai daqui (nunca em GETs comuns), exige o header
    ``X-Portal-Admin-Token`` igual ao ``PORTAL_ADMIN_TOKEN`` do ambiente (falha
    fechada: sem token configurado, o acesso é negado — nunca público). Registra
    um evento de auditoria sem gravar o valor do segredo e descifra sob demanda."""
    expected = settings.portal_admin_token
    if not expected:
        # Falha fechada: sem token de operação configurado, não liberamos a credencial.
        log.warning("tentativa de acesso a credencial sem PORTAL_ADMIN_TOKEN configurado: auctioneer_id=%s portal_id=%s", auctioneer_id, portal_id)
        raise HTTPException(503, "Recuperação de credencial indisponível: proteção de acesso não configurada (PORTAL_ADMIN_TOKEN).")
    if not x_portal_admin_token or x_portal_admin_token != expected:
        raise HTTPException(401, "Token de administração ausente ou inválido para recuperar a credencial.")
    auctioneer_or_404(db, auctioneer_id)
    portal = db.get(models.PortalAccess, portal_id)
    if not portal or portal.auctioneer_id != auctioneer_id:
        raise HTTPException(404, "Portal/acesso não encontrado")
    log.info("credencial de portal acessada (autorizada): auctioneer_id=%s portal_id=%s (valor nao registrado)", auctioneer_id, portal_id)
    return {"portal_id": portal.id, "username": portal.username, "secret": secrets_crypto.decrypt_secret(portal.secret)}


@app.post("/api/leiloeiros/{auctioneer_id}/documentos", status_code=201)
def add_auctioneer_document(auctioneer_id: int, data: schemas.AuctioneerDocumentCreate, db: Session = Depends(get_db)):
    auctioneer_or_404(db, auctioneer_id)
    doc = models.AuctioneerDocument(auctioneer_id=auctioneer_id, **data.model_dump())
    db.add(doc); db.flush()
    payload = data.model_dump(mode="json")
    event = record_global_event(db, "DOCUMENTO_LEILOEIRO_ADICIONADO", "AuctioneerDocument", doc.id, payload | {"auctioneer_id": auctioneer_id}, ["leiloeiros"])
    record_global_history(db, "AuctioneerDocument", doc.id, "CREATE", None, payload, event.id)
    db.commit(); db.refresh(doc)
    return _auctioneer_doc_out(doc)


@app.patch("/api/leiloeiros/{auctioneer_id}/documentos/{document_id}")
def update_auctioneer_document(auctioneer_id: int, document_id: int, data: schemas.AuctioneerDocumentUpdate, db: Session = Depends(get_db)):
    """Edita os METADADOS do documento do leiloeiro (TASK 75.2.1). NÃO sobrescreve
    conteúdo/versionamento (file_path/version são preservados). Histórico before/after
    + evento. Só edita doc_type/name/observations."""
    auctioneer_or_404(db, auctioneer_id)
    doc = db.get(models.AuctioneerDocument, document_id)
    if not doc or doc.auctioneer_id != auctioneer_id:
        raise HTTPException(404, "Documento do leiloeiro não encontrado")
    before = _snapshot(doc, AUCTIONEER_DOC_FIELDS)
    changes = data.model_dump(exclude_unset=True)
    _apply_updates(doc, changes)
    db.flush()
    after = _snapshot(doc, AUCTIONEER_DOC_FIELDS)
    event = record_global_event(db, "DOCUMENTO_LEILOEIRO_ATUALIZADO", "AuctioneerDocument", doc.id, {"auctioneer_id": auctioneer_id, "changes": list(changes.keys())}, ["leiloeiros"])
    record_global_history(db, "AuctioneerDocument", doc.id, "UPDATE", before, after, event.id)
    db.commit(); db.refresh(doc)
    return _auctioneer_doc_out(doc)


@app.delete("/api/leiloeiros/{auctioneer_id}/documentos/{document_id}")
def delete_auctioneer_document(auctioneer_id: int, document_id: int, db: Session = Depends(get_db)):
    """Exclui um documento do leiloeiro. Registra histórico/evento."""
    auctioneer_or_404(db, auctioneer_id)
    doc = db.get(models.AuctioneerDocument, document_id)
    if not doc or doc.auctioneer_id != auctioneer_id:
        raise HTTPException(404, "Documento do leiloeiro não encontrado")
    before = _snapshot(doc, AUCTIONEER_DOC_FIELDS)
    event = record_global_event(db, "DOCUMENTO_LEILOEIRO_REMOVIDO", "AuctioneerDocument", doc.id, before | {"auctioneer_id": auctioneer_id}, ["leiloeiros"])
    record_global_history(db, "AuctioneerDocument", doc.id, "DELETE", before, None, event.id)
    db.delete(doc); db.commit()
    return {"removido": document_id, "auctioneer_id": auctioneer_id}


@app.post("/api/imoveis/{property_id}/leilao/leiloeiro")
def link_auction_auctioneer(property_id: int, data: schemas.AuctionAuctioneerLink, db: Session = Depends(get_db)):
    """Associa o leiloeiro ao leilão corrente do imóvel (preserva o texto histórico)."""
    prop = property_or_404(db, property_id)
    auctioneer = auctioneer_or_404(db, data.auctioneer_id)
    auction = current_auction(prop)
    if auction is None:
        raise HTTPException(400, "Imóvel não possui leilão cadastrado")
    before = {"auctioneer_id": auction.auctioneer_id, "auctioneer": auction.auctioneer}
    auction.auctioneer_id = auctioneer.id
    if not (auction.auctioneer or "").strip():
        auction.auctioneer = auctioneer.name
    db.flush()
    payload = {"auction_id": auction.id, "auctioneer_id": auctioneer.id, "auctioneer_nome": auctioneer.name}
    event = record_event(db, prop, "LEILAO_LEILOEIRO_ASSOCIADO", "Auction", auction.id, payload, ["financeiro", "checklist"])
    record_history(db, prop, "Auction", auction.id, "UPDATE", before, {"auctioneer_id": auction.auctioneer_id, "auctioneer": auction.auctioneer}, event.id)
    db.commit()
    return {"property_id": property_id, "auction_id": auction.id, "auctioneer_id": auctioneer.id, "auctioneer_nome": auctioneer.name}


# ============================================================================
# HUBS GLOBAIS — movidos para backend/app/routers/hubs.py (M0 modularização).
# Contrato preservado (mesmos paths/métodos/respostas); montados via include_router.
# ============================================================================


# ============================================================================
# PÓS-ARREMATAÇÃO (novo módulo). Acompanha a execução real do investimento.
# Convenção do projeto: cada mutação cadastral gera DomainEvent + EntityHistory
# (entram na linha do tempo /historico existente). Ativação sob demanda — imóveis
# apenas analisados não têm PostAuction e seguem o fluxo atual. Reuso: a etapa de
# ação judicial referencia LegalProcess; o estado de ocupação segue em /ocupacao;
# o financeiro da análise (build_finance) NÃO é sobrescrito — o consolidado pós é
# um resumo separado (post_auction_cost_summary).
# ============================================================================
POST_STAGE_FIELDS = ["stage_key", "title", "sort_order", "status", "responsible", "planned_date", "actual_date", "observations", "legal_process_id"]
POST_COST_FIELDS = ["category", "description", "planned_amount", "actual_amount", "status", "competence_date", "payment_date", "supplier", "payment_method", "origin", "document_version_id", "stage_id", "observations"]
OCCUPANT_FIELDS = ["name", "phone", "email", "contact_type", "relationship_label", "next_action", "next_action_date", "observations"]
CONSULTANCY_FIELDS = ["company_name", "cnpj", "responsible", "phone", "email", "address", "services", "status", "selected", "observations"]
NOTIFICATION_FIELDS = ["template_key", "title", "recipient", "notifier", "status", "current_version", "delivery_channel", "sent_at", "receipt_status", "receipt_reference", "observations"]


def _post_auction_or_404(db: Session, property_id: int) -> models.PostAuction:
    pa = get_post_auction(db, property_id)
    if not pa:
        raise HTTPException(409, "Fluxo de pós-arrematação não ativado para este imóvel.")
    return pa


def _stage_out(s: models.PostAuctionStage) -> dict:
    return {"id": s.id, "property_id": s.property_id, "stage_key": s.stage_key, "title": s.title,
            "sort_order": s.sort_order, "status": s.status, "responsible": s.responsible,
            "planned_date": s.planned_date, "actual_date": s.actual_date, "observations": s.observations,
            "legal_process_id": s.legal_process_id, "created_at": s.created_at, "updated_at": s.updated_at}


def _contact_out(c: models.OccupantContact, with_attempts: bool = True) -> dict:
    base = {"id": c.id, "property_id": c.property_id, "name": c.name, "phone": c.phone, "email": c.email,
            "contact_type": c.contact_type, "relationship_label": c.relationship_label,
            "next_action": c.next_action, "next_action_date": c.next_action_date,
            "observations": c.observations, "created_at": c.created_at, "updated_at": c.updated_at}
    if with_attempts:
        base["tentativas"] = [{"id": a.id, "attempt_date": a.attempt_date, "channel": a.channel,
                               "result": a.result, "next_action": a.next_action,
                               "next_action_date": a.next_action_date, "observations": a.observations,
                               "created_at": a.created_at} for a in sorted(c.attempts, key=lambda x: x.id)]
    return base


def _consultancy_out(c: models.Consultancy, with_proposals: bool = True) -> dict:
    base = {"id": c.id, "property_id": c.property_id, "company_name": c.company_name, "cnpj": c.cnpj,
            "responsible": c.responsible, "phone": c.phone, "email": c.email, "address": c.address,
            "services": c.services, "status": c.status, "selected": c.selected,
            "observations": c.observations, "created_at": c.created_at, "updated_at": c.updated_at}
    if with_proposals:
        base["propostas"] = [{"id": p.id, "title": p.title, "fixed_fee": p.fixed_fee,
                              "variable_fee": p.variable_fee, "additional_costs": p.additional_costs,
                              "payment_schedule": p.payment_schedule, "included_scope": p.included_scope,
                              "excluded_scope": p.excluded_scope, "deadline_days": p.deadline_days,
                              "document_version_id": p.document_version_id, "observations": p.observations,
                              "created_at": p.created_at} for p in sorted(c.proposals, key=lambda x: x.id)]
    return base


def _draft_out(d: models.NotificationDraft, with_versions: bool = True) -> dict:
    base = {"id": d.id, "property_id": d.property_id, "template_key": d.template_key, "title": d.title,
            "recipient": d.recipient, "notifier": d.notifier, "status": d.status,
            "current_version": d.current_version, "delivery_channel": d.delivery_channel,
            "sent_at": d.sent_at, "receipt_status": d.receipt_status, "receipt_reference": d.receipt_reference,
            "observations": d.observations, "created_at": d.created_at, "updated_at": d.updated_at}
    if with_versions:
        base["versoes"] = [{"id": v.id, "version": v.version, "body": v.body, "status": v.status,
                            "created_at": v.created_at} for v in sorted(d.versions, key=lambda x: x.version)]
    return base


def _post_auction_out(pa: models.PostAuction) -> dict:
    return {"id": pa.id, "property_id": pa.property_id, "status": pa.status, "current_stage": pa.current_stage,
            "eviction_mode": pa.eviction_mode, "initial_budget": pa.initial_budget,
            "expected_sale_value": pa.expected_sale_value, "observations": pa.observations,
            "activated_at": pa.activated_at, "closed_at": pa.closed_at,
            "created_at": pa.created_at, "updated_at": pa.updated_at}


@app.get("/api/imoveis/{property_id}/pos-arrematacao")
def get_post_auction_overview(property_id: int, db: Session = Depends(get_db)):
    """Visão consolidada do pós-arrematação. Quando não ativado, retorna
    ``ativado=false`` para o front exibir o CTA de ativação (o imóvel segue o fluxo
    atual normalmente)."""
    prop = property_or_404(db, property_id)
    pa = get_post_auction(db, property_id)
    if not pa:
        return {"property_id": property_id, "ativado": False, "pos_arrematacao": None,
                "etapas": [], "custos": [], "contatos": [], "consultorias": [], "minutas": [],
                "resumo_financeiro": post_auction_cost_summary(db, property_id),
                "financeiro_analise": serialize(build_finance(prop))}
    stages = db.scalars(select(models.PostAuctionStage).where(models.PostAuctionStage.property_id == property_id).order_by(models.PostAuctionStage.sort_order, models.PostAuctionStage.id)).all()
    costs = db.scalars(select(models.PostAuctionCost).where(models.PostAuctionCost.property_id == property_id).order_by(models.PostAuctionCost.id)).all()
    contacts = db.scalars(select(models.OccupantContact).where(models.OccupantContact.property_id == property_id).order_by(models.OccupantContact.id)).all()
    consultancies = db.scalars(select(models.Consultancy).where(models.Consultancy.property_id == property_id).order_by(models.Consultancy.id)).all()
    drafts = db.scalars(select(models.NotificationDraft).where(models.NotificationDraft.property_id == property_id).order_by(models.NotificationDraft.id)).all()
    return {
        "property_id": property_id,
        "ativado": True,
        "pos_arrematacao": _post_auction_out(pa),
        "etapas": [_stage_out(s) for s in stages],
        "custos": costs,
        "contatos": [_contact_out(c) for c in contacts],
        "consultorias": [_consultancy_out(c) for c in consultancies],
        "minutas": [_draft_out(d, with_versions=False) for d in drafts],
        "resumo_financeiro": post_auction_cost_summary(db, property_id),
        "financeiro_analise": serialize(build_finance(prop)),
    }


@app.post("/api/imoveis/{property_id}/pos-arrematacao/ativar", status_code=201)
def activate_post_auction(property_id: int, data: schemas.PostAuctionActivate, db: Session = Depends(get_db)):
    """Ativa o fluxo pós-arrematação sob demanda. Idempotente: se já ativo, apenas
    retorna o registro. Congela o orçamento inicial a partir do financeiro da análise
    (custo total determinístico) quando não informado — sem sobrescrever a análise."""
    prop = property_or_404(db, property_id)
    existing = get_post_auction(db, property_id)
    if existing:
        return {"property_id": property_id, "ativado": True, "pos_arrematacao": _post_auction_out(existing), "ja_ativo": True}
    finance = build_finance(prop)
    initial_budget = data.initial_budget
    if initial_budget is None:
        ct = finance.get("custo_total")
        initial_budget = ct if isinstance(ct, Decimal) else (Decimal(str(ct)) if ct is not None else None)
    expected_sale = data.expected_sale_value
    if expected_sale is None:
        mv = finance.get("valor_mercado")
        expected_sale = mv if isinstance(mv, Decimal) else (Decimal(str(mv)) if mv is not None else None)
    pa = models.PostAuction(property_id=property_id, status="EM_ANDAMENTO", eviction_mode=data.eviction_mode,
                            initial_budget=initial_budget, expected_sale_value=expected_sale,
                            observations=data.observations, activated_at=datetime.utcnow())
    db.add(pa); db.flush()
    if data.seed_default_stages:
        seed_default_stages(db, property_id)
    payload = {"eviction_mode": data.eviction_mode, "initial_budget": str(initial_budget) if initial_budget is not None else None}
    event = record_event(db, prop, "POS_ARREMATACAO_ATIVADA", "PostAuction", pa.id, payload, ["financeiro", "desocupacao", "juridico", "checklist"])
    record_history(db, prop, "PostAuction", pa.id, "CREATE", None, payload, event.id)
    db.commit(); db.refresh(pa)
    return {"property_id": property_id, "ativado": True, "pos_arrematacao": _post_auction_out(pa), "evento_id": event.id}


@app.patch("/api/imoveis/{property_id}/pos-arrematacao")
def update_post_auction(property_id: int, data: schemas.PostAuctionUpdate, db: Session = Depends(get_db)):
    """Atualiza estado/modalidade/orçamento do fluxo. Histórico + evento."""
    prop = property_or_404(db, property_id)
    pa = _post_auction_or_404(db, property_id)
    before = _snapshot(pa, ["status", "current_stage", "eviction_mode", "initial_budget", "expected_sale_value", "observations"])
    changes = data.model_dump(exclude_unset=True)
    _apply_updates(pa, changes)
    if changes.get("status") == "CONCLUIDO" and pa.closed_at is None:
        pa.closed_at = datetime.utcnow()
    db.flush()
    after = _snapshot(pa, ["status", "current_stage", "eviction_mode", "initial_budget", "expected_sale_value", "observations"])
    event = record_event(db, prop, "POS_ARREMATACAO_ATUALIZADA", "PostAuction", pa.id, {"changes": list(changes.keys())}, ["financeiro", "desocupacao", "checklist"])
    record_history(db, prop, "PostAuction", pa.id, "UPDATE", before, after, event.id)
    db.commit(); db.refresh(pa)
    return {"pos_arrematacao": _post_auction_out(pa), "resumo_financeiro": serialize(post_auction_cost_summary(db, property_id)), "evento_id": event.id}


# ---- Etapas -----------------------------------------------------------------
@app.post("/api/imoveis/{property_id}/pos-arrematacao/etapas", status_code=201)
def add_stage(property_id: int, data: schemas.StageCreate, db: Session = Depends(get_db)):
    prop = property_or_404(db, property_id)
    _post_auction_or_404(db, property_id)
    stage = models.PostAuctionStage(property_id=property_id, **data.model_dump())
    db.add(stage); db.flush()
    event = record_event(db, prop, "POS_ETAPA_ADICIONADA", "PostAuctionStage", stage.id, data.model_dump(mode="json"), ["desocupacao", "juridico", "checklist"])
    record_history(db, prop, "PostAuctionStage", stage.id, "CREATE", None, data.model_dump(mode="json"), event.id)
    db.commit(); db.refresh(stage)
    return _stage_out(stage)


@app.patch("/api/imoveis/{property_id}/pos-arrematacao/etapas/{stage_id}")
def update_stage(property_id: int, stage_id: int, data: schemas.StageUpdate, db: Session = Depends(get_db)):
    prop = property_or_404(db, property_id)
    stage = db.get(models.PostAuctionStage, stage_id)
    if not stage or stage.property_id != property_id:
        raise HTTPException(404, "Etapa não encontrada para o imóvel")
    before = _snapshot(stage, POST_STAGE_FIELDS)
    changes = data.model_dump(exclude_unset=True)
    _apply_updates(stage, changes)
    db.flush()
    after = _snapshot(stage, POST_STAGE_FIELDS)
    event = record_event(db, prop, "POS_ETAPA_ATUALIZADA", "PostAuctionStage", stage.id, {"changes": list(changes.keys())}, ["desocupacao", "juridico", "checklist"])
    record_history(db, prop, "PostAuctionStage", stage.id, "UPDATE", before, after, event.id)
    db.commit(); db.refresh(stage)
    return {"etapa": _stage_out(stage), "evento_id": event.id}


@app.delete("/api/imoveis/{property_id}/pos-arrematacao/etapas/{stage_id}")
def delete_stage(property_id: int, stage_id: int, db: Session = Depends(get_db)):
    prop = property_or_404(db, property_id)
    stage = db.get(models.PostAuctionStage, stage_id)
    if not stage or stage.property_id != property_id:
        raise HTTPException(404, "Etapa não encontrada para o imóvel")
    before = _snapshot(stage, POST_STAGE_FIELDS)
    event = record_event(db, prop, "POS_ETAPA_REMOVIDA", "PostAuctionStage", stage.id, before, ["desocupacao", "juridico", "checklist"])
    record_history(db, prop, "PostAuctionStage", stage.id, "DELETE", before, None, event.id)
    db.delete(stage); db.commit()
    return {"property_id": property_id, "removido": stage_id, "evento_id": event.id}


# ---- Custos pós-arrematação (previsto/realizado/pago) -----------------------
@app.post("/api/imoveis/{property_id}/pos-arrematacao/custos", status_code=201)
def add_post_cost(property_id: int, data: schemas.PostCostCreate, db: Session = Depends(get_db)):
    prop = property_or_404(db, property_id)
    _post_auction_or_404(db, property_id)
    item = models.PostAuctionCost(property_id=property_id, **data.model_dump())
    db.add(item); db.flush()
    event = record_event(db, prop, "POS_CUSTO_ADICIONADO", "PostAuctionCost", item.id, data.model_dump(mode="json"), ["financeiro", "checklist"])
    record_history(db, prop, "PostAuctionCost", item.id, "CREATE", None, data.model_dump(mode="json"), event.id)
    db.commit(); db.refresh(item)
    return {"custo": item, "resumo_financeiro": serialize(post_auction_cost_summary(db, property_id)), "evento_id": event.id}


@app.patch("/api/imoveis/{property_id}/pos-arrematacao/custos/{cost_id}")
def update_post_cost(property_id: int, cost_id: int, data: schemas.PostCostUpdate, db: Session = Depends(get_db)):
    prop = property_or_404(db, property_id)
    item = db.get(models.PostAuctionCost, cost_id)
    if not item or item.property_id != property_id:
        raise HTTPException(404, "Custo pós-arrematação não encontrado para o imóvel")
    before = _snapshot(item, POST_COST_FIELDS)
    changes = data.model_dump(exclude_unset=True)
    _apply_updates(item, changes)
    db.flush()
    after = _snapshot(item, POST_COST_FIELDS)
    event = record_event(db, prop, "POS_CUSTO_ATUALIZADO", "PostAuctionCost", item.id, {"changes": list(changes.keys())}, ["financeiro", "checklist"])
    record_history(db, prop, "PostAuctionCost", item.id, "UPDATE", before, after, event.id)
    db.commit(); db.refresh(item)
    return {"custo": item, "resumo_financeiro": serialize(post_auction_cost_summary(db, property_id)), "evento_id": event.id}


@app.delete("/api/imoveis/{property_id}/pos-arrematacao/custos/{cost_id}")
def delete_post_cost(property_id: int, cost_id: int, db: Session = Depends(get_db)):
    prop = property_or_404(db, property_id)
    item = db.get(models.PostAuctionCost, cost_id)
    if not item or item.property_id != property_id:
        raise HTTPException(404, "Custo pós-arrematação não encontrado para o imóvel")
    before = _snapshot(item, POST_COST_FIELDS)
    event = record_event(db, prop, "POS_CUSTO_REMOVIDO", "PostAuctionCost", item.id, before, ["financeiro", "checklist"])
    record_history(db, prop, "PostAuctionCost", item.id, "DELETE", before, None, event.id)
    db.delete(item); db.commit()
    return {"property_id": property_id, "removido": cost_id, "resumo_financeiro": serialize(post_auction_cost_summary(db, property_id)), "evento_id": event.id}


# ---- Ocupante e contatos ----------------------------------------------------
@app.post("/api/imoveis/{property_id}/pos-arrematacao/contatos", status_code=201)
def add_contact(property_id: int, data: schemas.OccupantContactCreate, db: Session = Depends(get_db)):
    prop = property_or_404(db, property_id)
    _post_auction_or_404(db, property_id)
    contact = models.OccupantContact(property_id=property_id, **data.model_dump())
    db.add(contact); db.flush()
    event = record_event(db, prop, "POS_CONTATO_ADICIONADO", "OccupantContact", contact.id, data.model_dump(mode="json"), ["desocupacao", "checklist"])
    record_history(db, prop, "OccupantContact", contact.id, "CREATE", None, data.model_dump(mode="json"), event.id)
    db.commit(); db.refresh(contact)
    return _contact_out(contact)


@app.patch("/api/imoveis/{property_id}/pos-arrematacao/contatos/{contact_id}")
def update_contact(property_id: int, contact_id: int, data: schemas.OccupantContactUpdate, db: Session = Depends(get_db)):
    prop = property_or_404(db, property_id)
    contact = db.get(models.OccupantContact, contact_id)
    if not contact or contact.property_id != property_id:
        raise HTTPException(404, "Contato não encontrado para o imóvel")
    before = _snapshot(contact, OCCUPANT_FIELDS)
    changes = data.model_dump(exclude_unset=True)
    _apply_updates(contact, changes)
    db.flush()
    after = _snapshot(contact, OCCUPANT_FIELDS)
    event = record_event(db, prop, "POS_CONTATO_ATUALIZADO", "OccupantContact", contact.id, {"changes": list(changes.keys())}, ["desocupacao", "checklist"])
    record_history(db, prop, "OccupantContact", contact.id, "UPDATE", before, after, event.id)
    db.commit(); db.refresh(contact)
    return _contact_out(contact)


@app.delete("/api/imoveis/{property_id}/pos-arrematacao/contatos/{contact_id}")
def delete_contact(property_id: int, contact_id: int, db: Session = Depends(get_db)):
    prop = property_or_404(db, property_id)
    contact = db.get(models.OccupantContact, contact_id)
    if not contact or contact.property_id != property_id:
        raise HTTPException(404, "Contato não encontrado para o imóvel")
    before = _snapshot(contact, OCCUPANT_FIELDS)
    event = record_event(db, prop, "POS_CONTATO_REMOVIDO", "OccupantContact", contact.id, before, ["desocupacao", "checklist"])
    record_history(db, prop, "OccupantContact", contact.id, "DELETE", before, None, event.id)
    db.delete(contact); db.commit()
    return {"property_id": property_id, "removido": contact_id, "evento_id": event.id}


@app.post("/api/imoveis/{property_id}/pos-arrematacao/contatos/{contact_id}/tentativas", status_code=201)
def add_contact_attempt(property_id: int, contact_id: int, data: schemas.ContactAttemptCreate, db: Session = Depends(get_db)):
    """Registra uma tentativa de contato (append-only)."""
    prop = property_or_404(db, property_id)
    contact = db.get(models.OccupantContact, contact_id)
    if not contact or contact.property_id != property_id:
        raise HTTPException(404, "Contato não encontrado para o imóvel")
    attempt = models.ContactAttempt(contact_id=contact_id, **data.model_dump())
    db.add(attempt); db.flush()
    payload = {"contact_id": contact_id, **data.model_dump(mode="json")}
    event = record_event(db, prop, "POS_CONTATO_TENTATIVA", "ContactAttempt", attempt.id, payload, ["desocupacao", "checklist"])
    record_history(db, prop, "ContactAttempt", attempt.id, "CREATE", None, payload, event.id)
    db.commit(); db.refresh(contact)
    return _contact_out(contact)


# ---- Consultorias e propostas -----------------------------------------------
@app.post("/api/imoveis/{property_id}/pos-arrematacao/consultorias", status_code=201)
def add_consultancy(property_id: int, data: schemas.ConsultancyCreate, db: Session = Depends(get_db)):
    prop = property_or_404(db, property_id)
    _post_auction_or_404(db, property_id)
    c = models.Consultancy(property_id=property_id, **data.model_dump())
    db.add(c); db.flush()
    event = record_event(db, prop, "POS_CONSULTORIA_ADICIONADA", "Consultancy", c.id, data.model_dump(mode="json"), ["desocupacao", "financeiro", "checklist"])
    record_history(db, prop, "Consultancy", c.id, "CREATE", None, data.model_dump(mode="json"), event.id)
    db.commit(); db.refresh(c)
    return _consultancy_out(c)


@app.patch("/api/imoveis/{property_id}/pos-arrematacao/consultorias/{consultancy_id}")
def update_consultancy(property_id: int, consultancy_id: int, data: schemas.ConsultancyUpdate, db: Session = Depends(get_db)):
    prop = property_or_404(db, property_id)
    c = db.get(models.Consultancy, consultancy_id)
    if not c or c.property_id != property_id:
        raise HTTPException(404, "Consultoria não encontrada para o imóvel")
    before = _snapshot(c, CONSULTANCY_FIELDS)
    changes = data.model_dump(exclude_unset=True)
    _apply_updates(c, changes)
    db.flush()
    after = _snapshot(c, CONSULTANCY_FIELDS)
    event = record_event(db, prop, "POS_CONSULTORIA_ATUALIZADA", "Consultancy", c.id, {"changes": list(changes.keys())}, ["desocupacao", "financeiro", "checklist"])
    record_history(db, prop, "Consultancy", c.id, "UPDATE", before, after, event.id)
    db.commit(); db.refresh(c)
    return _consultancy_out(c)


@app.delete("/api/imoveis/{property_id}/pos-arrematacao/consultorias/{consultancy_id}")
def delete_consultancy(property_id: int, consultancy_id: int, db: Session = Depends(get_db)):
    prop = property_or_404(db, property_id)
    c = db.get(models.Consultancy, consultancy_id)
    if not c or c.property_id != property_id:
        raise HTTPException(404, "Consultoria não encontrada para o imóvel")
    before = _snapshot(c, CONSULTANCY_FIELDS)
    event = record_event(db, prop, "POS_CONSULTORIA_REMOVIDA", "Consultancy", c.id, before, ["desocupacao", "financeiro", "checklist"])
    record_history(db, prop, "Consultancy", c.id, "DELETE", before, None, event.id)
    db.delete(c); db.commit()
    return {"property_id": property_id, "removido": consultancy_id, "evento_id": event.id}


@app.post("/api/imoveis/{property_id}/pos-arrematacao/consultorias/{consultancy_id}/propostas", status_code=201)
def add_proposal(property_id: int, consultancy_id: int, data: schemas.ProposalCreate, db: Session = Depends(get_db)):
    """Adiciona uma proposta à consultoria (permite comparar valores/escopo)."""
    prop = property_or_404(db, property_id)
    c = db.get(models.Consultancy, consultancy_id)
    if not c or c.property_id != property_id:
        raise HTTPException(404, "Consultoria não encontrada para o imóvel")
    proposal = models.ConsultancyProposal(consultancy_id=consultancy_id, **data.model_dump())
    db.add(proposal); db.flush()
    payload = {"consultancy_id": consultancy_id, **data.model_dump(mode="json")}
    event = record_event(db, prop, "POS_CONSULTORIA_PROPOSTA", "ConsultancyProposal", proposal.id, payload, ["desocupacao", "financeiro", "checklist"])
    record_history(db, prop, "ConsultancyProposal", proposal.id, "CREATE", None, payload, event.id)
    db.commit(); db.refresh(c)
    return _consultancy_out(c)


# ---- Minutas de notificação extrajudicial (versionadas) ---------------------
@app.post("/api/imoveis/{property_id}/pos-arrematacao/notificacoes", status_code=201)
def add_notification_draft(property_id: int, data: schemas.NotificationDraftCreate, db: Session = Depends(get_db)):
    """Cria uma minuta (rascunho) com a 1ª versão do texto. É uma MINUTA editável,
    não um parecer — sem afirmar validade/recebimento sem comprovação."""
    prop = property_or_404(db, property_id)
    _post_auction_or_404(db, property_id)
    draft = models.NotificationDraft(property_id=property_id, template_key=data.template_key, title=data.title,
                                     recipient=data.recipient, notifier=data.notifier, status="RASCUNHO", current_version=1)
    db.add(draft); db.flush()
    version = models.NotificationDraftVersion(draft_id=draft.id, version=1, body=data.body or "", status="RASCUNHO")
    db.add(version); db.flush()
    payload = {"title": data.title, "recipient": data.recipient, "template_key": data.template_key}
    event = record_event(db, prop, "POS_NOTIFICACAO_CRIADA", "NotificationDraft", draft.id, payload, ["juridico", "desocupacao", "checklist"])
    record_history(db, prop, "NotificationDraft", draft.id, "CREATE", None, payload, event.id)
    db.commit(); db.refresh(draft)
    return _draft_out(draft)


@app.get("/api/imoveis/{property_id}/pos-arrematacao/notificacoes/{draft_id}")
def get_notification_draft(property_id: int, draft_id: int, db: Session = Depends(get_db)):
    property_or_404(db, property_id)
    draft = db.get(models.NotificationDraft, draft_id)
    if not draft or draft.property_id != property_id:
        raise HTTPException(404, "Minuta não encontrada para o imóvel")
    return _draft_out(draft)


@app.post("/api/imoveis/{property_id}/pos-arrematacao/notificacoes/{draft_id}/versoes", status_code=201)
def add_notification_version(property_id: int, draft_id: int, data: schemas.NotificationVersionCreate, db: Session = Depends(get_db)):
    """Salva uma NOVA versão do texto da minuta (append-only; mantém o histórico).
    Nunca sobrescreve versões anteriores."""
    prop = property_or_404(db, property_id)
    draft = db.get(models.NotificationDraft, draft_id)
    if not draft or draft.property_id != property_id:
        raise HTTPException(404, "Minuta não encontrada para o imóvel")
    new_version = draft.current_version + 1
    status = data.status or draft.status
    version = models.NotificationDraftVersion(draft_id=draft.id, version=new_version, body=data.body or "", status=status)
    db.add(version)
    before = {"current_version": draft.current_version, "status": draft.status}
    draft.current_version = new_version
    draft.status = status
    db.flush()
    after = {"current_version": draft.current_version, "status": draft.status}
    event = record_event(db, prop, "POS_NOTIFICACAO_VERSAO", "NotificationDraft", draft.id, {"version": new_version, "status": status}, ["juridico", "desocupacao", "checklist"])
    record_history(db, prop, "NotificationDraft", draft.id, "UPDATE", before, after, event.id)
    db.commit(); db.refresh(draft)
    return _draft_out(draft)


@app.patch("/api/imoveis/{property_id}/pos-arrematacao/notificacoes/{draft_id}")
def update_notification_draft(property_id: int, draft_id: int, data: schemas.NotificationDraftUpdate, db: Session = Depends(get_db)):
    """Edita metadados da minuta e registra envio/recebimento (com evidência). O
    texto (body) NÃO é alterado aqui — use o endpoint de versões."""
    prop = property_or_404(db, property_id)
    draft = db.get(models.NotificationDraft, draft_id)
    if not draft or draft.property_id != property_id:
        raise HTTPException(404, "Minuta não encontrada para o imóvel")
    before = _snapshot(draft, NOTIFICATION_FIELDS)
    changes = data.model_dump(exclude_unset=True)
    _apply_updates(draft, changes)
    db.flush()
    after = _snapshot(draft, NOTIFICATION_FIELDS)
    event = record_event(db, prop, "POS_NOTIFICACAO_ATUALIZADA", "NotificationDraft", draft.id, {"changes": list(changes.keys())}, ["juridico", "desocupacao", "checklist"])
    record_history(db, prop, "NotificationDraft", draft.id, "UPDATE", before, after, event.id)
    db.commit(); db.refresh(draft)
    return _draft_out(draft)


# ============================================================================
# DUE DILIGENCE INTEGRADA (4 frentes). Evolução reuse-first: reusa matrícula,
# processos (Judicial API), débitos (Debt) e eventos; adiciona a frente Localização
# (nova) e um orquestrador de leitura consolidada. Integrações sem credencial ficam
# "NAO_CONFIGURADO" (nunca simula consulta). Ausência de resultado ≠ ausência de risco.
# ============================================================================
LOCATION_FIELDS = ["normalized_address", "latitude", "longitude", "geocode_precision", "geocode_source", "coordinates_confirmed", "observations", "inspected_at", "location_checklist"]


@app.get("/api/imoveis/{property_id}/due-diligence")
def get_due_diligence(property_id: int, db: Session = Depends(get_db)):
    """Visão consolidada das 4 frentes (somente leitura; não dispara consultas)."""
    prop = property_or_404(db, property_id)
    return serialize(due_diligence_overview(db, prop))


@app.get("/api/imoveis/{property_id}/localizacao")
def get_location(property_id: int, db: Session = Depends(get_db)):
    prop = property_or_404(db, property_id)
    return serialize(location_out(db, prop))


@app.put("/api/imoveis/{property_id}/localizacao")
def update_location(property_id: int, data: schemas.LocationUpdate, db: Session = Depends(get_db)):
    """Atualiza coordenadas (manuais), confirmação, observações e checklist de
    localização. Histórico before/after + evento. Reflete pendência de localização
    no checklist (ATENCAO) quando as coordenadas não estão confirmadas."""
    prop = property_or_404(db, property_id)
    loc = ensure_property_location(db, prop)
    before = _snapshot(loc, LOCATION_FIELDS)
    changes = data.model_dump(exclude_unset=True)
    if "location_checklist" in changes and changes["location_checklist"] is not None:
        changes["location_checklist"] = validate_location_checklist(changes["location_checklist"])
    # Coordenadas manuais marcam a fonte como Manual (não sobrescreve geocode automático
    # a menos que o usuário informe explicitamente lat/lng).
    if ("latitude" in changes or "longitude" in changes) and loc.geocode_source is None:
        loc.geocode_source = "Manual"
    _apply_updates(loc, changes)
    db.flush()
    after = _snapshot(loc, LOCATION_FIELDS)
    event = record_event(db, prop, "LOCALIZACAO_ATUALIZADA", "PropertyLocation", loc.id, {"changes": list(changes.keys())}, ["mercado", "checklist"])
    record_history(db, prop, "PropertyLocation", loc.id, "UPDATE", before, after, event.id)
    geocoded = loc.latitude is not None and loc.longitude is not None
    status = "CONSULTADO" if (geocoded and loc.coordinates_confirmed) else ("NECESSITA_REVISAO" if geocoded else "AGUARDANDO_ACAO")
    pend = [] if (geocoded and loc.coordinates_confirmed) else (["Confirmar que o ponto no mapa corresponde à unidade."] if geocoded else ["Coordenadas não informadas/geocodificadas."])
    upsert_due_diligence_front(db, prop, "LOCALIZACAO", status=status, source=loc.geocode_source or "Manual", mode="MANUAL", pendencias=pend, findings_count=1 if geocoded else 0, consulted=True)
    reflect_due_diligence_signals(db, prop, "LOCALIZACAO", pend)
    db.commit()
    return serialize(location_out(db, prop))


@app.post("/api/imoveis/{property_id}/localizacao/geocodificar")
def geocode_location(property_id: int, data: schemas.GeocodeRequest | None = None, db: Session = Depends(get_db)):
    """Geocodifica o endereço via Google Maps quando configurado. Sem API key,
    retorna 200 com ``integracao="NAO_CONFIGURADO"`` e NÃO inventa coordenadas:
    a tela segue com links externos e registro manual (SPEC §7.2)."""
    from .geocoding_client import GeocodingClient, GeocodingUnavailable, GeocodingError, maps_link, street_view_link
    prop = property_or_404(db, property_id)
    data = data or schemas.GeocodeRequest()
    address = data.address or ", ".join(p for p in [prop.address, prop.neighborhood, prop.city, prop.state] if p)
    client = GeocodingClient()
    loc = ensure_property_location(db, prop)
    if not client.configured:
        upsert_due_diligence_front(db, prop, "LOCALIZACAO", status="NAO_CONFIGURADO", source="Google Maps", mode="AUTOMATICO",
                                   pendencias=["Integração Google Maps não configurada; use o link externo e registre coordenadas manualmente."], consulted=False)
        db.commit()
        return {"property_id": prop.id, "integracao": "NAO_CONFIGURADO",
                "mensagem": "Geocodificação automática indisponível (API key não configurada). Use o link externo do Google Maps e registre as coordenadas manualmente.",
                "maps_url": maps_link(address=address), "street_view_url": street_view_link(address=address),
                "localizacao": serialize(location_out(db, prop))}
    try:
        result = client.geocode(address)
    except GeocodingUnavailable as exc:
        db.rollback()
        upsert_due_diligence_front(db, prop, "LOCALIZACAO", status="INDISPONIVEL", source="Google Maps", mode="AUTOMATICO",
                                   pendencias=[f"Geocodificação indisponível: {str(exc)[:120]}"], consulted=False)
        db.commit()
        return {"property_id": prop.id, "integracao": "INDISPONIVEL", "disponivel": False,
                "mensagem": "Geocodificação indisponível no momento; a análise não foi interrompida.",
                "localizacao": serialize(location_out(db, prop))}
    except GeocodingError as exc:
        public_error(502, "Falha ao geocodificar o endereço. Confira o endereço ou tente mais tarde.", exc, context=f"geocodificar property_id={property_id}")
    if not result.found:
        upsert_due_diligence_front(db, prop, "LOCALIZACAO", status="SEM_OCORRENCIA", source="Google Maps", mode="AUTOMATICO",
                                   pendencias=["Endereço não geocodificado (ZERO_RESULTS); confirme/ajuste o endereço."], consulted=True)
        db.commit()
        return {"property_id": prop.id, "integracao": "CONFIGURADO", "geocodificado": False,
                "mensagem": "Endereço não encontrado pela geocodificação.", "localizacao": serialize(location_out(db, prop))}
    loc.normalized_address = result.formatted_address
    loc.latitude = Decimal(str(result.latitude))
    loc.longitude = Decimal(str(result.longitude))
    loc.geocode_precision = result.location_type
    loc.geocode_source = "Google Maps"
    loc.geocoded_at = datetime.utcnow()
    loc.coordinates_confirmed = False  # usuário ainda precisa confirmar que é a unidade
    loc.maps_url = maps_link(latitude=result.latitude, longitude=result.longitude)
    loc.street_view_url = street_view_link(latitude=result.latitude, longitude=result.longitude)
    db.flush()
    event = record_event(db, prop, "LOCALIZACAO_GEOCODIFICADA", "PropertyLocation", loc.id,
                         {"precision": result.location_type, "partial_match": result.partial_match}, ["mercado", "checklist"])
    record_history(db, prop, "PropertyLocation", loc.id, "GEOCODE", None, _snapshot(loc, LOCATION_FIELDS), event.id)
    pend = ["Confirmar que o ponto no mapa corresponde à unidade."]
    if result.partial_match or result.location_type == "APPROXIMATE":
        pend.append("Geocodificação aproximada/parcial — validar o endereço exato.")
    upsert_due_diligence_front(db, prop, "LOCALIZACAO", status="NECESSITA_REVISAO", source="Google Maps", mode="AUTOMATICO",
                               pendencias=pend, findings_count=1, consulted=True)
    reflect_due_diligence_signals(db, prop, "LOCALIZACAO", pend)
    db.commit()
    return {"property_id": prop.id, "integracao": "CONFIGURADO", "geocodificado": True,
            "precisao": result.location_type, "partial_match": result.partial_match,
            "localizacao": serialize(location_out(db, prop))}


@app.post("/api/imoveis/{property_id}/due-diligence/prefeitura/debito", status_code=201)
def add_prefeitura_debt(property_id: int, data: schemas.PrefeituraDebtCreate, db: Session = Depends(get_db)):
    """Registro MANUAL de débito municipal (IPTU/taxas) — reutiliza o aggregate Debt
    (não cria custo duplicado). Preserva data-base e situação; recalcula o financeiro
    sem sobrescrever a análise histórica."""
    prop = property_or_404(db, property_id)
    if data.sem_debito:
        # v1.0.15 (F3): "sem débito" é resultado de consulta (SEM_OCORRENCIA), registrado pela mesma consulta assistida da Central
        # de Débitos. Nenhuma dívida de valor zero é criada; o Resumo e a aba Débitos leem a mesma consulta.
        from . import debt_query_service, debts_service
        from .viability import municipality_id_for
        debts_service.seed_all(db)   # idempotente: catálogo de tipos (como GET /debitos/orientacao-iptu)
        code = "IPTU" if data.category == "IPTU" else "TAXA_MUNICIPAL"
        out = debt_query_service.run_query(db, prop, debt_type_code=code, municipality_id=municipality_id_for(db, prop),
                                           payload={"sem_ocorrencia": True, "mensagem": data.source})
        upsert_due_diligence_front(db, prop, "PREFEITURA", status="CONSULTADO", source=data.source or "Registro manual", mode="MANUAL",
                                   pendencias=[], consulted=True)
        db.commit()
        return {"divida": None, "consulta": out["consulta"], "financeiro": serialize(build_finance(prop)),
                "resumo_prefeitura": serialize(due_diligence_overview(db, prop)["frentes"]["PREFEITURA"]), "evento_id": out["evento_id"]}
    # Mapeia a situação informada para o status do Debt; preserva a distinção
    # INFORMADO/ESTIMADO/CONFIRMADO/CONTESTADO no próprio status (string livre). A natureza (municipal) vem da categoria.
    item = models.Debt(property_id=property_id, category=data.category, creditor=data.creditor or "Prefeitura",
                        amount=data.amount, reference_date=data.reference_date, status=data.status)
    db.add(item); db.flush()
    payload = {"category": data.category, "amount": str(data.amount), "status": data.status, "source": data.source, "reference_date": data.reference_date.isoformat() if data.reference_date else None}
    event = record_event(db, prop, "DIVIDA_ADICIONADA", "Debt", item.id, payload, ["financeiro", "checklist"])
    record_history(db, prop, "Debt", item.id, "CREATE", None, payload, event.id)
    if data.status.upper() == "CONFIRMADO":
        pend = []
    elif data.status.upper() in {"PAGO", "CANCELADO"}:
        # Revisão da PR #12: débito encerrado não é consulta sem ocorrência; a frente não fica "Consultado" por causa dele.
        pend = [f"Débito {data.category} registrado como {data.status.lower()}: isso não é consulta sem ocorrência. Consulte a fonte "
                "oficial para confirmar que não há outros débitos."]
    elif data.status.upper() == "ESTIMADO":
        pend = [f"Débito {data.category} registrado como estimativa: confirme o valor na fonte oficial."]
    elif data.status.upper() == "CONTESTADO":
        pend = [f"Débito {data.category} contestado: confirme o desfecho da contestação na fonte oficial."]
    else:
        pend = [f"Débito {data.category} não confirmado na fonte oficial."]
    upsert_due_diligence_front(db, prop, "PREFEITURA", status="CONSULTADO" if not pend else "CONCLUIDO_COM_PENDENCIAS",
                               source=data.source or "Registro manual", mode="MANUAL", pendencias=pend, consulted=True)
    if pend:
        reflect_due_diligence_signals(db, prop, "PREFEITURA", pend)
    db.commit(); db.refresh(item)
    return {"divida": item, "financeiro": serialize(build_finance(prop)), "resumo_prefeitura": serialize(due_diligence_overview(db, prop)["frentes"]["PREFEITURA"]), "evento_id": event.id}


@app.post("/api/imoveis/{property_id}/due-diligence/{frente}/revisar")
def review_due_diligence_front(property_id: int, frente: str, data: schemas.DueDiligenceFrontReview, db: Session = Depends(get_db)):
    """Marca uma frente como revisada (ou reabre) + anotação do responsável."""
    prop = property_or_404(db, property_id)
    frente = frente.upper()
    if frente not in models.DD_FRENTES:
        raise HTTPException(400, f"Frente inválida. Use uma de: {', '.join(models.DD_FRENTES)}")
    front = get_due_diligence_front(db, prop.id, frente)
    if front is None:
        front = models.DueDiligenceFront(property_id=property_id, frente=frente, status="NECESSITA_REVISAO")
        db.add(front); db.flush()
    front.reviewed = data.reviewed
    front.reviewed_by = data.reviewed_by
    front.reviewed_at = datetime.utcnow() if data.reviewed else None
    if data.summary is not None:
        front.summary = data.summary
    db.flush()
    event = record_event(db, prop, "DILIGENCIA_FRENTE_REVISADA", "DueDiligenceFront", front.id, {"frente": frente, "reviewed": data.reviewed, "by": data.reviewed_by}, ["documental", "juridico", "financeiro", "checklist"])
    record_history(db, prop, "DueDiligenceFront", front.id, "REVIEW", None, {"reviewed": data.reviewed, "by": data.reviewed_by}, event.id)
    db.commit()
    return serialize(due_diligence_overview(db, prop)["frentes"][frente])


# ============================================================================
# CENTRAL JURÍDICA — movida para backend/app/routers/legal_central.py (M0).
# Contrato preservado (mesmos paths/métodos/respostas); montada via include_router.
# ============================================================================
