<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/readme-banner-dark.webp">
  <img alt="Bernstein: An open-source governance layer for AI agents. Chords: Gm9, C13(♭9), Fmaj9/A, F6/9." src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/readme-banner-light.webp" width="820">
</picture>

<br>

> *"To achieve great things, two things are needed: a plan and not quite enough time."* - [attributed to](https://quoteinvestigator.com/2020/08/19/plan-time/) Leonard Bernstein (listen to the maestro [here](https://patefona.com/), completely free)

### опенсорсний governance-шар для AI-агентів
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

> **Статус: бета.** Bernstein підтримує один розробник. Мінорні випуски можуть змінювати інтерфейси. Зафіксуйте потрібну версію. [Повідомити про регресію](https://github.com/sipyourdrink-ltd/bernstein/issues).

Bernstein — опенсорсний governance-шар для AI-агентів. Працює на policy as code: ти пишеш політику — хто що може робити, що потребує погодження, що має фіксуватися — а Bernstein застосовує її і формує запис, який можна перевірити. Детермінований планувальник — без моделі в циклі координації — запускає агентів паралельно, перевіряє результат на гейтах і записує кожен крок, тож запуск можна верифікувати постфактум, офлайн, лише за артефактами. CLI-агенти для коду працюють з коробки (Claude Code, Codex, Gemini CLI), і той самий шар говернить будь-яке агентне навантаження: результатом може бути диф, дослідницький звіт, датасет або пакет аудиторських свідчень. Профіль установки для air-gap у комплекті. Apache-2.0.

### короткий огляд
<!-- l10n: en="at a glance" hash="sha256:72692977a163" -->

Планувальник можна запускати локально й зберігати журнал у себе.

- **Жодних LLM у циклі координації.** Планувальник на Python визначає готові завдання за планом та їхнім поточним станом.
- **Свідчення апаратного ключа.** Офлайн-перевірки володіння PIV та схвалень FIDO2 використовують спільний протокол квитанцій із закріпленою довірою та явним часом. Володіння токеном не підвищує рівні довіри TRACE. [Свідчення апаратного ключа](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/hardware-key-evidence.md).
- **Перевірка постфактум.** Перевірка відтворення повідомляє про першу знайдену розбіжність у журналі. Установіть `BERNSTEIN_AUDIT=1` для додаткового журналу аудиту з ланцюжком HMAC.
- **Робочі простори сеансів** Типово група із завданнями програмування отримує робоче дерево Git. Група лише з артефактами отримує каталог у `.sdd/workspaces/`. Якщо вимкнути робочі дерева, сеанси матимуть спільну робочу копію. Див. [варіанти ізоляції](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/architecture/sandbox.md). Робочу копію відокремлено, але команди й далі виконуються з правами хоста.
- **Вибір адаптера** `bernstein adapters list` показує 55 доступних назв, зокрема обгортку `--prompt`.

Повний список наведено на [сторінці можливостей](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/capabilities.md); [матриця функцій](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/FEATURE_MATRIX.md) є вичерпним покажчиком.

Сервер завдань підтримує операторський контроль видачі нових завдань зі збереженням стану; див. [посібник](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/claim-admission.md).

У політиці адаптерів можна задати типовий список дозволених адаптерів для ролей, не вказаних окремо; див. [посібник](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/role-adapter-policy.md).

### як виглядає запуск
<!-- l10n: en="what a run looks like" hash="sha256:09e9d6914342" -->

Етапи, ролі й залежності описано в [`.bernstein/workflows/audit-evidence-pack.yaml`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/.bernstein/workflows/audit-evidence-pack.yaml). Щоб переглянути план, виконайте `bernstein workflow run audit-evidence-pack --dry-run` у корені репозиторію.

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

У цьому уривку завдання `assemble-pack` має роль `docs`. Етап `validate` дозволяє лише `qa` і `security`, тож фільтр ролей відсіює це завдання. [Контракт артефакту](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/artifacts.md) визначає результат і перевірки. Інші приклади є в [`.bernstein/scenarios/`](https://github.com/sipyourdrink-ltd/bernstein/tree/main/.bernstein/scenarios).

Повторні спроби зберігають `dispatch_tier`; під час повторного відкриття завдання можна явно вибрати рівень. Див. [контракт рівнів виконання](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/task-tier-classification.md#retry-and-reopen).

### встановлення й запуск
<!-- l10n: en="install and run" hash="sha256:2606d7923489" -->

```bash
uv tool install bernstein    # or: pipx install bernstein
bernstein demo               # zero-key local run (4 mock tasks); prints project path & run_id
# Inside the printed demo directory, sign and verify your own receipt offline:
openssl genpkey -algorithm ED25519 -out demo.key && openssl pkey -in demo.key -pubout -out demo.pub
bernstein verify run <run_id> --signing-key-path demo.key
bernstein verify receipt .sdd/runs/<run_id>/run-receipt.json --public-key demo.pub
```

Запускайте завдання з робочої гілки. Bernstein зливає перевірені зміни з поточною гілкою. У гілці за замовчуванням він зупиняє запуски, які можуть призвести до злиття. Перегляньте зміни в робочій гілці перед створенням pull request.

pipx, pip, brew, dnf, npm та Docker описані в [посібнику зі встановлення](https://docs.bernstein.run/en/latest/getting-started/install/); ізольований wheelhouse має власний [посібник з air-gap](https://docs.bernstein.run/en/latest/installation/air-gap/). Операційні перевірки: `doctor --json`, `worktrees list --no-size`, `worktrees sweep`, [doctor](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/doctor.md), [worktrees](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/worktrees.md#task-terminal-lane-sweep), [quarantine](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/declaration-quarantine.md).

[GHCR](https://ghcr.io/sipyourdrink-ltd/bernstein) &middot; [GitHub Codespaces](https://codespaces.new/sipyourdrink-ltd/bernstein?quickstart=1)

<img alt="Імітатори агентів виправляють чотири навмисно додані помилки, а оператор перевіряє квитанцію без мережі" src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/demo-run/demo.gif" width="820">

Запис, квитанція й відкритий ключ містяться в [`docs/assets/demo-run/`](https://github.com/sipyourdrink-ltd/bernstein/tree/main/docs/assets/demo-run). Ця команда перевіряє записаний запуск без мережі за допомогою демонстраційного ключа.

```bash
bernstein verify receipt docs/assets/demo-run/run-receipt.json \
    --public-key docs/assets/demo-run/run-receipt.pub.pem
```

`scripts/record_demo.sh` підписує квитанцію, об’єднує записи демонстрації та перевірки й налаштовує швидкість відтворення. Перевірка зміненої квитанції може повернути `2` (`TAMPER DETECTED`).

Обидві панелі читають дані з API завдань. У `bernstein live` стовпці прокручуються незалежно.

| ![A two-column terminal dashboard - agents with their live logs on the left, the task board on the right - with a full-width activity feed and a cost line underneath](https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/tui-agents.png) | ![A browser dashboard listing sixty-two tasks with eleven running, one of them opened to its working-tree diff](https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/webui-agents-diffs.png) |
|:---:|:---:|
| `BERNSTEIN_SERVER_URL="<task-server-url>"` `bernstein live` — панель у терміналі (віддалені робочі вузли) | `<task-server-url>/ui/` — панель у браузері вже запущеного сервера завдань, якщо встановлено файли GUI. `bernstein gui serve` запускає окремий сервер у поточному робочому каталозі. |

На [телефоні](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/gui/mobile.md#layout-on-a-phone) перемикайтеся між розділами через меню. Торкніться завдання, щоб переглянути перебіг роботи, журнали або трасування.

Якщо сервер вимагає автентифікацію, задайте `BERNSTEIN_AUTH_TOKEN` для термінала й введіть дозволений токен на екрані входу в браузері. [GUI authentication](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/gui/index.md#quickstart).

### підтвердження виконання
<!-- l10n: en="prove a run" hash="sha256:19086befa83d" -->

Детермінізм тут — це властивість, яку ви перевіряєте, а не те, що приймається на віру. Запустіть один раз з увімкненим аудитом, а потім перевірте збережені записи:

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

Журнал записується під час кожного запуску; хребет походження завжди активний і додає запис для кожного кроку з історією походження, тому коротке виконання може завершитися дійсним, порожнім хребтом. `bernstein audit verify` перевіряє ланцюг лише тоді, коли запуск було ініційовано з `BERNSTEIN_AUDIT=1`, пресетом відповідності або `bernstein run --audit`. Прапорець `--audit` належить команді `bernstein run`; у формі `bernstein -g` вище встановіть змінну середовища.

За наявності ключа Bernstein підписує [квитанцію запуску](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/deterministic-replay.md#signed-run-receipt-one-file-offline-verification) з кінцевим значенням журналу, кінцем ланцюжка походження за його наявності й необов’язковим діапазоном аудиту. Перевірте підпис без мережі за допомогою `--public-key` та відкритого ключа Ed25519 оператора. Без зазначеного ключа перевіряється лише цілісність. Якщо виявлено підміну, команда повертає `2`. Доказ повноти також потребує незалежної печатки кінцевого значення журналу та кількості подій.

У вебінтерфейсі відкрийте **Governance** і виберіть **Verify a receipt**, щоб перевірити квитанцію виконання на сервері. Браузер показує результат перевірки лише цілісності й джерело ключа. Див. [Governance operator guide](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/governance.md#verifying-a-dropped-receipt).

Для опублікованих артефактів [пакет доказів за статтею 50](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/compliance.md#article-50-content-credential-evidence-pack) збирає раніше видані посвідчення походження вмісту за вказаний діапазон дат у UTC і показує прогалини в покритті. Аудитор може перевірити ZIP-архів та його підписи без підключення до мережі.

Створіть [квитанцію надійності](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/eval/reliability.md) командою `bernstein bench run golden-v1 --reliability 3 --stub-signer --out reliability.json`. Імітатор успішно проходить кожну спробу. `pass^3` показує частку завдань із трьома успішними спробами, а `pass@1` — частку завдань принаймні з однією. Перевірте результат без мережі командою `bernstein bench reliability-verify reliability.json`. Псевдонім `bernstein eval --reliability` також потребує `--stub-signer`.

Для машинозчитуваних результатів перевірок використовуйте `bernstein govern audit --format json` або `--format sarif`, а для перевірки в CI — `--strict --quiet`. Докладніше: [govern audit](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/governance.md#govern-audit-machine-readable-output-and-ci-gates). Пакет доказів `cosai` містить класи загроз MCP із зафіксованої версії документа від 2026-01-08 і вказує на решту прогалин у покритті.

`bernstein delegation verify RUN` порівнює ланцюжок квитанцій із кінцевим хешем і кількістю переходів, запечатаними в маніфесті запуску за допомогою HMAC із ключем аудиту. Перевірка виявляє видалення хвоста, підміну й нарощування ланцюжка після закриття, зокрема переписування оголошення без ключа. Видалення оголошення залишає запуск незавершеним (код виходу `3`), і він ніколи не вважається дійсним. Це не виявляє повторного пред’явлення старішого справжнього знімка й не захищає від автора запису, який володіє ключем аудиту. Див. [порядок перевірки делегування](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/delegation-verify.md).

`self-conformance-bench-v1` вимірює п’ять перевірок підміни пакета результатів із підписаними контрольними зразками та офлайн-відтворенням; див. [посібник](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/bench-envelope-conformance.md).

### як це працює
<!-- l10n: en="how it works" hash="sha256:826a5064ea8c" -->

Кожна мета проходить чотири етапи:

1. **Декомпозиція (Decompose)**. Менеджер розбиває ціль на завдання з ролями, файлами й умовами завершення.
2. **Запуск (Spawn)**. Сеанс роботи з кодом зазвичай отримує [робоче дерево Git](https://git-scm.com/docs/git-worktree). Сеанс лише з артефактами отримує каталог.
3. **Верифікація (Verify)**. Перевіряються налаштовані умови, зокрема проходження тестів або наявність потрібних файлів.
4. **Злиття (Merge)**. Після перевірок злиття зміни можуть потрапити до цільової гілки. У разі збоїв діють правила повторних спроб.

Створюючи підзавдання через REST, передайте [`idempotency_key`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/bare-tasks.md#retry-a-subtask-split). Якщо відповідь загубиться, повторіть запит із тим самим ключем.

Чому планувальник написаний чистою мовою Python і на які компроміси це спирається: [чому детермінізм](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/architecture/WHY_DETERMINISTIC.md).

Перевірка `can_spawn()` у модулі обліку витрат повертає `False`, коли сукупні витрати після коригування досягають заданого порога зупинки за бюджетом або перевищують його, навіть якщо про нові токени не повідомляли. Після перезапуску самих лише збережених лічильників токенів недостатньо, щоб відновити точну суму витрат, раніше зазначену для конкретної комбінації агента, завдання й моделі.

Під час відстеження бюджету в реальному часі та читання `.tokens` застосовується окремий тариф моделі `gpt-5.4-mini`.

Коли виконавець, що працює в тому самому процесі, самостійно завершує роботу, реєстр викликів моделі фіксує успіх чи збій і зберігає доступну кінцеву частину журналу виконавця. [Переглянути запис про виклик моделі](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/cost-optimization.md#cost-monitoring).

### повсякденні команди
<!-- l10n: en="everyday commands" hash="sha256:2186c7874f96" -->

```bash
cd your-project
bernstein init                    # set goal in bernstein.yaml unless using --from-plan
bernstein -g "Add rate limiting"  # agents spawn, work in parallel, verify, exit
bernstein live                    # watch progress in the TUI dashboard
bernstein run plan.yaml           # multi-stage plan: skip LLM planning, execute directly
bernstein stop                    # graceful shutdown with drain
```

Якщо завдання у від’єднаному запуску SSH завершується з ненульовим кодом виходу, і завдання, і весь запуск позначаються як невдалі. Код виходу зберігається у квитанції завдання, а наступні завдання залишаються в очікуванні.

Повний набір інструментів оператора (автоматизація PR, розклади, чат-мости, демон автофіксу) описано в [командах оператора](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/commands.md). [`bernstein mcp catalog install`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/mcp-catalog.md) попереджає, якщо інший керований ID має ті самі параметри запуску та версію.

`bernstein workflow` виконує декларативні YAML DAG із вузлів agent / command / loop — з підтримкою відновлення перерваних запусків:

```bash
bernstein workflow run idea-to-pr -g "Add JWT auth"   # prints run_id
bernstein workflow resume <run_id> -g "Add JWT auth" # picks up at the first non-completed node
```

Прямі команди workflow зберігають контрольні точки в `runs/<run_id>/` відносно поточного робочого каталогу. Під час відновлення перевіряється хеш початкового маніфесту. Якщо хеш цілі записано, передайте точне початкове значення `-g`, зокрема й з `-m`. Можна опустити `-g`, якщо початкова ціль була порожньою або якщо в старому запуску жоден із решти промптів агента не може використати `{goal}`. Дивіться [маніфести workflow](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/workflows.md). Вузли очищення можуть задавати `always_run: true`, щоб виконуватися після збою команди або диспетчеризації, не перетворюючи перерваний запуск на успішний (гейтинг завершення агента відстежується в [#6639](https://github.com/sipyourdrink-ltd/bernstein/issues/6639)).

Цикл команд відновлюється з останньої контрольної точки в межах початкового ліміту ітерацій. Якщо команду могли виконати або умову перевірити, але результат не збережено, відновлення зупиняється. Якщо цикл уже міг початися, відсутність контрольної точки також зупиняє відновлення. Перед новим запуском перевірте наслідки виконання.

`bernstein compliance controls` показує набори тестів для кожного контролю та останній повний результат вимірювання, якщо він є. [Покриття тестами](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/compliance/regulator-mapped-packs.md#cli-inspection)

Гейти гігієни репозиторію: `bernstein readme-l10n verify` блокує PR, перекладені README якого відстали від англійського оригіналу (називаючи застарілий розділ), а `bernstein readme-l10n sync` оновлює зв'язки після змін в англійському тексті. Дивіться [readme-l10n](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/playbooks/readme-l10n.md).

### підтримувані агенти
<!-- l10n: en="supported agents" hash="sha256:a8145514c9c1" -->

Claude Code, Codex CLI, Gemini CLI, GitHub Copilot CLI, Cursor, Aider, Goose, Muse Code, OpenAI Agents SDK, Amp, Cody, Continue, Devin Terminal, Junie, Kilo, Kiro, AWS Q Developer, Ollama, OpenCode, OpenHands, Open Interpreter, gptme, Plandex, AIChat, Letta Code, Qwen та інші. [Індекс адаптерів](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/adapters/index.md) містить команди встановлення для 30 з них. Команда `bernstein integrations list` перелічує всі 57 підключені інтеграції з файлу `src/bernstein/adapters/registry.py`, єдиного джерела істини. 55 з них — це доступні для вибору адаптери агентів; інші два рядки — тестова заглушка `mock` та профіль кінцевих точок `self-hosted-endpoints`. Будь-який інший інструмент із прапорцем `--prompt` працює через універсальну обгортку. `bernstein adapters list` → `Selectable CLI agent adapter names: 55` (`generic`; `agy` = `antigravity`).

Поєднуйте локальні й хмарні моделі в одному запуску. `bernstein integrations list --installed` показує адаптери, виконувані файли яких є в `PATH`.

У Codex виберіть доступну для вашого облікового запису модель за допомогою `--model`. Після завершення завдання Codex Bernstein може відновити кількість токенів із журналу сеансу.

В Aider наявні файли, які завдання вказує в `owned_files`, відкриваються для редагування без запиту на підтвердження.

### за межами головної сторінки
<!-- l10n: en="beyond the front page" hash="sha256:4b28e430895b" -->

Усі докладні відомості розміщено на [сайті документації](https://docs.bernstein.run/):

| сторінка | що вона охоплює |
|---|---|
| [capabilities](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/capabilities.md) | повний список можливостей: режим MCP-сервера, підписані картки агентів, бекенди пісочниці, приймачі артефактів, регуляторна відповідність |
| [Agent Manifest export](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/agent-manifest.md) | `bernstein manifest export-agent` · `composition-only` · `0.2` COSE · `agent-manifest==0.15.0` |
| [`bernstein_create_task`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/bare-tasks.md) | `POST /api/v1/tasks` → `bernstein_claim` → `bernstein_complete` |
| [MCP-сервер](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/mcp/server.md) | локальний stdio та Streamable HTTP у розгортанні оператора для MCP `2026-07-28` і старих клієнтів; перевірка квитанцій лише для читання на `mcp.bernstein.run`; питання про репозиторій через [DeepWiki](https://deepwiki.com/sipyourdrink-ltd/bernstein) |
| [who this is for](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/use-cases.md) | де виникає цінність і коли Bernstein не є потрібним інструментом |
| [workflows](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/workflow-manifests.md) | декларативні YAML DAG із вузлів agent / command / loop |
| [web UI](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/gui/index.md) | браузерна панель на тому ж API, який використовує TUI (створення й перегляд завдань) |
| [стан робочих вузлів кластера](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/cluster-mode.md#worker-health-telemetry) (`bernstein worker`) | Вузол припиняє брати нові завдання, доки обсяг вільного місця на диску, використання пам’яті чи затримка мережі виходять за встановлені межі. |
| [Prometheus і Grafana](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/observability-overview.md#prometheus--grafana-wiring) | Налаштуйте збір метрик із `/metrics` та імпортуйте панель, що показує кількість оброблених завдань за хвилину, активних агентів, довжину черги й витрати. |
| [datasources](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/datasources.md) | квитанції запитів тільки для читання, а також драйвер запитів, який зв'язує кожен результат зі знімком схеми |
| [agent catalogs](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/agent-catalogs.md) | спрямовуйте ролі на визначення агентів за межами вбудованих шаблонів — загальний каталог YAML/SKILL.md або дерево плагінів Claude Code |
| [security](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/security.md) | картка оцінки (scorecard), фазинг, посилення захисту |
| [architecture](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/architecture/ARCHITECTURE.md) | як система влаштована зсередини |
| [`bernstein compaction log`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/context-compaction.md) | записує економію від випереджального стиснення лише після підтвердження нового опису сервером завдань |
| [Згадки про проєкт](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/mentions.md) | Каталоги, розсилки й цитування |
| [A2A JSON-RPC](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/a2a-server.md) | інтерфейс завдань A2A 1.0, що вмикається за бажанням, зі збереженням сумісності з 0.3 |

### чому саме така назва?
<!-- l10n: en="why the name?" hash="sha256:e9839a1c718d" -->

Bernstein названо на честь Леонарда Бернстайна, американського диригента та композитора. Оркестратор проєкту керує командою AI-агентів так само, як Бернстайн керував Нью-Йоркським філармонічним: кожен виконавець вступає вчасно, партитура детермінована, диригент відповідає за підсумковий результат. Метафора диригента описує здатність Bernstein оркеструвати агентні завдання, результатом яких можуть бути код, дослідницькі звіти або набори даних.

Bernstein створювався як детермінований шар керування, щоб усунути недетерміновані злиття та неперевірюваний стан під час паралельної роботи кодових агентів. Apache-2.0. Релізи та документація: [bernstein.run](https://bernstein.run).

### рекомендуємо
<!-- l10n: en="we recommend" hash="sha256:d69a390ecaf2" -->

<a href="https://trace.agentrust-io.com/#gh-light-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-trace-light.svg?v=editorial-2#gh-light-mode-only" width="173" height="20" alt="Bernstein recommends TRACE"></a><a href="https://trace.agentrust-io.com/#gh-dark-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-trace-dark.svg?v=editorial-2#gh-dark-mode-only" width="173" height="20" alt="Bernstein recommends TRACE"></a>
<a href="https://agentrust-io.com/#gh-light-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-agentrust-light.svg?v=editorial-2#gh-light-mode-only" width="191" height="20" alt="Bernstein recommends AgenTrust"></a><a href="https://agentrust-io.com/#gh-dark-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-agentrust-dark.svg?v=editorial-2#gh-dark-mode-only" width="191" height="20" alt="Bernstein recommends AgenTrust"></a>
<a href="https://claude.com/#gh-light-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-claude-light.svg?v=editorial-2#gh-light-mode-only" width="173" height="20" alt="Bernstein recommends Claude"></a><a href="https://claude.com/#gh-dark-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-claude-dark.svg?v=editorial-2#gh-dark-mode-only" width="173" height="20" alt="Bernstein recommends Claude"></a>

### участь, підтримка, ліцензія
<!-- l10n: en="contributing, support, license" hash="sha256:cb937af4a6cc" -->

Запрошуємо створювати PR; файл [CONTRIBUTING.md](https://github.com/sipyourdrink-ltd/bernstein/blob/main/CONTRIBUTING.md) містить правила налаштування та стилю коду. Повідомлення про вразливості приймаються через [SECURITY.md](https://github.com/sipyourdrink-ltd/bernstein/blob/main/SECURITY.md). Контакт: [forte@bernstein.run](mailto:forte@bernstein.run).

Метадані для цитування містяться в [CITATION.cff](https://github.com/sipyourdrink-ltd/bernstein/blob/main/CITATION.cff). Ліцензія: [Apache-2.0](https://github.com/sipyourdrink-ltd/bernstein/blob/main/LICENSE); назва проєкту захищена окремо в [TRADEMARKS.md](https://github.com/sipyourdrink-ltd/bernstein/blob/main/TRADEMARKS.md).

---

[Alex Chernysh](https://alexchernysh.com) &middot; [GitHub](https://github.com/chernistry) &middot; [X](https://x.com/alex_chernysh) &middot; [bernstein.run](https://bernstein.run) &middot; [task notifications](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/notifications.md#role-task-subscriptions-sse)

<!-- mcp-name: io.github.sipyourdrink-ltd/bernstein -->
