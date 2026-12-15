# Segurança — TaskMind Logistics

## Como relatar uma vulnerabilidade

Não abra uma issue pública. Use **Security → Report a vulnerability** neste repositório (relato privado do GitHub). Descreva o endpoint ou módulo, os passos para reproduzir e o impacto esperado. A resposta inicial vem em até 7 dias; a correção é publicada no `develop` e depois no `main`, e o relato é creditado se você quiser.

Versões atendidas: somente a última versão do `main`.

## Antes de expor a API

Defina `TASKMIND_AUTH_ISSUER` e `TASKMIND_AUTH_JWKS_URL` (autenticação) e `TASKMIND_SERVER_CLOCK=1`. **Sem o emissor a
API REST aceita qualquer cliente** (modo de desenvolvimento, com aviso no log ao iniciar): nesse caso rode o Uvicorn
só em `127.0.0.1`.

## Controles em vigor

| Área | Controle |
|---|---|
| Autenticação | JWT emitido pelo Keycloak (realm `taskmind` da TaskMind API): assinatura conferida nas chaves do JWKS (só algoritmos assimétricos; `none` e HMAC recusados), emissor, audiência (`taskmind-logistics`), validade e `sub` obrigatórios. Falhas respondem `401` com `WWW-Authenticate: Bearer`, sem dizer qual verificação falhou. Só `/health` e `/ready` são públicos. Um `kid` desconhecido busca as chaves no provedor no máximo uma vez por minuto. |
| Autorização | Rotas sem organização: ler exige token; alterar exige o papel de realm `logistics-operator` (`403`). Rotas `/organizations/{uuid}/...`: permissão pelo papel do usuário na organização (OWNER, ADMIN, MANAGER, MEMBER, COURIER, VIEWER), consultado na TaskMind API com o token do próprio usuário (nunca com o da conta de serviço) e guardado por 30 s. Quem não participa recebe `404`; TaskMind API fora do ar, `503`. |
| Entregadores | Com o papel `COURIER`, saída e entrega exigem que o pedido esteja com o entregador ligado ao usuário (`PUT /couriers/{id}/user`), conferido na mesma transação da operação (uma reatribuição no meio não passa) e antes de devolver a resposta guardada de uma chave de idempotência. |
| Organizações | Um arquivo SQLite por organização (`tenants/<uuid>.db`): pedidos, entregadores, chaves de idempotência, planos e auditoria de uma organização não estão no banco das outras. O nome do arquivo vem do UUID já validado. |
| Limite de requisições | Balde de fichas por usuário (`sub`) ou, sem token, por endereço IP: 120 de rajada e 20/s (`TASKMIND_RATE_LIMIT_*`), `429` com `Retry-After`. Tokens inválidos gastam o balde do endereço. |
| Auditoria | Cada registro guarda o autor (`sub` do token). Bancos antigos ganham a coluna sem perder dados. |
| Relógio | Com `TASKMIND_SERVER_CLOCK=1`, operações reais usam o relógio do servidor e recusam `current_time` do cliente, que assim não consegue antedatar entregas. |
| Entrada | Corpo limitado a 1 MiB, inclusive em envio *chunked* (`413`). Tamanho máximo de ids (100), títulos (200), locais (100), lista de dependências (100) e chave de idempotência (128). Números precisam ser finitos; as mensagens de erro não repetem o valor enviado. |
| Recursos | Simulação limitada a 2.000 eventos e a 1 execução por vez (`429` com `Retry-After`). O plano de distribuição é calculado fora da transação de escrita, para não segurar o banco. |
| Idempotência | Repetir uma chave devolve a resposta original; usá-la para outra operação é conflito. Chaves, planos gravados e registros de tentativas repetidas ou recusadas expiram após `TASKMIND_RETENTION_DAYS` (padrão 90); o histórico de status nunca é apagado. |
| Documentação interativa | `/docs`, `/redoc` e `/openapi.json` desligados, a menos que `TASKMIND_DOCS_ENABLED=1`. |
| Cliente da TaskMind API | Com `TASKMIND_API_TOKEN_URL`, usa *client credentials* e a rota `/api/v1`; o token fica em cache até 30 s antes de vencer e é descartado num `401`. O segredo não aparece em `repr` nem em log, e o corpo de erro do provedor de token não é registrado. Não segue redirecionamentos; resposta limitada a 16 MiB e corpo de erro a 64 KiB. |
| Dependências | `requirements*.txt` travados com versões exatas e hashes, instalados com `--require-hashes`; `pip-audit` no CI; Dependabot para pip e Actions. |
| CI (`security.yml`) | Gitleaks no histórico inteiro e CodeQL (`security-extended`) para Python e para os workflows, a cada push e toda segunda-feira. Actions fixadas por SHA de commit; Gitleaks baixado da release oficial e conferido por SHA-256. |

## Limitações conhecidas

1. Autenticação, organizações e relógio do servidor são opcionais (desligados por padrão, para desenvolvimento local).
2. Um membro removido na TaskMind API ainda opera por até 30 s (cache do papel).
3. O papel `COURIER` lê todos os pedidos da organização; só a saída e a entrega são restritas aos do entregador dele.
4. O limite de requisições é do processo (o Logistics roda num processo só, por causa do SQLite). Atrás de um proxy,
   rode o Uvicorn com `--proxy-headers` e `--forwarded-allow-ips` para o IP ser o do cliente.

## Plano

1. PostgreSQL no lugar do SQLite quando o volume pedir mais de um processo (limite de requisições compartilhado).
2. Ligar autenticação e relógio do servidor por padrão quando o Keycloak fizer parte do ambiente de desenvolvimento.
