import { useCallback, useEffect, useState, type FormEvent } from 'react'
import { ExternalLink, MapPin, Plus, RefreshCw, ShieldCheck } from 'lucide-react'
import { Alert, Badge, Button, Card, LoadingState, Section, Select } from '../components/ui'
import {
  addPrefeituraDebt, geocodeLocation, getDueDiligence, reviewFront, updateLocation,
  type DueDiligenceOverview, type FrontSummary,
} from '../services/dueDiligence'

type Props = { propertyId: number }

const RATINGS = ['NAO_VERIFICADO', 'BOM', 'REGULAR', 'RUIM']

// Tom visual por estado da frente (distingue consultado/negativo/não consultado/etc).
const statusTone: Record<string, 'neutral' | 'warning' | 'success' | 'danger' | 'info'> = {
  CONSULTADO: 'success',
  SEM_OCORRENCIA: 'info',
  NAO_INICIADO: 'neutral',
  NAO_CONFIGURADO: 'neutral',
  AGUARDANDO_ACAO: 'warning',
  EM_EXECUCAO: 'warning',
  CONCLUIDO_COM_PENDENCIAS: 'warning',
  NECESSITA_REVISAO: 'warning',
  INDISPONIVEL: 'warning',
  FALHOU: 'danger',
}

const statusLabel: Record<string, string> = {
  CONSULTADO: 'Consultado',
  SEM_OCORRENCIA: 'Sem ocorrência encontrada',
  NAO_INICIADO: 'Não consultado',
  NAO_CONFIGURADO: 'Integração não configurada',
  AGUARDANDO_ACAO: 'Aguardando ação',
  EM_EXECUCAO: 'Em execução',
  CONCLUIDO_COM_PENDENCIAS: 'Concluído com pendências',
  NECESSITA_REVISAO: 'Necessita revisão',
  INDISPONIVEL: 'Consulta indisponível',
  FALHOU: 'Falhou',
}

function money(value: number | string | null | undefined) {
  if (value === undefined || value === null || value === '') return '—'
  const n = Number(value)
  if (Number.isNaN(n)) return String(value)
  return new Intl.NumberFormat('pt-BR', { style: 'currency', currency: 'BRL' }).format(n)
}

const QUERY_TYPE_LABEL: Record<string, string> = { IPTU: 'IPTU', TAXA_MUNICIPAL: 'Taxa municipal', DIVIDA_ATIVA_MUNICIPAL: 'Dívida ativa municipal', OUTRO_DEBITO_MUNICIPAL: 'Outro débito municipal' }
const QUERY_STATUS_LABEL: Record<string, string> = { SEM_OCORRENCIA: 'sem ocorrência', CONCLUIDA: 'com resultado', PARCIAL: 'resultado parcial', REQUER_INTERVENCAO_MANUAL: 'aguardando resultado', INDISPONIVEL: 'indisponível', ERRO: 'falhou', NAO_ENCONTRADO: 'imóvel não encontrado' }

const SITUATION_LABEL: Record<string, string> = { NAO_CONSULTADO: 'não consultado', SEM_OCORRENCIA: 'sem ocorrência', COM_DEBITO: 'com débito', SOMENTE_ENCERRADOS: 'só encerrados', INCONCLUSIVO: 'inconclusivo' }

function typeNames(codes: string[] | undefined): string {
  return (codes ?? []).map((c) => (QUERY_TYPE_LABEL[c] ?? c).toLowerCase().replace(/^iptu$/, 'IPTU')).join(', ')
}

// v1.0.15: nunca consultado ≠ consultado sem ocorrência ≠ consultado com débito. Desconhecido nunca aparece como 0 ou R$ 0,00.
// Missão 1: consulta parcial (só um tipo municipal) nunca aparece como conclusão completa.
function municipalDebtText(front: FrontSummary): string {
  const pending = (front.tipos_pendentes?.length ?? 0) > 0 ? typeNames(front.tipos_pendentes) : ''
  switch (front.estado_debito) {
    case 'COM_DEBITO':
      return `Débitos municipais: ${front.debitos_municipais ?? '—'} · Em aberto: ${money(front.total_em_aberto)} (${front.debito_confirmado ? 'confirmado' : 'informado, não confirmado'})`
        + (pending ? `. Total mínimo conhecido: falta apurar ${pending}.` : '')
    case 'SEM_OCORRENCIA':
      return 'Sem débito na fonte consultada em todos os tipos municipais relevantes (não é certidão negativa).'
    case 'SOMENTE_ENCERRADOS':
      return `Nenhum débito municipal em aberto registrado: ${front.registros_encerrados ?? 0} registro(s) pago(s), quitado(s) ou cancelado(s). Não é resultado de consulta: o débito atual continua desconhecido.`
    case 'INCONCLUSIVO':
      return pending
        ? `Débito municipal desconhecido: apuração parcial, falta apurar ${pending}.`
        : 'Débito municipal desconhecido: há consulta ou registro, mas sem valor apurado.'
    default:
      return 'Débito municipal desconhecido: não consultado.'
  }
}

