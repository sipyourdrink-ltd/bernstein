<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/readme-banner-dark.webp">
  <img alt="Bernstein: An open-source governance layer for AI agents. Chords: Gm9, C13(♭9), Fmaj9/A, F6/9." src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/readme-banner-light.webp" width="820">
</picture>

<br>

> *"To achieve great things, two things are needed: a plan and not quite enough time."* - [attributed to](https://quoteinvestigator.com/2020/08/19/plan-time/) Leonard Bernstein (listen to the maestro [here](https://patefona.com/), completely free)

### governance-lagret med öppen källkod för AI-agenter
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

> **Status: beta.** En person underhåller Bernstein. Även mindre uppdateringar kan ändra gränssnitt. Lås den version du använder. [Rapportera regressioner](https://github.com/sipyourdrink-ltd/bernstein/issues).

Bernstein är governance-lagret med öppen källkod för AI-agenter. Det körs på policy as code: du skriver policyn - vem som får göra vad, vad som kräver godkännande, vad som måste loggas - och Bernstein tillämpar den och tar fram det verifierbara beviset. En deterministisk schemaläggare - ingen modell i koordinationsloopen - kör agenter parallellt, grindar det de producerar och loggar varje steg, så att en körning kan verifieras i efterhand, offline, enbart från artefakterna. CLI-kodagenter fungerar direkt (Claude Code, Codex, Gemini CLI), och samma lager governar vilken agentlast som helst: leveransen kan vara en diff, en forskningsrapport, ett dataset eller ett paket med revisionsbevis. Air-gap-installationsprofil ingår. Apache-2.0.

### i korthet
<!-- l10n: en="at a glance" hash="sha256:72692977a163" -->

Du kan köra schemaläggaren och spara körloggen lokalt.

- **Ingen LLM i koordineringsloopen.** Schemaläggaren i Python avgör utifrån planen och uppgifternas status vilka som är redo.
- **Bevis för hårdvarunycklar.** Offlineverifierare för PIV-förvaring och FIDO2-godkännanden delar kvittoprotokollet, med fastlagd tillit och explicit tid. Tokenförvaring höjer inte TRACE:s tillitsnivåer. [Bevis för hårdvarunycklar](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/hardware-key-evidence.md).
- **Verifierbar i efterhand.** Kontrollen av uppspelningen visar den första avvikelsen i journalen. Ange `BERNSTEIN_AUDIT=1` för att även skapa en HMAC-kedjad granskningslogg.
- **Arbetsytor** En grupp med koduppgifter får normalt ett Git-arbetsträd. En grupp med bara artefakter får en katalog under `.sdd/workspaces/`. Utan arbetsträd delar sessionerna arbetskopian. Se [alternativ för isolering](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/architecture/sandbox.md). Arbetskopian är separat, men kommandon körs fortfarande med värdens behörigheter.
- **Val av adapter** `bernstein adapters list` visar 55 valbara namn inklusive omslaget `--prompt`.

Hela listan finns på [funktionssidan](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/capabilities.md); [funktionsmatrisen](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/FEATURE_MATRIX.md) är det fullständiga indexet.

Uppgiftsservern stöder en beständig, operatörsstyrd spärr för att ta nya uppgifter; se [guiden](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/claim-admission.md).

Adapterpolicyn för roller stöder en valfri standardlista över tillåtna adaptrar för roller som inte anges separat; se [guiden](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/role-adapter-policy.md).

### hur en körning ser ut
<!-- l10n: en="what a run looks like" hash="sha256:09e9d6914342" -->

Faser, roller och beroenden finns i [`.bernstein/workflows/audit-evidence-pack.yaml`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/.bernstein/workflows/audit-evidence-pack.yaml). Förhandsgranska planen med `bernstein workflow run audit-evidence-pack --dry-run` i arkivets rot.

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

I utdraget har `assemble-pack` rollen `docs`. Fasen `validate` tillåter bara `qa` och `security`, så rollfiltret utesluter uppgiften. Ett [artefaktkontrakt](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/artifacts.md) anger resultatet och kontrollerna. Fler exempel finns i [`.bernstein/scenarios/`](https://github.com/sipyourdrink-ltd/bernstein/tree/main/.bernstein/scenarios).

Nya försök behåller `dispatch_tier`; när en uppgift öppnas igen kan nivån väljas uttryckligen. Se [kontraktet för körningsnivåer](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/task-tier-classification.md#retry-and-reopen).

### installera och kör
<!-- l10n: en="install and run" hash="sha256:2606d7923489" -->

```bash
uv tool install bernstein    # or: pipx install bernstein
bernstein demo               # zero-key local run (4 mock tasks); prints project path & run_id
# Inside the printed demo directory, sign and verify your own receipt offline:
openssl genpkey -algorithm ED25519 -out demo.key && openssl pkey -in demo.key -pubout -out demo.pub
bernstein verify run <run_id> --signing-key-path demo.key
bernstein verify receipt .sdd/runs/<run_id>/run-receipt.json --public-key demo.pub
```

Starta körningen från en arbetsgren. Bernstein slår ihop verifierade ändringar med den utcheckade grenen och stoppar körningar som kan slå ihop ändringar med standardgrenen. Granska ändringarna i arbetsgrenen innan du öppnar en pull request.

pipx, pip, brew, dnf, npm och Docker beskrivs i [installationsguiden](https://docs.bernstein.run/en/latest/getting-started/install/); det isolerade paketet har en egen [air-gap-guide](https://docs.bernstein.run/en/latest/installation/air-gap/). Driftkontroller: `doctor --json`, `worktrees list --no-size`, `worktrees sweep`, [doctor](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/doctor.md), [worktrees](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/worktrees.md#task-terminal-lane-sweep), [quarantine](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/declaration-quarantine.md).

[GHCR](https://ghcr.io/sipyourdrink-ltd/bernstein) &middot; [GitHub Codespaces](https://codespaces.new/sipyourdrink-ltd/bernstein?quickstart=1)

<img alt="Simulerade agenter rättar fyra inlagda fel och operatören verifierar kvittot offline" src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/demo-run/demo.gif" width="820">

Inspelningen, kvittot och den offentliga nyckeln finns i [`docs/assets/demo-run/`](https://github.com/sipyourdrink-ltd/bernstein/tree/main/docs/assets/demo-run). Kommandot verifierar den inspelade körningen offline med demonyckeln.

```bash
bernstein verify receipt docs/assets/demo-run/run-receipt.json \
    --public-key docs/assets/demo-run/run-receipt.pub.pem
```

`scripts/record_demo.sh` signerar kvittot, fogar ihop demon och verifieringen och justerar uppspelningshastigheten. Ett ändrat kvitto kan ge `2` (`TAMPER DETECTED`) vid kontroll.

Båda panelerna läser uppgifts-API:t. I `bernstein live` kan du rulla de två kolumnerna oberoende av varandra.

| ![A two-column terminal dashboard - agents with their live logs on the left, the task board on the right - with a full-width activity feed and a cost line underneath](https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/tui-agents.png) | ![A browser dashboard listing sixty-two tasks with eleven running, one of them opened to its working-tree diff](https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/webui-agents-diffs.png) |
|:---:|:---:|
| `BERNSTEIN_SERVER_URL="<task-server-url>"` `bernstein live` — terminalpanelen (fjärranslutna arbetsnoder) | `<task-server-url>/ui/` — webbpanelen för den körande uppgiftsservern när GUI-filerna är installerade. `bernstein gui serve` startar en fristående server i den aktuella arbetsytan. |

Öppna menyn på [telefonen](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/gui/mobile.md#layout-on-a-phone) för att byta vy. Tryck på en uppgift för att se förlopp, loggar eller körningsspår.

Om servern kräver autentisering, ange `BERNSTEIN_AUTH_TOKEN` för terminalen och mata in en auktoriserad token på webbläsarens inloggningssida. [GUI authentication](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/gui/index.md#quickstart).

### bevisa en körning
<!-- l10n: en="prove a run" hash="sha256:19086befa83d" -->

Determinism är här något du verifierar, inte något du accepterar på god tro. Kör en gång med granskning aktiverad och kontrollera sedan vad som loggades:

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

Journalen skrivs vid varje körning; lineage-ryggraden är alltid aktiv och lägger till en post för varje spårbart steg, så att en kort körning kan avslutas med en giltig, tom ryggrad. `bernstein audit verify` har bara en kedja att kontrollera när körningen startades med `BERNSTEIN_AUDIT=1`, en regelefterlevnadsprofil eller `bernstein run --audit`. Flaggan `--audit` tillhör `bernstein run`; i `bernstein -g`-formen ovan anger du miljövariabeln.

Med en signeringsnyckel signerar Bernstein ett [körkvitto](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/deterministic-replay.md#signed-run-receipt-one-file-offline-verification) med journalens slutvärde, ursprungskedjans slutvärde om det finns och ett valfritt granskningsintervall. Kontrollera signaturen offline med `--public-key` och operatörens offentliga Ed25519-nyckel. Utan den referensen kontrolleras bara integriteten. Upptäckt manipulation ger `2`. För att visa fullständighet krävs också en oberoende försegling av journalens slutvärde och antalet händelser.

Öppna **Governance** i webbgränssnittet och använd **Verify a receipt** för att kontrollera ett körkvitto på servern. Webbläsaren visar resultatet av enbart integritetskontrollen och nyckelns källa. Se [Governance operator guide](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/governance.md#verifying-a-dropped-receipt).

För publicerade artefakter samlar [bevispaketet för artikel 50](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/compliance.md#article-50-content-credential-evidence-pack) in redan utfärdade ursprungsintyg för innehållet för ett valt datumintervall i UTC och redovisar luckor i täckningen. En granskare kan verifiera ZIP-arkivet och dess signaturer utan nätanslutning.

Prova ett [tillförlitlighetskvitto](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/eval/reliability.md) med `bernstein bench run golden-v1 --reliability 3 --stub-signer --out reliability.json`. Den simulerade adaptern klarar varje försök. `pass^3` visar andelen uppgifter som lyckas alla tre gångerna och `pass@1` andelen som lyckas minst en gång. Kontrollera offline med `bernstein bench reliability-verify reliability.json`. Även aliaset `bernstein eval --reliability` kräver `--stub-signer`.

Använd `bernstein govern audit --format json` eller `--format sarif` för maskinläsbara kontrollresultat och `--strict --quiet` som godkännandekrav i CI. Se [govern audit](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/governance.md#govern-audit-machine-readable-output-and-ci-gates). Evidenspaketet `cosai` innehåller MCP-hotklasserna från den låsta versionen av dokumentet daterat 2026-01-08 och anger de återstående luckorna i täckningen.

`bernstein delegation verify RUN` jämför kvittokedjan med det slutliga kedjehuvudet och antalet delegeringssteg, som förseglats i körningsmanifestet med en HMAC baserad på granskningsnyckeln. Det upptäcker borttagning av kedjans slut, utbyte och förlängning efter avslut, inklusive omskrivning av deklarationen utan nyckeln. Om deklarationen tas bort förblir körningen ofullständig (avslutskod `3`) och betraktas aldrig som giltig. Detta upptäcker inte återanvändning av en äldre autentisk ögonblicksbild och skyddar inte mot en skribent som har granskningsnyckeln. Se [arbetsflödet för delegeringsverifiering](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/delegation-verify.md).

`self-conformance-bench-v1` mäter fem manipulationstester för benchmarkpaket med signerade kontrollprov och återspelning offline; se [guiden](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/bench-envelope-conformance.md).

### hur det fungerar
<!-- l10n: en="how it works" hash="sha256:826a5064ea8c" -->

Varje mål rör sig genom fyra steg:

1. **Dela upp (Decompose)**. Hanteraren delar upp målet i uppgifter med roller, filer och slutvillkor.
2. **Starta (Spawn)**. En kodsession får normalt ett [Git-arbetsträd](https://git-scm.com/docs/git-worktree). En session med bara artefakter får en katalog.
3. **Verifiera (Verify)**. Kontrollanten granskar de angivna villkoren, till exempel godkända tester eller obligatoriska filer.
4. **Slå ihop (Merge)**. Efter sammanslagningskontrollerna kan ändringarna föras in i målgrenen. Policyn för nya försök styr hur fel hanteras.

Skicka med [`idempotency_key`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/bare-tasks.md#retry-a-subtask-split) när du skapar en deluppgift via REST. Om svaret försvinner använder du samma värde när du försöker igen.

Varför schemaläggaren är i ren Python och vilka avvägningar det innebär: [varför deterministisk](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/architecture/WHY_DETERMINISTIC.md).

Kontrollen `can_spawn()` i kostnadsuppföljningen returnerar `False` när de korrigerade sammanlagda utgifterna når eller överskrider budgetens inställda stoppgräns, även om inga nya token har rapporterats. Efter en omstart räcker de sparade tokenantalen inte för att återskapa den exakta sammanlagda kostnad som tidigare rapporterats för en viss kombination av agent, uppgift och modell.

Både budgetuppföljningen i realtid och `.tokens`-läsaren använder det särskilda priset för `gpt-5.4-mini`.

När en arbetare som körs i samma process avslutas av sig själv registrerar loggen över modellanrop om körningen lyckades eller misslyckades och sparar den tillgängliga slutdelen av arbetarens logg. [Granska en post för ett modellanrop](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/cost-optimization.md#cost-monitoring).

### vardagliga kommandon
<!-- l10n: en="everyday commands" hash="sha256:2186c7874f96" -->

```bash
cd your-project
bernstein init                    # set goal in bernstein.yaml unless using --from-plan
bernstein -g "Add rate limiting"  # agents spawn, work in parallel, verify, exit
bernstein live                    # watch progress in the TUI dashboard
bernstein run plan.yaml           # multi-stage plan: skip LLM planning, execute directly
bernstein stop                    # graceful shutdown with drain
```

Om en uppgift i en frikopplad SSH-körning avslutas med en annan slutkod än noll misslyckas både uppgiften och körningen. Uppgiftens kvitto innehåller slutkoden och efterföljande uppgifter får vänta.

Hela operatörsytan (PR-automatisering, scheman, chattbryggor, autofix-demonen) finns i [operatörskommandon](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/commands.md). [`bernstein mcp catalog install`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/mcp-catalog.md) varnar om ett annat hanterat ID har samma startinställningar och version.

`bernstein workflow` kör deklarativa YAML-DAG:ar av agent-, kommando- och loop-noder - med stöd för att återuppta avbrutna körningar:

```bash
bernstein workflow run idea-to-pr -g "Add JWT auth"   # prints run_id
bernstein workflow resume <run_id> -g "Add JWT auth" # picks up at the first non-completed node
```

De direkta workflow-kommandona sparar checkpoints i `runs/<run_id>/` relativt den aktuella arbetskatalogen. Vid återupptagning kontrolleras det ursprungliga manifestets digest. Om målets digest har sparats anger du det exakta ursprungliga värdet för `-g`, även när du använder `-m`. Du kan utelämna `-g` om det ursprungliga målet var tomt eller om ingen kvarvarande agentprompt i en äldre körning kan använda `{goal}`. Se [workflow-manifest](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/workflows.md). Städnoder kan ange `always_run: true` för att köras efter ett kommando- eller dispatchfel utan att göra om en avbruten körning till en framgång (gating för agenters slutförande spåras i [#6639](https://github.com/sipyourdrink-ltd/bernstein/issues/6639)). S

En kommandoloop återupptas från den senaste kontrollpunkten med den ursprungliga iterationsgränsen. Om ett kommando kan ha körts eller ett villkor kan ha prövats utan att resultatet sparats, avbryts återupptagningen. Återupptagningen avbryts även om en kontrollpunkt saknas och loopen kan ha startat redan. Kontrollera effekterna innan du startar en ny körning.

`bernstein compliance controls` visar testsviterna för varje kontroll och den senaste fullständiga mätningen om den finns. [Testtäckning](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/compliance/regulator-mapped-packs.md#cli-inspection)

Grindar för kodhygien: `bernstein readme-l10n verify` underkänner en PR vars översatta README-filer avviker från den engelska källan (med angivande av inaktuellt avsnitt), `bernstein readme-l10n sync` uppdaterar kopplingarna efter engelska ändringar. Se [readme-l10n](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/playbooks/readme-l10n.md).

### agenter som stöds
<!-- l10n: en="supported agents" hash="sha256:a8145514c9c1" -->

Claude Code, Codex CLI, Gemini CLI, GitHub Copilot CLI, Cursor, Aider, Goose, Muse Code, OpenAI Agents SDK, Amp, Cody, Continue, Devin Terminal, Junie, Kilo, Kiro, AWS Q Developer, Ollama, OpenCode, OpenHands, Open Interpreter, gptme, Plandex, AIChat, Letta Code, Qwen och fler. [Adapterindexet](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/adapters/index.md) innehåller installationskommandon för 30 av dem. `bernstein integrations list` listar alla 57 anslutna integrationer från `src/bernstein/adapters/registry.py`, källan till sanning. 55 av dem är valbara agentadaptrar; de övriga två raderna är teststubben `mock` och slutpunktsprofilen `self-hosted-endpoints`. Allt annat med en `--prompt`-flagga fungerar via den generiska wrappern. `bernstein adapters list` → `Selectable CLI agent adapter names: 55` (`generic`; `agy` = `antigravity`).

Blanda lokala modeller och molnmodeller i en körning. `bernstein integrations list --installed` listar adaptrar med körbara filer i `PATH`.

Välj en modell som är tillgänglig för ditt konto med `--model` när du använder Codex. När en Codex-uppgift är klar kan Bernstein läsa av antalet token i sessionsloggen.

Med Aider öppnas de befintliga filer som en uppgift anger i `owned_files` för redigering utan bekräftelse.

### bortom förstasidan
<!-- l10n: en="beyond the front page" hash="sha256:4b28e430895b" -->

All fördjupad information finns på [dokumentationswebbplatsen](https://docs.bernstein.run/):

| sida | vad den täcker |
|---|---|
| [capabilities](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/capabilities.md) | hela funktionslistan: MCP-serverläge, signerade agentkort, sandbox-backends, artefaktsänkor, regulatoriska mappningar |
| [Agent Manifest export](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/agent-manifest.md) | `bernstein manifest export-agent` · `composition-only` · `0.2` COSE · `agent-manifest==0.15.0` |
| [`bernstein_create_task`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/bare-tasks.md) | `POST /api/v1/tasks` → `bernstein_claim` → `bernstein_complete` |
| [MCP-server](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/mcp/server.md) | lokal stdio och operatörsdriven Streamable HTTP för MCP `2026-07-28` och äldre klienter; skrivskyddad kvittoverifiering på `mcp.bernstein.run`; frågor om repot via [DeepWiki](https://deepwiki.com/sipyourdrink-ltd/bernstein) |
| [who this is for](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/use-cases.md) | var värdet finns och när Bernstein är fel verktyg |
| [workflows](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/workflow-manifests.md) | deklarativa YAML-DAG:ar av agent- / kommando- / loop-noder |
| [web UI](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/gui/index.md) | webbläsardashboard baserad på samma API som TUI använder (skapa och granska uppgifter) |
| [klusterarbetarnas status](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/cluster-mode.md#worker-health-telemetry) (`bernstein worker`) | Arbetarna hämtar inga nya uppgifter så länge ledigt diskutrymme, minnesanvändning eller nätverksfördröjning ligger utanför de konfigurerade gränserna. |
| [Prometheus och Grafana](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/observability-overview.md#prometheus--grafana-wiring) | Hämta mätvärden från `/metrics` och importera en instrumentpanel som visar antalet bearbetade uppgifter per minut, aktiva agenter, kölängd och kostnader. |
| [datasources](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/datasources.md) | skrivskyddade frågekvitton plus en frågedrivrutin som binder varje resultat till den schemaögonblicksbild det härleddes mot |
| [agent catalogs](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/agent-catalogs.md) | peka roller mot agentdefinitioner utanför de inbyggda mallarna — en generisk YAML/SKILL.md-katalog eller Claude Code-plugin-struktur |
| [security](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/security.md) | scorecard, fuzzing, härdning |
| [architecture](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/architecture/ARCHITECTURE.md) | hur det fungerar under huven |
| [`bernstein compaction log`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/context-compaction.md) | registrerar besparingar från proaktiv komprimering först när uppgiftsservern har bekräftat den nya beskrivningen |
| [Registrerade omnämnanden](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/mentions.md) | Kataloger, nyhetsbrev och citeringar |
| [A2A JSON-RPC](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/a2a-server.md) | valfritt aktiverat A2A 1.0-gränssnitt för uppgifter med bibehållen 0.3-kompatibilitet |

### varför namnet?
<!-- l10n: en="why the name?" hash="sha256:e9839a1c718d" -->

Bernstein är uppkallat efter Leonard Bernstein, den amerikanske dirigenten och kompositören. Projektets orkestrerare styr en ensemble av AI-agenter på samma sätt som Bernstein ledde New York Philharmonic: varje musiker på rätt insats, partituret deterministiskt, dirigenten ansvarig för slutresultatet. Dirigentmetaforen beskriver Bernsteins förmåga att orkestrera agentuppgifter som producerar kod, forskningsrapporter eller datamängder.

Bernstein startade som en deterministisk ram för att förhindra icke-deterministiska sammanslagningar och overifierat tillstånd mellan parallella kodagenter. Apache-2.0. Utgåvor och dokumentation: [bernstein.run](https://bernstein.run).

### vi rekommenderar
<!-- l10n: en="we recommend" hash="sha256:d69a390ecaf2" -->

<a href="https://trace.agentrust-io.com/#gh-light-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-trace-light.svg?v=editorial-2#gh-light-mode-only" width="173" height="20" alt="Bernstein recommends TRACE"></a><a href="https://trace.agentrust-io.com/#gh-dark-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-trace-dark.svg?v=editorial-2#gh-dark-mode-only" width="173" height="20" alt="Bernstein recommends TRACE"></a>
<a href="https://agentrust-io.com/#gh-light-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-agentrust-light.svg?v=editorial-2#gh-light-mode-only" width="191" height="20" alt="Bernstein recommends AgenTrust"></a><a href="https://agentrust-io.com/#gh-dark-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-agentrust-dark.svg?v=editorial-2#gh-dark-mode-only" width="191" height="20" alt="Bernstein recommends AgenTrust"></a>
<a href="https://claude.com/#gh-light-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-claude-light.svg?v=editorial-2#gh-light-mode-only" width="173" height="20" alt="Bernstein recommends Claude"></a><a href="https://claude.com/#gh-dark-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-claude-dark.svg?v=editorial-2#gh-dark-mode-only" width="173" height="20" alt="Bernstein recommends Claude"></a>

### bidra, support, licens
<!-- l10n: en="contributing, support, license" hash="sha256:cb937af4a6cc" -->

Pull requests välkomnas; [CONTRIBUTING.md](https://github.com/sipyourdrink-ltd/bernstein/blob/main/CONTRIBUTING.md) beskriver installation och kodstil. Säkerhetsrapporter lämnas via [SECURITY.md](https://github.com/sipyourdrink-ltd/bernstein/blob/main/SECURITY.md). Kontakt: [forte@bernstein.run](mailto:forte@bernstein.run).

Citeringsmetadata finns i [CITATION.cff](https://github.com/sipyourdrink-ltd/bernstein/blob/main/CITATION.cff). Licens: [Apache-2.0](https://github.com/sipyourdrink-ltd/bernstein/blob/main/LICENSE); projektnamnet omfattas separat i [TRADEMARKS.md](https://github.com/sipyourdrink-ltd/bernstein/blob/main/TRADEMARKS.md).

---

[Alex Chernysh](https://alexchernysh.com) &middot; [GitHub](https://github.com/chernistry) &middot; [X](https://x.com/alex_chernysh) &middot; [bernstein.run](https://bernstein.run) &middot; [task notifications](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/notifications.md#role-task-subscriptions-sse)

<!-- mcp-name: io.github.sipyourdrink-ltd/bernstein -->
