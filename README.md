# Nexo Chat — Sistema de Chat Distribuído

**Sistemas Distribuídos · CEFET-MG · Trabalho Final**  
Professora: Michelle Hanne · roteiro fornecido: 2026/1

**Autores:** Gabriel Araujo Barbosa, Luisa Reis Ribeiro e Maria Vitória Rodrigues Peixoto.

Aplicação acadêmica de chat privado e em grupos com microsserviços, autenticação, WebSockets, histórico persistente, réplicas de aplicação e balanceamento. A interface e os comentários estão em português. Os serviços executam em processos independentes e se comunicam por HTTP; o navegador recebe mensagens por uma conexão WebSocket persistente.

## Começar em poucos passos

É necessário **Python 3.12 ou superior** e instalar as dependências. Não é necessário instalar Redis, PostgreSQL ou Node.js. A primeira instalação das dependências precisa de acesso à internet. Depois disso a aplicação funciona localmente sem serviços externos.

### Windows (PowerShell)

Abra o terminal dentro da pasta que contém este README:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe scripts\run_local.py
```

O comando usa diretamente o Python do ambiente virtual, sem precisar mudar a política de execução de scripts do PowerShell.

### Linux e macOS

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python scripts/run_local.py
```

Abra **http://127.0.0.1:8080**. O iniciador tenta abrir o navegador automaticamente. Use `--no-browser` para desativar isso. Para encerrar, pressione **Ctrl+C** no terminal do iniciador. Os dados são preservados em `data/nexo.sqlite3`.

Nos demais comandos deste README, `python` representa o Python do ambiente virtual: use `.\.venv\Scripts\python.exe` no Windows ou `.venv/bin/python` no Linux/macOS. Assim, os testes usam as mesmas dependências instaladas acima.

### Usar o chat

1. Crie uma conta com nome, usuário e senha de pelo menos oito caracteres.
2. Abra outra sessão em uma janela anônima ou em outro navegador e crie outra conta.
3. Selecione **Nova conversa**, escolha o usuário e envie uma mensagem.
4. Para um grupo, escolha a opção de grupo, informe o nome e selecione os participantes.
5. Observe a identificação da réplica e o estado de conexão. Recarregue a página para conferir o histórico.

Cada aba guarda seu token em `sessionStorage`. Duplicar uma aba pode copiar inicialmente a sessão no navegador; prefira uma janela anônima para representar outro usuário. O exemplo não oferece redefinição de senha por e-mail, anexos ou edição de participantes após criar o grupo.

## Arquitetura

```mermaid
flowchart TD
    U["Navegadores"] --> G["Gateway HTTP e WebSocket"]
    G --> A1["Auth 1"]
    G --> A2["Auth 2"]
    G --> C1["Chat 1"]
    G --> C2["Chat 2"]
    A1 --> S["Store HTTP"]
    A2 --> S
    C1 --> S
    C2 --> S
    S --> D["SQLite local e log de eventos"]
```

| Componente | Responsabilidade | Porta local padrão |
|---|---|---:|
| Gateway | Interface, encaminhamento HTTP, round robin e proxy WebSocket | 8080 |
| Store | Usuários, conversas, membros, mensagens e log durável de eventos | 8090 |
| Auth 1 e 2 | Cadastro, login, verificação de senha e emissão de JWT | 8101 e 8102 |
| Chat 1 e 2 | API de conversas, envio, histórico e entrega em tempo real | 8201 e 8202 |

O Gateway escolhe uma réplica por requisição HTTP ou abertura de WebSocket. Uma conexão já aberta permanece na réplica escolhida. Sondagens de saúde ocorrem a cada segundo. Após falha de uma réplica, o navegador reconecta e busca o histórico incremental.

O **Store é o único processo que abre o SQLite**. O arquivo não é montado em máquinas diferentes nem compartilhado por sistema de arquivos de rede. Auth e Chat precisam apenas da URL e do segredo de acesso ao Store, portanto podem executar em hosts diferentes, embora os experimentos entregues tenham usado um único host.

Cada réplica Chat consulta o log com seu próprio cursor a cada 50 ms quando não há backlog. Ela entrega cada evento somente às conexões locais dos membros autorizados. Esse log resolve a comunicação entre réplicas, que não compartilham suas listas de WebSockets em memória. Mensagem e evento são gravados em uma única transação SQLite.

## Garantias e limites

