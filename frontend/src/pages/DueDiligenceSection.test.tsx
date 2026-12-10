import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { DueDiligenceSection } from './DueDiligenceSection'

function response(body: unknown, ok = true, status = 200) {
  return Promise.resolve({ ok, status, json: () => Promise.resolve(body) }) as Promise<Response>
}

const overview = {
  property_id: 7,
  frentes: {
    MATRICULA: { frente: 'MATRICULA', status: 'NAO_INICIADO', integracao: 'NAO_CONFIGURADO', pendencias: ['Matrícula atualizada não importada/consultada.'], achados: 0, revisado: false, titular: null, matricula: null },
    JUDICIAL: { frente: 'JUDICIAL', status: 'CONSULTADO', integracao: 'CONFIGURADO', pendencias: [], achados: 2, revisado: false, processos: 2, relevantes: 1, homonimos: 1 },
    PREFEITURA: { frente: 'PREFEITURA', status: 'NAO_INICIADO', integracao: 'NAO_CONFIGURADO', pendencias: [], achados: 0, revisado: false, estado_debito: 'NAO_CONSULTADO', debitos_municipais: null, total_em_aberto: null },
    LOCALIZACAO: { frente: 'LOCALIZACAO', status: 'NAO_INICIADO', integracao: 'NAO_CONFIGURADO', pendencias: ['Coordenadas não geocodificadas/confirmadas.'], achados: 0, revisado: false, geocodificado: false, coordenadas_confirmadas: false },
  },
  localizacao: {
    property_id: 7,
    endereco: 'Rua Teste, 100, Curitiba, PR',
    latitude: null,
    longitude: null,
    coordinates_confirmed: false,
    maps_url: 'https://www.google.com/maps/search/?api=1&query=Rua%20Teste',
    street_view_url: 'https://www.google.com/maps/search/?api=1&query=Rua%20Teste&layer=c',
    location_checklist: [
      { key: 'acesso_viario', label: 'Acesso viário', rating: 'NAO_VERIFICADO' },
      { key: 'transporte_publico', label: 'Transporte público', rating: 'NAO_VERIFICADO' },
    ],
    observations: null,
    integracao_maps: 'NAO_CONFIGURADO',
  },
}

