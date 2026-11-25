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

---

## Limitações conhecidas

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
