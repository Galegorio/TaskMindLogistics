# TaskMind Logistics

**Núcleo de decisão e distribuição inteligente de entregas, desenvolvido em Python.**

O TaskMind Logistics é um sistema voltado à organização e distribuição de pedidos, combinando algoritmos de priorização, grafos, cálculo de rotas, alocação de entregadores e processamento de eventos.

O projeto foi desenvolvido com foco em **integridade dos dados, previsibilidade, concorrência e eficiência algorítmica**, utilizando principalmente a biblioteca padrão do Python. A API REST com FastAPI é uma interface opcional.

---

## Funcionalidades

- **Priorização de pedidos:** classificação por urgência, prioridade, prazo e ordem de criação.
- **Gerenciamento de dependências:** validação de relações entre pedidos e identificação de ciclos.
- **Cálculo de rotas:** determinação do menor caminho entre locais utilizando Dijkstra.
- **Distribuição de entregas:** alocação de pedidos considerando capacidade, disponibilidade, distância e prazos.
- **Persistência transacional:** armazenamento em SQLite com controle de concorrência e integridade.
- **Idempotência:** prevenção de operações duplicadas em requisições repetidas.
- **Simulação de eventos:** processamento cronológico de alterações e replanejamento das entregas.
- **Auditoria e logging:** registro de operações e eventos para rastreabilidade.
- **Testes automatizados:** validação de regras de negócio, algoritmos, concorrência e integridade dos dados.

## Tecnologias e ferramentas

| Tecnologia | Aplicação |
|---|---|
| Python 3.10+ | Linguagem principal |
| SQLite | Persistência e integridade dos dados |
| FastAPI | API REST opcional |
| Uvicorn | Servidor ASGI |
| Pytest | Testes automatizados |
| heapq | Estrutura de prioridade para Dijkstra |
| JSON | Entrada, saída e dados de simulação |
| Logging | Registro de eventos e operações |

O núcleo de decisão utiliza a biblioteca padrão do Python. O FastAPI é utilizado apenas na camada de interface HTTP.

---

## Arquitetura

O projeto é organizado em camadas, separando modelos de domínio, regras de negócio, persistência e interfaces de execução.

```text
TaskMindLogistics/
├── app/
│   ├── domain/
│   │   ├── models.py
│   │   └── exceptions.py
│   │
│   ├── services/
│   │   ├── prioritization.py
│   │   ├── dependencies.py
│   │   ├── routing.py
│   │   ├── assignment.py
│   │   └── simulation.py
│   │
│   ├── repositories/
│   │   ├── orders.py
│   │   └── files.py
│   │
│   ├── api.py
│   ├── cli.py
│   ├── config.py
│   └── logging_config.py
│
├── benchmarks/
├── data/
├── docs/
├── tests/
├── .github/
│   └── workflows/
├── pytest.ini
├── requirements.txt
└── README.md
```

### Responsabilidades das camadas

| Camada | Responsabilidade |
|---|---|
| `domain/` | Modelos, validações, estados e exceções de domínio |
| `services/` | Algoritmos e regras de negócio |
| `repositories/` | Persistência SQLite e leitura de arquivos JSON |
| `api.py` | Interface REST com FastAPI |
| `cli.py` | Execução e demonstração pelo terminal |
| `tests/` | Testes unitários, integração, concorrência e regressão |
| `benchmarks/` | Avaliação de desempenho e consumo de memória |

---

## Algoritmos e decisões técnicas

O núcleo do projeto foi dividido em seis módulos principais, cada um responsável por uma parte do processo de distribuição.

### 1. Priorização de pedidos

**Módulo:** `app/services/prioritization.py`

Utiliza uma única chave de ordenação para classificar os pedidos:

```python
(não_urgente, -prioridade, tempo_restante, created_at, id)
```

A ordenação considera:

1. Pedidos urgentes primeiro.
2. Maior prioridade primeiro.
3. Menor tempo restante até o prazo.
4. Ordem de criação.
5. Identificador como critério final de desempate.

