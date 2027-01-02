<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/readme-banner-dark.webp">
  <img alt="Bernstein: An open-source governance layer for AI agents. Chords: Gm9, C13(♭9), Fmaj9/A, F6/9." src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/readme-banner-light.webp" width="820">
</picture>

<br>

> *"To achieve great things, two things are needed: a plan and not quite enough time."* - [attributed to](https://quoteinvestigator.com/2020/08/19/plan-time/) Leonard Bernstein (listen to the maestro [here](https://patefona.com/), completely free)

### avoimen lähdekoodin governance-kerros AI-agenteille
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

> **Tila: beta.** Bernsteinilla on yksi ylläpitäjä. Myös pienet julkaisut voivat muuttaa rajapintoja. Lukitse käyttämäsi versio. [Ilmoita regressioista](https://github.com/sipyourdrink-ltd/bernstein/issues).

Bernstein on avoimen lähdekoodin governance-kerros AI-agenteille. Se toimii policy as code -periaatteella: sinä kirjoitat käytännön - kuka saa tehdä mitä, mikä vaatii hyväksynnän, mikä on kirjattava - ja Bernstein toteuttaa sen ja tuottaa todennettavan tallenteen. Deterministinen skeduloija - ei mallia koordinaatiosilmukassa - ajaa agentteja rinnakkain, portittaa niiden tuotokset ja kirjaa jokaisen askeleen, joten ajon voi verifioida jälkikäteen, offline, pelkistä artefakteista. CLI-koodiagentit toimivat suoraan (Claude Code, Codex, Gemini CLI), ja sama kerros governoi mitä tahansa agenttikuormaa: tulos voi olla diff, tutkimusraportti, datasetti tai auditointievidenssipaketti. Air-gap-asennusprofiili mukana. Apache-2.0.

### lyhyesti
<!-- l10n: en="at a glance" hash="sha256:72692977a163" -->

Voit käyttää ajoitinta ja säilyttää ajolokin paikallisesti.

- **Ei kielimallia koordinointisilmukassa.** Python-ajoitin päättelee suunnitelmasta ja tehtävien tilasta, mitkä tehtävät ovat valmiita alkamaan.
- **Laitteistoavainten todisteet.** PIV-säilytyksen ja FIDO2-hyväksynnän offline-tarkistimet jakavat kuittiprotokollan, kiinnitetyt luottamusankkurit ja nimenomaisen ajan. Tokenin säilytys ei nosta TRACE-luottamustasoja. [Laitteistoavainten todisteet](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/hardware-key-evidence.md).
- **Tarkistettavissa jälkikäteen.** Toiston tarkistus ilmoittaa ensimmäisen löytämänsä eron tapahtumalokissa. Asetus `BERNSTEIN_AUDIT=1` ottaa käyttöön myös HMAC-ketjutetun tarkastuslokin.
- **Työtilat** Koodaustehtäviä sisältävä erä saa oletuksena Git-työpuun. Pelkkiä tuotoksia sisältävä erä saa alihakemiston hakemistosta `.sdd/workspaces/`. Ilman työpuita istunnot käyttävät samaa työkopiota. Katso [eristysvaihtoehdot](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/architecture/sandbox.md). Työkopio on erillinen, mutta komennot suoritetaan edelleen isäntäkoneen käyttöoikeuksilla.
- **Sovittimen valinta** `bernstein adapters list` näyttää 55 valittavaa nimeä, myös yleiskäyttöisen `--prompt`-sovittimen.

Täydellinen luettelo löytyy [kyvykkyyssivulta](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/capabilities.md); [ominaisuusmatriisi](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/FEATURE_MATRIX.md) toimii kattavana hakemistona.

Tehtäväpalvelin tukee operaattorin hallitsemaa, tilansa säilyttävää porttia uusien tehtävien varaamiseen; katso [opas](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/claim-admission.md).

Roolien sovitinkäytäntö tukee valinnaista sallittujen sovittimien oletuslistaa rooleille, joita ei ole määritelty erikseen; katso [opas](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/role-adapter-policy.md).

### miltä ajo näyttää
<!-- l10n: en="what a run looks like" hash="sha256:09e9d6914342" -->

Vaiheet, roolit ja riippuvuudet löytyvät tiedostosta [`.bernstein/workflows/audit-evidence-pack.yaml`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/.bernstein/workflows/audit-evidence-pack.yaml). Esikatsele suunnitelmaa arkiston juuressa komennolla `bernstein workflow run audit-evidence-pack --dry-run`.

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

Esimerkissä tehtävän `assemble-pack` rooli on `docs`. Vaihe `validate` sallii vain roolit `qa` ja `security`, joten roolisuodatin rajaa tehtävän pois. [Tuotossopimus](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/artifacts.md) määrittää tuotoksen ja tarkistukset. Lisää esimerkkejä on hakemistossa [`.bernstein/scenarios/`](https://github.com/sipyourdrink-ltd/bernstein/tree/main/.bernstein/scenarios).

Uudelleenyritykset säilyttävät `dispatch_tier`-arvon; tehtävää uudelleen avattaessa tason voi valita erikseen. Katso [suoritustasojen sopimus](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/task-tier-classification.md#retry-and-reopen).

### asennus ja suoritus
<!-- l10n: en="install and run" hash="sha256:2606d7923489" -->

```bash
uv tool install bernstein    # or: pipx install bernstein
bernstein demo               # zero-key local run (4 mock tasks); prints project path & run_id
# Inside the printed demo directory, sign and verify your own receipt offline:
openssl genpkey -algorithm ED25519 -out demo.key && openssl pkey -in demo.key -pubout -out demo.pub
bernstein verify run <run_id> --signing-key-path demo.key
bernstein verify receipt .sdd/runs/<run_id>/run-receipt.json --public-key demo.pub
```

Käynnistä ajo työhaarasta. Bernstein yhdistää tarkistetut muutokset nykyiseen haaraan ja estää muutoksia yhdistävät ajot oletushaarassa. Tarkista muutokset työhaarassa ennen pull requestin avaamista.

pipx, pip, brew, dnf, npm ja Docker käsitellään [asennusoppaassa](https://docs.bernstein.run/en/latest/getting-started/install/); eristetyllä paketilla on oma [air-gap-oppaansa](https://docs.bernstein.run/en/latest/installation/air-gap/). Toiminnan tarkistukset: `doctor --json`, `worktrees list --no-size`, `worktrees sweep`, [doctor](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/doctor.md), [worktrees](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/worktrees.md#task-terminal-lane-sweep), [quarantine](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/declaration-quarantine.md).

[GHCR](https://ghcr.io/sipyourdrink-ltd/bernstein) &middot; [GitHub Codespaces](https://codespaces.new/sipyourdrink-ltd/bernstein?quickstart=1)

<img alt="Simuloidut agentit korjaavat neljä lisättyä virhettä ja käyttäjä tarkistaa kuitin ilman verkkoyhteyttä" src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/demo-run/demo.gif" width="820">

Tallenne, kuitti ja julkinen avain ovat hakemistossa [`docs/assets/demo-run/`](https://github.com/sipyourdrink-ltd/bernstein/tree/main/docs/assets/demo-run). Tämä komento tarkistaa tallennetun ajon ilman verkkoyhteyttä demon avaimella.

```bash
bernstein verify receipt docs/assets/demo-run/run-receipt.json \
    --public-key docs/assets/demo-run/run-receipt.pub.pem
```

`scripts/record_demo.sh` allekirjoittaa kuitin, yhdistää demon ja tarkistuksen tallenteet ja säätää toistonopeutta. Muutetun kuitin tarkistus voi palauttaa tuloksen `2` (`TAMPER DETECTED`).

Molemmat näkymät käyttävät tehtävärajapintaa. Komennon `bernstein live` näkymässä voit vierittää sarakkeita erikseen.

| ![A two-column terminal dashboard - agents with their live logs on the left, the task board on the right - with a full-width activity feed and a cost line underneath](https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/tui-agents.png) | ![A browser dashboard listing sixty-two tasks with eleven running, one of them opened to its working-tree diff](https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/webui-agents-diffs.png) |
|:---:|:---:|
| `BERNSTEIN_SERVER_URL="<task-server-url>"` `bernstein live` — terminaalinäkymä (etätyöntekijäsolmut) | `<task-server-url>/ui/` — käynnissä olevan tehtäväpalvelimen selainkäyttöliittymä, kun GUI-tiedostot on asennettu. `bernstein gui serve` käynnistää erillisen palvelimen nykyisessä työtilassa. |

Vaihda näkymää [puhelimella](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/gui/mobile.md#layout-on-a-phone) avaamalla valikko. Napauta tehtävää nähdäksesi sen edistymisen, lokit tai suoritusjäljen.

Jos palvelin vaatii todennuksen, aseta terminaalille `BERNSTEIN_AUTH_TOKEN` ja anna valtuutettu tunniste selaimen kirjautumisnäkymässä. [GUI authentication](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/gui/index.md#quickstart).

### ajon todistaminen
<!-- l10n: en="prove a run" hash="sha256:19086befa83d" -->

Deterministiikka on täällä ominaisuus, jonka voit tarkistaa, ei asia jota pitäisi uskoa sokeasti. Aja kerran auditointi päällä ja vahvista tallennetut tiedot:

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

Loki kirjoitetaan jokaisella ajolla; alkuperärunko on aina aktiivinen ja saa merkinnän jokaisesta jäljitettävästä vaiheesta, joten lyhyt ajo voi päättyä kelvolliseen, tyhjään runkoon. `bernstein audit verify` tarkistaa ketjun vain silloin, kun ajo käynnistettiin parametrilla `BERNSTEIN_AUDIT=1`, vaatimustenmukaisuusprofiililla tai komennolla `bernstein run --audit`. Valitsin `--audit` kuuluu komentoon `bernstein run`; yllä olevassa `bernstein -g` -muodossa aseta ympäristömuuttuja.

Allekirjoitusavaimella Bernstein allekirjoittaa [ajokuitin](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/deterministic-replay.md#signed-run-receipt-one-file-offline-verification), joka sisältää lokin loppuarvon, mahdollisen alkuperäketjun loppuarvon ja valinnaisen tarkastusvälin. Tarkista allekirjoitus ilman verkkoyhteyttä antamalla `--public-key` ja käyttäjän julkinen Ed25519-avain. Ilman tätä viitettä tarkistetaan vain eheys. Havaitun muutoksen paluukoodi on `2`. Täydellisyyden osoittaminen vaatii myös riippumattoman sinetin lokin loppuarvolle ja tapahtumamäärälle.

Avaa verkkokäyttöliittymässä **Governance** ja tarkista ajokuitti palvelimella valitsemalla **Verify a receipt**. Selain näyttää pelkän eheystarkistuksen tuloksen ja avaimen lähteen. Katso [Governance operator guide](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/governance.md#verifying-a-dropped-receipt).

Julkaistujen artefaktien [50 artiklan todistepaketti](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/compliance.md#article-50-content-credential-evidence-pack) kokoaa valitulta UTC-päivämääräväliltä aiemmin myönnetyt sisällön alkuperätodistukset ja ilmoittaa kattavuuden puutteet. Tarkastaja voi varmentaa ZIP-tiedoston ja sen allekirjoitukset ilman verkkoyhteyttä.

Kokeile [luotettavuuskuittia](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/eval/reliability.md) komennolla `bernstein bench run golden-v1 --reliability 3 --stub-signer --out reliability.json`. Simuloitu sovitin läpäisee jokaisen yrityksen. `pass^3` kertoo kaikilla kolmella yrityksellä onnistuneiden tehtävien osuuden ja `pass@1` vähintään kerran onnistuneiden osuuden. Tarkista tulos paikallisesti komennolla `bernstein bench reliability-verify reliability.json`. Myös alias `bernstein eval --reliability` vaatii valitsimen `--stub-signer`.

Käytä `bernstein govern audit --format json`- tai `--format sarif`-valintaa koneluettaviin tarkistustuloksiin ja `--strict --quiet`-valintaa CI:n hyväksymisehtona. Katso [govern audit](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/governance.md#govern-audit-machine-readable-output-and-ci-gates). `cosai`-todistepaketti sisältää MCP-uhkaluokat 2026-01-08 päivätyn julkaisun kiinnitetystä versiosta ja kertoo jäljellä olevat kattavuuspuutteet.

`bernstein delegation verify RUN` vertaa kuittiketjua lopulliseen ketjun päähän ja hyppyjen määrään, jotka on sinetöity ajon manifestiin auditointiavaimella lasketulla HMAC-tunnisteella. Se havaitsee ketjun loppuosan poistamisen, korvaamisen ja ketjun kasvattamisen sulkemisen jälkeen sekä ilmoituksen uudelleenkirjoittamisen ilman avainta. Ilmoituksen poistaminen jättää ajon keskeneräiseksi (paluukoodi `3`), eikä ajoa koskaan pidetä kelvollisena. Tämä ei havaitse vanhemman aidon tilannekuvan uudelleenkäyttöä eikä suojaa kirjoittajalta, jolla on auditointiavain. Katso [delegoinnin tarkistuksen työnkulku](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/delegation-verify.md).

`self-conformance-bench-v1` mittaa viisi vertailutulospaketin peukalointitestiä allekirjoitetuilla verrokeilla ja offline-toistolla; katso [opas](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/bench-envelope-conformance.md).

### miten se toimii
<!-- l10n: en="how it works" hash="sha256:826a5064ea8c" -->

Jokainen tavoite etenee neljän vaiheen läpi:

1. **Paloittelu (Decompose)**. Hallinta jakaa tavoitteen tehtäviin, joilla on roolit, tiedostot ja valmistumisehdot.
2. **Käynnistys (Spawn)**. Koodausistunto saa yleensä [Git-työpuun](https://git-scm.com/docs/git-worktree). Pelkkiä tuotoksia käsittelevä istunto saa hakemiston.
3. **Vahvistus (Verify)**. Tarkistin tutkii määritetyt ehdot, kuten testien läpäisyn tai vaaditut tiedostot.
4. **Yhdistäminen (Merge)**. Muutokset voi yhdistää kohdehaaraan yhdistämistarkistusten jälkeen. Uudelleenyrityskäytäntö ohjaa epäonnistuneiden tehtävien käsittelyä.

Kun luot alitehtävän REST-rajapinnan kautta, lähetä mukana [`idempotency_key`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/bare-tasks.md#retry-a-subtask-split). Jos vastaus katoaa, käytä uuteen yritykseen samaa arvoa.

Miksi aikatauluttaja on toteutettu puhtaalla Pythonilla ja mitä kompromisseja siihen liittyy: [miksi deterministinen](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/architecture/WHY_DETERMINISTIC.md).

Kustannusseurannan `can_spawn()`-tarkistus palauttaa arvon `False`, kun korjatut kokonaiskulut saavuttavat budjetille asetetun pysäytysrajan tai ylittävät sen, vaikka uusia tokeneita ei olisi raportoitu. Uudelleenkäynnistyksen jälkeen pelkistä tallennetuista tokenimääristä ei voi päätellä tietylle agentin, tehtävän ja mallin yhdistelmälle aiemmin raportoitua tarkkaa kokonaiskustannusta.

Sekä reaaliaikainen budjetin seuranta että `.tokens`-tiedoston lukija käyttävät `gpt-5.4-mini`-mallin omaa hintaa.

Kun samassa prosessissa toimiva työntekijä päättyy itsestään, mallikutsujen kirjanpito tallentaa, onnistuiko vai epäonnistuiko suoritus, ja säilyttää lokin saatavilla olevan loppuosan. [Tarkastele mallikutsun tietuetta](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/cost-optimization.md#cost-monitoring).

### arkipäiväiset komennot
<!-- l10n: en="everyday commands" hash="sha256:2186c7874f96" -->

```bash
cd your-project
bernstein init                    # set goal in bernstein.yaml unless using --from-plan
bernstein -g "Add rate limiting"  # agents spawn, work in parallel, verify, exit
bernstein live                    # watch progress in the TUI dashboard
bernstein run plan.yaml           # multi-stage plan: skip LLM planning, execute directly
bernstein stop                    # graceful shutdown with drain
```

Jos irrotetun SSH-ajon tehtävä päättyy nollasta poikkeavaan paluukoodiin, sekä tehtävä että ajo epäonnistuvat. Tehtävän kuittiin kirjataan paluukoodi, ja myöhemmät tehtävät jäävät odottamaan.

Koko operaattoripinta (PR-automaatio, aikataulut, chat-sillat, autofix-taustaprosessi) löytyy sivulta [operaattorin komennot](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/commands.md). [`bernstein mcp catalog install`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/mcp-catalog.md) varoittaa, jos toisella hallitulla ID:llä on samat käynnistysasetukset ja versio.

`bernstein workflow` ajaa deklaratiivisia YAML DAG -rakenteita, jotka koostuvat agentti-, komento- ja silmukkasolmuista - tukien keskeytyneiden ajojen jatkamista:

```bash
bernstein workflow run idea-to-pr -g "Add JWT auth"   # prints run_id
bernstein workflow resume <run_id> -g "Add JWT auth" # picks up at the first non-completed node
```

Suorat workflow-komennot tallentavat tarkistuspisteet nykyisen työhakemiston alle hakemistoon `runs/<run_id>/`. Jatkettaessa tarkistetaan alkuperäisen manifestin tiiviste. Jos tavoitteen tiiviste on tallennettu, anna täsmälleen alkuperäinen `-g`-arvo myös `-m`-valintaa käytettäessä. Voit jättää `-g`-valinnan pois, jos alkuperäinen tavoite oli tyhjä tai jos vanhan ajon jäljellä olevista agentin kehotteista mikään ei voi käyttää merkintää `{goal}`. Katso [workflow-manifestit](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/workflows.md). Siivoussolmut voivat asettaa arvon `always_run: true` suoritettavaksi komento- tai jakeluvirheen jälkeen muuttamatta keskeytettyä ajoa onnistuneeksi (agentin valmistumisen portitusta seurataan tiketissä [#6639](https://github.com/sipyourdrink-ltd/bernstein/issues/6639)).

Komentosilmukka jatkuu viimeisestä tarkistuspisteestä alkuperäisen iteraatiorajan puitteissa. Jos komento on voitu suorittaa tai ehto tarkistaa ilman tallennettua tulosta, ajon jatkaminen keskeytyy. Jatkaminen keskeytyy myös, jos tarkistuspiste puuttuu ja silmukka on voinut jo alkaa. Tarkista vaikutukset ennen uuden ajon aloittamista.

`bernstein compliance controls` näyttää kunkin kontrollin testikokoelmat ja viimeisimmän täydellisen mittauksen, jos sellainen on saatavilla. [Vertailutestien kattavuus](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/compliance/regulator-mapped-packs.md#cli-inspection)

Koodihygieniaportit: `bernstein readme-l10n verify` hylkää PR:n, jonka käännetyt README-tiedostot poikkeavat englanninkielisestä lähteestä (nimetten vanhentuneen osion), ja `bernstein readme-l10n sync` päivittää sidokset englanninkielisten muokkausten jälkeen. Katso [readme-l10n](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/playbooks/readme-l10n.md).

### tuetut agentit
<!-- l10n: en="supported agents" hash="sha256:a8145514c9c1" -->

Claude Code, Codex CLI, Gemini CLI, GitHub Copilot CLI, Cursor, Aider, Goose, Muse Code, OpenAI Agents SDK, Amp, Cody, Continue, Devin Terminal, Junie, Kilo, Kiro, AWS Q Developer, Ollama, OpenCode, OpenHands, Open Interpreter, gptme, Plandex, AIChat, Letta Code, Qwen ja muita. [Sovitinindeksi](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/adapters/index.md) sisältää asennuskomennot 30 agentille. `bernstein integrations list` luettelee kaikki 57 kytkettyä integraatiota tiedostosta `src/bernstein/adapters/registry.py`, joka on ainoa totuuden lähde. 55 niistä on valittavia agenttisovittimia; kaksi muuta riviä ovat testivastine `mock` ja päätepisteprofiili `self-hosted-endpoints`. Kaikki muut työkalut, joissa on `--prompt`-valitsin, toimivat yleisen kääreen kautta. `bernstein adapters list` → `Selectable CLI agent adapter names: 55` (`generic`; `agy` = `antigravity`).

Yhdistä paikallisia ja pilvimalleja samassa ajossa. `bernstein integrations list --installed` luettelee sovittimet, joiden ohjelmat löytyvät hakupolusta `PATH`.

Valitse Codexissa tililläsi käytettävissä oleva malli valitsimella `--model`. Kun Codex-tehtävä on valmis, Bernstein voi lukea tokenien määrät istunnon lokista.

Aiderissa tehtävän kentässä `owned_files` luetellut olemassa olevat tiedostot avataan muokattaviksi ilman vahvistusta.

### etusivun lisäksi
<!-- l10n: en="beyond the front page" hash="sha256:4b28e430895b" -->

Kaikki syvällisempi materiaali löytyy [dokumentaatiosivustolta](https://docs.bernstein.run/):

| sivu | aihealue |
|---|---|
| [capabilities](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/capabilities.md) | koko ominaisuuslista: MCP-palvelintila, allekirjoitetut agenttikortit, hiekkalaatikkotaustat, artefaktinielut, sääntelykartoitukset |
| [Agent Manifest export](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/agent-manifest.md) | `bernstein manifest export-agent` · `composition-only` · `0.2` COSE · `agent-manifest==0.15.0` |
| [`bernstein_create_task`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/bare-tasks.md) | `POST /api/v1/tasks` → `bernstein_claim` → `bernstein_complete` |
| [MCP-palvelin](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/mcp/server.md) | paikallinen stdio ja ylläpitäjän isännöimä Streamable HTTP MCP-versiolle `2026-07-28` ja vanhemmille asiakkaille; kuittien tarkistus vain luku -tilassa osoitteessa `mcp.bernstein.run`; kysymykset tietovarastosta [DeepWikin](https://deepwiki.com/sipyourdrink-ltd/bernstein) kautta |
| [who this is for](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/use-cases.md) | missä arvo syntyy ja milloin Bernstein ei ole oikea työkalu |
| [workflows](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/workflow-manifests.md) | deklaratiiviset YAML DAG -rakenteet agentti- / komento- / silmukkasolmuista |
| [web UI](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/gui/index.md) | selainpohjainen hallintapaneeli samalla rajapinnalla kuin TUI (tehtävien luonti ja tarkastelu) |
| [klusterin työntekijäsolmujen tila](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/cluster-mode.md#worker-health-telemetry) (`bernstein worker`) | Solmu ei ota uusia tehtäviä, kun vapaa levytila, muistinkäyttö tai verkon viive ylittää asetetut rajat tai alittaa vähimmäisarvon. |
| [Prometheus ja Grafana](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/observability-overview.md#prometheus--grafana-wiring) | Kerää mittarit `/metrics`-päätepisteestä ja tuo koontinäyttö, josta näet minuutissa käsiteltyjen tehtävien määrän, aktiiviset agentit, jonon pituuden ja kustannukset. |
| [datasources](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/datasources.md) | vain luku -kyselykuitit sekä kyselyajuri, joka sitoo jokaisen tuloksen vastaavaan skeematilannevedokseen |
| [agent catalogs](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/agent-catalogs.md) | osoita roolit sisäänrakennettujen mallien ulkopuolisiin agenttimäärityksiin — yleiseen YAML/SKILL.md-hakemistoon tai Claude Coden lisäosarakenteeseen |
| [security](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/security.md) | tulostaulu, sumea testaus (fuzzing), koventaminen |
| [architecture](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/architecture/ARCHITECTURE.md) | miten järjestelmä toimii konepellin alla |
| [`bernstein compaction log`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/context-compaction.md) | kirjaa ennakoivan tiivistyksen säästöt vasta, kun tehtäväpalvelin vahvistaa uuden kuvauksen |
| [Kootut maininnat](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/mentions.md) | Hakemistot, uutiskirjeet ja viittaukset |
| [A2A JSON-RPC](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/a2a-server.md) | erikseen käyttöön otettava A2A 1.0 -tehtävärajapinta, joka säilyttää 0.3-yhteensopivuuden |

### miksi tämä nimi?
<!-- l10n: en="why the name?" hash="sha256:e9839a1c718d" -->

Bernstein on nimetty yhdysvaltalaisen kapellimestarin ja säveltäjän Leonard Bernsteinin mukaan. Projektin orkestroija hallitsee AI-agenttien ryhmää samaan tapaan kuin Bernstein johti New Yorkin filharmonikkoja: jokainen soittaja ajallaan, partituuri deterministinen, kapellimestari vastuussa lopputuloksesta. Kapellimestarivertaus kuvaa Bernsteinin kykyä orkestroida agenttien tehtäviä, joiden tuloksena syntyy koodia, tutkimusraportteja tai tietoaineistoja.

Bernstein sai alkunsa deterministisena kehyksenä, joka estää epädeterministiset yhdistämiset ja todentamattoman tilan rinnakkaisten koodausagenttien välillä. Apache-2.0. Julkaisut ja dokumentaatio: [bernstein.run](https://bernstein.run).

### suosittelemme
<!-- l10n: en="we recommend" hash="sha256:d69a390ecaf2" -->

<a href="https://trace.agentrust-io.com/#gh-light-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-trace-light.svg?v=editorial-2#gh-light-mode-only" width="173" height="20" alt="Bernstein recommends TRACE"></a><a href="https://trace.agentrust-io.com/#gh-dark-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-trace-dark.svg?v=editorial-2#gh-dark-mode-only" width="173" height="20" alt="Bernstein recommends TRACE"></a>
<a href="https://agentrust-io.com/#gh-light-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-agentrust-light.svg?v=editorial-2#gh-light-mode-only" width="191" height="20" alt="Bernstein recommends AgenTrust"></a><a href="https://agentrust-io.com/#gh-dark-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-agentrust-dark.svg?v=editorial-2#gh-dark-mode-only" width="191" height="20" alt="Bernstein recommends AgenTrust"></a>
<a href="https://claude.com/#gh-light-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-claude-light.svg?v=editorial-2#gh-light-mode-only" width="173" height="20" alt="Bernstein recommends Claude"></a><a href="https://claude.com/#gh-dark-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-claude-dark.svg?v=editorial-2#gh-dark-mode-only" width="173" height="20" alt="Bernstein recommends Claude"></a>

### osallistuminen, tuki, lisenssi
<!-- l10n: en="contributing, support, license" hash="sha256:cb937af4a6cc" -->

Pull requestit ovat tervetulleita; [CONTRIBUTING.md](https://github.com/sipyourdrink-ltd/bernstein/blob/main/CONTRIBUTING.md) sisältää asennus- ja koodityyliohjeet. Tietoturvailmoitukset tehdään tiedoston [SECURITY.md](https://github.com/sipyourdrink-ltd/bernstein/blob/main/SECURITY.md) kautta. Yhteys: [forte@bernstein.run](mailto:forte@bernstein.run).

Viittausmetatiedot löytyvät tiedostosta [CITATION.cff](https://github.com/sipyourdrink-ltd/bernstein/blob/main/CITATION.cff). Lisenssi: [Apache-2.0](https://github.com/sipyourdrink-ltd/bernstein/blob/main/LICENSE); projektin nimi on suojattu erikseen dokumentissa [TRADEMARKS.md](https://github.com/sipyourdrink-ltd/bernstein/blob/main/TRADEMARKS.md).

---

[Alex Chernysh](https://alexchernysh.com) &middot; [GitHub](https://github.com/chernistry) &middot; [X](https://x.com/alex_chernysh) &middot; [bernstein.run](https://bernstein.run) &middot; [task notifications](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/notifications.md#role-task-subscriptions-sse)

<!-- mcp-name: io.github.sipyourdrink-ltd/bernstein -->