- O ACK de envio confirma que o Store fez **COMMIT**. Não é recibo de leitura nem confirmação de recepção de todos os membros.
- O par `(sender_id, client_message_id)` é único. Reenviar a mesma operação retorna a mensagem original. Reutilizar a chave com conteúdo ou conversa diferente retorna conflito `409`.
- Eventos e respostas podem se repetir na rede. A interface mescla pelo ID persistido e recupera o histórico paginado. Não se promete entrega de rede exatamente uma vez.
- A ordem de apresentação usa o ID crescente atribuído no Store. Horários são gravados em UTC e exibidos no fuso do navegador.
- A composição dos grupos é fixa após a criação. Somente membros podem ler o histórico ou enviar mensagens.
- Senhas usam PBKDF2-HMAC-SHA256 com 600.000 iterações e salt aleatório de 16 bytes. JWTs duram uma hora por padrão. O WebSocket autentica no primeiro frame, sem token em URL, e encerra quando a sessão expira.
- Sair remove o token local. Não há revogação distribuída nem refresh token. Os segredos simétricos exigem confiança entre os serviços internos.
- O ensaio de falha cobre **réplicas Auth/Chat**. Gateway e Store únicos continuam sendo pontos únicos de falha. A solução não demonstra alta disponibilidade integral do cluster.
- SQLite serializa as escritas. Adicionar réplicas Chat distribui conexões e trabalho de transmissão, mas não elimina o limite do Store. Comparações de desempenho em um único host não equivalem a um ensaio em máquinas independentes.
- O log de eventos cresce com as mensagens. Uma implantação prolongada precisaria de política de retenção, backup, monitoramento e migrações.
- O ambiente local usa HTTP. Para disponibilizar o sistema fora de uma rede controlada, são necessários HTTPS/WSS, limitação de tentativas de autenticação e configuração de infraestrutura apropriada.

## Reprodução dos testes

Os testes usam `unittest` da biblioteca padrão. Carga e integração usam clientes HTTP e WebSocket reais. Os arquivos `results/` contêm os resultados efetivamente executados e as amostras usadas para calcular percentis.

### Testes unitários

```bash
python -m unittest discover -s tests -v
```

Cobrem validação, senhas, JWT, privacidade, transações, concorrência, persistência, paginação e idempotência. Um teste injeta falha no registro do evento para verificar que a mensagem também é revertida.

### Avaliação completa e automática

```bash
python scripts/run_evaluation.py --output-dir results/nova_execucao
```

Esse comando inicia e encerra os próprios serviços. Executa testes unitários, integração com falhas controladas e **três repetições alternadas com uma e duas réplicas Chat**. Cada rodada de carga usa banco novo, 100 logins concorrentes, 100 WebSockets abertos antes dos envios, 20 grupos de cinco pessoas e dez mensagens por usuário. A fase de mensagens contém 1.000 mensagens e 5.000 entregas esperadas, incluindo o remetente. Há uma operação pendente por cliente e pausa de 20 ms após cada ACK.

A avaliação completa requer **Linux**, pois a interrupção controlada verifica os processos em `/proc` antes de usar `SIGKILL`. No Windows/macOS, execute a avaliação com `--skip-integration` e rode separadamente a integração sem `--failover` e sem `--store-outage`, contra o sistema já iniciado. Essas plataformas não foram executadas no ambiente desta entrega.

O modo `--quick --repetitions 1` usa dez usuários, dois grupos e três mensagens por usuário. É apenas uma verificação rápida e **não substitui a carga mínima do roteiro**.

### Executar carga contra um sistema já aberto

Em outro terminal, com `run_local.py` ativo:

```bash
python scripts/load_test.py --users 100 --groups 20 --messages-per-user 10 --expected-chat-replicas 2 --output-dir results/carga_manual
```

Para testar apenas uma réplica, inicie a aplicação com `python scripts/run_local.py --chat-replicas 1` e informe `--expected-chat-replicas 1` no teste. Encerre a execução anterior antes de trocar a configuração.

### Integração e falhas controladas

```bash
python scripts/integration_test.py --base-url http://127.0.0.1:8080 --output-dir results/integracao_manual
```

As opções abaixo só devem ser usadas na instância local de demonstração. O teste verifica os processos descritos pelo iniciador e encerra réplicas específicas:

Este modo de interrupção requer Linux. Para a integração comum no Windows/macOS, use o comando anterior, sem as opções de falha.

```bash
python scripts/integration_test.py --runtime-file data/runtime.json --jwt-secret-file data/secrets.json --failover --store-outage --output-dir results/falhas
```

Esse ensaio pode interromper as sessões de demonstração e, com `--store-outage`, o Store. Reinicie `run_local.py` ao terminar. A opção `--jwt-secret-file` lê apenas os segredos de teste para criar tokens expirados; os resultados não registram esses segredos.

### Interface automatizada

Os testes do estado do cliente e da integração cliente/servidor podem ser executados com Node.js 24, sem instalar pacotes npm:

