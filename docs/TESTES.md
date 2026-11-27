# Testes e interpretação das evidências

Os testes usam clientes HTTP e WebSocket reais. Nenhum script gera números de desempenho fictícios. `summary.json` registra parâmetros, horário, versões, ambiente do gerador e o resultado observado. Uma falha produz saída de processo diferente de zero e permanece registrada.

## 1. Testes unitários e de repositório

Na raiz do projeto:

```bash
python -m unittest discover -s tests -p "test_*.py" -v
```

Os testes criam bancos temporários separados. Não alteram o banco usado pela demonstração.

| Arquivo | Invariantes verificadas |
|---|---|
| `tests/test_security.py` | Salt diferente para a mesma senha, senha correta/incorreta, hash malformado, assinatura JWT, emissor, audiência, claims obrigatórias, expiração e rejeição de algoritmo não autorizado. |
| `tests/test_models.py` | Username, tamanho de senha, nome de usuário, conteúdo vazio/excessivo, UUID de mensagem, dados extras e preservação de Unicode/quebras de linha. |
| `tests/test_store.py` | Usuário único, privacidade de hashes, privado único sob 24 solicitações concorrentes, grupo e membros, autorização de leitura/escrita, commit conjunto de mensagem e evento, rollback por falha injetada no evento, 24 reenvios concorrentes com uma gravação, conflitos de idempotência, paginação de 107 mensagens e persistência após reabrir o banco. |

O teste de rollback injeta uma exceção durante a inserção do evento e consulta o banco real depois. O teste não substitui a transação nem o mecanismo de persistência por mocks.

## 2. Integração entre serviços

Com o sistema iniciado pelo runner, em outro terminal:

```bash
python scripts/integration_test.py --base-url http://127.0.0.1:8080 \
  --jwt-secret-file data/secrets.json \
  --output-dir evidence/integration
```

O JSON de segredos permite ao teste emitir JWTs corretamente assinados, mas expirados, e um token de dois segundos para conferir o encerramento de um socket já aberto. O segredo não é gravado nos resultados. Sem esse arquivo ou a variável `JWT_SECRET`, o cenário de expiração em rede fica explicitamente marcado como não executado. A validação unitária de expiração continua independente desse arquivo.

Os cenários verificam o fluxo cadastro/login, autorização e busca de usuários, segredo do Store, handshake WebSocket, conversas privadas concorrentes, grupos, comunicação entre réplicas, fanout, isolamento de não membros, validação de conteúdo e remetente, idempotência entre REST e WebSocket e recuperação de mais de 100 mensagens depois de uma desconexão.

`--expected-chat-replicas 2` exige que os quatro sockets usados no teste alcancem duas réplicas. Também exige que o par privado escolhido esteja em instâncias diferentes. Use `1` somente quando estiver avaliando explicitamente uma instância.

### Falhas reais de processos

```bash
python scripts/integration_test.py --base-url http://127.0.0.1:8080 \
  --runtime-file data/runtime.json --jwt-secret-file data/secrets.json \
  --failover --store-outage --output-dir evidence/failover
```

Esse comando encerra processos de teste. Deve ser executado depois dos ensaios de carga e da demonstração visual. O script verifica PID, módulo e porta contra `/proc` antes de enviar `SIGKILL`; em ambiente sem `/proc`, recusa o encerramento. O runner pode ser encerrado e iniciado novamente ao término.

O teste de Chat mantém sockets conectados nas duas réplicas, encerra uma delas, envia por uma sobrevivente, reconecta os afetados, consulta o histórico e repete uma mensagem com o mesmo UUID. Confere que o ID persistente não muda e que todos os participantes voltam a receber. O teste de Auth encerra uma réplica e faz 12 logins, registrando qualquer requisição transitória que precisou de repetição.

`--store-outage` encerra o Store ao final e comprova que REST retorna `503` e WebSocket retorna erro, sem ACK falso. Esse teste documenta a limitação de disponibilidade da persistência central. Ele não pretende demonstrar recuperação automática do Store.

Os resultados ficam em `summary.json` e `cases.csv`. Casos não habilitados ficam com status `skipped`; não são contados como aprovados. O teste de falha confirma continuidade após a perda das réplicas de aplicação, e não tolerância à falha de qualquer componente ou do host inteiro.

## 3. Carga mínima do roteiro

```bash
python scripts/load_test.py --base-url http://127.0.0.1:8080 \
  --users 100 --groups 20 --messages-per-user 10 \
  --dataset evidence/load_dataset.json --expected-chat-replicas 2 \
  --output-dir evidence/load_2_replicas --label duas_replicas
```

O gerador executa estas fases separadamente:

1. Provisiona ou reutiliza 100 contas sintéticas. A criação de contas usa concorrência limitada e não entra na vazão de mensagens.
2. Libera uma barreira para disparar 100 logins concorrentes. Mede latência e réplica que atendeu cada login.
3. Cria ou reutiliza 20 grupos de cinco participantes. Cada usuário pertence a exatamente um grupo de carga.
4. Abre 100 WebSockets autenticados. Só libera os envios quando todos receberam `ready` e continuam abertos.
5. Cada usuário envia dez mensagens, aguardando o ACK de cada uma antes da seguinte. A pausa padrão após cada ACK é de 20 ms, configurável por `--interval-ms`.
6. Aguarda o conjunto completo de entregas. Consulta o histórico de cada grupo por páginas de 17 e compara com os IDs esperados.

O número de mensagens esperado é:

`100 usuários × 10 mensagens = 1.000 mensagens persistidas`