export function DueDiligenceSection({ propertyId }: Props) {
  const [data, setData] = useState<DueDiligenceOverview | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [actionError, setActionError] = useState('')
  const [busy, setBusy] = useState(false)
  const [debtOpen, setDebtOpen] = useState(false)
  const emptyDebtForm = { category: 'IPTU', hasDebt: 'SIM', amount: '', reference_date: '', status: 'INFORMADO', source: '' }
  const [debtForm, setDebtForm] = useState(emptyDebtForm)
  const [debtError, setDebtError] = useState('')

  const load = useCallback(async () => {
    setLoading(true); setError('')
    try { setData(await getDueDiligence(propertyId)) }
    catch (cause) { setError(cause instanceof Error ? cause.message : 'Não foi possível carregar a due diligence.') }
    finally { setLoading(false) }
  }, [propertyId])

  useEffect(() => { void load() }, [load])

  const run = async (fn: () => Promise<unknown>) => {
    setBusy(true); setActionError('')
    try { await fn(); await load(); return true }
    catch (cause) { setActionError(cause instanceof Error ? cause.message : 'Não foi possível concluir a operação.'); return false }
    finally { setBusy(false) }
  }

  if (loading) return <Section title="Due Diligence" className="dossier-section"><LoadingState label="Carregando due diligence…" /></Section>
  if (error || !data) {
    return (
      <Section title="Due Diligence" className="dossier-section">
        <Card padding="lg" className="dossier-error">
          <Alert tone="danger" title="Não foi possível carregar">{error || 'Sem dados.'}</Alert>
          <Button variant="secondary" onClick={() => void load()}><RefreshCw size={16} /> Tentar novamente</Button>
        </Card>
      </Section>
    )
  }

  const loc = data.localizacao
  const f = data.frentes

  const submitDebt = async (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault()
    setDebtError('')
    const semDebito = debtForm.hasDebt === 'NAO'
    const amount = debtForm.amount.trim().replace(',', '.')
    // v1.0.15: valor vazio nunca vira R$ 0,00. Sem débito é marcado explicitamente e não cria dívida.
    if (!semDebito && !(Number(amount) > 0)) {
      setDebtError('Informe o valor do débito (maior que zero) ou marque "Sem débito na fonte consultada".')
      return
    }
    const ok = await run(() => addPrefeituraDebt(propertyId, {
      category: debtForm.category,
      ...(semDebito ? { sem_debito: true } : { amount, status: debtForm.status, reference_date: debtForm.reference_date.trim() || undefined }),
      source: debtForm.source.trim() || undefined,
    }))
    if (ok) { setDebtOpen(false); setDebtForm(emptyDebtForm) }
  }

  const setRating = (key: string, rating: string) => {
    const checklist: Record<string, string> = {}
    for (const item of loc.location_checklist) checklist[item.key] = item.rating
    checklist[key] = rating
    void run(() => updateLocation(propertyId, { location_checklist: checklist }))
  }

  return (
    <Section title="Due Diligence" description="Investigação integrada: matrícula/ônus, processos judiciais, prefeitura/IPTU e localização. Ausência de resultado não é prova de ausência de risco." className="dossier-section">
      {actionError && <Alert tone="danger" title="Falha na operação" className="dossier-feedback">{actionError}</Alert>}

      <div className="finance-list">
        <FrontCard title="Matrícula e ônus" front={f.MATRICULA} busy={busy} onReview={(r) => void run(() => reviewFront(propertyId, 'MATRICULA', { reviewed: r, reviewed_by: 'usuário' }))}>
          <div className="wizard-muted">Titular: {f.MATRICULA.titular || 'Não confirmado'} · Matrícula: {f.MATRICULA.matricula || '—'}</div>
          <div className="wizard-muted">Importe a matrícula atualizada em Documentos; a extração estruturada alimenta esta frente.</div>
        </FrontCard>

        <FrontCard title="Processos judiciais" front={f.JUDICIAL} busy={busy} onReview={(r) => void run(() => reviewFront(propertyId, 'JUDICIAL', { reviewed: r, reviewed_by: 'usuário' }))}>
          <div className="wizard-muted">Processos: {f.JUDICIAL.processos ?? 0} · Relevantes: {f.JUDICIAL.relevantes ?? 0} · Possíveis homônimos: {f.JUDICIAL.homonimos ?? 0}</div>
          <div className="wizard-muted">Consulta e correlação na aba Processos Jurídicos (reutiliza a Judicial API).</div>
        </FrontCard>

        <FrontCard title="Prefeitura e IPTU" front={f.PREFEITURA} busy={busy} onReview={(r) => void run(() => reviewFront(propertyId, 'PREFEITURA', { reviewed: r, reviewed_by: 'usuário' }))}>
          <div className="wizard-muted">{municipalDebtText(f.PREFEITURA)}</div>
          {f.PREFEITURA.estado_debito !== 'NAO_CONSULTADO' && (f.PREFEITURA.situacao_por_tipo?.length ?? 0) > 0 && (
            <div className="wizard-muted">Por tipo: {f.PREFEITURA.situacao_por_tipo!.map((s) => `${QUERY_TYPE_LABEL[s.tipo] ?? s.tipo}: ${SITUATION_LABEL[s.situacao] ?? s.situacao}`).join(' · ')}</div>
          )}
          {(f.PREFEITURA.consultas_por_tipo?.length ?? 0) > 0 && (
            <div className="wizard-muted">Consultas registradas: {f.PREFEITURA.consultas_por_tipo!.map((c) => `${QUERY_TYPE_LABEL[c.tipo] ?? c.tipo}: ${QUERY_STATUS_LABEL[c.status] ?? c.status}${c.em ? ` em ${new Date(c.em).toLocaleDateString('pt-BR')}` : ''}`).join(' · ')}</div>
          )}
          {f.PREFEITURA.estado_debito === 'COM_DEBITO' && f.PREFEITURA.origem_valor && <div className="wizard-muted">Origem: {f.PREFEITURA.origem_valor}</div>}
          {f.PREFEITURA.estimativa && f.PREFEITURA.estimativa.valor != null && (
            <div className="wizard-muted">Estimativa (não é dívida confirmada): {money(f.PREFEITURA.estimativa.valor)}{f.PREFEITURA.estimativa.origem ? ` (${f.PREFEITURA.estimativa.origem})` : ''}</div>
          )}
          <Button size="sm" variant="ghost" disabled={busy} onClick={() => setDebtOpen((v) => !v)}><Plus size={14} /> Registrar débito (consulta manual)</Button>
          {debtOpen && (
            <form className="dossier-form" onSubmit={submitDebt} noValidate>
              <p className="finance-hint">Só débito municipal. Débito de condomínio é registrado em Débitos e despesas.</p>
              <Select label="Categoria" value={debtForm.category} onChange={(e) => setDebtForm((c) => ({ ...c, category: e.target.value }))}>
                <option value="IPTU">IPTU</option>
                <option value="TAXA">Taxa municipal</option>
              </Select>
              <div className="field" role="radiogroup" aria-label="Resultado da consulta">
                <label><input type="radio" name="dd-resultado" checked={debtForm.hasDebt === 'SIM'} onChange={() => setDebtForm((c) => ({ ...c, hasDebt: 'SIM' }))} /> Há débito</label>{' '}
                <label><input type="radio" name="dd-resultado" checked={debtForm.hasDebt === 'NAO'} onChange={() => setDebtForm((c) => ({ ...c, hasDebt: 'NAO', amount: '' }))} /> Sem débito na fonte consultada</label>
              </div>
              {debtForm.hasDebt === 'SIM' && (
                <>
                  <label className="field"><span>Valor</span><input type="number" step="0.01" min="0.01" required value={debtForm.amount} onChange={(e) => setDebtForm((c) => ({ ...c, amount: e.target.value }))} /></label>
                  <label className="field"><span>Data-base/exercício</span><input type="date" value={debtForm.reference_date} onChange={(e) => setDebtForm((c) => ({ ...c, reference_date: e.target.value }))} /></label>
                  <Select label="Situação" value={debtForm.status} onChange={(e) => setDebtForm((c) => ({ ...c, status: e.target.value }))}>
                    {['INFORMADO', 'ESTIMADO', 'CONFIRMADO', 'CONTESTADO', 'PAGO', 'CANCELADO', 'PENDENTE'].map((o) => <option key={o} value={o}>{o}</option>)}
                  </Select>
                </>
              )}
              <label className="field"><span>Fonte</span><input value={debtForm.source} onChange={(e) => setDebtForm((c) => ({ ...c, source: e.target.value }))} /></label>
              {debtError && <Alert tone="danger">{debtError}</Alert>}
              <div className="dossier-form-actions">
                <Button variant="ghost" type="button" onClick={() => setDebtOpen(false)} disabled={busy}>Cancelar</Button>
                <Button type="submit" loading={busy}>Salvar débito</Button>
              </div>
            </form>
          )}
        </FrontCard>

        <FrontCard title="Localização e entorno" front={f.LOCALIZACAO} busy={busy} onReview={(r) => void run(() => reviewFront(propertyId, 'LOCALIZACAO', { reviewed: r, reviewed_by: 'usuário' }))}>
          <div className="wizard-muted">{loc.endereco}</div>
          <div className="wizard-muted">
            Integração Google Maps: <strong>{loc.integracao_maps === 'CONFIGURADO' ? 'configurada' : 'não configurada'}</strong>
            {loc.latitude != null && loc.longitude != null ? ` · ${loc.latitude}, ${loc.longitude} (${loc.geocode_precision || '—'})` : ' · sem coordenadas'}
          </div>
          <div className="dossier-form-actions" style={{ gap: 8, flexWrap: 'wrap' }}>
            {loc.integracao_maps === 'CONFIGURADO' && (
              <Button size="sm" variant="secondary" disabled={busy} onClick={() => void run(() => geocodeLocation(propertyId))}><MapPin size={14} /> Geocodificar</Button>
            )}
            {loc.maps_url && <a className="link-button" href={loc.maps_url} target="_blank" rel="noreferrer"><ExternalLink size={14} /> Abrir no Google Maps</a>}
            {loc.street_view_url && <a className="link-button" href={loc.street_view_url} target="_blank" rel="noreferrer"><ExternalLink size={14} /> Street View</a>}
            {loc.latitude != null && (
              <Button size="sm" variant="ghost" disabled={busy} onClick={() => void run(() => updateLocation(propertyId, { coordinates_confirmed: !loc.coordinates_confirmed }))}>
                <ShieldCheck size={14} /> {loc.coordinates_confirmed ? 'Ponto confirmado' : 'Confirmar que o ponto é a unidade'}
              </Button>
            )}
          </div>
          <div className="dd-checklist">
            <p className="eyebrow">CHECKLIST DE LOCALIZAÇÃO</p>
            {loc.location_checklist.map((item) => (
              <div key={item.key} className="dd-checklist-row" style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 8 }}>
                <span>{item.label}</span>
                <Select aria-label={item.label} value={item.rating} disabled={busy} onChange={(e) => setRating(item.key, e.target.value)}>
                  {RATINGS.map((r) => <option key={r} value={r}>{r.replace('_', ' ')}</option>)}
                </Select>
              </div>
            ))}
            <p className="finance-hint">A avaliação se limita a características observáveis do local; não se infere perfil socioeconômico das pessoas nem a condição interna do imóvel a partir da fachada.</p>
          </div>
        </FrontCard>
      </div>
    </Section>
  )
}