describe('DueDiligenceSection', () => {
  beforeEach(() => {
    vi.restoreAllMocks()
    globalThis.fetch = vi.fn()
  })

  it('exibe os quatro cards de due diligence', async () => {
    vi.mocked(fetch).mockReturnValueOnce(response(overview))
    render(<DueDiligenceSection propertyId={7} />)
    expect(await screen.findByText('Matrícula e ônus')).toBeInTheDocument()
    expect(screen.getByText('Processos judiciais')).toBeInTheDocument()
    expect(screen.getByText('Prefeitura e IPTU')).toBeInTheDocument()
    expect(screen.getByText('Localização e entorno')).toBeInTheDocument()
  })

  it('distingue estados: consultado x não consultado x não configurado', async () => {
    vi.mocked(fetch).mockReturnValueOnce(response(overview))
    render(<DueDiligenceSection propertyId={7} />)
    await screen.findByText('Matrícula e ônus')
    expect(screen.getByText('Consultado')).toBeInTheDocument()       // JUDICIAL
    expect(screen.getAllByText('Não consultado').length).toBeGreaterThan(0)  // MATRICULA/PREFEITURA/LOCALIZACAO
    // nunca usa "sem riscos"
    expect(screen.queryByText(/sem riscos/i)).toBeNull()
  })

  it('mostra links externos e status de integração não configurada na localização', async () => {
    vi.mocked(fetch).mockReturnValueOnce(response(overview))
    render(<DueDiligenceSection propertyId={7} />)
    await screen.findByText('Localização e entorno')
    expect(screen.getByText('Abrir no Google Maps')).toBeInTheDocument()
    expect(screen.getByText('Street View')).toBeInTheDocument()
    // checklist de localização renderizado
    expect(screen.getByText('Acesso viário')).toBeInTheDocument()
  })

  it('registra um débito municipal (consulta manual) reutilizando /dividas', async () => {
    vi.mocked(fetch)
      .mockReturnValueOnce(response(overview))
      .mockReturnValueOnce(response({ divida: {}, financeiro: {} }))
      .mockReturnValueOnce(response(overview))
    render(<DueDiligenceSection propertyId={7} />)
    await screen.findByText('Prefeitura e IPTU')
    fireEvent.click(screen.getByRole('button', { name: /Registrar débito/ }))
    fireEvent.change(screen.getByLabelText('Valor'), { target: { value: '1200' } })
    fireEvent.click(screen.getByRole('button', { name: 'Salvar débito' }))
    await waitFor(() => {
      const call = vi.mocked(fetch).mock.calls.find(([url, init]) => String(url).endsWith('/due-diligence/prefeitura/debito') && init?.method === 'POST')
      expect(call).toBeTruthy()
      const body = JSON.parse(String(call?.[1]?.body))
      expect(body.amount).toBe('1200')
      expect(body.sem_debito).toBeUndefined()
    })
  })

  // v1.0.15 (F2): imóvel nunca consultado (caso do imóvel 7) não mostra 0 nem R$ 0,00.
  it('débito municipal nunca consultado aparece como desconhecido, sem zero', async () => {
    vi.mocked(fetch).mockReturnValueOnce(response(overview))
    render(<DueDiligenceSection propertyId={7} />)
    await screen.findByText('Prefeitura e IPTU')
    expect(screen.getByText('Débito municipal desconhecido: não consultado.')).toBeInTheDocument()
    expect(screen.queryByText(/R\$\s?0,00/)).toBeNull()
    expect(screen.queryByText(/Débitos municipais: 0/)).toBeNull()
  })

  it('consulta sem ocorrência e consulta com débito têm textos distintos', async () => {
    const semOcorrencia = { ...overview, frentes: { ...overview.frentes, PREFEITURA: { ...overview.frentes.PREFEITURA, status: 'CONSULTADO', estado_debito: 'SEM_OCORRENCIA', debitos_municipais: 0, total_em_aberto: 0 } } }
    vi.mocked(fetch).mockReturnValueOnce(response(semOcorrencia))
    const { unmount } = render(<DueDiligenceSection propertyId={7} />)
    expect(await screen.findByText('Sem débito na fonte consultada em todos os tipos municipais relevantes (não é certidão negativa).')).toBeInTheDocument()
    unmount()
    const comDebito = { ...overview, frentes: { ...overview.frentes, PREFEITURA: { ...overview.frentes.PREFEITURA, status: 'CONSULTADO', estado_debito: 'COM_DEBITO', debitos_municipais: 1, total_em_aberto: 850, debito_confirmado: false, origem_valor: 'débito da Central de Débitos' } } }
    vi.mocked(fetch).mockReturnValueOnce(response(comDebito))
    render(<DueDiligenceSection propertyId={7} />)
    expect(await screen.findByText(/Débitos municipais: 1 · Em aberto: R\$\s?850,00 \(informado, não confirmado\)/)).toBeInTheDocument()
    expect(screen.getByText('Origem: débito da Central de Débitos')).toBeInTheDocument()
  })

  // Revisão da PR #12: débito encerrado sem consulta não aparece como "sem débito na fonte consultada"; a origem fica visível.
  it('só débitos encerrados não viram consulta sem ocorrência e as consultas por tipo aparecem', async () => {
    const encerrado = { ...overview, frentes: { ...overview.frentes, PREFEITURA: { ...overview.frentes.PREFEITURA, status: 'CONCLUIDO_COM_PENDENCIAS', estado_debito: 'SOMENTE_ENCERRADOS', registros_encerrados: 1, consultas_por_tipo: [] } } }
    vi.mocked(fetch).mockReturnValueOnce(response(encerrado))
    const { unmount } = render(<DueDiligenceSection propertyId={7} />)
    expect(await screen.findByText(/Nenhum débito municipal em aberto registrado: 1 registro\(s\) pago\(s\), quitado\(s\) ou cancelado\(s\)\. Não é resultado de consulta/)).toBeInTheDocument()
    expect(screen.queryByText(/Sem débito na fonte consultada/)).toBeNull()
    expect(screen.queryByText(/Consultas registradas/)).toBeNull()
    unmount()
    const porTipo = { ...overview, frentes: { ...overview.frentes, PREFEITURA: { ...overview.frentes.PREFEITURA, status: 'CONSULTADO', estado_debito: 'COM_DEBITO', debitos_municipais: 1, total_em_aberto: 850, debito_confirmado: false,
      consultas_por_tipo: [{ tipo: 'IPTU', status: 'CONCLUIDA', em: '2026-10-01T12:00:00' }, { tipo: 'TAXA_MUNICIPAL', status: 'SEM_OCORRENCIA', em: '2026-11-30T12:00:00' }] } } }
    vi.mocked(fetch).mockReturnValueOnce(response(porTipo))
    render(<DueDiligenceSection propertyId={7} />)
    expect(await screen.findByText(/Consultas registradas: IPTU: com resultado em 01\/10\/2026 · Taxa municipal: sem ocorrência em 30\/11\/2026/)).toBeInTheDocument()
  })

  // Missão 1: IPTU sem ocorrência com taxa e dívida ativa não consultadas é apuração parcial, nunca "sem débito".
  it('consulta parcial mostra o que falta apurar e a situação por tipo', async () => {
    const parcial = { ...overview, frentes: { ...overview.frentes, PREFEITURA: { ...overview.frentes.PREFEITURA, status: 'CONCLUIDO_COM_PENDENCIAS', estado_debito: 'INCONCLUSIVO',
      tipos_pendentes: ['TAXA_MUNICIPAL', 'DIVIDA_ATIVA_MUNICIPAL'], cobertura_completa: false,
      situacao_por_tipo: [{ tipo: 'IPTU', situacao: 'SEM_OCORRENCIA' }, { tipo: 'TAXA_MUNICIPAL', situacao: 'NAO_CONSULTADO' }, { tipo: 'DIVIDA_ATIVA_MUNICIPAL', situacao: 'NAO_CONSULTADO' }] } } }
    vi.mocked(fetch).mockReturnValueOnce(response(parcial))
    const { unmount } = render(<DueDiligenceSection propertyId={7} />)
    expect(await screen.findByText('Débito municipal desconhecido: apuração parcial, falta apurar taxa municipal, dívida ativa municipal.')).toBeInTheDocument()
    expect(screen.getByText('Por tipo: IPTU: sem ocorrência · Taxa municipal: não consultado · Dívida ativa municipal: não consultado')).toBeInTheDocument()
    expect(screen.queryByText(/Sem débito na fonte consultada/)).toBeNull()
    expect(screen.getByText('Concluído com pendências')).toBeInTheDocument()
    unmount()
    const minimo = { ...overview, frentes: { ...overview.frentes, PREFEITURA: { ...overview.frentes.PREFEITURA, status: 'CONCLUIDO_COM_PENDENCIAS', estado_debito: 'COM_DEBITO', debitos_municipais: 1, total_em_aberto: 300,
      debito_confirmado: false, tipos_pendentes: ['IPTU', 'DIVIDA_ATIVA_MUNICIPAL'], cobertura_completa: false } } }
    vi.mocked(fetch).mockReturnValueOnce(response(minimo))
    render(<DueDiligenceSection propertyId={7} />)
    expect(await screen.findByText(/Total mínimo conhecido: falta apurar IPTU, dívida ativa municipal\./)).toBeInTheDocument()
  })

  // v1.0.15 (F3): valor vazio não grava débito zero; "sem débito" não manda valor.
  it('valor vazio não envia débito e "sem débito" envia a consulta sem valor', async () => {
    vi.mocked(fetch)
      .mockReturnValueOnce(response(overview))
      .mockReturnValueOnce(response({ divida: null, consulta: { status: 'SEM_OCORRENCIA' } }))
      .mockReturnValueOnce(response(overview))
    render(<DueDiligenceSection propertyId={7} />)
    await screen.findByText('Prefeitura e IPTU')
    fireEvent.click(screen.getByRole('button', { name: /Registrar débito/ }))
    fireEvent.click(screen.getByRole('button', { name: 'Salvar débito' }))
    expect(await screen.findByText(/Informe o valor do débito/)).toBeInTheDocument()
    expect(vi.mocked(fetch).mock.calls.some(([url]) => String(url).endsWith('/due-diligence/prefeitura/debito'))).toBe(false)
    expect(screen.queryByRole('option', { name: 'CONDOMINIO' })).toBeNull()       // F5: só débito municipal neste formulário
    fireEvent.click(screen.getByLabelText(/Sem débito na fonte consultada/))
    fireEvent.click(screen.getByRole('button', { name: 'Salvar débito' }))
    await waitFor(() => {
      const call = vi.mocked(fetch).mock.calls.find(([url, init]) => String(url).endsWith('/due-diligence/prefeitura/debito') && init?.method === 'POST')
      expect(call).toBeTruthy()
      const body = JSON.parse(String(call?.[1]?.body))
      expect(body.sem_debito).toBe(true)
      expect(body.amount).toBeUndefined()
    })
  })

  it('exibe erro quando o carregamento falha', async () => {
    vi.mocked(fetch).mockReturnValueOnce(response({ detail: 'Falhou' }, false, 500))
    render(<DueDiligenceSection propertyId={7} />)
    expect(await screen.findByText('Não foi possível carregar')).toBeInTheDocument()
  })
})
