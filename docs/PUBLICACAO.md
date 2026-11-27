# Publicar o código e completar a URL do relatório

O roteiro exige uma URL para o código-fonte. Não foi inventado um endereço de repositório. A publicação depende da conta que o grupo pretende usar.

## Pelo site do GitHub

1. Entre na conta escolhida e crie um repositório chamado, por exemplo, `nexo-chat-distribuido`.
2. Defina a visibilidade. Se for privado, conceda acesso à professora pelo mecanismo que ela informar. Não envie convites a pessoas sem verificar a identidade e a autorização do grupo.
3. Envie os arquivos da pasta do projeto. Inclua código, README, testes e resultados. Não envie `data/`, `.env`, `secrets.json`, bancos de dados, ambientes virtuais nem tokens.
4. Abra a página do repositório em uma sessão que represente o acesso da professora e confirme que ela consegue ler o código.
5. Copie a URL real e atualize `\CodigoURL` no arquivo do relatório para Overleaf. Recompile o PDF e confira que ele continua com no máximo dez páginas.

## Com Git instalado

Dentro da pasta do projeto, depois de criar um repositório vazio na conta correta:

```bash
git init
git add .
git status
git commit -m "Implementa chat distribuido e estudos de caso"
git branch -M main
git remote add origin URL_REAL_DO_REPOSITORIO
git push -u origin main
```

`URL_REAL_DO_REPOSITORIO` é um campo a substituir, não um endereço fornecido como se já existisse. Confira `git status` antes do commit para garantir que segredos não foram adicionados. O `.gitignore` entregue já exclui os arquivos locais sensíveis.

## O que a URL precisa permitir

A professora deve conseguir ler os arquivos e reproduzir os passos do README. Um link pessoal que exige acesso à conta do ChatGPT não deve ser tratado como um repositório público. Se a disciplina aceitar o ZIP anexado ao ambiente de entrega, o grupo pode perguntar se isso atende à exigência da URL.
