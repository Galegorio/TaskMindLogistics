# Segurança — TaskMind Logistics

## Como relatar uma vulnerabilidade

Não abra uma issue pública. Use **Security → Report a vulnerability** neste repositório (relato privado do GitHub). Descreva o endpoint ou módulo, os passos para reproduzir e o impacto esperado. A resposta inicial vem em até 7 dias; a correção é publicada no `develop` e depois no `main`, e o relato é creditado se você quiser.

Versões atendidas: somente a última versão do `main`.

## Estado atual: leia antes de expor a API

**A API REST ainda não tem autenticação nem autorização.** Qualquer cliente que alcance a porta cadastra pedidos, atribui entregadores e roda simulações. Até a versão nova (abaixo) ficar pronta, rode o Uvicorn só em `127.0.0.1` ou numa rede confiável, e não o publique atrás de um proxy sem autenticação.

## Controles em vigor

| Área | Controle |
|---|---|
| Entrada | Corpo limitado a 1 MiB, inclusive em envio *chunked* (`413`). Tamanho máximo de ids (100), títulos (200), locais (100), lista de dependências (100) e chave de idempotência (128). Números precisam ser finitos; as mensagens de erro não repetem o valor enviado. |
| Recursos | Simulação limitada a 2.000 eventos e a 1 execução por vez (`429` com `Retry-After`). O plano de distribuição é calculado fora da transação de escrita, para não segurar o banco. |
| Idempotência | Repetir uma chave devolve a resposta original; usá-la para outra operação é conflito. Chaves, planos gravados e registros de tentativas repetidas ou recusadas expiram após `TASKMIND_RETENTION_DAYS` (padrão 90); o histórico de status nunca é apagado. |
| Documentação interativa | `/docs`, `/redoc` e `/openapi.json` desligados, a menos que `TASKMIND_DOCS_ENABLED=1`. |
| Cliente da TaskMind API | Não segue redirecionamentos (evita que um redirect leve a requisição a outro host); resposta limitada a 16 MiB e corpo de erro a 64 KiB. |
| Dependências | `requirements*.txt` travados com versões exatas e hashes, instalados com `--require-hashes`; `pip-audit` no CI; Dependabot para pip e Actions. |
| CI (`security.yml`) | Gitleaks no histórico inteiro e CodeQL (`security-extended`) para Python e para os workflows, a cada push e toda segunda-feira. Actions fixadas por SHA de commit; Gitleaks baixado da release oficial e conferido por SHA-256. |

## Limitações conhecidas

1. Sem autenticação, autorização nem separação por organização.
2. Sem limite de requisições por cliente, além do limite de simulações simultâneas.
3. `current_time` das operações reais vem do cliente; em produção o relógio deve ser o do servidor.
4. A auditoria não registra quem fez a mudança, porque ainda não há usuário.
5. O cliente da TaskMind API não envia credencial, porque a API ainda não as exige.

## Plano

Acompanha a versão `/api/v1` da TaskMind API (veja o `SECURITY.md` dela):

1. Validação de JWT emitido pelo Keycloak; chamadas à TaskMind API por *client credentials* com escopos próprios.
2. Papéis (Manager, Courier, Viewer…) e separação por organização em pedidos, entregadores, chaves de idempotência e auditoria.
3. Relógio do servidor nas operações reais; `current_time` do cliente só em simulação.
4. Auditoria com o autor de cada mudança e *rate limiting* por cliente.