O protocolo entrega o evento ao remetente e aos demais membros:

`1.000 mensagens × 5 participantes = 5.000 entregas autorizadas únicas`

Cada grupo acumula 50 mensagens da execução. O script diferencia ACK, frame de entrega, entrega única, repetição e persistência. Para cada mensagem observa todos os sockets de carga; um evento recebido por qualquer usuário de outro grupo incrementa o contador de entrega indevida e reprova o ensaio.

A chave de entrega única é `(usuário destinatário, client_message_id)`. Assim, várias cópias de uma mensagem para o mesmo destinatário não encobrem uma entrega ausente para outro. O script também confere 1.000 IDs persistentes distintos nos ACKs. Mensagens de execuções anteriores não entram nas contagens.

### Dados produzidos

| Arquivo | Conteúdo |
|---|---|
| `summary.json` | Parâmetros, ambiente, status dos serviços, contagens, verificações, latências, vazão e erros. |
| `logins.csv` | Usuário sintético, latência de login e instância Auth. |
| `connections.csv` | Usuário, grupo, instância Chat e instante da conexão. |
| `acknowledgements.csv` | UUID do cliente, ID do servidor, latência e momento do ACK. |
| `deliveries.csv` | Destinatário, mensagem, latência, instante, repetição e autorização. |

### Definições das métricas

Todos os intervalos de latência usam `time.perf_counter()` no mesmo processo gerador. O relógio de parede serve apenas para registrar data/hora do ensaio. Não há subtração entre relógios de servidores diferentes.

- **Latência de ACK:** momento em que o cliente recebe a confirmação menos o momento imediatamente anterior ao envio.
- **Latência de entrega:** momento em que o destinatário recebe o evento menos o início do envio original. Inclui persistência, propagação interna e transporte até o destinatário.
- **Vazão de mensagens confirmadas:** quantidade de ACKs únicos dividida pelo intervalo entre o primeiro envio e o último ACK.
- **Vazão até completar entregas:** quantidade de mensagens confirmadas dividida pelo intervalo entre o primeiro envio e a última entrega observada.
- **p50, p95, p99:** percentis calculados por interpolação linear sobre as latências individuais. Os CSVs permitem recalcular essas estatísticas.

Os 5.000 eventos são entregas, não 5.000 mensagens diferentes. O relatório deve preservar essa distinção.

### Critérios automáticos de aprovação

- Todos os logins concluíram.
- Todos os sockets estavam abertos na barreira.
- Todas as mensagens receberam ACK e têm IDs persistentes distintos.
- Todas as entregas esperadas chegaram aos destinatários corretos.
- Nenhum não membro recebeu mensagens dos outros grupos.
- O histórico contém exatamente uma cópia persistida de cada mensagem da execução.
- A paginação preserva a ordem por ID.
- Não ocorreram erros de requisição, fechamento inesperado ou erro de protocolo nos sockets de carga.

Um ensaio menor é possível, por exemplo `--users 10 --groups 2 --messages-per-user 3`, mas o resumo marca `meets_syllabus_load_dimensions=false`. Esse smoke test não substitui a carga mínima do roteiro.

## 4. Comparação entre uma e duas réplicas

Use os mesmos parâmetros, a mesma semente e o mesmo `--dataset`, com **banco novo em cada rodada**. Inicie o runner em uma pasta de dados nova ao trocar `--chat-replicas 1` por `--chat-replicas 2` e a cada repetição. A quantidade de réplicas Auth deve permanecer igual se a comparação se refere à camada Chat. Faça três repetições alternadas por cenário e guarde cada execução em pasta própria. `scripts/run_evaluation.py` automatiza essa preparação; sua avaliação completa com interrupções de processos requer Linux.

O dataset conserva usernames, grupo de cada usuário e padrões de conteúdo. Os UUIDs de mensagens mudam a cada execução para que o segundo cenário faça novas gravações, em vez de apenas repetir operações idempotentes. Os cursores de histórico anteriores ao ensaio permitem conferir somente as mensagens novas.

Não concluir ganho de capacidade apenas porque duas instâncias aceitaram conexões. Distribuição por instância comprova balanceamento; envio entre instâncias comprova distribuição; sobrevivência à queda de uma réplica comprova tolerância àquela falha. Ganho de desempenho depende dos números medidos. Como o Store tem escritor único e os processos compartilham os recursos do host, duas réplicas podem apresentar resultado semelhante ou inferior em determinada carga.

O teste de integração por API não substitui o teste da interface. A execução no navegador deve conferir cadastro/login, seleção de usuário, criação de grupo, envio e histórico em desktop e em largura móvel. As evidências visuais e o resultado do navegador devem ser identificados separadamente.

## 5. Checklist de interpretação para o relatório

- [ ] Informar versão do código e parâmetros utilizados.
- [ ] Informar que os processos rodaram em um mesmo host, se esse foi o ambiente real.
- [ ] Separar provisionamento, login e fase de mensagens.
- [ ] Apresentar 100 conexões simultâneas, 20 grupos, mensagens e entregas como contagens distintas.
- [ ] Mostrar distribuição de sockets por réplica.
- [ ] Apresentar erros e casos não executados, além dos casos aprovados.
- [ ] Descrever o que foi interrompido no teste de falha.
- [ ] Distinguir recuperação de histórico, persistência idempotente e entrega pela rede.
- [ ] Discutir Store e Gateway únicos como limitações.
- [ ] Usar exclusivamente os resultados realmente presentes nas evidências.
