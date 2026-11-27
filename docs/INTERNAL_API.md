# API interna e garantias de implementação

O Store é um serviço HTTP separado. Apenas ele abre o banco SQLite. Todas as rotas `/internal/*` exigem o cabeçalho `X-Internal-Token`, comparado em tempo constante com `INTERNAL_TOKEN`. O Gateway não encaminha essas rotas. O corpo e a resposta são JSON. `/health` não exige autenticação e não expõe credenciais.

| Método e rota | Entrada | Resposta |
|---|---|---|
| `POST /internal/users` | `username`, `display_name`, `password_hash` | `201 {user}` |
| `GET /internal/users/auth` | query `username` | `{user}` com hash, exclusivamente interno |
| `GET /internal/users` | query `exclude_id`, `q` opcional | `{users}` com até 200 usuários e sem hashes |
| `GET /internal/users/{user_id}` | UUID | `{user}` público |
| `GET /internal/conversations` | query `user_id` | `{conversations}` |
| `POST /internal/conversations/direct` | `user_id`, `peer_id` | `{conversation}` |
| `POST /internal/conversations/group` | `user_id`, `name`, `member_ids` | `201 {conversation}` |
| `GET /internal/conversations/{id}/messages` | query `user_id`, `after` ou `before`, `limit` | `{messages,has_more,next_after,next_before}` |
| `POST /internal/conversations/{id}/messages` | `user_id`, `content`, `client_message_id` | `{message,duplicate}` |
| `GET /internal/events` | query `after=0`, `limit=1000` (máximo 2000) | `{events,latest_event_id,next_after}` |
| `GET /health` | nenhuma | `{status,instance_id,latest_event_id,schema_version}` |

Cada evento possui `id`, `kind`, `payload`, `recipients` e `created_at`. Eventos de mensagem trazem `payload.message`. Eventos de criação de conversa trazem `payload.conversation_id`. A lista de destinatários é o conjunto de membros no momento da transação. Nesta versão a composição do grupo é fixa após a criação.

## Semântica de mensagens

1. O Chat valida JWT e dados, então encaminha o usuário extraído do token ao Store. O cliente não escolhe o remetente.
2. O Store inicia `BEGIN IMMEDIATE`, verifica participação e procura `(sender_id, client_message_id)`.
3. Repetição da mesma conversa e conteúdo retorna a mensagem já existente. Reutilização da chave para outro conteúdo ou conversa recebe `409`.
4. Na primeira ocorrência, o Store insere mensagem e evento na mesma transação, com `COMMIT` antes de responder. Se a inserção do evento falhar, a mensagem é revertida.
5. O Chat emite `ack` somente depois dessa resposta. O ack confirma persistência, não leitura por todos os destinatários.
6. Cada réplica lê todos os eventos usando seu próprio cursor. Eventos são colocados nas filas dos sockets locais que pertencem aos destinatários.

Não se promete entrega exatamente uma vez pela rede. Uma repetição do cliente produz no máximo uma linha durável por remetente e UUID. O cliente elimina repetições pelo ID persistente e recupera lacunas por REST. Um `ack` perdido não deve levar à criação de outro UUID: a repetição conserva o UUID original.

## Histórico e ordenação

O ID inteiro de mensagem representa a ordem de inserção/commit serializada no Store. A data em UTC serve para exibição e não arbitra concorrência. Sem `after`, a API retorna as últimas mensagens em ordem crescente. `after` permite recuperação incremental paginada; `before` permite carregar mensagens antigas. `has_more` refere-se à direção consultada. O cliente utiliza `next_after` na recuperação e `next_before` no histórico antigo.

## Disponibilidade e filas

Uma réplica Chat reiniciada começa a seguir o máximo do log existente e recebe apenas novos eventos. O histórico permanece no Store. O cliente se reconecta ao Gateway e recupera as conversas por REST depois do `ready`; esse passo cobre também eventos publicados antes de seu novo socket entrar na réplica. As sessões são registradas antes do envio do `ready`, sem ponto de suspensão entre as duas operações.

Cada socket possui fila limitada a 512 frames por padrão. Um cliente que ultrapasse essa fila é desconectado com código `1013`, para que sua lentidão não bloqueie outros participantes. A transmissão de um frame tem timeout de 5 segundos. Falhas temporárias de leitura do log preservam o cursor e são repetidas com espera progressiva de até 1 segundo. Escritas HTTP não são repetidas automaticamente, pois seu resultado pode ser ambíguo. Mensagens podem ser repetidas pelo cliente usando o mesmo UUID.

## Credenciais

As senhas usam PBKDF2-HMAC-SHA256 com 600.000 iterações e salt aleatório de 128 bits. O trabalho de hashing ocorre em threads, com até oito tarefas simultâneas por réplica. A comparação é feita com `hmac.compare_digest`. Não há senha em logs ou respostas. O login de usuário inexistente também calcula PBKDF2 com um hash fictício, reduzindo a diferença de tempo em relação a senha inválida.

O JWT usa HS256 e exige `sub`, `iat`, `nbf`, `exp`, `iss`, `aud` e `jti`. Sua validade padrão é de uma hora. Auth e Chat conhecem o mesmo segredo; uma réplica comprometida pode assinar tokens, limitação do segredo simétrico. O WebSocket autentica no primeiro frame em até cinco segundos, sem token na URL, e fecha quando o token expira. Sair da interface remove a sessão local; não há lista de revogação de tokens nesta versão.

## Pontos de teste

`backend.store.Repository(path)` expõe funções síncronas para testes unitários sem rede: `initialize`, `create_user`, `get_user`, `auth_user`, `search_users`, `create_direct`, `create_group`, `list_conversations`, `send_message`, `history`, `events` e `health`. Erros de domínio usam `RepositoryError.status` e `.detail`. Todas as funções com mais de uma operação SQL usam transação com snapshot consistente.

Auth e Chat expõem `create_app(settings=None)`. Store expõe `create_app(settings=None, repo=None)`. Os aplicativos globais em cada módulo permitem `python -m uvicorn backend.store:app` e os equivalentes de Auth e Chat. Toda resposta HTTP inclui `X-Instance-Id` e `Cache-Control: no-store`. O frame `ready` identifica a réplica Chat usada pela conexão.