A elegibilidade considera pedidos `pending` e `blocked` cujas dependências foram entregues.

**Complexidade:** O(n log n) em tempo.

Pedidos atrasados também são considerados urgentes. A janela padrão de urgência é de 30 minutos, com limite inclusivo.

### 2. Validação de dependências

**Módulo:** `app/services/dependencies.py`

Utiliza o algoritmo de Kahn para validar dependências representadas por um grafo direcionado.

- Identifica ciclos.
- Rejeita identificadores duplicados ou inexistentes.
- Apresenta um ciclo concreto quando encontra dependências circulares.
- Utiliza processamento iterativo, evitando problemas de profundidade de recursão.

**Complexidade:** O(V + E), considerando vértices e arestas do grafo.

O algoritmo foi testado com cadeias de até 50.000 pedidos.

### 3. Cálculo de rotas

**Módulo:** `app/services/routing.py`

Implementa o algoritmo de Dijkstra utilizando `heapq` e a estratégia de *lazy deletion*.

Características:

- Busca do menor caminho entre dois locais.
- Encerramento antecipado quando o destino é alcançado.
- Rejeição de pesos negativos na construção do grafo.
- Identificação de locais inexistentes.
- Cache de resultados de rotas.

**Complexidade:** O((V + E) log V), na implementação com heap binário, como limite assintótico usual.

Quando não existe caminho entre os locais, o sistema retorna uma rota não encontrada, sem confundir essa situação com um local inexistente.

### 4. Distribuição de pedidos

**Módulo:** `app/services/assignment.py`

Utiliza uma heurística gulosa para distribuir pedidos entre entregadores.

Para cada pedido, considera os entregadores elegíveis e minimiza:

```python
(perde_prazo, tempo_de_viagem, id)
```

A distribuição considera:

- Capacidade disponível.
- Carga já comprometida.
- Disponibilidade do entregador.
- Distância e tempo de viagem.
- Prazos de entrega.
- Posição e horário após cada atribuição.

**Limitação algorítmica:** a estratégia gulosa não garante uma solução globalmente ótima. Problemas de roteamento de veículos com janelas de tempo pertencem a uma classe de problemas combinatórios difíceis.

Quando nenhum prazo pode ser cumprido, o sistema não oculta o problema: registra a atribuição como `late=True`, acompanhada de uma indicação de risco.

### 5. Persistência e integridade

**Módulo:** `app/repositories/orders.py`

A persistência utiliza SQLite com mecanismos para proteger a integridade das operações.

Principais decisões:

- `BEGIN IMMEDIATE` para serializar escritores.
- Atualizações condicionais com `UPDATE ... WHERE status='pending'`.
- Verificação de `rowcount` para detectar conflitos.
- Restrição de chave primária em `assignments.order_id` para impedir atribuições duplicadas.
- Chaves de idempotência persistidas na mesma transação da operação.
- Registro de auditoria.
- Rollback em caso de falhas.

O objetivo é garantir que a integridade não dependa exclusivamente da lógica da aplicação: o próprio banco também impõe restrições.

### 6. Simulação e replanejamento

**Módulo:** `app/services/simulation.py`

Processa eventos em ordem cronológica, considerando o horário e a posição original como critérios de ordenação.

Características:

- Eventos repetidos são ignorados por identificador.
- Eventos inválidos são registrados como rejeitados, sem interromper toda a simulação.
- Após cada evento aplicado, o sistema replaneja as atribuições.
- Entregadores indisponíveis liberam pedidos ainda não iniciados.
- Pedidos em trânsito continuam em execução.
- O resultado possui uma impressão digital SHA-256 do histórico para verificação de reprodutibilidade.

---

## Modelo de domínio e máquina de estados

**Módulo:** `app/domain/models.py`

Os pedidos possuem uma máquina de estados explícita. Transições não permitidas geram `InvalidTransitionError`.

