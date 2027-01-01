# Genshin Orchestra Watcher

**Português** · [English](README.en.md)

Monitor que procura, uma vez por dia, concertos orquestrais **oficiais** de Genshin Impact no mundo todo e avisa por e-mail quando um é anunciado ou muda. Roda inteiro no GitHub Actions, sem servidor. Os e-mails e os logs são em inglês.

**[Conhecer o site](https://maria-brito15.github.io/genshin-orchestra-watcher/)**

![Python 3.12+](https://img.shields.io/badge/Python-3.12+-3776AB?logo=python&logoColor=white)
![GitHub Actions](https://img.shields.io/badge/GitHub_Actions-2088FF?logo=githubactions&logoColor=white)
![tests pytest](https://img.shields.io/badge/tests-pytest-0A9EDC?logo=pytest&logoColor=white)

> Projeto pessoal e independente, sem vínculo com a HoYoverse.

## Sumário

- [Funcionalidades](#funcionalidades)
- [Tecnologias](#tecnologias)
- [Como funciona](#como-funciona)
- [Como configurar no GitHub](#como-configurar-no-github)
- [Como executar localmente](#como-executar-localmente)
- [Uso no dia a dia](#uso-no-dia-a-dia)
- [Estrutura do projeto](#estrutura-do-projeto)
- [Decisões de implementação](#decisões-de-implementação)
- [Segurança](#segurança)
- [Testes](#testes)
- [Limites](#limites)
- [Solução de problemas](#solução-de-problemas)

## Funcionalidades

- Leitura dos canais oficiais de notícias em nove idiomas e do HoYoLAB
- Leitura das páginas de evento da HoYoverse e de três sites oficiais de concertos
- Busca opcional na web, também em nove idiomas
- E-mail com cidade, local, datas, horários, ingressos, preços e as provas de que o evento é oficial
- Aviso único por evento, e outro só quando algo importante muda
- Resumo de cada execução no GitHub, com as fontes que falharam e os achados não confirmados

## Tecnologias

| Camada | Escolha |
|---|---|
| Linguagem | Python 3.12+ |
| Requisições e HTML | `requests` e `beautifulsoup4` |
| Busca na web | API Tavily, opcional |
| E-mail | SMTP com TLS, em HTML e texto puro |
| Armazenamento | Arquivo JSON no próprio repositório |
| Testes | pytest e Ruff |
| Agendamento | GitHub Actions |

## Como funciona

1. O GitHub Actions inicia a verificação todos os dias às 12h no horário do Pacífico (`America/Los_Angeles`), com ajuste automático ao horário de verão.
2. O sistema lê as fontes oficiais e segue os links das publicações sobre concertos.
3. Cada página é classificada pela origem, e só as oficiais geram aviso.
4. Datas, locais e ingressos são extraídos e comparados com o que já era conhecido.
5. As novidades são enviadas por e-mail, e o arquivo de eventos é salvo no repositório.

### O que conta como oficial

Texto, logotipo e resultado de busca nunca servem como prova. O que vale é **onde** a informação foi publicada:

| Nível | Origem | Gera aviso |
|---|---|---|
| 1 | Páginas da própria HoYoverse | Sim |
| 2 | Site de concertos cadastrado, que a HoYoverse já divulgou e que ainda mostra o aviso de licença | Sim |
| 3 | Página com link direto em uma página de concerto dos níveis 1 ou 2, como a venda de ingressos | Sim |
| – | Todo o resto: agendas, notícias e páginas de fãs | Não. Vai no resumo e, sem prova contrária, no e-mail de não verificados |

### Quando chega um e-mail

| Situação | E-mail |
|---|---|
| Novo anúncio, cidade ou data | Sim, uma vez |
| Mudança em ingressos, preços, local ou horário, ou cancelamento | Sim, com o valor antigo e o novo |
| Evento já avisado, visto de novo ou em outra fonte | Não |
| Fonte fora do ar ou informação que sumiu da página | Não |
| Achado novo sem prova de que é oficial | E-mail separado, `[UNVERIFIED]`, no máximo um por dia |
| Evento que se declara de fãs ou não oficial | Não |

Se o envio falhar, o evento fica pendente e a próxima execução tenta de novo.

## Como configurar no GitHub

É preciso ter um repositório **privado** com este código na branch padrão e uma conta de e-mail com SMTP. Para criar o repositório a partir de uma cópia local:

```bash
gh repo create genshin-orchestra-watcher --private --source=. --push
```

1. **Senha do e-mail.** No Gmail, ative a verificação em duas etapas e crie uma [senha de app](https://myaccount.google.com/apppasswords). A senha normal não funciona.
2. **Chave de busca, opcional.** Crie uma conta na [Tavily](https://app.tavily.com). O plano gratuito tem 1.000 créditos por mês, e o projeto usa cerca de 460.
3. **Secrets.** Em **Settings → Secrets and variables → Actions**, cadastre as variáveis abaixo.
4. **Teste do e-mail.** Na aba **Actions**, ative os workflows se o GitHub pedir. Abra **Monitor official concerts → Run workflow** e escolha `test-email`. Deve chegar uma mensagem com `[TEST]` no assunto. Veja também o spam.
5. **Primeira verificação.** Rode de novo com `run` e leia o resumo. Zero eventos novos é o normal quando não há turnê anunciada.

Depois disso, a verificação diária acontece sozinha.

### Variáveis de ambiente

| Variável | Obrigatória | Padrão | Uso |
|---|---|---|---|
| `EMAIL_HOST` | sim | – | Servidor SMTP. No Gmail, `smtp.gmail.com` |
| `EMAIL_USER` | sim | – | Conta que envia |
| `EMAIL_PASSWORD` | sim | – | Senha de app |
| `EMAIL_TO` | sim | – | Quem recebe. Separe vários endereços com vírgula |
| `EMAIL_PORT` | não | `587` | `587` ou `465` |
| `EMAIL_FROM` | não | `EMAIL_USER` | Remetente exibido |
| `TAVILY_API_KEY` | não | – | Ativa a busca na web |

## Como executar localmente

```bash
git clone https://github.com/maria-brito15/genshin-orchestra-watcher.git
cd genshin-orchestra-watcher
```

```bash
python3 -m venv .venv
source .venv/bin/activate   # no Windows: .venv\Scripts\activate
pip install --require-hashes -r requirements-dev.txt
cp .env.example .env        # preencha os valores
export PYTHONPATH=src       # no Windows: set PYTHONPATH=src
python -m genshin_watcher run --dry-run
```

**Nunca envie o `.env` ao repositório.**

| Comando | O que faz |
|---|---|
| `python -m genshin_watcher run` | Verifica, envia os e-mails e salva |
| `python -m genshin_watcher run --dry-run` | Verifica sem enviar nem salvar. Se houver aviso, a prévia fica em `out/` |
| `python -m genshin_watcher test-email` | Envia um e-mail de teste, com evento inventado |
| `python -m genshin_watcher check-config` | Confere os arquivos de configuração |

## Uso no dia a dia

| Tarefa | Como fazer |
|---|---|
| Ver o resultado de uma execução | **Actions** → execução → **Summary** |
| Mudar o horário | Edite `cron` e `timezone` em `.github/workflows/monitor.yml` |
| Cadastrar um site oficial | Copie um bloco `[[partners]]` em `config/sources.toml`. O `evidence_url` deve ser a página da HoYoverse que tem o link para o site |
| Ler as datas de um organizador sem aviso de licença | Inclua um bloco `[[linked_pages]]` em `config/sources.toml`. Só vale se a HoYoverse tiver link direto para a página |
| Adicionar uma cidade | Inclua uma linha em `config/cities.toml` |
| Desligar o e-mail de não verificados | Use `unverified_email = false` em `config/sources.toml` |
| Receber avisos do HoYoFair | Apague a entrada dele em `[exclusions]`, em `config/sources.toml` |

Depois de mudar a configuração, rode `check-config`.

## Estrutura do projeto

```
.github/workflows/
├── monitor.yml          # verificação diária e execução manual
└── tests.yml            # testes
config/
├── sources.toml         # fontes confiáveis, exclusões e busca
└── cities.toml          # cidades e fusos horários
data/seen_events.json    # eventos já conhecidos
docs/                    # site do projeto (GitHub Pages)
src/genshin_watcher/
├── cli.py               # comandos e resumo da execução
├── pipeline.py          # uma execução, do início ao fim
├── sources/             # canais oficiais e busca na web
├── browser.py           # Chrome isolado para páginas que dependem de JavaScript
├── http.py              # novas tentativas, limites, robots.txt e validação de URLs
├── documents.py         # transforma páginas em texto
├── relevance.py         # identifica textos sobre concertos de Genshin
├── verification.py      # decide se a fonte é oficial
├── extraction.py        # datas, locais, preços e ingressos
├── tracker.py           # o que é novo e o que mudou
├── storage.py           # gravação segura do JSON
└── notify.py            # e-mails
tests/                   # testes com cópias de páginas reais
```

## Decisões de implementação

- **Na dúvida, não avisa.** Um alerta falso é pior do que um evento perdido. O que não tem prova nunca entra no aviso oficial, só no e-mail `[UNVERIFIED]`, que pode ser desligado.
- **Nada inventado.** Informação ausente aparece como não anunciada ou não verificada.
- **Banco em JSON no repositório.** Dispensa servidor e mantém o histórico no Git.
- **Janela de 30 dias.** Cada execução relê as publicações recentes, então uma execução perdida não perde anúncios.
- **HoYoFair fora por padrão.** A HoYoverse o apresenta como um programa de obras de fãs, e o foco aqui são os concertos orquestrais oficiais.

## Segurança

- Credenciais só nos Secrets do GitHub ou no `.env` local, e nunca nos logs
- Scripts só rodam em páginas confiáveis que chegam vazias, em um Chrome isolado, sem rede própria e sem acesso às credenciais
- Redirecionamentos verificados e endereços de rede privada bloqueados
- Dependências fixadas por hash e actions fixadas por commit
- Workflows com o mínimo de permissões

## Testes

```bash
ruff check .
pytest
```

Os testes não acessam a internet nem enviam e-mails. No GitHub, rodam em Python 3.12, 3.13 e 3.14.

## Limites

- **Verificação diária.** Um anúncio pode levar cerca de um dia para chegar. O GitHub também pode atrasar ou pular uma execução.
- **Redes sociais.** X, Facebook, Instagram, Weibo e YouTube não são lidos diretamente. A busca na web procura posts das contas oficiais no X e no Facebook, mas pode não achar todos.
- **Imagens.** O texto de pôsteres não é lido. O aviso chega com o link, mas sem as datas.
- **Sites bloqueados.** Eventim e Ticketmaster recusaram o acesso automático nos testes, então ingressos esgotados podem passar despercebidos. Páginas que dependem de JavaScript são abertas no Chrome, até seis por execução, e ainda podem falhar.
- **E-mail repetido.** Pode acontecer se o envio funcionar e o GitHub falhar ao salvar o arquivo de eventos.
- **Repositório público.** O GitHub desativa agendamentos após 60 dias sem atividade. Isso não afeta repositórios privados.

## Solução de problemas

| Sintoma | Causa e solução |
|---|---|
| `Missing email settings` | Faltam Secrets. Cadastre os que a mensagem cita. |
| `The mail server rejected the login (code 535)` | Use uma senha de app e confira `EMAIL_USER`. |
| `The mail server does not offer TLS on this port` | Use a porta `587` ou `465` em `EMAIL_PORT`. |
| A execução deu certo, mas não chegou e-mail | É normal com zero eventos novos. Confira o envio com `test-email`. |
| `has failed 3 runs in a row` | A fonte mudou de endereço ou formato. Atualize ou remova em `config/sources.toml`. |
| `Shows on ...: none can be read` | A página abre, mas os shows sumiram. Confira se o formato mudou ou se a turnê foi retirada. |
| `Licence notice missing or site moved` | O site de concertos mudou. Confira a página antes de editar `requires`. |
| `HTTP 401` ou `HTTP 432` na busca | Chave errada ou créditos do mês esgotados. As fontes oficiais continuam funcionando. |
| `The event database could not be saved` | Confira **Settings → Actions → General → Workflow permissions** e as regras de proteção da branch. |
| `The event database is unreadable` | Restaure uma versão anterior: `git checkout <commit> -- data/` |

---

Desenvolvido por [Duda P. Brito](https://dudabrito.netlify.app/)

Se esta ferramenta te ajudou, [me paga um café no Ko-fi](https://ko-fi.com/dudapbrt) ☕
