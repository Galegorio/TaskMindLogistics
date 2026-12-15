# TaskMind Logistics

[![Testes](https://github.com/Galegorio/TaskMindLogistics/actions/workflows/logistics.yml/badge.svg)](https://github.com/Galegorio/TaskMindLogistics/actions/workflows/logistics.yml)
![Python](https://img.shields.io/badge/python-3.12%2B-blue)
![SQLite](https://img.shields.io/badge/SQLite-transacional-003B57)
![FastAPI](https://img.shields.io/badge/FastAPI-opcional-009688)

**Núcleo de decisão e distribuição de entregas em Python**, com priorização de pedidos, validação de dependências, cálculo de rotas e alocação de entregadores. Utiliza SQLite para persistência transacional e oferece uma API REST opcional com FastAPI.

O núcleo utiliza apenas a biblioteca padrão do Python. A API REST é uma camada opcional sobre ele.

## Destaques

- **Algoritmos:** Dijkstra com `heapq`, ordenação topológica pelo algoritmo de Kahn e alocação gulosa considerando capacidade, disponibilidade e prazos.
- **Testes automatizados** com pytest, incluindo concorrência, falhas injetadas em transações, testes de propriedade e oráculos independentes.
- **Integridade sob concorrência:** 400 requisições simultâneas para 100 pedidos resultaram em 100 atribuições e nenhuma duplicada.
- **Integridade no banco:** máquina de estados explícita, idempotência persistida na mesma transação e restrições `CHECK` e de chave primária no SQLite.
- **Desempenho medido:** ranking de 10.000 pedidos em aproximadamente 20 ms e validação de 10.000 pedidos com cerca de 30.000 dependências em aproximadamente 173 ms.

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
- [API REST](#api-rest)
- [Limitações conhecidas](#limitações-conhecidas)
- [Documentação complementar](#documentação-complementar)
- [Projeto relacionado](#projeto-relacionado)
- [Autor](#autor)
- [Licença](#licença)

---

## Funcionalidades

| Funcionalidade | Descrição |
|---|---|
| Priorização de pedidos | Ordenação por urgência, prioridade, prazo e ordem de criação |
| Dependências entre pedidos | Validação de grafos, detecção de ciclos e identificação do ciclo encontrado |
| Cálculo de rotas | Menor caminho entre locais utilizando Dijkstra e cache de resultados |
| Distribuição de entregas | Alocação considerando capacidade, disponibilidade, distância e prazos |
| Persistência transacional | SQLite com serialização de escritores, detecção de conflitos e rollback |
| Idempotência | Requisições repetidas não geram operações duplicadas |
| Simulação de eventos | Processamento cronológico de eventos com replanejamento automático |
| Auditoria e logging | Registro de operações e logs estruturados em JSON |

## Tecnologias

| Tecnologia | Utilização |
|---|---|
| Python 3.12+ | Linguagem principal |
| SQLite | Persistência e integridade dos dados |
| FastAPI | API REST opcional |
| Uvicorn | Servidor ASGI para a API |
| pytest | Testes automatizados |
| `heapq` | Fila de prioridade utilizada pelo Dijkstra |
| JSON | Entrada, saída e dados de simulação |
| `logging` | Registro de eventos e logs estruturados |
| GitHub Actions | Execução automática dos testes |

---

## Arquitetura

O projeto é organizado em camadas, separando domínio, regras de negócio, persistência e interfaces.

```text
TaskMindLogistics/
├── app/
│   ├── domain/
│   │   ├── models.py           # Entidades, estados e invariantes
│   │   ├── delivery.py         # Regras de saída e conclusão de entregas
│   │   └── exceptions.py       # Exceções de domínio
│   ├── services/
│   │   ├── prioritization.py   # Ranking de pedidos
│   │   ├── dependencies.py     # Grafo de dependências (Kahn)
│   │   ├── routing.py          # Cálculo de rotas (Dijkstra)
│   │   ├── assignment.py       # Alocação de entregadores
│   │   └── simulation.py       # Eventos e replanejamento
│   ├── repositories/
│   │   ├── orders.py           # Persistência SQLite
│   │   └── files.py            # Leitura de arquivos JSON
│   ├── api.py                  # API REST (FastAPI)
│   ├── cli.py                  # Demonstração pelo terminal
│   ├── config.py               # Configuração por variáveis de ambiente
│   └── logging_config.py       # Configuração de logging
├── benchmarks/                 # Testes de desempenho e memória
├── data/                       # Dados de exemplo
├── docs/                       # Documentação técnica
├── tests/                      # Testes unitários e de integração
├── .github/workflows/          # Integração contínua
├── pytest.ini
├── requirements.in            # Dependências diretas (editadas à mão)
├── requirements.txt           # Lock gerado: versões exatas com hashes
├── requirements-dev.in
├── requirements-dev.txt
├── pyproject.toml
└── README.md
```

O fluxo de dependência segue de fora para dentro: `api.py` e `cli.py` chamam os serviços, que utilizam o domínio e os repositórios. O domínio não depende das outras camadas.

---

## Algoritmos e decisões técnicas

### 1. Priorização de pedidos

**Módulo:** `app/services/prioritization.py`

Os pedidos são ordenados por uma única chave composta:

```python
(nao_urgente, -prioridade, tempo_restante, created_at, id)
```

A ordenação considera, nesta sequência:

1. Pedidos urgentes primeiro.
2. Maior prioridade.
3. Menor tempo restante até o prazo.
4. Ordem de criação.
5. Identificador como critério determinístico de desempate.

Regras adicionais:

- São elegíveis os pedidos `pending` e `blocked` cujas dependências já foram entregues.
- Pedidos atrasados também são considerados urgentes.
- A janela de urgência padrão é de 30 minutos, com limite inclusivo, e pode ser configurada.
- A configuração da janela é aplicada ao ranking, à atribuição, à simulação, à CLI e à API.

**Complexidade:** O(n log n).

### 2. Validação de dependências

**Módulo:** `app/services/dependencies.py`

As dependências formam um grafo direcionado, validado pelo algoritmo de Kahn.

- Detecta ciclos e apresenta um ciclo concreto quando encontra dependências circulares.
- Rejeita identificadores duplicados ou inexistentes.
- Utiliza uma implementação iterativa, evitando estouro de recursão.
- Foi testado com cadeias de até 50.000 pedidos.
- A criação de um novo pedido utiliza validação incremental, verificando seu identificador e suas dependências.

**Complexidade:** O(V + E) para a validação completa.

### 3. Cálculo de rotas

**Módulo:** `app/services/routing.py`

O cálculo do menor caminho utiliza Dijkstra com `heapq` e *lazy deletion*.

- Encerra a busca assim que o destino é alcançado.
- Rejeita pesos negativos na construção do grafo.
- Diferencia local inexistente de rota não encontrada.
- Mantém cache de resultados.
- O cache pode calcular uma árvore de caminhos mínimos por origem quando há consultas para destinos diferentes, reduzindo o custo de consultas repetidas a partir do mesmo local.

**Complexidade:** O((V + E) log V) para uma execução de Dijkstra com heap binário.

### 4. Distribuição de pedidos

**Módulo:** `app/services/assignment.py`

A distribuição utiliza uma heurística gulosa. Para cada pedido, escolhe entre os entregadores elegíveis aquele que minimiza:

```python
(perde_prazo, tempo_de_viagem, id)
```

Se ninguém chega no prazo, o horário de chegada substitui o tempo de viagem, para reduzir o atraso.

A decisão considera:

- Capacidade disponível.
- Carga já comprometida.
- Disponibilidade do entregador.
- Tempo de viagem.
- Prazos dos pedidos.
- Posição e horário do entregador após cada atribuição.

Quando nenhum entregador consegue cumprir o prazo, o sistema não oculta o problema: registra a atribuição com `late=True` e uma indicação de risco.

**Limitação:** a estratégia gulosa não garante o ótimo global. O problema de roteamento de veículos com janelas de tempo é combinatório e NP-difícil. A heurística foi escolhida pelo equilíbrio entre qualidade da decisão e custo computacional.

### 5. Persistência e integridade

**Módulo:** `app/repositories/orders.py`

A integridade dos dados não depende apenas das regras da aplicação: o próprio banco reforça as invariantes.

- `BEGIN IMMEDIATE` para serializar escritores.
- Atualizações condicionais (`UPDATE ... WHERE status = 'pending'`) com verificação de `rowcount` para detectar conflitos.
- Chave primária em `assignments.order_id`, impedindo atribuições duplicadas.
- Chaves de idempotência gravadas na mesma transação da operação.
- Restrições `CHECK` para reforçar as regras de status e entregador.
- Registro de auditoria.
- Rollback em caso de falha.

### 6. Simulação e replanejamento

**Módulo:** `app/services/simulation.py`

A simulação processa eventos em ordem cronológica, utilizando o horário e a posição original como critérios de desempate.

- Eventos repetidos são ignorados pelo identificador.
- Pedidos já atribuídos (por exemplo, após `/plan/commit`) mantêm o entregador: a saída é simulada com `ORDER_DEPARTED` e a conclusão com `ORDER_DELIVERED`, pelas mesmas regras da operação real e sem alterar os dados gravados.
- Eventos inválidos são registrados como rejeitados, sem interromper toda a simulação.
- Após cada evento aplicado, as atribuições são replanejadas.
- Entregadores indisponíveis liberam pedidos ainda não iniciados; pedidos em trânsito continuam.
- O resultado inclui uma impressão digital SHA-256 do histórico, permitindo verificar a reprodutibilidade.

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
| `delivered` | Estado final |
| `cancelled` | Estado final |

O estado `blocked` é derivado da existência de dependências ainda não entregues.

### Invariantes

As invariantes são verificadas na construção de qualquer `Order`, inclusive em substituições e mudanças de estado.

- `assigned` e `in_transit` exigem um entregador associado.
- `pending`, `blocked` e `cancelled` não podem ter entregador associado.
- `delivered` preserva o entregador como informação histórica.
- Um pedido não pode depender de si mesmo.
- Dependências repetidas são normalizadas.
- IDs e nomes de locais não podem ser vazios nem conter espaços nas extremidades.
- Campos desconhecidos no JSON são rejeitados, com sugestão para possíveis erros de digitação.
- O grafo expõe seus vizinhos por meio de uma visão somente leitura.

Os serviços alteram o estado dos pedidos por meio de `with_status`, que valida as transições e as invariantes.

---

## Testes e qualidade

A suíte de testes usa pytest. Além dos caminhos normais, são cobertos cenários de falhas, concorrência e casos extremos.

Entre os cenários testados:

- Entradas vazias, identificadores inexistentes e campos inválidos.
- Dependências circulares e grafos desconectados.
- Prazos impossíveis e limites de capacidade.
- Requisições repetidas e idempotência.
- Atribuições concorrentes, com oito threads sincronizadas por barreira.
- Falhas injetadas durante transações e corridas entre leitura e escrita.
- Restrições impostas pelo próprio banco.
- Invariantes após replanejamento e fluxos de eventos aleatórios.

### Oráculos independentes

Os algoritmos são conferidos com implementações alternativas:

- Comparador par a par para a fila de priorização.
- Floyd-Warshall para validar as rotas calculadas pelo Dijkstra.

### Regressão e mutação

- Os 12 achados da auditoria de `models.py` foram corrigidos, cada um com seu teste de regressão ([relatório](docs/AUDITORIA_MODELS.md)).
- Um teste de propriedade percorre a máquina de estados com passeios aleatórios.
- A suíte passou a eliminar 19 mutantes adicionais.
- Em uma rodada com 30 defeitos injetados manualmente, os dois que não foram detectados inicialmente receberam testes específicos. Na rodada final, a suíte detectou os 30.

Os testes são executados automaticamente pelo GitHub Actions a cada envio e pull request.

### Ferramentas de qualidade

O projeto também possui configuração para Ruff e mypy.

Instalação das ferramentas de desenvolvimento:

```bash
pip install -r requirements-dev.txt
```

Execução:

```bash
ruff check .
ruff format --check .
mypy
coverage run -m pytest
coverage report
```

A integração contínua executa Ruff (lint e formatação), mypy e pytest; qualquer falha reprova o pipeline. As versões do Ruff e do mypy são fixas em `requirements-dev.txt`, para o resultado local ser o mesmo do CI.

### Dependências travadas

Os `requirements*.txt` são gerados e trazem a versão exata e o hash de cada pacote, inclusive os indiretos; o CI instala com `--require-hashes`, então um pacote adulterado no índice não é aceito. Para mudar uma dependência, edite o `.in` correspondente e regenere (o comando está no cabeçalho do arquivo):

```bash
uv pip compile --universal --python-version 3.10 --generate-hashes requirements.in -o requirements.txt
uv pip compile --universal --python-version 3.10 --generate-hashes requirements-dev.in -o requirements-dev.txt
```

O CI roda `pip-audit` sobre o lock a cada push; o workflow **Segurança** roda Gitleaks no histórico e CodeQL a cada push e toda segunda-feira.

---

## Benchmarks

Medições de uma execução de `benchmarks/stress.py` em máquina de desenvolvimento com Python 3.12. São referências de desempenho, não garantias para outros ambientes.

| Cenário | Tempo | Pico de memória |
|---|---:|---:|
| Ranking de 10.000 pedidos | 20 ms | 1,5 MB |
| Validação de 10.000 pedidos e aproximadamente 30.000 dependências | 173 ms | 8,6 MB |
| Detecção de ciclo em grafo de 10.000 nós | 17 ms | 3,5 MB |
| 200 consultas de rota em mapa de 5.000 locais | 1,4 s | 1,1 MB |
| Atribuição de 1.000 pedidos para 10 entregadores | 245 ms | 2,9 MB |
| Simulação de 2.000 eventos e 200 pedidos | 278 ms | 4,7 MB |
| 400 atribuições sequenciais no SQLite | 765 ms | — |
| 400 requisições concorrentes para 100 pedidos | 541 ms | — |

**Resultado do teste de concorrência:** 100 atribuições realizadas e nenhuma duplicada.

### Gargalos e otimizações

- **Roteamento:** o Dijkstra representava a maior parte do tempo de `assign_orders`. O cache foi aprimorado para aproveitar consultas com a mesma origem, executando uma árvore de caminhos mínimos em vez de repetir buscas ponto a ponto.
- **Resultado da otimização:** o cenário de atribuição de 1.000 pedidos passou de aproximadamente 783 ms para 245 ms, mantendo os resultados das rotas.
- **Replanejamento:** reordenar pedidos a cada evento tem custo menor em comparação com o roteamento.
- **SQLite:** nas atribuições sequenciais, o custo dominante é o commit durável de cada operação.

Os benchmarks imprimem informações do ambiente e parâmetros utilizados. Para comparar resultados, utilize o mesmo ambiente e as mesmas condições de execução.

Possíveis otimizações futuras incluem pré-computação de rotas frequentes e operações em lote no banco. A regra do projeto é medir antes de otimizar.

---

## Como executar

### Pré-requisitos

- Python 3.12 ou superior.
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

O núcleo utiliza apenas a biblioteca padrão do Python. FastAPI e Uvicorn são utilizados pela API REST.

### 4. Executar os testes

```bash
pytest
```

Os testes da API são ignorados automaticamente quando o FastAPI não está instalado.

### 5. Executar a demonstração

```bash
python -m app.cli --time 100
```

A CLI utiliza os arquivos JSON de `data/` e apresenta as decisões tomadas pelo sistema.

### 6. Executar os benchmarks

```bash
python benchmarks/stress.py
```

### 7. Iniciar a API REST (opcional)

```bash
uvicorn app.api:create_app --factory
```

A documentação interativa (`/docs`, `/redoc` e `/openapi.json`) fica desligada por padrão. Para usá-la localmente:

```bash
TASKMIND_DOCS_ENABLED=1 uvicorn app.api:create_app --factory
```

e abra `http://127.0.0.1:8000/docs`.

Em produção, ligue a autenticação (`TASKMIND_AUTH_ISSUER` e `TASKMIND_AUTH_JWKS_URL`) e o relógio do servidor
(`TASKMIND_SERVER_CLOCK=1`); sem o emissor a API aceita qualquer cliente e registra um aviso ao iniciar.

Limites de entrada da API: corpo de até 1 MB (acima disso, 413); `id` até 100 caracteres, `title` até 200,
`destination` e `location` até 100, até 100 dependências por pedido; `Idempotency-Key` até 128 caracteres; uma
simulação por vez por processo (a segunda recebe 429 com `Retry-After`).

---

## Configuração

As variáveis de ambiente são lidas em `app/config.py` e validadas durante a inicialização.

| Variável | Padrão | Descrição e regras |
|---|---|---|
| `TASKMIND_URGENT_WINDOW` | `30` | Janela de urgência em minutos. Aceita números finitos maiores ou iguais a zero. |
| `TASKMIND_LOG_LEVEL` | `INFO` | Nível de log: `DEBUG`, `INFO`, `WARNING`, `ERROR` ou `CRITICAL`. |
| `TASKMIND_LOG_JSON` | `1` | Ativa ou desativa logs JSON. Aceita `1/0`, `true/false`, `yes/no` e `on/off`. |
| `TASKMIND_DB_PATH` | `taskmind.db` | Caminho do arquivo SQLite. Não aceita `:memory:`. |
| `TASKMIND_DATA_DIR` | `data/` | Diretório com os arquivos `orders.json`, `couriers.json` e `map.json`. |
| `TASKMIND_RETENTION_DAYS` | `90` | Dias até apagar chaves de idempotência, planos de distribuição gravados (que só servem para repetir a resposta da chave) e registros de tentativas repetidas ou recusadas. `0` guarda tudo. O histórico de status e as atribuições nunca são apagados. |
| `TASKMIND_API_ENABLED` | `0` | Compara o ranking local com o da TaskMindAPI (o resultado usado é sempre o local). |
| `TASKMIND_API_URL` | `http://localhost:8080` | Endereço da TaskMindAPI. |
| `TASKMIND_API_TIMEOUT` | `5` | Tempo limite por chamada, em segundos. |
| `TASKMIND_API_EPOCH` | `2026-01-01T00:00:00Z` | Instante que corresponde ao minuto 0 do Logistics. |
| `TASKMIND_DOCS_ENABLED` | `0` | `1` liga a documentação interativa da API (`/docs`, `/redoc`, `/openapi.json`). Mantenha desligada fora do ambiente local. |
| `TASKMIND_AUTH_ISSUER` | vazio | Emissor OIDC (ex.: `http://localhost:8180/realms/taskmind`). Definido, a API REST exige token JWT em toda rota, menos `/health` e `/ready`. |
| `TASKMIND_AUTH_JWKS_URL` | vazio | Endereço das chaves públicas do emissor (`.../protocol/openid-connect/certs`). Obrigatório com o emissor. |
| `TASKMIND_AUTH_AUDIENCE` | `taskmind-logistics` | Audiência exigida no token. |
| `TASKMIND_AUTH_WRITE_ROLE` | `logistics-operator` | Papel de realm exigido para alterar dados; ler basta o token. |
| `TASKMIND_SERVER_CLOCK` | `0` | `1` faz atribuir, sair, entregar e confirmar o plano usarem o relógio do servidor (minutos desde `TASKMIND_API_EPOCH`); `current_time` no corpo dessas operações passa a ser recusado (`422`). `/plan`, `/rank` e `/simulate` continuam aceitando o horário do cliente. |
| `TASKMIND_API_TOKEN_URL` | vazio | Endpoint de token do Keycloak. Com client id e segredo, a comparação de ranking usa `/api/v1/prioritization/rank` com token (*client credentials*). |
| `TASKMIND_API_CLIENT_ID` / `TASKMIND_API_CLIENT_SECRET` | vazio | Credenciais do cliente de serviço na TaskMindAPI. O segredo nunca aparece em log. |
| `TASKMIND_RATE_LIMIT_CAPACITY` | `120` | Requisições em rajada por cliente (usuário do token ou, sem token, endereço IP). `0` desliga o limite. |
| `TASKMIND_RATE_LIMIT_REFILL` | `20` | Requisições por segundo, em regime, por cliente. Acima do limite: `429` com `Retry-After`. |

A CLI também aceita `--urgent-window`, que sobrepõe o valor definido em `TASKMIND_URGENT_WINDOW`.

Valores inválidos interrompem a inicialização com uma mensagem que identifica a configuração problemática. Os serviços também validam `current_time` e `urgent_window`, rejeitando valores como `NaN`, infinito, `None`, texto e booleanos.

---

## API REST

A API é uma interface opcional construída com FastAPI.

Com a autenticação ligada, toda rota menos `/health` e `/ready` exige `Authorization: Bearer <token>` (`401`
sem token ou com token inválido); requisições que alteram dados exigem o papel de escrita (`403` sem ele).

**Organizações.** Com a autenticação ligada, todas as rotas abaixo (menos as sondas) também existem dentro de uma
organização da TaskMind API: `/organizations/{uuid}/orders`, `/organizations/{uuid}/plan/commit` etc. Cada
organização tem o próprio banco (`tenants/<uuid>.db`, ao lado de `TASKMIND_DB_PATH`), e o Logistics pergunta à
TaskMind API (`TASKMIND_API_URL`, com o token do próprio usuário, que por isso precisa da audiência `taskmind-api`)
qual é o papel do usuário. Quem não participa recebe `404`. Nas rotas sem organização continua valendo o papel de
realm `logistics-operator`.

| Papel na organização | Ler e simular | Cadastrar, cancelar e devolver pedidos | Entregadores, atribuir e confirmar planos | Saída e entrega |
|---|---|---|---|---|
| `OWNER`, `ADMIN`, `MANAGER` e administrador da plataforma | sim | sim | sim | sim |
| `MEMBER` | sim | sim | não | não |
| `COURIER` | sim | não | não | só dos pedidos do entregador ligado ao seu usuário |
| `VIEWER` | sim | não | não | não |

| Endpoint | Função |
|---|---|
| `GET /health` | Liveness: verifica se o processo responde, sem consultar o banco. |
| `GET /ready` | Readiness: verifica se o SQLite responde e se o mapa está legível; retorna `503` caso contrário. |
| `POST /orders` | Cadastra um pedido novo (`pending`). O destino precisa existir no mapa e as dependências, já estar cadastradas (`422` caso contrário). Um ID com barras não pode conter `history`, `times` ou `dependencies`, que fazem parte das rotas, e nenhum ID pode ter `.` ou `..` como trecho. |
| `POST /orders/{id}/release` | Devolve à fila um pedido atribuído que ainda não saiu. |
| `DELETE /orders/{id}/dependencies/{dependência}` | Remove uma dependência antes da atribuição. Uma dependência cancelada bloqueia o pedido até ser removida. |
| `GET /orders`, `GET /orders/{id}`, `GET /couriers` | Consultam pedidos e entregadores. `GET /orders` aceita `status`, `limit` (até 1000) e `offset`; sem eles, devolve tudo. |
| `PUT /couriers/{id}/user`, `GET`, `DELETE` | Liga o entregador a um usuário (`{"subject": "<sub do token>"}`), consulta e desfaz a ligação. Um usuário fica ligado a um entregador só (`409`). |
| `GET /audit` | Trilha de auditoria, com o autor (`actor`, o `sub` do token) de cada mudança. Aceita `order_id`, `limit` e `offset`. |
| `POST /couriers/{id}/availability` | `{"available_at": 120}` corrige quando o entregador fica livre (ex.: entrega concluída com horário errado). `{"active": false}` o afasta e devolve à fila os pedidos que ainda não saíram, listados em `released`. |
| `POST /plan?current_time=` | Calcula uma distribuição em modo *dry-run*, sem persistir atribuições. |
| `POST /plan/commit` | Calcula, confirma e guarda um plano. Exige `Idempotency-Key`; repetir a chave devolve o resultado original. |
| `POST /orders/{id}/assign` | Realiza uma atribuição individual idempotente; corpo `{"courier_id": "D01"}` (`current_time` opcional). Exige `Idempotency-Key`; repetir a chave com outros dados retorna `409`. |
| `POST /orders/{id}/start` | Registra a saída para entrega (`assigned → in_transit`); corpo `{"current_time": 100}`. Exige `Idempotency-Key`. |
| `POST /orders/{id}/deliver` | Confirma a entrega (`in_transit → delivered`); corpo `{"current_time": 120}`. Exige `Idempotency-Key`. |
| `GET /orders/{id}/history` | Transições do pedido, com instante do registro (`recorded_at`, UTC) e entregador responsável. |
| `GET /orders/{id}/times` | Horários operacionais em minutos: `assigned_at`, `estimated_arrival_at`, `dispatched_at` e `delivered_at`. |
| `POST /simulate` | Executa uma simulação com eventos e horário inicial validados (até 2.000 eventos por requisição). |

### Planejamento e confirmação

O endpoint `/plan` apenas calcula uma proposta de distribuição e não grava as atribuições.

Já `/plan/commit` calcula, confirma e guarda o plano em uma única transação. Rejeições são apresentadas individualmente por pedido, e repetir a mesma chave devolve o resultado original.

### Ciclo de entrega

`/plan/commit` e `/assign` apenas atribuem o pedido. A saída e a conclusão são operações próprias, atômicas e idempotentes:

Quem já saiu para entrega não recebe pedidos novos até concluir; quem ainda não saiu pode receber mais, até a capacidade.

1. `/start` exige entregador ativo, dependências entregues e nenhuma outra entrega em andamento: elas são feitas uma de cada vez.
2. `/deliver` libera a carga do entregador, atualiza sua posição para o destino e devolve em `released` os pedidos que deixaram de estar bloqueados.

Repetir a mesma chave devolve a resposta original; usá-la em outra operação ou com outros dados resulta em `409`.

---

## Limitações conhecidas

- **Volume:** dependências ficam em JSON na tabela `orders`; concluir uma entrega percorre os pedidos em aberto. Antes de volumes comerciais, avaliar uma tabela `order_dependencies` indexada.
- **Organizações:** o papel vem da TaskMind API e fica em cache por 30 s; um membro removido ainda opera por até esse tempo. Com o papel `COURIER`, saída e entrega só valem para pedidos do entregador ligado ao usuário (`PUT /couriers/{id}/user`); a leitura continua aberta a toda a organização.
- **Várias empresas:** o SQLite atende desenvolvimento e demonstrações. A migração para PostgreSQL deve ser avaliada quando o modelo multi-tenant estiver definido.
- **Heurística gulosa:** a distribuição não garante o ótimo global. Em determinados cenários, uma escolha local pode prejudicar uma atribuição posterior. O sistema sinaliza os casos de risco com `late=True`.
- **Replanejamento:** um entregador ocioso só recebe novos pedidos depois de concluir a carga atual, conforme a simplificação adotada.
- **Cancelamento:** pedidos em trânsito não podem ser cancelados. Essa é uma regra de negócio definida na máquina de estados.
- **Simulação:** é executada em memória; seu histórico não sobrevive a reinicializações.
- **Idempotência persistente:** atribuir, iniciar e concluir entregas têm idempotência persistida. As demais operações possuem mecanismos próprios de segurança, conforme documentado na revisão técnica.
- **Confirmação de planos:** o plano é gravado em uma única transação, mas um pedido recusado não impede a confirmação dos demais; o desfecho de cada um aparece em `results`.
- **SQLite:** o projeto exige um arquivo físico para o banco, pois cada operação abre sua própria conexão. Essa decisão também permite testar concorrência entre conexões reais.

---

## Documentação complementar

- [Arquitetura do projeto](docs/ARQUITETURA.md): camadas, módulos, fluxo de execução e decisões arquiteturais.
- [Revisão dos 22 itens](docs/REVISAO_22_ITENS.md): status dos itens revisados, incluindo correções, documentação e decisões de escopo.
- [Auditoria dos modelos](docs/AUDITORIA_MODELS.md): os 12 achados da auditoria de `models.py` e suas respectivas correções.
- `docs/auditoria_models.xlsx`: planilha complementar da auditoria.

---

## Projeto relacionado

- **[TaskMind API](https://github.com/Galegorio/TaskMindAPI):** API REST em Java para gerenciamento de tarefas. Faz parte do ecossistema TaskMind, mas é desenvolvida e versionada de forma independente.

---

## Autor

**Lailson Rodrigues da Costa**

Estudante de Análise e Desenvolvimento de Sistemas, com foco em desenvolvimento backend.

[GitHub](https://github.com/Galegorio) · [LinkedIn](https://www.linkedin.com/in/lailson-rodrigues-59b569252/)

Projeto pessoal de engenharia de software, com foco em algoritmos, estruturas de dados, integridade de dados e desenvolvimento backend.

## Licença

Distribuído sob os termos descritos no arquivo [LICENSE](LICENSE).
