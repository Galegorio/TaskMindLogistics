# TaskMind Logistics

[![Testes](https://github.com/Galegorio/TaskMindLogistics/actions/workflows/logistics.yml/badge.svg)](https://github.com/Galegorio/TaskMindLogistics/actions/workflows/logistics.yml)
![Python](https://img.shields.io/badge/python-3.12%2B-blue)
![SQLite](https://img.shields.io/badge/SQLite-transacional-003B57)
![FastAPI](https://img.shields.io/badge/FastAPI-opcional-009688)

**Núcleo de decisão e distribuição de entregas em Python: priorização de pedidos, grafos de dependência, cálculo de rotas e alocação de entregadores, com persistência transacional em SQLite.**

O núcleo usa apenas a biblioteca padrão do Python. A API REST com FastAPI é uma camada opcional sobre ele.

## Destaques

- **Algoritmos:** Dijkstra com heap binário, ordenação topológica (Kahn) com detecção de ciclos e alocação gulosa que considera capacidade, disponibilidade e prazos.
- **160 testes automatizados** com pytest, incluindo concorrência, falhas injetadas em transações, testes de propriedade e oráculos independentes (Floyd-Warshall para rotas).
- **Integridade sob concorrência:** 400 requisições simultâneas para 100 pedidos resultaram em 100 atribuições e **nenhuma duplicada**.
- **Integridade garantida também pelo banco:** máquina de estados explícita, idempotência persistida na mesma transação e restrições `CHECK` e de chave primária no SQLite.
- **Desempenho medido:** ranking de 10.000 pedidos em 20 ms; validação de 10.000 pedidos com cerca de 30.000 dependências em 173 ms.

## Execução rápida

```bash
git clone https://github.com/Galegorio/TaskMindLogistics.git
cd TaskMindLogistics
python -m venv .venv
.venv\Scripts\activate        # Windows (CMD)
# source .venv/bin/activate   # Linux / macOS
pip install -r requirements.txt
pytest
python -m app.cli --time 100
```

Instruções completas em [Como executar](#como-executar).

---

## Sumário

- [Funcionalidades](#funcionalidades)
- [Tecnologias](#tecnologias)
- [Arquitetura](#arquitetura)
- [Algoritmos e decisões técnicas](#algoritmos-e-decisões-técnicas)
- [Modelo de domínio e máquina de estados](#modelo-de-domínio-e-máquina-de-estados)
- [Testes e qualidade](#testes-e-qualidade)
- [Benchmarks](#benchmarks)
- [Como executar](#como-executar)
- [Configuração](#configuração)
- [Limitações conhecidas](#limitações-conhecidas)
- [Documentação complementar](#documentação-complementar)

---

## Funcionalidades

| Funcionalidade | Descrição |
|---|---|
| Priorização de pedidos | Ordenação por urgência, prioridade, prazo e ordem de criação |
| Dependências entre pedidos | Validação do grafo, detecção de ciclos e exibição do ciclo encontrado |
| Cálculo de rotas | Menor caminho entre locais com Dijkstra e cache de resultados |
| Distribuição de entregas | Alocação considerando capacidade, disponibilidade, distância e prazos |
| Persistência transacional | SQLite com serialização de escritores, detecção de conflitos e rollback |
| Idempotência | Requisições repetidas não geram operações duplicadas |
| Simulação de eventos | Processamento cronológico de eventos com replanejamento automático |
| Auditoria e logging | Registro de operações e logs estruturados em JSON |

## Tecnologias

| Tecnologia | Uso no projeto |
|---|---|
| Python 3.12+ | Linguagem principal |
| SQLite | Persistência e integridade dos dados |
| FastAPI + Uvicorn | API REST opcional |
| pytest | Testes automatizados |
| `heapq` | Fila de prioridade do Dijkstra |
| JSON | Entrada, saída e dados de simulação |
| `logging` | Logs estruturados, um evento por linha |
| GitHub Actions | Execução automática dos testes a cada envio |

---

## Arquitetura

O projeto é organizado em camadas, separando domínio, regras de negócio, persistência e interfaces.

```text
TaskMindLogistics/
├── app/
│   ├── domain/
│   │   ├── models.py           # Entidades, estados e invariantes
│   │   └── exceptions.py       # Exceções de domínio
│   ├── services/
│   │   ├── prioritization.py   # Ranking de pedidos
│   │   ├── dependencies.py     # Grafo de dependências (Kahn)
│   │   ├── routing.py          # Rotas (Dijkstra)
│   │   ├── assignment.py       # Alocação de entregadores
│   │   └── simulation.py       # Eventos e replanejamento
│   ├── repositories/
│   │   ├── orders.py           # Persistência SQLite
│   │   └── files.py            # Leitura de arquivos JSON
│   ├── api.py                  # API REST (FastAPI)
│   ├── cli.py                  # Demonstração pelo terminal
│   ├── config.py               # Configuração por variáveis de ambiente
│   └── logging_config.py
├── benchmarks/                 # Desempenho e consumo de memória
├── data/                       # Dados de exemplo
├── docs/                       # Documentação técnica
├── tests/                      # Unitários, integração, concorrência e regressão
├── .github/workflows/          # Integração contínua
├── pytest.ini
├── requirements.txt
└── README.md
```

O fluxo de dependência é de fora para dentro: `api.py` e `cli.py` chamam `services/`, que usam `domain/` e `repositories/`. O domínio não depende de nenhuma outra camada.

---

## Algoritmos e decisões técnicas

### 1. Priorização de pedidos — `app/services/prioritization.py`

Os pedidos são ordenados por uma única chave composta:

```python
(nao_urgente, -prioridade, tempo_restante, created_at, id)
```

Ou seja: urgentes primeiro, depois maior prioridade, menor tempo até o prazo, ordem de criação e, por fim, o identificador como desempate determinístico.

- São elegíveis os pedidos `pending` e `blocked` cujas dependências já foram entregues.
- Pedidos atrasados também contam como urgentes.
- A janela de urgência padrão é de 30 minutos, com limite inclusivo, e pode ser configurada.

**Complexidade:** O(n log n).

### 2. Validação de dependências — `app/services/dependencies.py`

As dependências formam um grafo direcionado validado com o algoritmo de Kahn.

- Detecta ciclos e informa um ciclo concreto quando encontra dependências circulares.
- Rejeita identificadores duplicados ou inexistentes.
- É iterativo, sem risco de estouro de recursão. Foi testado com cadeias de até 50.000 pedidos.

**Complexidade:** O(V + E).

### 3. Cálculo de rotas — `app/services/routing.py`

Dijkstra com `heapq` e *lazy deletion*.

- Encerra a busca assim que o destino é alcançado.
- Rejeita pesos negativos na construção do grafo.
- Diferencia "local inexistente" de "rota não encontrada".
- Mantém cache das rotas já calculadas.

**Complexidade:** O((V + E) log V).

### 4. Distribuição de pedidos — `app/services/assignment.py`

Heurística gulosa: para cada pedido, escolhe entre os entregadores elegíveis aquele que minimiza

```python
(perde_prazo, tempo_de_viagem, id)
```

considerando capacidade disponível, carga já comprometida, disponibilidade, tempo de viagem, prazos e a posição e o horário do entregador após cada atribuição.

Quando nenhum entregador consegue cumprir o prazo, o sistema não esconde o problema: registra a atribuição com `late=True` e uma indicação de risco.

**Limitação:** a estratégia gulosa não garante o ótimo global. Roteamento de veículos com janelas de tempo é um problema combinatório NP-difícil, e a heurística foi escolhida pelo equilíbrio entre qualidade e custo.

### 5. Persistência e integridade — `app/repositories/orders.py`

A integridade não depende só da aplicação: o banco também impõe as regras.

- `BEGIN IMMEDIATE` para serializar escritores.
- Atualizações condicionais (`UPDATE ... WHERE status = 'pending'`) com verificação de `rowcount` para detectar conflitos.
- Chave primária em `assignments.order_id`, impedindo atribuições duplicadas.
- Chaves de idempotência gravadas na mesma transação da operação.
- Restrições `CHECK` reforçando as invariantes de status e entregador.
- Registro de auditoria e rollback em caso de falha.

### 6. Simulação e replanejamento — `app/services/simulation.py`

Processa eventos em ordem cronológica (horário e posição original como critério de desempate).

- Eventos repetidos são ignorados pelo identificador.
- Eventos inválidos são registrados como rejeitados, sem interromper a simulação.
- Após cada evento aplicado, as atribuições são replanejadas.
- Entregadores indisponíveis liberam os pedidos ainda não iniciados; pedidos em trânsito continuam.
- O resultado inclui uma impressão digital SHA-256 do histórico, para verificar a reprodutibilidade.

---

## Modelo de domínio e máquina de estados

**Módulo:** `app/domain/models.py`

Transições não permitidas geram `InvalidTransitionError`.

| Estado atual | Transições permitidas |
|---|---|
| `pending` | `assigned`, `blocked`, `cancelled` |
| `blocked` | `pending`, `assigned`, `cancelled` |
| `assigned` | `in_transit`, `pending`, `cancelled` |
| `in_transit` | `delivered` |
| `delivered` | estado final |
| `cancelled` | estado final |

O estado `blocked` é derivado da existência de dependências ainda não entregues.

### Invariantes

Verificadas na construção de qualquer `Order`, inclusive em substituições e mudanças de estado:

- `assigned` e `in_transit` exigem entregador associado.
- `pending`, `blocked` e `cancelled` não podem ter entregador associado.
- `delivered` preserva o entregador como informação histórica.
- Um pedido não pode depender de si mesmo, e dependências repetidas são normalizadas.
- IDs e nomes de locais não podem ser vazios nem ter espaços nas extremidades.
- Campos desconhecidos no JSON são rejeitados, com sugestão para possíveis erros de digitação.
- O grafo expõe os vizinhos em uma visão somente leitura.

---

## Testes e qualidade

A suíte tem **160 testes automatizados** e cobre, além dos caminhos normais, falhas, concorrência e casos extremos:

- Entradas vazias, identificadores inexistentes e campos inválidos.
- Dependências circulares e grafos desconectados.
- Prazos impossíveis e limites de capacidade.
- Requisições repetidas (idempotência).
- Atribuições concorrentes, com oito threads sincronizadas por barreira.
- Falhas injetadas durante transações e corridas entre leitura e escrita.
- Restrições impostas pelo próprio banco.
- Invariantes após replanejamento e fluxos de eventos aleatórios.

**Oráculos independentes** conferem os algoritmos com implementações alternativas:

- comparador par a par para a fila de priorização;
- Floyd-Warshall para as rotas calculadas pelo Dijkstra.

### Regressão e mutação

- Os 12 achados da auditoria de `models.py` foram corrigidos, cada um com o seu teste de regressão ([relatório](docs/AUDITORIA_MODELS.md)).
- Um teste de propriedade percorre a máquina de estados com passeios aleatórios.
- Com os novos testes, a suíte passou a eliminar 19 mutantes adicionais.
- Em uma rodada com 30 defeitos injetados manualmente, os 2 que não foram detectados de início ganharam testes específicos. Na rodada final, a suíte detectou os 30.

Os testes rodam automaticamente no GitHub Actions a cada envio.

---

## Benchmarks

Medições de uma execução de `benchmarks/stress.py` em máquina de desenvolvimento, com Python 3.12. São uma referência, não garantias de desempenho em outros ambientes.

| Cenário | Tempo | Pico de memória |
|---|---:|---:|
| Ranking de 10.000 pedidos | 20 ms | 1,5 MB |
| Validação de 10.000 pedidos e ~30.000 dependências | 173 ms | 8,6 MB |
| Detecção de ciclo em grafo de 10.000 nós | 17 ms | 3,5 MB |
| 200 consultas de rota em mapa de 5.000 locais | 1,4 s | 1,1 MB |
| Atribuição de 1.000 pedidos para 10 entregadores | 783 ms | 0,8 MB |
| Simulação de 2.000 eventos e 200 pedidos | 1,1 s | 3,0 MB |
| 400 atribuições sequenciais no SQLite | 765 ms | — |
| 400 requisições concorrentes para 100 pedidos | 541 ms | — |

**Resultado de concorrência:** 100 atribuições realizadas e 0 duplicadas.

### Gargalos identificados

- **Roteamento:** o Dijkstra responde por cerca de 98% do tempo de `assign_orders` nos cenários medidos.
- **Replanejamento:** reordenar os pedidos a cada evento custa pouco em comparação com o roteamento.
- **SQLite:** nas atribuições sequenciais, o custo dominante é o commit durável de cada operação.

Próximas otimizações possíveis: rotas de múltiplos destinos por origem, pré-cálculo de rotas frequentes e operações em lote no banco. A regra do projeto é medir antes de otimizar.

---

## Como executar

### Pré-requisitos

- Python 3.12 ou superior
- pip

### 1. Clonar o repositório

```bash
<<<<<<< HEAD
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt          # pytest (+ fastapi/uvicorn/httpx se quiser a API)
pip install -r requirements-dev.txt      # opcional: ruff, mypy, coverage (qualidade; veja a seção Qualidade)
pytest                                   # suíte completa (tests/test_api.py é pulado sem FastAPI)
python -m app.cli --time 100             # demo sobre data/*.json, explicando cada decisão
python benchmarks/stress.py              # teste de estresse (tempo e memória)
uvicorn app.api:create_app --factory     # API REST (opcional)
=======
git clone https://github.com/Galegorio/TaskMindLogistics.git
cd TaskMindLogistics
>>>>>>> 0b42be9d942e273945d598d3b91b0d0c01ff9c48
```

### 2. Criar e ativar o ambiente virtual

<<<<<<< HEAD
## Configuração

Variáveis de ambiente (validadas ao iniciar; valor inválido interrompe com uma mensagem que cita a variável):

| Variável | Padrão | Regra |
|---|---|---|
| `TASKMIND_URGENT_WINDOW` | `30` | minutos até o prazo para um pedido ser "urgente"; número finito >= 0. Vale para ranking, atribuição, simulação, CLI e API |
| `TASKMIND_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` ou `CRITICAL` |
| `TASKMIND_LOG_JSON` | `1` | `1/0`, `true/false`, `yes/no`, `on/off` |
| `TASKMIND_DB_PATH` | `taskmind.db` | arquivo SQLite (não aceita `:memory:`) |
| `TASKMIND_DATA_DIR` | `data/` | pasta com `orders.json`, `couriers.json`, `map.json` |

A CLI aceita `--urgent-window` (sobrepõe a variável) e termina com código 2 e uma mensagem em `stderr` (sem traceback) em caso de erro.
`current_time` e `urgent_window` também são validados nos serviços: `NaN`, `inf`, `None`, texto e `bool` levantam `ValidationError`.

## API REST (resumo)

| Endpoint | Função |
|---|---|
| `GET /health` | liveness: o processo responde (não toca no banco) |
| `GET /ready` | readiness: o SQLite responde (503 se não) |
| `POST /plan?current_time=` | **dry-run**: calcula a distribuição, **não grava nada** (`"dry_run": true`) |
| `POST /plan/commit` | calcula e **confirma** via `process_order`; exige `Idempotency-Key`; cada atribuição é atômica e idempotente, o plano inteiro não (rejeições aparecem por pedido) |
| `POST /orders/{id}/assign` | atribuição individual idempotente (`Idempotency-Key`) |
| `POST /simulate` | corpo `{"events": [...], "start_time": 0}` validado por inteiro antes de simular |

## Documentação

- [`docs/ARQUITETURA.md`](docs/ARQUITETURA.md): camadas, módulos, fluxo e decisões registradas.
- [`docs/REVISAO_22_ITENS.md`](docs/REVISAO_22_ITENS.md): status de cada item da lista de revisão (feito, documentado ou adiado, com o motivo).
- [`docs/AUDITORIA_MODELS.md`](docs/AUDITORIA_MODELS.md): os 12 achados da auditoria do modelo e suas correções (planilha em `docs/auditoria_models.xlsx`).
=======
**Windows (CMD):**

```cmd
python -m venv .venv
.venv\Scripts\activate
```
>>>>>>> 0b42be9d942e273945d598d3b91b0d0c01ff9c48

**Linux / macOS:**

```bash
python -m venv .venv
source .venv/bin/activate
```

### 3. Instalar as dependências

```bash
pip install -r requirements.txt
```

O núcleo usa só a biblioteca padrão. O FastAPI é necessário apenas para a API REST.

### 4. Rodar os testes

```bash
pytest
```

Os testes da API são ignorados automaticamente quando o FastAPI não está instalado.

### 5. Rodar a demonstração

```bash
python -m app.cli --time 100
```

A CLI usa os arquivos JSON de `data/` e mostra as decisões tomadas pelo sistema.

### 6. Rodar os benchmarks

```bash
python benchmarks/stress.py
```

### 7. Iniciar a API REST (opcional)

```bash
uvicorn app.api:create_app --factory
```

Com o servidor no ar, a documentação interativa fica em `http://127.0.0.1:8000/docs`.

---

## Configuração

Variáveis de ambiente lidas em `app/config.py`:

| Variável | Descrição |
|---|---|
| `TASKMIND_DB_PATH` | Caminho do banco SQLite |
| `TASKMIND_DATA_DIR` | Diretório dos arquivos de dados |
| `TASKMIND_LOG_LEVEL` | Nível de log |
| `TASKMIND_LOG_JSON` | Ativa logs em formato JSON |
| `TASKMIND_URGENT_WINDOW` | Janela de urgência em minutos (padrão: 30) |

<<<<<<< HEAD
## Modelo, estados e invariantes (`app/domain/models.py`)

Máquina de estados (qualquer outra transição levanta `InvalidTransitionError`):

| De | Para |
|---|---|
| `pending` | `assigned`, `blocked`, `cancelled` |
| `blocked` | `pending`, `assigned`, `cancelled` (`blocked` é derivado: dependências não entregues) |
| `assigned` | `in_transit`, `pending` (liberação), `cancelled` |
| `in_transit` | `delivered` (não pode ser cancelado) |
| `delivered`, `cancelled` | nenhum (estados finais) |

Invariantes verificadas **na construção** de qualquer `Order` (inclusive via `replace`/`with_status`):

- `assigned`/`in_transit` **exigem** `assigned_to`; `pending`/`blocked`/`cancelled` **não podem** tê-lo; `delivered` guarda o entregador como histórico.
  O banco reforça isso com um `CHECK` na tabela `orders`.
- Um pedido não depende de si mesmo (`SelfDependencyError`); dependências repetidas viram uma só.
- IDs, destinos e nomes de locais: texto não vazio, **sem espaços nas pontas**. `created_at` e `available_at` >= 0.
- JSON com **campos desconhecidos é rejeitado**, com sugestão (`'dependecies' (você quis dizer 'dependencies'?)`).
- `Graph.neighbors()` devolve uma visão somente leitura; uma aresta inválida não cria nós.
- Serviços mudam status **somente** via `with_status`, que valida a transição e as invariantes.

> JSON no formato exato do enunciado com `"status": "assigned"` e sem `assigned_to` é rejeitado com mensagem clara:
> sem saber o entregador não há como contar a carga dele na capacidade.

## Decisões técnicas (e por quê)

**Missão 1 – `rank_orders`.** Uma única chave de ordenação `(não-urgente, -prioridade, tempo restante, created_at, id)`
em `sorted()` (Timsort): O(n log n), nunca compara todos os pares, não altera a lista original. Elegível = `pending`/`blocked`
com todas as dependências *entregues*; `blocked` é tratado como estado derivado e reavaliado. Dependência cancelada ou inexistente
mantém o pedido bloqueado. "Urgente" é inclusivo (≤ 30 min) e inclui atrasados.

**Missão 2 – `validate_dependencies`.** Kahn iterativo, O(V+E): sem recursão (cadeia de 50.000 pedidos não estoura a pilha).
Se sobram nós, um passo O(V) extrai **um ciclo concreto** (`P1 -> P2 -> P3 -> P1`) para a mensagem de erro. Também rejeita IDs
duplicados e inexistentes (listando todos). Autodependência e dependências repetidas são tratadas já na construção do `Order`.

**Missão 3 – `shortest_path`.** Dijkstra com `heapq` e *lazy deletion* (o heap não tem decrease-key). Para assim que o destino
é retirado do heap (medido: destino a 10 saltos expande 10 locais, não 5.000). Pesos negativos são rejeitados **na construção do
grafo**, garantindo a pré-condição do algoritmo. Sem rota → `Route(found=False)`; local inexistente → `UnknownLocationError`.

**Missão 4 – `assign_orders` (heurística gulosa).** Processa pedidos na ordem do ranking; para cada um escolhe o entregador que minimiza
`(perde prazo?, tempo de viagem, id)`. Premissas: cada entregador leva uma carga por rodada (soma dos pesos ≤ capacidade, contando
carga já comprometida); entrega em sequência (posição e horário avançam a cada atribuição). **Limitações:** é gulosa, então pode usar o
entregador mais próximo em um pedido folgado e deixar um pedido seguinte sem opção no prazo; o ótimo global é NP-difícil (VRP com janelas
de tempo). Prazo impossível **não** vira atribuição "mágica": o pedido vai ao entregador mais rápido, marcado `late=True` com motivo `RISCO`.
Sem entregador elegível, o pedido fica sem atribuição com a razão (capacidade / sem rota / ninguém disponível).

**Missão 5 – `OrderRepository.process_order`.** Por que cada peça existe:
`BEGIN IMMEDIATE` (serializa escritores: elimina o *check-then-act*), `UPDATE … WHERE status='pending'` + `rowcount`
(compare-and-set, defesa em profundidade), `assignments.order_id PRIMARY KEY` (o banco recusa dupla atribuição mesmo se a aplicação falhar),
chave de idempotência gravada **na mesma transação** do efeito (sem janela "efeito feito, chave não salva"), e auditoria. Falhas de regra
não consomem a chave. Tentativas rejeitadas são auditadas numa transação separada. Transições inválidas (`delivered → pending`,
`in_transit → cancelled`…) são barradas pela máquina de estados em `domain/models.py`.

**Missão 6 – `simulate`.** Eventos ordenados por `(time, posição)`; `id` repetido é ignorado (idempotência); eventos inválidos são
registrados como `rejected` sem interromper. Após cada evento aplicado, replaneja com `assign_orders` usando entregadores ativos e
**ociosos**. Indisponibilidade libera apenas pedidos `assigned` que ainda não saíram; os `in_transit` continuam. `SimulationResult.fingerprint()`
(SHA-256 do histórico) prova a reprodutibilidade.

## Resultado do estresse (`benchmarks/stress.py`, máquina de desenvolvimento, Python 3.12)

| Cenário | Tempo | Pico de memória | Observação |
|---|---|---|---|
| 10.000 pedidos – ranking | 20 ms | 1,5 MB | O(n log n); teste de escala 4× dados ≈ 4–5× tempo |
| 10.000 pedidos, ~30.000 dependências – validação | 173 ms | 8,6 MB | inclui criar os objetos |
| Ciclo gigante (anel de 10.000) | 17 ms | 3,5 MB | rejeitado, com o caminho do ciclo |
| 200 consultas de rota, mapa de 5.000 locais | 1,4 s (~7 ms cada) | 1,1 MB | early exit confirmado |
| Atribuir 1.000 pedidos × 10 entregadores (mapa 300) | 245 ms (antes: 783 ms) | 2,9 MB | 386 atribuídos, 226 em risco |
| Simulação: 2.000 eventos, 200 pedidos | 278 ms (antes: 1,1 s) | 4,7 MB | 670 aplicados, 1.331 rejeitados (eventos aleatórios) |
| SQLite: 400 atribuições sequenciais | 765 ms | – | ~520 ops/s (1 commit/fsync cada) |
| SQLite: 400 requisições concorrentes, 100 pedidos | 541 ms | – | **100 atribuições, 0 duplicadas** |

**Gargalos identificados e o que foi feito.** (1) Em `assign_orders`, ~98% do tempo era Dijkstra e o cache por (origem, destino) acertava só
**12%** (as origens mudam a cada atribuição). Depois de medir, o `RouteCache` passou a rodar **um Dijkstra completo por origem** a partir do 2º destino
diferente consultado (160 árvores no lugar de ~3.000 consultas ponto a ponto): **5,3× mais rápido**, com resultados idênticos (testes comparam rota, custo e
`found` com o cálculo ponto a ponto em milhares de consultas aleatórias). Custo: mais memória (0,8 → 2,9 MB). Dijkstra continua sendo ~90% do tempo restante;
próximos passos possíveis: pré-computar rotas entre locais frequentes ou A* com heurística geográfica. (2) Replanejar **a cada evento** reordena tudo, mas o
ranking é ~2% do custo; o custo real também é roteamento. (3) No SQLite, o custo dominante é o commit durável por operação; operações em lote amortizariam isso.
Os benchmarks imprimem o ambiente (Python, SO, CPU) e os parâmetros; só compare números obtidos no mesmo ambiente. Não fixei metas de velocidade: números acima são para orientar otimização.

## Testes

`tests/` cobre: caminhos normais, entradas vazias, IDs inexistentes, ciclos, mapas desconectados, prazos impossíveis, falta de capacidade (inclusive
o limite exato), repetição de requisições, atribuições concorrentes (8 threads com barreira), falhas injetadas em 3 pontos da transação, corrida
simulada entre leitura e escrita, restrições do próprio banco, invariantes após replanejamento (incluindo 25 fluxos de eventos aleatórios) e
oráculos independentes (comparador par-a-par para a fila, Floyd-Warshall para rotas).

**Auditoria de `models.py` (M-01 a M-12):** 12 achados corrigidos (1 Alto, 5 Médios, 6 Baixos), cada um com teste de regressão, mais um teste de
propriedade (passeios aleatórios sobre a máquina de estados) e 19 mutantes novos, todos detectados.

**Os testes foram verificados com mutação manual:** 30 defeitos injetados de propósito (prioridade invertida, `<` vs `<=`,
`BEGIN` sem `IMMEDIATE`, UPDATE sem condição, idempotência desligada, etc.). Na primeira rodada 2 sobreviveram (limite exato de capacidade e
entregador ocupado recebendo pedido novo); foram adicionados testes e hoje os 30 são detectados.
=======
---
>>>>>>> 0b42be9d942e273945d598d3b91b0d0c01ff9c48

## Qualidade

`pyproject.toml` traz a configuração de **Ruff** (lint + formatação) e **mypy** (tipos); `requirements-dev.txt` instala as ferramentas:

```
pip install -r requirements-dev.txt
ruff check .
ruff format --check .
mypy
coverage run -m pytest && coverage report
```

> Essas ferramentas ainda **não** fazem parte do CI: rode-as localmente, corrija o que apontarem e só então adicione-as ao workflow.

## Limitações conhecidas

<<<<<<< HEAD
- **Bancos antigos:** ao abrir um banco criado antes do `CHECK` (status x `assigned_to`), o repositório **migra** a tabela `orders` automaticamente
  (procedimento oficial do SQLite: tabela nova, cópia, `DROP`, `RENAME`). Se existirem pedidos inconsistentes, a migração é **recusada** com a lista dos IDs
  e nada é alterado.
- **A heurística gulosa pode perder um prazo que o ótimo global cumpriria.** Exemplo real em `tests/test_assignment.py` (`test_known_limitation_...`): P1
  (prioridade 5, prazo folgado) vai ao entregador mais próximo (D1: 30 min contra 36 min do D2); com isso D1 fica longe de P2, que chega atrasado de qualquer
  jeito (90 > 80). O ótimo manda P1 para D2 e P2 para D1: zero atrasos. O sistema **sinaliza** o risco (`late=True`) em vez de escondê-lo.
- **Cada atribuição de `POST /plan/commit` é atômica, mas o plano inteiro não é.** Um pedido cancelado entre o planejamento e a confirmação é rejeitado
  individualmente; os demais seguem.
- **A simulação é em memória** (decisão de escopo): o histórico não sobrevive a reinicializações. Persisti-lo é um próximo passo possível.
- **`ORDER_CREATED` usa validação incremental** (O(k), k = dependências do pedido novo): um pedido novo não tem arestas de entrada e não pode fechar
  ciclo, então só se verificam ID duplicado e dependências inexistentes. A validação completa (`validate_dependencies`) segue como referência nos testes.
- **SQLite exige arquivo** (não `:memory:`) porque cada operação abre sua própria conexão; é isso que permite testar concorrência de verdade.

- O entregador ocioso só recebe pedidos novos depois de concluir a carga atual (simplificação do replanejamento).
- Cancelar pedido `in_transit` é proibido (regra de negócio assumida; ajuste em `ALLOWED_TRANSITIONS`).
- `process_order` (e, por derivação, `POST /plan/commit`) é a única operação com idempotência persistente; as demais são seguras por outros meios
  (ver `docs/REVISAO_22_ITENS.md`, item 15).
=======
- A distribuição gulosa não garante o ótimo global.
- Um entregador só recebe novos pedidos depois de concluir a carga atual.
- Não é permitido cancelar pedidos em trânsito.
- A simulação roda em memória; a API usa os dados persistidos para alimentá-la.
- Apenas `process_order` tem idempotência persistente.
- O SQLite exige um arquivo físico, porque cada operação abre a própria conexão.
- O evento `ORDER_CREATED` revalida o grafo inteiro, com custo O(V + E) por evento.
- A restrição `CHECK` de status e entregador existe nos bancos criados pela versão atual; bancos antigos precisam ser recriados ou migrados.

---

## Documentação complementar

- [Arquitetura do projeto](docs/ARQUITETURA.md): camadas, módulos, fluxo de execução e decisões arquiteturais.
- [Auditoria dos modelos](docs/AUDITORIA_MODELS.md): os 12 achados e as respectivas correções.
- `docs/auditoria_models.xlsx`: planilha complementar da auditoria.

## Projeto relacionado

- **[TaskMind API](https://github.com/Galegorio/TaskMindAPI)**: API REST em Java para gerenciamento de tarefas, em desenvolvimento. Faz parte do ecossistema TaskMind, mas é desenvolvida e versionada de forma independente.

---

## Autor

**Lailson Rodrigues da Costa**
Estudante de Análise e Desenvolvimento de Sistemas, com foco em desenvolvimento backend.

[GitHub](https://github.com/Galegorio) · [LinkedIn](https://www.linkedin.com/in/lailson-rodrigues-59b569252/)

Projeto pessoal de engenharia de software, com foco em algoritmos, estruturas de dados, integridade de dados e desenvolvimento backend.

## Licença

Distribuído sob os termos descritos no arquivo [LICENSE](LICENSE).
>>>>>>> 0b42be9d942e273945d598d3b91b0d0c01ff9c48