```bash
node scripts/test_frontend_state.mjs
node scripts/test_frontend_network.mjs --base-url http://127.0.0.1:8080 --output-dir results/cliente_rede
```

O segundo comando precisa dos serviços iniciados. Ele usa o `app.js` real, HTTP e WebSocket reais, com DOM mínimo em uma VM Node. As evidências entregues registram seis testes de estado e onze verificações de integração aprovados. Esses ensaios não validam CSS nem renderização de navegador.

O código principal não depende de Playwright. Para reproduzir os testes de navegador, instale a dependência opcional:

```bash
python -m pip install playwright
python -m playwright install chromium
python scripts/run_evaluation.py --browser --skip-load --skip-integration --skip-unit --output-dir results/interface
```

O ensaio foi preparado para verificar fluxos reais no navegador e produzir capturas desktop e mobile. **A execução no navegador não foi concluída no ambiente desta entrega:** faltava o Chromium e seu download foi bloqueado. Não há aprovação visual nem capturas reais declaradas. Se a sua instalação usa um Chromium do sistema, o script aceita a configuração descrita em `scripts/browser_test.py`.

## Executar com Docker Compose

Incluímos um Dockerfile e um Compose com seis contêineres. As medições entregues foram feitas com processos Python; **Docker não estava disponível no ambiente de avaliação, portanto não declaramos execução validada dos contêineres**.

```bash
python scripts/generate_env.py
docker compose up --build
```

Abra http://127.0.0.1:8080. Somente a porta do Gateway é publicada. O banco usa um volume persistente. Para parar preservando os dados:

```bash
docker compose down
```

O `.env` contém segredos locais gerados aleatoriamente. Não o envie ao repositório nem o inclua na entrega. A imagem deve ter uma versão atualizada do SQLite; as evidências entregues registram a versão usada nos ensaios.

## Configuração

| Configuração | Padrão/uso |
|---|---|
| `--chat-replicas` | 2; aceita de 1 a 8 no iniciador local |
| `--auth-replicas` | 2; aceita de 1 a 8 |
| `--port` | 8080; desloca também as portas internas |
| `--data-dir` | `data/`; preserva banco, segredos e logs |
| `--host` | `127.0.0.1`; endereço de escuta do Gateway |
| `EVENT_POLL_INTERVAL` | 0,05 s entre consultas internas sem backlog |
| `TOKEN_TTL_SECONDS` | 3.600 s; entre 10 e 86.400 |
| `SOCKET_QUEUE_SIZE` | 512 frames por conexão |
| `AUTH_BACKENDS` e `CHAT_BACKENDS` | URLs separadas por vírgula no Gateway |
| `STORE_URL` | URL HTTP do Store para Auth e Chat |
| `ALLOWED_ORIGINS` | Opcional; origens WebSocket permitidas, separadas por vírgula |

O iniciador gera e guarda `JWT_SECRET` e `INTERNAL_TOKEN` em `data/secrets.json`. A mesma configuração é usada pelas réplicas. Mudanças no código exigem reiniciar os processos; não foi habilitado autoreload nas medições.

## Organização

```text
backend/     Gateway, autenticação, chat, persistência e segurança
frontend/    HTML, CSS e JavaScript sem etapa de build
tests/       Testes unitários e clientes de apoio
scripts/     Iniciador local, carga, integração, navegador e avaliação
docs/        Contratos, roteiro de demonstração, relatório e apresentação
results/     Resumos JSON, dados CSV, console e evidências dos ensaios
```

Consulte `docs/CONTRATO.md`, `docs/INTERNAL_API.md` e `docs/TESTES.md` para os formatos e a metodologia.

## Conferência antes da entrega

O roteiro pede a URL do código-fonte no relatório. O pacote contém todos os arquivos necessários, mas uma publicação em repositório precisa de uma conta e de uma URL efetiva. Use `docs/PUBLICACAO.md` para criar esse endereço e atualizar o campo do relatório. Não substitua o campo por uma URL que ainda não exista.

O enunciado aceita trabalho individual ou em dupla. Os três autores foram mantidos conforme informado; a formação em trio precisa estar autorizada pela professora.

## Referências técnicas

- FastAPI, [WebSockets](https://fastapi.tiangolo.com/advanced/websockets/).
- SQLite, [Write-Ahead Logging](https://www.sqlite.org/wal.html).
- SQLite, [SQLite Over a Network](https://sqlite.org/useovernet.html).
- Python, [hashlib: derivação de chaves](https://docs.python.org/3/library/hashlib.html#key-derivation).

As escolhas, medidas e limites específicos deste projeto estão documentados no relatório. As referências não são evidência de execução dos nossos testes; os arquivos em `results/` cumprem essa função.
