<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/readme-banner-dark.webp">
  <img alt="Bernstein: An open-source governance layer for AI agents. Chords: Gm9, C13(♭9), Fmaj9/A, F6/9." src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/readme-banner-light.webp" width="820">
</picture>

<br>

> *"To achieve great things, two things are needed: a plan and not quite enough time."* - [attributed to](https://quoteinvestigator.com/2020/08/19/plan-time/) Leonard Bernstein (listen to the maestro [here](https://patefona.com/), completely free)

### a camada de governança open source para agentes de IA
<!-- l10n: en="an open-source governance layer for AI agents" hash="sha256:0fa8897deda1" -->

[![CI](https://img.shields.io/github/actions/workflow/status/sipyourdrink-ltd/bernstein/ci.yml?branch=main&label=CI)](https://github.com/sipyourdrink-ltd/bernstein/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/bernstein)](https://pypi.org/project/bernstein/)
[![Python 3.12+](https://img.shields.io/badge/python-3.12+-3776ab)](https://python.org)
[![License](https://img.shields.io/github/license/sipyourdrink-ltd/bernstein)](https://github.com/sipyourdrink-ltd/bernstein/blob/main/LICENSE)
[![OpenSSF Scorecard](https://img.shields.io/ossf-scorecard/github.com/sipyourdrink-ltd/bernstein?label=openssf%20scorecard)](https://scorecard.dev/viewer/?uri=github.com/sipyourdrink-ltd/bernstein)
![built with Bernstein](https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/built-with-bernstein.svg)
<a href="https://deepwiki.com/sipyourdrink-ltd/bernstein"><img src="https://devin.ai/assets/askdeepwiki.png" alt="Ask DeepWiki" height="20"/></a>

[website](https://bernstein.run) &middot; [demo](https://demo.bernstein.run) &middot; [docs](https://docs.bernstein.run/) &middot; [deepwiki](https://deepwiki.com/sipyourdrink-ltd/bernstein) &middot; [install](https://docs.bernstein.run/en/latest/getting-started/install/) &middot; [first run](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/getting-started/first-run.md) &middot; [plugins](https://github.com/sipyourdrink-ltd/bernstein-addons) &middot; [org-kit](https://github.com/sipyourdrink-ltd/bernstein-addons/tree/main/plugins/org-kit) &middot; [glossary](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/GLOSSARY.md) &middot; [limitations](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/KNOWN_LIMITATIONS.md) &middot; [name policy](https://github.com/sipyourdrink-ltd/bernstein/blob/main/TRADEMARKS.md)

[简体中文](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/i18n/README.zh-Hans.md) &middot; [繁體中文](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/i18n/README.zh-TW.md) &middot; [日本語](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/i18n/README.ja.md) &middot; [한국어](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/i18n/README.ko.md) &middot; [हिन्दी](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/i18n/README.hi.md) &middot; [বাংলা](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/i18n/README.bn.md) &middot; [Русский](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/i18n/README.ru.md) &middot; [Español](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/i18n/README.es.md) &middot; [Português](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/i18n/README.pt.md) &middot; [Deutsch](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/i18n/README.de.md) &middot; [Français](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/i18n/README.fr.md) &middot; [Italiano](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/i18n/README.it.md) &middot; [Nederlands](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/i18n/README.nl.md) &middot; [Polski](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/i18n/README.pl.md) &middot; [Svenska](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/i18n/README.sv.md) &middot; [Suomi](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/i18n/README.fi.md) &middot; [Українська](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/i18n/README.uk.md) &middot; [Türkçe](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/i18n/README.tr.md) &middot; [العربية](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/i18n/README.ar.md) &middot; [עברית](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/i18n/README.he.md) &middot; [Bahasa Indonesia](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/i18n/README.id.md) &middot; [Tiếng Việt](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/i18n/README.vi.md) &middot; [ไทย](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/i18n/README.th.md)

</div>

---

> **Status: beta.** Uma pessoa mantém o Bernstein. Versões menores podem alterar as interfaces. Fixe a versão que você usa. [Informe regressões](https://github.com/sipyourdrink-ltd/bernstein/issues).

Bernstein é a camada de governança open source para agentes de IA. Funciona em cima de policy as code: você escreve a política - quem pode fazer o quê, o que precisa de aprovação, o que precisa ser registrado - e o Bernstein a aplica e produz o registro verificável. Um escalonador determinístico - sem modelo no loop de coordenação - executa agentes em paralelo, filtra o que produzem com gates e registra cada passo, de modo que uma execução pode ser verificada depois, offline, apenas com os artefatos. Agentes CLI de código funcionam de fábrica (Claude Code, Codex, Gemini CLI), e a mesma camada governa qualquer carga agêntica: a entrega pode ser um diff, um relatório de pesquisa, um dataset ou um pacote de evidências de auditoria. Perfil de instalação air-gap incluído. Apache-2.0.

### em resumo
<!-- l10n: en="at a glance" hash="sha256:72692977a163" -->

Você pode executar o agendador e manter o registro da execução localmente.

- **Sem LLM no loop de coordenação.** O agendador em Python usa o plano e o estado atual das tarefas para determinar quais estão prontas.
- **Evidências de chaves físicas.** Os verificadores offline de custódia PIV e aprovação FIDO2 compartilham o protocolo de recibos, com confiança fixada e tempo explícito. A custódia do token não eleva os níveis de confiança TRACE. [Evidências de chaves físicas](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/hardware-key-evidence.md).
- **Auditável após o fato.** A verificação da reprodução aponta a primeira divergência encontrada no diário. Ative `BERNSTEIN_AUDIT=1` para manter também um registro de auditoria encadeado com HMAC.
- **Espaços de trabalho** Por padrão, um lote com tarefas de programação recebe um worktree do Git. Um lote só de artefatos recebe um diretório em `.sdd/workspaces/`. Desativar os worktrees faz as sessões compartilharem a cópia de trabalho. Veja as [opções de isolamento](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/architecture/sandbox.md). A cópia de trabalho é separada, mas os comandos continuam sendo executados com as permissões do host.
- **Seleção de adaptadores** `bernstein adapters list` lista 55 nomes disponíveis, incluindo o adaptador genérico `--prompt`.

A lista completa está na [página de capacidades](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/capabilities.md); a [matriz de recursos](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/FEATURE_MATRIX.md) é o índice exaustivo.

O servidor de tarefas oferece um controle persistente do operador para a obtenção de novas tarefas; consulte o [guia](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/claim-admission.md).

A política de adaptadores por função permite definir uma lista padrão opcional de adaptadores permitidos para funções não listadas; consulte o [guia](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/role-adapter-policy.md).

### como é uma execução
<!-- l10n: en="what a run looks like" hash="sha256:09e9d6914342" -->

Consulte as fases, funções e dependências em [`.bernstein/workflows/audit-evidence-pack.yaml`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/.bernstein/workflows/audit-evidence-pack.yaml). Na raiz do repositório, visualize o plano com `bernstein workflow run audit-evidence-pack --dry-run`.

```yaml
name: audit-evidence-pack
version: "1.0.0"

phases:
  - name: scope
    allowed_roles: [manager, architect]
  - name: collect
  - name: validate
    allowed_roles: [qa, security]
  - name: deliver
    allowed_roles: [security, manager]

nodes:
  define-control-inventory:
    phase: scope
    role: architect

  collect-audit-logs:
    phase: collect
    role: security
    depends_on: [define-control-inventory]

  # three more evidence streams collect in parallel:
  # collect-sboms-and-attestations, collect-runbooks-and-policies,
  # collect-eval-results

  assemble-pack:
    phase: validate
    role: docs
    depends_on:
      - collect-audit-logs
      - collect-sboms-and-attestations
      - collect-runbooks-and-policies
      - collect-eval-results

  mock-auditor-pass:
    phase: validate
    role: qa
    depends_on: [assemble-pack]

  remediate-findings:
    phase: collect
    role: docs
    depends_on:
      - source: mock-auditor-pass
        condition: "status == 'failed'"
    retry:
      max_attempts: 3
      until: "status == 'done'"

  sign-and-deliver:
    phase: deliver
    role: security
    depends_on:
      - source: mock-auditor-pass
        condition: "status == 'done'"
```

```mermaid
flowchart LR
    inv[define-control-inventory] --> logs[collect-audit-logs]
    inv --> sbom[collect-sboms-and-attestations]
    inv --> rb[collect-runbooks-and-policies]
    inv --> ev[collect-eval-results]
    logs --> pack[assemble-pack]
    sbom --> pack
    rb --> pack
    ev --> pack
    pack --> gate{mock-auditor-pass}
    gate -->|failed| fix["remediate-findings (retry x3)"]
    gate -->|done| sign[sign-and-deliver]
```

Neste trecho, `assemble-pack` tem a função `docs`. A fase `validate` só permite `qa` e `security`, portanto o filtro de funções exclui a tarefa. Um [contrato de artefato](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/artifacts.md) define o resultado e as verificações. Mais exemplos em [`.bernstein/scenarios/`](https://github.com/sipyourdrink-ltd/bernstein/tree/main/.bernstein/scenarios).

As novas tentativas preservam `dispatch_tier`; ao reabrir uma tarefa, é possível selecionar explicitamente o nível. Consulte o [contrato dos níveis de execução](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/task-tier-classification.md#retry-and-reopen).

### instalar e executar
<!-- l10n: en="install and run" hash="sha256:2606d7923489" -->

```bash
uv tool install bernstein    # or: pipx install bernstein
bernstein demo               # zero-key local run (4 mock tasks); prints project path & run_id
# Inside the printed demo directory, sign and verify your own receipt offline:
openssl genpkey -algorithm ED25519 -out demo.key && openssl pkey -in demo.key -pubout -out demo.pub
bernstein verify run <run_id> --signing-key-path demo.key
bernstein verify receipt .sdd/runs/<run_id>/run-receipt.json --public-key demo.pub
```

Execute a tarefa em uma branch de trabalho. O Bernstein integra as alterações verificadas à branch atual e interrompe execuções que poderiam integrar alterações à branch padrão. Revise as alterações na branch de trabalho antes de abrir um pull request.

pipx, pip, brew, dnf, npm e Docker estão documentados no [guia de instalação](https://docs.bernstein.run/en/latest/getting-started/install/); o wheelhouse isolado tem seu próprio [guia air-gap](https://docs.bernstein.run/en/latest/installation/air-gap/). Verificações operacionais: `doctor --json`, `worktrees list --no-size`, `worktrees sweep`, [doctor](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/doctor.md), [worktrees](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/worktrees.md#task-terminal-lane-sweep), [quarantine](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/declaration-quarantine.md).

[GHCR](https://ghcr.io/sipyourdrink-ltd/bernstein) &middot; [GitHub Codespaces](https://codespaces.new/sipyourdrink-ltd/bernstein?quickstart=1)

<img alt="Agentes simulados corrigem quatro erros inseridos para a demonstração e o operador verifica o recibo offline" src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/demo-run/demo.gif" width="820">

A gravação, o recibo e a chave pública estão em [`docs/assets/demo-run/`](https://github.com/sipyourdrink-ltd/bernstein/tree/main/docs/assets/demo-run). Este comando verifica a execução gravada offline com a chave da demonstração.

```bash
bernstein verify receipt docs/assets/demo-run/run-receipt.json \
    --public-key docs/assets/demo-run/run-receipt.pub.pem
```

`scripts/record_demo.sh` assina o recibo, une as gravações da demonstração e da verificação e ajusta a velocidade de reprodução. Verificar um recibo alterado pode retornar `2` (`TAMPER DETECTED`).

Os dois painéis consultam a API de tarefas. Em `bernstein live`, as duas colunas rolam de forma independente.

| ![A two-column terminal dashboard - agents with their live logs on the left, the task board on the right - with a full-width activity feed and a cost line underneath](https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/tui-agents.png) | ![A browser dashboard listing sixty-two tasks with eleven running, one of them opened to its working-tree diff](https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/webui-agents-diffs.png) |
|:---:|:---:|
| `BERNSTEIN_SERVER_URL="<task-server-url>"` `bernstein live` — o dashboard no terminal (nós de trabalho remotos) | `<task-server-url>/ui/` — painel web do servidor de tarefas em execução, quando os arquivos da GUI estão instalados. `bernstein gui serve` inicia um servidor independente no espaço de trabalho atual. |

No [celular](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/gui/mobile.md#layout-on-a-phone), abra o menu para mudar de visualização. Toque em uma tarefa para ver o progresso, os logs ou o rastreamento da execução.

Se o servidor exigir autenticação, defina `BERNSTEIN_AUTH_TOKEN` para o terminal e insira um token autorizado na tela de login do navegador. [GUI authentication](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/gui/index.md#quickstart).

### comprovar uma execução
<!-- l10n: en="prove a run" hash="sha256:19086befa83d" -->

O determinismo aqui é algo que você confere, não algo que você aceita por fé. Execute uma vez com auditoria habilitada e depois verifique o que foi registrado:

```bash
BERNSTEIN_AUDIT=1 bernstein -g "fix the failing test in tests/test_foo.py"
bernstein replay list                 # run ids recorded on disk
bernstein replay latest --verify      # recompute the journal head, name the first divergent step
bernstein lineage verify <run_id>     # recompute the always-on lineage spine
bernstein audit verify                # HMAC chain + Merkle seal (written because audit was enabled)
bernstein audit diagnose <run_id> --signal gate --sign-key KEY
                                      # sign the diagnosis with the supplied key
bernstein verify run <run_id> --signing-key-path key.pem   # sign one portable run receipt
bernstein verify receipt .sdd/runs/<run_id>/run-receipt.json  # verify it offline: file only
```

O journal é gravado em cada execução; a espinha de lineage está sempre ativa e ganha uma entrada para cada etapa com linhagem, de modo que uma execução curta pode terminar com uma espinha válida e vazia. `bernstein audit verify` só tem uma cadeia para verificar quando a execução foi iniciada com `BERNSTEIN_AUDIT=1`, um preset de conformidade ou `bernstein run --audit`. A flag `--audit` pertence a `bernstein run`; na forma `bernstein -g` acima, defina a variável de ambiente.

Com uma chave de assinatura, o Bernstein assina um [recibo de execução](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/deterministic-replay.md#signed-run-receipt-one-file-offline-verification) com a referência final do diário, a da cadeia de proveniência quando presente e um intervalo opcional de auditoria. Use `--public-key` com a chave pública Ed25519 do operador para verificar a assinatura offline. Sem essa referência, só a integridade é verificada. Ao detectar adulteração, o comando retorna `2`. Comprovar a completude exige também um selo independente da referência final do diário e do número de eventos.

Na interface web, abra **Governance** e use **Verify a receipt** para verificar um recibo de execução no servidor. O navegador mostra o resultado da verificação apenas de integridade e a origem da chave. Consulte [Governance operator guide](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/governance.md#verifying-a-dropped-receipt).

Para artefatos publicados, o [pacote de evidências do artigo 50](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/compliance.md#article-50-content-credential-evidence-pack) reúne as credenciais de conteúdo já emitidas para um intervalo de datas em UTC e indica as lacunas de cobertura. Um auditor pode verificar o arquivo ZIP e suas assinaturas sem conexão com a internet.

Teste um [recibo de confiabilidade](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/eval/reliability.md) com `bernstein bench run golden-v1 --reliability 3 --stub-signer --out reliability.json`. O adaptador simulado passa em todas as tentativas. `pass^3` mostra a proporção de tarefas bem-sucedidas nas três tentativas e `pass@1` a das que passaram pelo menos uma vez. Verifique offline com `bernstein bench reliability-verify reliability.json`. O alias `bernstein eval --reliability` também exige `--stub-signer`.

Use `bernstein govern audit --format json` ou `--format sarif` para obter resultados legíveis por máquina e `--strict --quiet` para determinar a aprovação na CI. Consulte [govern audit](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/governance.md#govern-audit-machine-readable-output-and-ci-gates). O pacote de evidências `cosai` inclui as classes de ameaças MCP da versão fixada do documento de 2026-01-08 e indica as lacunas de cobertura restantes.

`bernstein delegation verify RUN` compara a cadeia de recibos com a cabeça final e o número de saltos selados no manifesto da execução por um HMAC com a chave de auditoria, detectando a exclusão do trecho final, a substituição e a extensão após o encerramento, incluindo a reescrita da declaração sem a chave. Remover a declaração deixa a execução incompleta (código de saída `3`), nunca válida. Isso não detecta a reutilização de um snapshot autêntico mais antigo nem protege contra quem escreve possuindo a chave de auditoria. Consulte o [fluxo de verificação de delegação](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/delegation-verify.md).

`self-conformance-bench-v1` mede cinco testes de adulteração do pacote de resultados, com controles assinados e reprodução offline; consulte o [guia](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/bench-envelope-conformance.md).

### como funciona
<!-- l10n: en="how it works" hash="sha256:826a5064ea8c" -->

Cada objetivo passa por quatro etapas:

1. **Decomposição (Decompose)**. O gerenciador divide o objetivo em tarefas com funções, arquivos e critérios de conclusão.
2. **Inicialização (Spawn)**. Uma sessão de programação costuma receber um [worktree do Git](https://git-scm.com/docs/git-worktree). Uma sessão só de artefatos recebe um diretório.
3. **Verificação (Verify)**. O verificador confere as condições configuradas, como testes aprovados ou arquivos necessários.
4. **Mesclagem (Merge)**. Após as verificações de merge, as alterações podem chegar à branch de destino. A política de novas tentativas trata as falhas.

Ao criar uma subtarefa via REST, envie [`idempotency_key`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/bare-tasks.md#retry-a-subtask-split) e reutilize o mesmo valor se a resposta se perder.

Por que o agendador é Python puro e quais são os trade-offs: [por que determinístico](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/architecture/WHY_DETERMINISTIC.md).

A verificação `can_spawn()` do módulo de acompanhamento de custos retorna `False` quando o gasto acumulado após a correção atinge ou ultrapassa o limite de parada configurado para o orçamento, mesmo que nenhum novo token tenha sido informado. Após uma reinicialização, as contagens de tokens salvas, por si só, não permitem reconstruir o custo acumulado exato informado anteriormente para uma determinada combinação de agente, tarefa e modelo.

Tanto o monitor de orçamento em tempo real quanto o leitor de arquivos `.tokens` usam a tarifa específica de `gpt-5.4-mini`.

Quando um worker executado no mesmo processo termina por conta própria, o registro de chamadas ao modelo indica se a execução teve êxito ou falhou e guarda o trecho final disponível do log. [Consultar o registro de uma chamada ao modelo](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/cost-optimization.md#cost-monitoring).

### comandos do dia a dia
<!-- l10n: en="everyday commands" hash="sha256:2186c7874f96" -->

```bash
cd your-project
bernstein init                    # set goal in bernstein.yaml unless using --from-plan
bernstein -g "Add rate limiting"  # agents spawn, work in parallel, verify, exit
bernstein live                    # watch progress in the TUI dashboard
bernstein run plan.yaml           # multi-stage plan: skip LLM planning, execute directly
bernstein stop                    # graceful shutdown with drain
```

Se uma tarefa em uma execução SSH desacoplada terminar com um código de saída diferente de zero, a tarefa e a execução falham. O recibo da tarefa registra o código de saída, e as tarefas seguintes ficam pendentes.

A superfície completa de operador (automação de PR, agendamentos, pontes de chat, daemon de autofix) está em [comandos de operador](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/commands.md). [`bernstein mcp catalog install`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/mcp-catalog.md) avisa se outro ID gerenciado tiver as mesmas configurações de execução e versão.

`bernstein workflow` executa DAGs declarativos em YAML de nós agent, command e loop - com suporte à retomada de execuções interrompidas:

```bash
bernstein workflow run idea-to-pr -g "Add JWT auth"   # prints run_id
bernstein workflow resume <run_id> -g "Add JWT auth" # picks up at the first non-completed node
```

Os comandos diretos de workflow salvam checkpoints em `runs/<run_id>/`, relativo ao diretório de trabalho atual. A retomada valida o digest do manifesto original. Se o digest do objetivo estiver registrado, informe exatamente o valor original de `-g`, inclusive com `-m`. Você pode omitir `-g` se o objetivo original estava vazio ou se nenhum prompt de agente restante de uma execução antiga puder usar `{goal}`. Veja [manifestos de workflow](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/workflows.md). Nós de limpeza podem definir `always_run: true` para executar após uma falha de comando ou de despacho sem transformar uma execução abortada em sucesso (o controle de conclusão de agente é acompanhado em [#6639](https://github.com/sipyourdrink-ltd/bernstein/issues/6639)).

Um laço de comandos é retomado a partir do último ponto de verificação e mantém o limite original de iterações. Se um comando pode ter sido executado ou uma condição avaliada sem que o resultado tenha sido salvo, a retomada é interrompida. A retomada também é interrompida se faltar um ponto de verificação e o laço já puder ter começado. Verifique os efeitos antes de iniciar uma nova execução.

`bernstein compliance controls` mostra os conjuntos de testes de cada controle e a última medição completa disponível. [Cobertura dos testes](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/compliance/regulator-mapped-packs.md#cli-inspection)

Gates de higiene do repositório: `bernstein readme-l10n verify` falha um PR cujos READMEs traduzidos divergiram do original em inglês (nomeando a seção desatualizada), `bernstein readme-l10n sync` os reatribui após edições em inglês. Veja [readme-l10n](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/playbooks/readme-l10n.md).

### agentes suportados
<!-- l10n: en="supported agents" hash="sha256:a8145514c9c1" -->

Claude Code, Codex CLI, Gemini CLI, GitHub Copilot CLI, Cursor, Aider, Goose, Muse Code, OpenAI Agents SDK, Amp, Cody, Continue, Devin Terminal, Junie, Kilo, Kiro, AWS Q Developer, Ollama, OpenCode, OpenHands, Open Interpreter, gptme, Plandex, AIChat, Letta Code, Qwen e mais. O [índice de adaptadores](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/adapters/index.md) traz comandos de instalação para 30 deles. `bernstein integrations list` enumera todas as 57 integrações conectadas em `src/bernstein/adapters/registry.py`, a única fonte da verdade para resoluções. 55 são adaptadores de agentes selecionáveis; as outras duas linhas são o stub de teste `mock` e o perfil de endpoints `self-hosted-endpoints`. Qualquer outra ferramenta com flag `--prompt` funciona através do wrapper genérico. `bernstein adapters list` → `Selectable CLI agent adapter names: 55` (`generic`; `agy` = `antigravity`).

Combine modelos locais e na nuvem em uma execução. `bernstein integrations list --installed` lista os adaptadores com executáveis no `PATH`.

Com o Codex, use `--model` para escolher um modelo disponível na sua conta. Quando uma tarefa do Codex termina, o Bernstein pode recuperar a contagem de tokens no registro da sessão.

Com o Aider, os arquivos existentes que uma tarefa declara em `owned_files` são abertos para edição sem pedir confirmação.

### além da página inicial
<!-- l10n: en="beyond the front page" hash="sha256:4b28e430895b" -->

Tudo aprofundado reside no [site de documentação](https://docs.bernstein.run/):

| página | o que aborda |
|---|---|
| [capabilities](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/capabilities.md) | lista completa de capacidades: modo MCP server, cartões de agente assinados, backends sandbox, sinks de artefatos, mapeamentos regulatórios |
| [Agent Manifest export](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/agent-manifest.md) | `bernstein manifest export-agent` · `composition-only` · `0.2` COSE · `agent-manifest==0.15.0` |
| [`bernstein_create_task`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/bare-tasks.md) | `POST /api/v1/tasks` → `bernstein_claim` → `bernstein_complete` |
| [servidor MCP](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/mcp/server.md) | stdio local e Streamable HTTP hospedado pelo operador para MCP `2026-07-28` e clientes antigos; verificação de recibos somente leitura em `mcp.bernstein.run`; perguntas sobre o repositório pelo [DeepWiki](https://deepwiki.com/sipyourdrink-ltd/bernstein) |
| [who this is for](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/use-cases.md) | onde está o valor e onde Bernstein não é a ferramenta certa |
| [workflows](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/workflow-manifests.md) | DAGs declarativos em YAML de nós agent / command / loop |
| [web UI](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/gui/index.md) | dashboard no navegador sobre a mesma API usada pela TUI (criar e revisar tarefas) |
| [estado dos nós do cluster](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/cluster-mode.md#worker-health-telemetry) (`bernstein worker`) | Os nós deixam de aceitar novas tarefas enquanto o espaço livre em disco, o uso de memória ou a latência da rede estiverem fora dos limites configurados. |
| [Prometheus e Grafana](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/observability-overview.md#prometheus--grafana-wiring) | Colete as métricas de `/metrics` e importe um dashboard que mostre o número de tarefas processadas por minuto, os agentes ativos, o tamanho da fila e os custos. |
| [datasources](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/datasources.md) | recibos de consulta somente leitura, mais um driver de consulta que vincula cada resultado ao snapshot do esquema correspondente |
| [agent catalogs](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/agent-catalogs.md) | aponte papéis para definições de agentes fora dos templates embutidos — um diretório genérico YAML/SKILL.md ou árvore de plugin do Claude Code |
| [security](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/security.md) | scorecard, fuzzing, endurecimento |
| [architecture](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/architecture/ARCHITECTURE.md) | como funciona por baixo dos panos |
| [`bernstein compaction log`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/context-compaction.md) | registra a economia da compactação proativa somente após o servidor de tarefas confirmar a nova descrição |
| [Menções registradas](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/mentions.md) | Diretórios, boletins e citações |
| [A2A JSON-RPC](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/a2a-server.md) | interface de tarefas A2A 1.0 de ativação opcional, mantendo compatibilidade com 0.3 |

### por que o nome?
<!-- l10n: en="why the name?" hash="sha256:e9839a1c718d" -->

Bernstein leva o nome de Leonard Bernstein, o maestro e compositor americano. O orquestrador do projeto coordena uma equipe de agentes de IA da mesma forma que Bernstein conduzia a Filarmônica de Nova York: cada músico no tempo certo, a partitura determinística, o maestro responsável pelo resultado. A metáfora do maestro descreve a capacidade de orquestração do Bernstein para tarefas de agentes que produzem código, relatórios de pesquisa ou conjuntos de dados.

Bernstein começou como um harness determinístico para evitar merges não determinísticos e estados não verificados entre agentes de código em paralelo. Apache-2.0. Versões e documentação: [bernstein.run](https://bernstein.run).

### recomendamos
<!-- l10n: en="we recommend" hash="sha256:d69a390ecaf2" -->

<a href="https://trace.agentrust-io.com/#gh-light-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-trace-light.svg?v=editorial-2#gh-light-mode-only" width="173" height="20" alt="Bernstein recommends TRACE"></a><a href="https://trace.agentrust-io.com/#gh-dark-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-trace-dark.svg?v=editorial-2#gh-dark-mode-only" width="173" height="20" alt="Bernstein recommends TRACE"></a>
<a href="https://agentrust-io.com/#gh-light-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-agentrust-light.svg?v=editorial-2#gh-light-mode-only" width="191" height="20" alt="Bernstein recommends AgenTrust"></a><a href="https://agentrust-io.com/#gh-dark-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-agentrust-dark.svg?v=editorial-2#gh-dark-mode-only" width="191" height="20" alt="Bernstein recommends AgenTrust"></a>
<a href="https://claude.com/#gh-light-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-claude-light.svg?v=editorial-2#gh-light-mode-only" width="173" height="20" alt="Bernstein recommends Claude"></a><a href="https://claude.com/#gh-dark-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-claude-dark.svg?v=editorial-2#gh-dark-mode-only" width="173" height="20" alt="Bernstein recommends Claude"></a>

### contribuição, suporte, licença
<!-- l10n: en="contributing, support, license" hash="sha256:cb937af4a6cc" -->

PRs são bem-vindos; [CONTRIBUTING.md](https://github.com/sipyourdrink-ltd/bernstein/blob/main/CONTRIBUTING.md) contém configuração e estilo de código. Relatórios de segurança devem ser enviados via [SECURITY.md](https://github.com/sipyourdrink-ltd/bernstein/blob/main/SECURITY.md). Contato: [forte@bernstein.run](mailto:forte@bernstein.run).

Metadados de citação estão em [CITATION.cff](https://github.com/sipyourdrink-ltd/bernstein/blob/main/CITATION.cff). Licença: [Apache-2.0](https://github.com/sipyourdrink-ltd/bernstein/blob/main/LICENSE); o nome do projeto é coberto separadamente em [TRADEMARKS.md](https://github.com/sipyourdrink-ltd/bernstein/blob/main/TRADEMARKS.md).

---

[Alex Chernysh](https://alexchernysh.com) &middot; [GitHub](https://github.com/chernistry) &middot; [X](https://x.com/alex_chernysh) &middot; [bernstein.run](https://bernstein.run) &middot; [task notifications](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/notifications.md#role-task-subscriptions-sse)

<!-- mcp-name: io.github.sipyourdrink-ltd/bernstein -->
