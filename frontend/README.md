# Interface do Nexo Chat

Interface em HTML, CSS e JavaScript, sem compilação, CDNs, bibliotecas externas ou recursos de terceiros. O Gateway serve `index.html`, `styles.css` e `app.js` na mesma origem das APIs e do WebSocket.

## Uso

1. Abra a URL do Gateway, normalmente `http://localhost:8080`.
2. Crie uma conta ou entre com usuário e senha.
3. Use o botão `+` para abrir uma conversa privada ou criar um grupo.
4. Envie com Enter. Use Shift + Enter para inserir uma nova linha.
5. Abra os participantes pelo texto abaixo do nome da conversa.
6. Em telas pequenas, use a seta de voltar para escolher outra conversa.

O histórico inicial mostra até 100 mensagens recentes. O botão de histórico recupera lotes anteriores. Na reconexão, o cliente consulta todas as páginas depois do último cursor sincronizado. Mensagens recebidas ao vivo e pelo histórico são mescladas por ID.

## Decisões importantes

- O JWT fica no `sessionStorage`, separado por aba. A senha não é armazenada. A saída remove o token local; não revoga um token já emitido no servidor.
- O WebSocket recebe o token na primeira mensagem. O token nunca aparece na URL.
- O cliente espera o evento `ready` antes de recuperar o histórico, evitando o intervalo entre uma consulta anterior e a abertura do canal ao vivo.
- Uma confirmação `ack` significa que o servidor confirmou a gravação. O sinal de confirmação não afirma que outra pessoa leu a mensagem.
- Cada envio cria um UUID. Reenvios por falta de confirmação usam o mesmo UUID, para que a idempotência do servidor impeça duplicação.
- A reconexão usa espera exponencial com variação aleatória. Uma mensagem tem no máximo quatro tentativas automáticas; erros permanentes pedem nova tentativa manual. O texto fica visível caso o envio falhe.
- Uma mensagem não confirmada e os rascunhos ficam em memória. Sobrevivem à reconexão na mesma página. Fechar ou recarregar a página pode removê-los; o navegador pede confirmação quando há texto pendente.
- Todas as mensagens, nomes e prévias são inseridos com `textContent`. Conteúdo recebido não é interpretado como HTML.
- Os grupos têm membros fixos após a criação, conforme o escopo da implementação. A interface consulta a lista de usuários para a seleção inicial.
- O indicador de conexão mostra a instância de Chat que atende aquele WebSocket, útil na demonstração do balanceamento.

## Verificação manual

- Cadastre duas contas em contextos separados de navegador; inicie uma conversa e verifique envio nos dois sentidos.
- Cadastre uma terceira conta, crie um grupo com os três e confirme nomes, horários e histórico.
- Envie um texto como `<img src=x onerror=alert(1)>` e confirme que ele aparece literalmente.
- Pare a réplica Chat indicada no cabeçalho e espere a reconexão. Confirme a troca da instância e a recuperação do histórico.
- Envie mensagens enquanto uma aba estiver desconectada e confira o histórico após reconectar, incluindo um intervalo com mais de 100 mensagens.
- Repita o fluxo em uma janela de 390 px de largura, verificando lista, navegação e formulário.

## Seletores para automação

`#login-form`, `#username`, `#password`, `#display-name`, `#register-tab`, `#auth-submit`, `#auth-error`, `#new-conversation`, `#new-dialog`, `#direct-tab`, `#group-tab`, `#group-name`, `#user-search`, `#user-list`, `#create-conversation`, `#conversation-list`, `#conversation-name`, `#message-list`, `#composer-input`, `#send-button`, `#connection-state`, `#server-instance`, `#load-older` e `#logout-button`.

Conversas têm `data-conversation-id`, mensagens persistidas têm `data-message-id` e mensagens pendentes têm `data-pending-id`.

## Testes automatizados do cliente

O teste de estado não exige navegador nem pacotes JavaScript:

```bash
node scripts/test_frontend_state.mjs --output results/frontend_state.json
```

Ele executa o JavaScript real em uma VM Node com DOM mínimo e respostas HTTP controladas. Cobre troca de sessão, respostas atrasadas, reconexão durante consulta em andamento, recuperação de mais de uma página e deduplicação. Esse teste não verifica layout, renderização nem tráfego real entre serviços.

Para testar o código do cliente com HTTP e WebSocket reais, inicie os serviços normalmente e execute, em outro terminal, com Node 22 ou posterior:

```bash
node scripts/test_frontend_network.mjs --base-url http://127.0.0.1:8080 --output-dir results/frontend_network
```

Esse teste executa os manipuladores reais de autenticação, criação de conversa, envio e recuperação do `app.js`, usando três sessões isoladas e os transportes nativos do Node. Verifica mensagens privadas, grupos, autenticação no primeiro frame, histórico, reconexão com 105 mensagens acumuladas e reenvio idempotente. Ele usa um DOM mínimo em memória: é integração real entre cliente e serviços, mas não é teste de navegador nem avaliação visual. O resultado fica em `results/frontend_network/summary.json`.

O teste de navegador usa Chromium e Playwright, instalados separadamente:

```bash
python -m pip install playwright
python -m playwright install chromium
python scripts/browser_test.py --start-local --output-dir results/browser
```

`--start-local` cria um banco temporário, inicia serviços reais e encerra uma réplica durante o ensaio de falha. Também é possível testar uma instância já iniciada com `--base-url http://localhost:8080 --output-dir results/browser`. Para habilitar o ensaio de falha nesse caso, passe `--runtime-file CAMINHO/runtime.json`; isso encerra um processo Chat daquele ambiente. Nunca use a opção em um ambiente que precise continuar intacto.

O teste verifica cadastro, mensagens privadas, grupo com três pessoas, texto semelhante a HTML, recuperação de 135 mensagens após desconexão, reenvio idempotente, histórico antigo, navegação em 390 px e ausência de erros JavaScript/CSP. As capturas e os resultados são gravados no diretório escolhido. Um Chromium do sistema pode ser indicado pela variável `CHROMIUM_PATH`.
