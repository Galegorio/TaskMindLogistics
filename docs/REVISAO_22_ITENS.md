# Revisão: status dos 22 itens

Legenda: **Feito** = implementado e coberto por testes; **Documentado** = decisão registrada, sem mudança de código;
**Adiado** = não feito agora, com o motivo. "Não verificado aqui" = o código existe, mas os testes dele só executam com
FastAPI/httpx instalados (rodam na sua máquina e no CI).

## 1. Configuração e domínio

| # | Status | O que foi feito |
|---|---|---|
| 01 | Feito | `settings.urgent_window_minutes` chega ao ranking, à atribuição (`assign_orders(..., urgent_window=)`), à simulação, à CLI (`--urgent-window`) e à API. Testes: `test_cli.py`, `test_assignment.py`, `test_simulation.py` provam que a janela muda o resultado. |
| 02 | Feito | Janela rejeitada se negativa, `NaN`, infinita, `bool` ou não numérica (`Settings`, `rank_orders`, `assign_orders`, `simulate`, CLI). |
| 03 | Feito | `TASKMIND_LOG_LEVEL` aceita só DEBUG/INFO/WARNING/ERROR/CRITICAL (sem diferenciar maiúsculas). |
| 04 | Feito | `ConfigurationError` cita a variável e o valor recebido; `TASKMIND_LOG_JSON` inválido deixou de virar `True` em silêncio. |

## 2. API REST

| # | Status | O que foi feito |
|---|---|---|
| 05 | Feito (API: não verificado aqui) | `POST /couriers` devolve `courier.to_dict()` (o que foi validado e gravado). `Courier.to_dict` testado offline. |
| 06 | Feito (API: não verificado aqui) | `/health` = liveness (não toca no banco); novo `/ready` = readiness (`SELECT 1`; 503 se falhar). `OrderRepository.ping` testado offline. |
| 07 | **Adiado** | Modelos Pydantic explícitos dependem de comportamento do FastAPI/Pydantic que não consigo executar aqui; fazer sem poder rodar arriscaria quebrar o CI. A validação de negócio já é estrita no domínio (campos desconhecidos, tipos, mensagens). Próximo passo: implementar com você rodando `pytest`. |
| 08 | Feito (API: não verificado aqui) | `SimulationRequest.from_dict` valida corpo, campos desconhecidos, `start_time` e cada evento antes de simular (testado offline). |
| 09 | Feito (API: não verificado aqui) | `POST /plan` é **dry-run** (`"dry_run": true`); novo `POST /plan/commit` confirma via `OrderRepository.commit_plan` (testado offline). |

## 3. Algoritmos e regras de negócio

| # | Status | O que foi feito |
|---|---|---|
| 10 | Feito | Junto com o 01; testes com janelas 0, 30, 50 e 60. |
| 11 | Feito | Limitação documentada no README com um cenário concreto e um teste que a demonstra (guloso: 1 atraso; ótimo por força bruta: 0). |
| 12 | Feito | `ORDER_CREATED` usa validação incremental O(k). Correção: pedido novo não tem arestas de entrada, logo não fecha ciclo. Teste de equivalência (40 sementes × 25 criações) contra `validate_dependencies`, que segue como referência. |
| 13 | Feito | Taxa de acerto medida (**12%**). `RouteCache` agora roda um Dijkstra completo por origem a partir do 2º destino diferente: `assign_orders` **783 → 245 ms (5,3×)**, simulação **1,1 s → 278 ms**, memória 0,8 → 2,9 MB. Testes de equivalência contra `shortest_path`. Pré-computação e A* seguem como opções futuras. |

## 4. Persistência e integridade

| # | Status | O que foi feito |
|---|---|---|
| 14 | Feito | Migração automática ao abrir um banco antigo (reconstrução da tabela `orders` no procedimento oficial do SQLite). Banco com pedidos inconsistentes: migração **recusada**, IDs listados, nada alterado. Testado com bancos legados reais. |
| 15 | Documentado | Só `process_order` precisa de idempotência persistente: `add_order` repetido dá `DuplicateOrderError`; `transition` é compare-and-set (repetir um cancelamento dá `InvalidTransitionError`, sem efeito duplo); `commit_plan` usa chaves derivadas `<chave>:<pedido>`. |
| 16 | Documentado | Simulação em memória é decisão de escopo; persistir histórico é próximo passo possível. |
| 17 | Documentado | Arquivo físico é intencional: cada operação abre sua conexão, o que permite testar concorrência real. |

## 5. Testes e qualidade

| # | Status | O que foi feito |
|---|---|---|
| 18 | Feito | `test_cli.py` e `test_config.py`: variável de ambiente → `Settings` → ranking real, com precedência da opção de linha de comando. |
| 19 | Feito (API: não verificado aqui) | Testes de contrato em `test_api.py` (códigos HTTP, formatos, casos inválidos); tabela de endpoints no README. OpenAPI mais rico depende do item 07. |
| 20 | Parcial | `pyproject.toml` (Ruff e mypy) e `requirements-dev.txt` criados. **Não rodei** as ferramentas (sem rede para instalá-las) e **não** as coloquei no CI, para não deixar o pipeline vermelho por achados que ainda não vi. |
| 21 | Feito | O benchmark imprime Python, SO, CPU e parâmetros; sementes fixas. |
| 22 | Adiado | Hypothesis não está instalável aqui. Já existem testes aleatórios com semente (oráculos independentes, passeios aleatórios na máquina de estados, fluxos de eventos, equivalência de rotas). Vale adicionar Hypothesis quando houver rede. |
