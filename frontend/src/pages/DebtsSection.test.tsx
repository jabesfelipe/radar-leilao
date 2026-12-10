import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { DebtsSection } from './DebtsSection'

function ok(body: unknown, status = 200) {
  return Promise.resolve({ ok: status < 400, status, json: () => Promise.resolve(body) }) as Promise<Response>
}

const debts = {
  property_id: 5,
  debitos: [],
  legado_debts: [],
  consolidacao: {
    property_id: 5,
    totais: { confirmados: 1000, informados: 500, estimados: 0, despesas_previstas: 0, nao_apurados: 0 },
    contagens: { confirmados: 1, informados: 1, estimados: 0, despesas_previstas: 0, nao_apurados: 0 },
    exposicao_passivo_com_ressalva: 1500,
    ressalvas: ['Estimativas não entram como passivo confirmado.'],
  },
}

const consultas = {
  property_id: 5,
  consultas: [{ id: 1, debt_type_code: 'IPTU', municipality_id: 1, provider: 'manual_assistida', mode: 'ASSISTIDA', status: 'REQUER_INTERVENCAO_MANUAL', attempts: 1, message: 'Aguardando operador.' }],
}

function routeFetch() {
  globalThis.fetch = vi.fn((input: RequestInfo | URL) => {
    const url = String(input)
    if (url.includes('/debitos/consultas')) return ok(consultas)
    if (url.includes('/debitos/estimar-condominio')) return ok({ property_id: 5, estimativa: { possivel: true, cenarios: { conservador: 13200, provavel: 12000, otimista: 8400 }, confianca: 'MEDIA', memoria_calculo: {}, parametros_usados: [], ressalva: 'Valor ESTIMADO; não comprova dívida.' }, alertas_idade: { nivel: 'ATENCAO', conclusivo: true, mensagem: 'Imóvel com 12 anos.', limites: { nivel_1_anos: 10, nivel_2_anos: 15 } }, estimativa_id: null })
    if (url.includes('/debitos')) return ok(debts)
    return ok({})
  }) as unknown as typeof fetch
}