| Estado atual | Transições permitidas |
|---|---|
| `pending` | `assigned`, `blocked`, `cancelled` |
| `blocked` | `pending`, `assigned`, `cancelled` |
| `assigned` | `in_transit`, `pending`, `cancelled` |
| `in_transit` | `delivered` |
| `delivered` | Estado final |
| `cancelled` | Estado final |

O estado `blocked` é derivado da existência de dependências ainda não entregues.

### Invariantes do domínio

As regras são verificadas na construção de qualquer objeto `Order`, inclusive durante operações de substituição ou mudança de estado.

- Pedidos `assigned` e `in_transit` exigem um entregador associado.
- Pedidos `pending`, `blocked` e `cancelled` não podem possuir entregador associado.
- Pedidos `delivered` preservam o entregador como informação histórica.
- Um pedido não pode depender de si mesmo.
- Dependências repetidas são normalizadas.
- IDs e nomes de locais não podem ser vazios ou possuir espaços nas extremidades.
- Campos desconhecidos em JSON são rejeitados, com sugestões para possíveis erros de digitação.
- O grafo disponibiliza vizinhos em uma visão somente leitura.

O SQLite reforça parte dessas invariantes por meio de restrições `CHECK`.

---

## Benchmarks e desempenho

Os benchmarks foram executados em uma máquina de desenvolvimento com Python 3.12, utilizando `benchmarks/stress.py`.

Os resultados abaixo representam medições de uma execução e servem como referência para análise, não como garantias de desempenho em outros ambientes.

| Cenário | Tempo | Pico de memória |
|---|---:|---:|
| Ranking de 10.000 pedidos | 20 ms | 1,5 MB |
| Validação de 10.000 pedidos e aproximadamente 30.000 dependências | 173 ms | 8,6 MB |
| Detecção de ciclo em grafo de 10.000 nós | 17 ms | 3,5 MB |
| 200 consultas de rota em mapa de 5.000 locais | 1,4 s | 1,1 MB |
| Atribuição de 1.000 pedidos para 10 entregadores | 783 ms | 0,8 MB |
| Simulação de 2.000 eventos e 200 pedidos | 1,1 s | 3,0 MB |
| 400 atribuições sequenciais no SQLite | 765 ms | — |
| 400 requisições concorrentes e 100 pedidos | 541 ms | — |

### Integridade sob concorrência

No cenário de 400 requisições concorrentes para 100 pedidos, o resultado foi:

- 100 atribuições realizadas.
- 0 atribuições duplicadas.

O teste utiliza oito threads com sincronização por barreira.

### Gargalos identificados

Os benchmarks também foram utilizados para identificar pontos de melhoria.

- **Roteamento:** Dijkstra representa aproximadamente 98% do tempo de `assign_orders` nos cenários medidos.
- **Replanejamento:** reordenar os pedidos a cada evento possui custo menor em comparação ao roteamento.
- **SQLite:** o custo dominante nas atribuições sequenciais é o commit durável de cada operação.

Possíveis otimizações incluem processamento de múltiplos destinos por origem, pré-computação de rotas frequentes e operações em lote no banco de dados.

A prioridade é medir antes de otimizar.

---

## Testes e qualidade

O projeto possui uma suíte de testes voltada não apenas aos caminhos normais, mas também a situações de falha, concorrência e casos extremos.

A cobertura de cenários inclui:

- Entradas vazias e identificadores inexistentes.
- Dependências circulares.
- Grafos desconectados.
- Prazos impossíveis.
- Limites de capacidade.
- Requisições repetidas.
- Atribuições concorrentes.
- Falhas injetadas durante transações.
- Corridas entre leitura e escrita.
- Restrições impostas pelo banco.
- Invariantes após replanejamento.
- Fluxos de eventos aleatórios.

Também foram utilizados oráculos independentes para validar algoritmos:

- Comparador par-a-par para a fila de priorização.
- Floyd-Warshall para conferência de rotas.

### Testes de regressão e mutação

Durante a validação do projeto:

