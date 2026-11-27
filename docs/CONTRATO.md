# Contrato de implementação — Nexo Chat

Autores: Gabriel Araujo Barbosa; Luisa Reis Ribeiro; Maria Vitória Rodrigues Peixoto.

Arquitetura: Python 3.12, FastAPI, HTTPX, websockets. Processos independentes Gateway, duas réplicas Auth, duas réplicas Chat, Store. O Store é o único dono do arquivo SQLite local (WAL, foreign_keys, transações). Nenhum serviço compartilha o arquivo por rede. O log persistente de eventos e a mensagem são gravados na mesma transação. Cada Chat consome todo o log com seu próprio cursor e distribui apenas a sockets de membros. Polling interno de 50 ms; transporte do navegador é WebSocket persistente. A alta disponibilidade demonstrada é das réplicas de aplicação. Store e Gateway únicos são limitações declaradas.

## API pública (servida pelo Gateway, porta 8080)

JSON UTF-8. Erros HTTP usam `{"detail":"mensagem"}`. Bearer JWT para APIs autenticadas. Não guardar JWT na URL. Token no sessionStorage do navegador, nunca senha. IDs de usuário e conversa são strings UUID. ID de mensagem e de evento são inteiros crescentes.

Auth:
- POST `/api/auth/register` `{username,display_name,password}` retorna `{access_token,token_type:"bearer",expires_in,user}`.
- POST `/api/auth/login` `{username,password}` retorna mesmo formato.
- GET `/api/auth/me` retorna `{user}`.
- GET `/api/auth/users?q=...` retorna `{users:[User]}`, excluindo o próprio usuário, no máximo 200.
- User: `{id,username,display_name,created_at}`. username 3–24 caracteres ASCII minúsculos, números e `_`; display_name 2–80; senha 8–128.

Chat:
- GET `/api/chat/conversations` retorna `{conversations:[Conversation]}`.
- POST `/api/chat/conversations/direct` `{peer_id}` retorna `{conversation}`; dupla única e idempotente.
- POST `/api/chat/conversations/group` `{name,member_ids}` retorna `{conversation}`; criador incluído. Grupo 2–100 pessoas no total; nome 2–80.
- GET `/api/chat/conversations/{id}/messages?after=0&limit=100` retorna `{messages:[Message],has_more,next_after}`. Ordem crescente; com `after` é recuperação incremental. Sem `after`, últimas 100, em ordem crescente. `before` opcional para histórico antigo; não combinar before/after.
- POST `/api/chat/conversations/{id}/messages` `{content,client_message_id}` retorna `{message,duplicate}`. Conteúdo 1–4000 caracteres, não pode conter só espaços. `client_message_id` UUID do cliente. Mesma chave por remetente com mesmo conteúdo/conversa retorna a mensagem original; payload diferente retorna 409.
- Conversation: `{id,kind:"direct"|"group",name,created_at,created_by,members:[User],last_message:Message|null}`.
- Message: `{id,conversation_id,sender_id,sender:User,content,client_message_id,created_at}`.

WebSocket `/ws`:
1. Cliente conecta sem token na URL e envia `{type:"auth",token:"JWT"}` em até 5s.
2. Servidor responde `{type:"ready",instance_id:"chat-1",user_id,latest_event_id}`.
3. Cliente envia `{type:"send",conversation_id,content,client_message_id}`.
4. Após COMMIT servidor confirma `{type:"ack",client_message_id,message,duplicate}`.
5. Todos os membros conectados, inclusive remetente, recebem `{type:"message",message,event_id}` (pode chegar antes do ack; UI deduplica por id).
6. Mudança de conversa recebe `{type:"conversation",conversation_id,event_id}`; UI refaz lista.
7. `{type:"ping"}` responde `{type:"pong"}`. Erros `{type:"error",code,detail,client_message_id?}`.
8. Reconexão exponencial com jitter; todas as conversas recuperadas por REST `after=ultimo_id` paginado, sem perder intervalo superior a 100 mensagens. Clientes lentos têm fila limitada e conexão encerrada; histórico permite recuperar.

## Internos e execução

Cada serviço expõe `/health`; Auth/Chat incluem `instance_id`, status e dependência Store. Gateway inclui distribuição e estado dos backends em `/api/status` (sem segredos). Backends só em loopback no runner local e sem portas publicadas no Docker. Store valida `X-Internal-Token` em todos os endpoints de dados. JWT HS256 validado por Auth/Chat com `iss`, `aud`, `exp`; segredo obrigatório de ambiente (gerado localmente pelo runner). Password hashing PBKDF2-HMAC-SHA256 com salt aleatório, custo documentado e comparação constante. Nunca hash bloqueando event loop.

Variáveis: `STORE_URL`, `INTERNAL_TOKEN`, `JWT_SECRET`, `INSTANCE_ID`, `AUTH_BACKENDS`, `CHAT_BACKENDS`, `DB_PATH`, `EVENT_POLL_INTERVAL=0.05`.

Store: `backend/store.py` (app + funções de repositório testáveis); `backend/security.py`; `backend/auth.py`; `backend/chat.py`; Gateway `backend/gateway.py`. Runner root-owned `scripts/run_local.py` irá iniciar serviços com portas Store=8090, Auth=8101/8102, Chat=8201/8202 e Gateway=8080. O runner aceita `--chat-replicas`, `--auth-replicas`, `--port`, `--data-dir`, `--no-browser`; gera log e PID JSON. Usar `python -m uvicorn backend.NOME:app`.

Código e comentários em português quando ajudam. Não usar frameworks frontend ou serviços externos. Testes reais, nada de métricas inventadas. O relatório terá no máximo 10 páginas, com fontes oficiais e limitações.