describe('DebtsSection', () => {
  beforeEach(() => { vi.restoreAllMocks(); routeFetch() })

  it('mostra a consolidação por natureza e a exposição de passivo', async () => {
    render(<DebtsSection propertyId={5} />)
    expect(await screen.findByText('CONSOLIDAÇÃO POR NATUREZA')).toBeInTheDocument()
    expect(screen.getByText('Confirmados')).toBeInTheDocument()
    expect(screen.getByText(/Estimativas não entram como passivo confirmado/i)).toBeInTheDocument()
  })

  // v1.0.15 (F7): sem registro e sem consulta, a exposição é desconhecida (nunca R$ 0,00).
  it('sem débitos nem consultas mostra exposição desconhecida, sem R$ 0,00', async () => {
    const vazio = { ...debts, consolidacao: { ...debts.consolidacao, estado: 'NAO_CONSULTADO', exposicao_passivo_com_ressalva: null,
      texto: 'Não existem débitos registrados nem consultas realizadas. A exposição de passivo é desconhecida.',
      totais: { confirmados: 0, informados: 0, estimados: 0, despesas_previstas: 0, nao_apurados: 0 },
      contagens: { confirmados: 0, informados: 0, estimados: 0, despesas_previstas: 0, nao_apurados: 0 } } }
    globalThis.fetch = vi.fn((input: RequestInfo | URL) => {
      const url = String(input)
      if (url.includes('/debitos/consultas')) return ok({ property_id: 5, consultas: [] })
      if (url.includes('/debitos')) return ok(vazio)
      return ok({})
    }) as unknown as typeof fetch
    render(<DebtsSection propertyId={5} />)
    expect(await screen.findByText('Exposição de passivo desconhecida')).toBeInTheDocument()
    expect(screen.getByText(/Não existem débitos registrados nem consultas realizadas/)).toBeInTheDocument()
    expect(screen.queryByText(/R\$\s?0,00/)).toBeNull()
  })

  it('só débitos encerrados (sem consulta) mostram exposição desconhecida, não R$ 0,00', async () => {
    const encerrados = { ...debts, consolidacao: { ...debts.consolidacao, estado: 'SOMENTE_ENCERRADOS', exposicao_passivo_com_ressalva: null,
      totais: { confirmados: 0, informados: 0, estimados: 0, despesas_previstas: 0, nao_apurados: 0 },
      contagens: { confirmados: 0, informados: 0, estimados: 0, despesas_previstas: 0, nao_apurados: 0 },
      texto: 'Só há débitos registrados como pagos, quitados ou cancelados, e nenhuma consulta sem ocorrência. Isso não é resultado de consulta: a exposição de passivo atual é desconhecida.' } }
    globalThis.fetch = vi.fn((input: RequestInfo | URL) => {
      const url = String(input)
      if (url.includes('/debitos/consultas')) return ok({ property_id: 5, consultas: [] })
      if (url.includes('/debitos')) return ok(encerrados)
      return ok({})
    }) as unknown as typeof fetch
    render(<DebtsSection propertyId={5} />)
    expect(await screen.findByText('Exposição de passivo desconhecida')).toBeInTheDocument()
    expect(screen.getByText(/Isso não é resultado de consulta/)).toBeInTheDocument()
    expect(screen.queryByText(/R\$\s?0,00/)).toBeNull()
  })

  // Missão 1: só estimativa ou valor não apurado mostra os totais por natureza, mas a exposição continua desconhecida.
  it('registros sem valor apurado mostram os totais e exposição desconhecida, sem R$ 0,00 de passivo', async () => {
    const inconclusivo = { ...debts, consolidacao: { ...debts.consolidacao, estado: 'INCONCLUSIVO', exposicao_passivo_com_ressalva: null,
      texto: 'Há débitos registrados, mas nenhum com valor apurado (estimativa, valor não informado ou consulta indisponível). A exposição de passivo é desconhecida.',
      totais: { confirmados: 0, informados: 0, estimados: 500, despesas_previstas: 0, nao_apurados: 0 },
      contagens: { confirmados: 0, informados: 0, estimados: 1, despesas_previstas: 0, nao_apurados: 0 } } }
    globalThis.fetch = vi.fn((input: RequestInfo | URL) => {
      const url = String(input)
      if (url.includes('/debitos/consultas')) return ok({ property_id: 5, consultas: [] })
      if (url.includes('/debitos')) return ok(inconclusivo)
      return ok({})
    }) as unknown as typeof fetch
    render(<DebtsSection propertyId={5} />)
    expect(await screen.findByText('Exposição de passivo desconhecida')).toBeInTheDocument()
    expect(screen.getByText('Estimados')).toBeInTheDocument()
    expect(screen.getByText('Desconhecida')).toBeInTheDocument()
  })

  it('consulta sem ocorrência mostra o texto e a exposição desconhecida', async () => {
    const sem = { ...debts, consolidacao: { ...debts.consolidacao, estado: 'SEM_OCORRENCIA', exposicao_passivo_com_ressalva: null,
      texto: 'Sem débito na fonte consultada (IPTU). Os tipos de débito não consultados (inclusive condomínio) continuam desconhecidos: a exposição de passivo total é desconhecida.',
      totais: { confirmados: 0, informados: 0, estimados: 0, despesas_previstas: 0, nao_apurados: 0 },
      contagens: { confirmados: 0, informados: 0, estimados: 0, despesas_previstas: 0, nao_apurados: 0 } } }
    globalThis.fetch = vi.fn((input: RequestInfo | URL) => {
      const url = String(input)
      if (url.includes('/debitos/consultas')) return ok({ property_id: 5, consultas: [] })
      if (url.includes('/debitos')) return ok(sem)
      return ok({})
    }) as unknown as typeof fetch
    render(<DebtsSection propertyId={5} />)
    expect(await screen.findByText(/inclusive condomínio/)).toBeInTheDocument()
    expect(screen.getByText('Desconhecida')).toBeInTheDocument()
  })

  it('lista o histórico de consultas com o status padronizado', async () => {
    render(<DebtsSection propertyId={5} />)
    expect(await screen.findByText('REQUER_INTERVENCAO_MANUAL')).toBeInTheDocument()
  })

  it('calcula a estimativa condominial com 3 cenários e ressalva', async () => {
    render(<DebtsSection propertyId={5} />)
    await screen.findByText('CONSOLIDAÇÃO POR NATUREZA')
    fireEvent.click(screen.getByRole('button', { name: 'Calcular estimativa' }))
    await waitFor(() => expect(screen.getByText(/Valor ESTIMADO/i)).toBeInTheDocument())
    expect(screen.getByText('Conservador')).toBeInTheDocument()
  })
})
