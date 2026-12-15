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
| Autenticação | JWT emitido pelo Keycloak (realm `taskmind` da TaskMind API): assinatura conferida nas chaves do JWKS (só algoritmos assimétricos; `none` e HMAC recusados), emissor, audiência (`taskmind-logistics`), validade e `sub` obrigatórios. Falhas respondem `401` com `WWW-Authenticate: Bearer`, sem dizer qual verificação falhou. Só `/health` e `/ready` são públicos. |
| Autorização | Ler exige token; alterar exige o papel de realm `logistics-operator` (`403`). |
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

1. Um único papel de escrita; sem separação de pedidos, entregadores e auditoria por organização.
2. Sem limite de requisições por cliente, além do limite de simulações simultâneas: use o proxy reverso para isso.
3. Autenticação e relógio do servidor são opcionais (desligados por padrão, para desenvolvimento local).

## Plano

1. Papéis por função (gerente, entregador, leitura) e separação por organização, alinhados às organizações da TaskMind API.
2. *Rate limiting* por `sub` na própria aplicação.
3. Ligar autenticação e relógio do servidor por padrão quando o Keycloak fizer parte do ambiente de desenvolvimento.