- 12 achados da auditoria de `models.py` foram corrigidos, cada um acompanhado de teste de regressão.
- Foi adicionado um teste de propriedade com passeios aleatórios pela máquina de estados.
- 19 novos mutantes foram detectados.
- Em uma rodada de testes com 30 defeitos injetados manualmente, os dois defeitos inicialmente não detectados receberam testes adicionais. Na rodada final, todos os 30 foram identificados.

---

## Como executar

### Pré-requisitos

- Python 3.10 ou superior.
- pip.

### 1. Clonar o repositório

```bash
git clone https://github.com/Galegorio/TaskMindLogistics.git
cd TaskMindLogistics
```

### 2. Criar e ativar o ambiente virtual

**Windows (CMD):**

```cmd
python -m venv .venv
.venv\Scripts\activate
```

**Linux / macOS:**

```bash
python -m venv .venv
source .venv/bin/activate
```

### 3. Instalar as dependências

```bash
pip install -r requirements.txt
```

O núcleo de decisão utiliza a biblioteca padrão do Python. O FastAPI é opcional para quem deseja executar a interface REST.

### 4. Executar os testes

```bash
pytest
```

Os testes da API são ignorados quando as dependências opcionais do FastAPI não estão disponíveis.

### 5. Executar a demonstração

```bash
python -m app.cli --time 100
```

A CLI executa uma demonstração utilizando os arquivos JSON de `data/`, apresentando as decisões tomadas pelo sistema.

### 6. Executar os benchmarks

```bash
python benchmarks/stress.py
```

### 7. Iniciar a API REST (opcional)

```bash
uvicorn app.api:create_app --factory
```

---

## Configuração

O comportamento da aplicação pode ser configurado por variáveis de ambiente, definidas em `app/config.py`.

| Variável | Descrição |
|---|---|
| `TASKMIND_DB_PATH` | Caminho do banco SQLite |
| `TASKMIND_DATA_DIR` | Diretório dos arquivos de dados |
| `TASKMIND_LOG_LEVEL` | Nível de logging |
| `TASKMIND_LOG_JSON` | Formato JSON dos logs |
| `TASKMIND_URGENT_WINDOW` | Janela de urgência em minutos; padrão de 30 minutos |

Os logs são emitidos em formato JSON, com um evento por linha.

---

## Documentação complementar

Para aprofundar os detalhes de implementação e as decisões tomadas durante o desenvolvimento:

- [Arquitetura do projeto](docs/ARQUITETURA.md) — camadas, módulos, fluxo de execução e decisões arquiteturais.
- [Auditoria dos modelos](docs/AUDITORIA_MODELS.md) — os 12 achados identificados e suas respectivas correções.
- `docs/auditoria_models.xlsx` — planilha complementar da auditoria.

---

## Limitações conhecidas

O projeto possui algumas simplificações e limitações assumidas em sua implementação atual:

- A estratégia gulosa de distribuição não garante o ótimo global.
- Um entregador ocioso só recebe novos pedidos depois de concluir sua carga atual.
- O cancelamento de pedidos em trânsito não é permitido.
- A simulação ocorre em memória; a API utiliza os dados persistidos para alimentá-la.
- Apenas `process_order` possui idempotência persistente.
- O SQLite exige um arquivo físico, pois cada operação utiliza uma conexão própria.
- O evento `ORDER_CREATED` revalida o grafo inteiro, com custo O(V + E) por evento.
- A restrição `CHECK` de status e entregador está presente nos bancos criados pela versão atual. Bancos antigos precisam ser recriados ou migrados.

---

## Projeto relacionado

O TaskMind Logistics integra o ecossistema de projetos TaskMind, mas é desenvolvido e versionado de forma independente.

- **[TaskMind API](https://github.com/Galegorio/TaskMindAPI)** — API REST desenvolvida em Java e Spring Boot, voltada ao gerenciamento de tarefas.

---

**Desenvolvido por [Galegorio](https://github.com/Galegorio).**

Projeto desenvolvido para estudo, aplicação prática de Engenharia de Software e aprofundamento em algoritmos, estruturas de dados, persistência e desenvolvimento backend.