function FrontCard({ title, front, busy, onReview, children }: { title: string; front: FrontSummary; busy: boolean; onReview: (reviewed: boolean) => void; children?: React.ReactNode }) {
  return (
    <Card padding="lg" className="finance-card dd-front-card">
      <div className="dossier-current-head">
        <div><p className="eyebrow">{title}</p></div>
        <Badge tone={statusTone[front.status] ?? 'neutral'} size="sm">{statusLabel[front.status] ?? front.status}</Badge>
      </div>
      {front.integracao && front.integracao !== 'CONFIGURADO' && (
        <Alert tone="info" title="Integração não configurada">A consulta automática desta fonte exige configuração/credencial. Use a importação/consulta manual.</Alert>
      )}
      {children}
      {Array.isArray(front.pendencias) && front.pendencias.length > 0 && (
        <div className="finance-pendencias">
          <strong>Pendências</strong>
          <ul>{front.pendencias.map((p, i) => <li key={i}>{p}</li>)}</ul>
        </div>
      )}
      <div className="dossier-form-actions">
        <span className="wizard-muted">{front.ultima_consulta ? `Última consulta: ${new Date(front.ultima_consulta).toLocaleString('pt-BR')}` : 'Nunca consultado'}</span>
        <Button size="sm" variant="ghost" disabled={busy} onClick={() => onReview(!front.revisado)}>
          {front.revisado ? 'Revisado ✓' : 'Marcar como revisado'}
        </Button>
      </div>
    </Card>
  )
}
