<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/readme-banner-dark.webp">
  <img alt="Bernstein: An open-source governance layer for AI agents. Chords: Gm9, C13(♭9), Fmaj9/A, F6/9." src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/readme-banner-light.webp" width="820">
</picture>

<br>

> *"To achieve great things, two things are needed: a plan and not quite enough time."* - [attributed to](https://quoteinvestigator.com/2020/08/19/plan-time/) Leonard Bernstein (listen to the maestro [here](https://patefona.com/), completely free)

### опенсорсный governance-слой для AI-агентов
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

> **Статус: beta.** Bernstein поддерживает один разработчик. Минорные выпуски могут менять интерфейсы. Зафиксируйте используемую версию. [Сообщить о регрессии](https://github.com/sipyourdrink-ltd/bernstein/issues).

Bernstein — опенсорсный governance-слой для AI-агентов. Работает на policy as code: ты описываешь политику — кто что может делать, что требует подтверждения, что должно фиксироваться — а Bernstein применяет её и формирует проверяемую запись. Детерминированный планировщик — в цикле координации нет модели — гоняет агентов параллельно, проверяет результат на гейтах и записывает каждый шаг, так что прогон можно верифицировать постфактум, офлайн, по одним лишь артефактам. CLI-агенты для кода работают из коробки (Claude Code, Codex, Gemini CLI), и тот же слой говернит любую агентную нагрузку: результатом может быть дифф, исследовательский отчёт, датасет или пакет аудиторских свидетельств. Профиль установки для air-gap в комплекте. Apache-2.0.

### коротко
<!-- l10n: en="at a glance" hash="sha256:72692977a163" -->

Планировщик можно запускать локально и хранить журнал у себя.

- **В цикле координации нет LLM.** Планировщик на Python определяет готовые задачи по плану и текущему состоянию задач.
- **Свидетельства аппаратного ключа.** Офлайн-проверки владения PIV и одобрений FIDO2 используют общий протокол квитанций с закреплённым доверием и явным временем. Владение токеном не повышает уровни доверия TRACE. [Свидетельства аппаратного ключа](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/hardware-key-evidence.md).
- **Проверяемо постфактум.** Проверка воспроизведения сообщает о первом найденном расхождении в журнале. Установите `BERNSTEIN_AUDIT=1` для дополнительного журнала аудита с цепочкой HMAC.
- **Рабочие области сеансов** По умолчанию группа задач с изменениями кода получает рабочее дерево Git. Группа только с артефактами получает каталог в `.sdd/workspaces/`. При отключении рабочих деревьев сеансы используют общую копию. См. [варианты изоляции](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/architecture/sandbox.md). Рабочая копия отделена, но команды по-прежнему выполняются с правами хоста.
- **Выбор адаптера** `bernstein adapters list` выводит 55 доступных имён, включая обёртку `--prompt`.

Полный список — на [странице возможностей](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/capabilities.md); [матрица возможностей](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/FEATURE_MATRIX.md) — исчерпывающий индекс.

Сервер задач поддерживает операторский контроль выдачи новых задач с сохранением состояния; см. [руководство](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/claim-admission.md).

В политике адаптеров можно задать список разрешённых адаптеров по умолчанию для ролей, не указанных отдельно; см. [руководство](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/role-adapter-policy.md).

### как выглядит прогон
<!-- l10n: en="what a run looks like" hash="sha256:09e9d6914342" -->

Этапы, роли и зависимости описаны в [`.bernstein/workflows/audit-evidence-pack.yaml`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/.bernstein/workflows/audit-evidence-pack.yaml). Для просмотра плана выполните `bernstein workflow run audit-evidence-pack --dry-run` в корне репозитория.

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

В этом фрагменте задача `assemble-pack` имеет роль `docs`. Этап `validate` допускает только `qa` и `security`, поэтому фильтр ролей исключает задачу. [Контракт артефакта](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/artifacts.md) определяет результат и проверки. Другие примеры есть в [`.bernstein/scenarios/`](https://github.com/sipyourdrink-ltd/bernstein/tree/main/.bernstein/scenarios).

Повторные попытки сохраняют `dispatch_tier`; при повторном открытии задачи можно явно выбрать уровень. См. [контракт dispatch tier](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/task-tier-classification.md#retry-and-reopen).

### установка и запуск
<!-- l10n: en="install and run" hash="sha256:2606d7923489" -->

```bash
uv tool install bernstein    # or: pipx install bernstein
bernstein demo               # zero-key local run (4 mock tasks); prints project path & run_id
# Inside the printed demo directory, sign and verify your own receipt offline:
openssl genpkey -algorithm ED25519 -out demo.key && openssl pkey -in demo.key -pubout -out demo.pub
bernstein verify run <run_id> --signing-key-path demo.key
bernstein verify receipt .sdd/runs/<run_id>/run-receipt.json --public-key demo.pub
```

Запускайте задачу из рабочей ветки. Bernstein вливает проверенные изменения в текущую ветку. В ветке по умолчанию он останавливает запуски, которые могут привести к слиянию. Проверьте изменения в рабочей ветке перед созданием pull request.

pipx, pip, brew, dnf, npm и Docker описаны в [руководстве по установке](https://docs.bernstein.run/en/latest/getting-started/install/); у air-gap-wheelhouse своё [руководство](https://docs.bernstein.run/en/latest/installation/air-gap/). Операционные проверки: `doctor --json`, `worktrees list --no-size`, `worktrees sweep`, [doctor](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/doctor.md), [worktrees](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/worktrees.md#task-terminal-lane-sweep), [quarantine](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/declaration-quarantine.md).

[GHCR](https://ghcr.io/sipyourdrink-ltd/bernstein) &middot; [GitHub Codespaces](https://codespaces.new/sipyourdrink-ltd/bernstein?quickstart=1)

<img alt="Агенты-имитаторы исправляют четыре специально добавленные ошибки, затем оператор проверяет квитанцию без подключения к сети" src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/demo-run/demo.gif" width="820">

Запись, квитанция и открытый ключ находятся в [`docs/assets/demo-run/`](https://github.com/sipyourdrink-ltd/bernstein/tree/main/docs/assets/demo-run). Эта команда проверяет записанный запуск без сети с помощью демонстрационного ключа.

```bash
bernstein verify receipt docs/assets/demo-run/run-receipt.json \
    --public-key docs/assets/demo-run/run-receipt.pub.pem
```

`scripts/record_demo.sh` подписывает квитанцию, объединяет записи демонстрации и проверки и настраивает скорость воспроизведения. Проверка изменённой квитанции может вернуть `2` (`TAMPER DETECTED`).

Обе панели читают данные из API задач. В `bernstein live` столбцы прокручиваются независимо.

| ![Терминальный дашборд в две колонки: слева агенты с живыми логами, справа доска задач, снизу лента активности во всю ширину и строка стоимости](https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/tui-agents.png) | ![Браузерный дашборд со списком из шестидесяти двух задач, одиннадцать выполняются, одна раскрыта до диффа рабочего дерева](https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/webui-agents-diffs.png) |
|:---:|:---:|
| `BERNSTEIN_SERVER_URL="<task-server-url>"` `bernstein live` — терминальный дашборд (удалённые рабочие узлы) | `<task-server-url>/ui/` — панель в браузере уже работающего сервера задач, если установлены файлы GUI. `bernstein gui serve` запускает отдельный сервер в текущем рабочем каталоге. |

На [телефоне](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/gui/mobile.md#layout-on-a-phone) переключайте разделы через меню. Нажмите на задачу, чтобы увидеть ход работы, журналы или трассировку.

Если сервер требует аутентификацию, задайте `BERNSTEIN_AUTH_TOKEN` для терминала и введите разрешённый токен на экране входа в браузере. [GUI authentication](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/gui/index.md#quickstart).

### проверить прогон
<!-- l10n: en="prove a run" hash="sha256:19086befa83d" -->

Детерминизм здесь — то, что проверяют, а не то, что принимают на веру. Прогони один раз с включённым аудитом, потом проверь записанное:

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

Журнал пишется на каждом прогоне; lineage-хребет включён всегда и получает запись на каждый шаг, несущий происхождение, так что короткий прогон может закончиться валидным пустым хребтом. Проверять цепочку в `bernstein audit verify` есть что только если прогон был запущен с `BERNSTEIN_AUDIT=1`, с compliance-пресетом или через `bernstein run --audit`. Флаг `--audit` принадлежит `bernstein run`; для формы `bernstein -g` выше задавай переменную окружения.

При наличии ключа Bernstein подписывает [квитанцию запуска](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/deterministic-replay.md#signed-run-receipt-one-file-offline-verification) с конечным значением журнала, концом цепочки происхождения при её наличии и необязательным диапазоном аудита. Проверьте подпись без сети с помощью `--public-key` и открытого ключа Ed25519 оператора. Без указанного ключа проверяется только целостность. При обнаружении подмены команда возвращает `2`. Для доказательства полноты требуется также независимая печать конечного значения журнала и числа событий.

В веб-интерфейсе откройте **Governance** и выберите **Verify a receipt**, чтобы проверить квитанцию прогона на сервере. Браузер показывает результат проверки только целостности и источник ключа. См. [Governance operator guide](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/governance.md#verifying-a-dropped-receipt).

Для опубликованных артефактов [пакет доказательств по статье 50](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/compliance.md#article-50-content-credential-evidence-pack) собирает ранее выданные удостоверения происхождения контента за заданный диапазон дат по UTC и указывает пробелы в покрытии. Аудитор может проверить ZIP-архив и его подписи без подключения к сети.

Попробуйте создать [квитанцию надёжности](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/eval/reliability.md) командой `bernstein bench run golden-v1 --reliability 3 --stub-signer --out reliability.json`. Имитатор успешно проходит каждую попытку. `pass^3` показывает долю задач с тремя успешными попытками, а `pass@1` — долю задач хотя бы с одной. Проверьте результат без сети командой `bernstein bench reliability-verify reliability.json`. Псевдоним `bernstein eval --reliability` также требует `--stub-signer`.

Для машиночитаемых результатов проверок используй `bernstein govern audit --format json` или `--format sarif`, а для проверки в CI — `--strict --quiet`. Подробнее: [govern audit](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/governance.md#govern-audit-machine-readable-output-and-ci-gates). Пакет доказательств `cosai` включает классы угроз MCP из закреплённой версии документа от 2026-01-08 и указывает оставшиеся пробелы в покрытии.

`bernstein delegation verify RUN` сравнивает цепочку квитанций с конечным хешем и числом переходов, запечатанными в манифесте прогона с помощью HMAC на ключе аудита. Проверка обнаруживает удаление хвоста, подмену и наращивание цепочки после закрытия, включая переписывание объявления без ключа. Удаление объявления оставляет прогон незавершённым (код выхода `3`), и он никогда не считается действительным. Это не обнаруживает повторное предъявление более старого подлинного снимка и не защищает от автора записи, владеющего ключом аудита. См. [порядок проверки делегирования](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/delegation-verify.md).

`self-conformance-bench-v1` измеряет пять проверок на подмену benchmark bundle с подписанными контрольными образцами и офлайн-проверкой; см. [руководство](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/bench-envelope-conformance.md).

### как это работает
<!-- l10n: en="how it works" hash="sha256:826a5064ea8c" -->

Каждая цель проходит четыре стадии:

1. **Decompose**. Менеджер делит цель на задачи с ролями, файлами и условиями завершения.
2. **Spawn**. Сеанс работы с кодом обычно получает [рабочее дерево Git](https://git-scm.com/docs/git-worktree). Сеанс только с артефактами получает каталог.
3. **Verify**. Служба проверки контролирует заданные условия, например прохождение тестов или наличие нужных файлов.
4. **Merge**. После проверок слияния изменения могут попасть в целевую ветку. При сбоях действует политика повторных попыток.

При создании подзадачи через REST передайте [`idempotency_key`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/bare-tasks.md#retry-a-subtask-split). Если ответ потеряется, повторите запрос с тем же ключом.

Почему планировщик — обычный Python и чем за это платим: [почему детерминизм](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/architecture/WHY_DETERMINISTIC.md).

Проверка `can_spawn()` в модуле учёта расходов возвращает `False`, когда после корректировки накопленные расходы достигают заданного порога остановки по бюджету или превышают его, даже если новых токенов в отчёте нет. После перезапуска по одним сохранённым счётчикам токенов нельзя восстановить точную сумму расходов, ранее указанную для конкретной комбинации агента, задачи и модели.

При учёте расходов в реальном времени и при чтении `.tokens` применяется собственный тариф модели `gpt-5.4-mini`.

Когда исполнитель, работающий в том же процессе, завершает работу самостоятельно, журнал вызовов модели фиксирует успех или сбой и сохраняет доступную заключительную часть лога исполнителя. [Просмотр записи о вызове модели](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/cost-optimization.md#cost-monitoring).

### повседневные команды
<!-- l10n: en="everyday commands" hash="sha256:2186c7874f96" -->

```bash
cd your-project
bernstein init                    # set goal in bernstein.yaml unless using --from-plan
bernstein -g "Add rate limiting"  # agents spawn, work in parallel, verify, exit
bernstein live                    # watch progress in the TUI dashboard
bernstein run plan.yaml           # multi-stage plan: skip LLM planning, execute directly
bernstein stop                    # graceful shutdown with drain
```

Если задача в отсоединённом SSH-запуске завершается с ненулевым кодом, задача и весь запуск получают статус ошибки. Код выхода сохраняется в квитанции задачи, а следующие задачи остаются в ожидании.

Полная операторская поверхность (автоматизация PR, расписания, чат-мосты, autofix-демон) — в [командах оператора](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/commands.md). [`bernstein mcp catalog install`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/mcp-catalog.md) предупреждает, если у другого управляемого ID совпадают параметры запуска и версия.

`bernstein workflow` выполняет декларативные YAML-DAG из узлов agent / command / loop — с поддержкой возобновления прерванных прогонов:

```bash
bernstein workflow run idea-to-pr -g "Add JWT auth"   # prints run_id
bernstein workflow resume <run_id> -g "Add JWT auth" # picks up at the first non-completed node
```

Команды workflow при прямом запуске сохраняют контрольные точки в `runs/<run_id>/` относительно текущего рабочего каталога. При возобновлении проверяется хеш исходного манифеста. Если хеш цели записан, передайте точное исходное значение `-g`, в том числе при использовании `-m`. Параметр `-g` можно опустить, если исходная цель была пустой или если в старом запуске ни один из оставшихся промптов агента не может использовать `{goal}`. См. [манифесты workflow](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/workflows.md). Узлы очистки могут задавать `always_run: true`, чтобы выполняться после сбоя команды или диспетчеризации, не превращая прерванный прогон в успешный (гейтинг завершения агента отслеживается в [#6639](https://github.com/sipyourdrink-ltd/bernstein/issues/6639)).

Цикл команд возобновляется с последней контрольной точки в пределах исходного лимита итераций. Если команда или проверка условия могла выполниться, а результат не сохранён, возобновление останавливается. Если цикл уже мог начаться, отсутствие контрольной точки тоже останавливает восстановление. Перед новым запуском проверьте последствия выполнения.

`bernstein compliance controls` показывает наборы тестов для каждого контроля и последний полный результат измерения, если он есть. [Покрытие тестами](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/compliance/regulator-mapped-packs.md#cli-inspection)

Гейты гигиены репозитория: `bernstein readme-l10n verify` роняет PR, в котором переводы README разошлись с английским источником (называя устаревшую секцию), `bernstein readme-l10n sync` перепривязывает их после правки английского. См. [readme-l10n](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/playbooks/readme-l10n.md).

### поддерживаемые агенты
<!-- l10n: en="supported agents" hash="sha256:a8145514c9c1" -->

Claude Code, Codex CLI, Gemini CLI, GitHub Copilot CLI, Cursor, Aider, Goose, Muse Code, OpenAI Agents SDK, Amp, Cody, Continue, Devin Terminal, Junie, Kilo, Kiro, AWS Q Developer, Ollama, OpenCode, OpenHands, Open Interpreter, gptme, Plandex, AIChat, Letta Code, Qwen и другие. В [индексе адаптеров](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/adapters/index.md) есть команды установки для 30 из них. `bernstein integrations list` перечисляет все 57 встроенную интеграцию из `src/bernstein/adapters/registry.py` — единственного источника правды о том, что резолвится. 55 из них — выбираемые адаптеры агентов; остальные две строки это тестовая заглушка `mock` и профиль эндпоинтов `self-hosted-endpoints`. Всё прочее, у чего есть флаг `--prompt`, работает через универсальную обёртку. `bernstein adapters list` → `Selectable CLI agent adapter names: 55` (`generic`; `agy` = `antigravity`).

Сочетайте локальные и облачные модели в одном запуске. `bernstein integrations list --installed` выводит адаптеры, исполняемые файлы которых есть в `PATH`.

Для Codex укажите через `--model` модель, доступную в вашей учётной записи. После завершения задачи Codex Bernstein может восстановить количество токенов по журналу сеанса.

В Aider существующие файлы, которые задача перечисляет в `owned_files`, открываются для правки без запроса подтверждения.

### за пределами первой страницы
<!-- l10n: en="beyond the front page" hash="sha256:4b28e430895b" -->

Всё глубокое живёт на [сайте документации](https://docs.bernstein.run/):

| страница | о чём |
|---|---|
| [возможности](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/capabilities.md) | полный список возможностей: режим MCP-сервера, подписанные карточки агентов, sandbox-бэкенды, приёмники артефактов, отображение на регуляторные требования |
| [Agent Manifest export](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/agent-manifest.md) | `bernstein manifest export-agent` · `composition-only` · `0.2` COSE · `agent-manifest==0.15.0` |
| [`bernstein_create_task`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/bare-tasks.md) | `POST /api/v1/tasks` → `bernstein_claim` → `bernstein_complete` |
| [MCP-сервер](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/mcp/server.md) | локальный stdio и Streamable HTTP в развёртывании оператора для MCP `2026-07-28` и старых клиентов; проверка квитанций только для чтения на `mcp.bernstein.run`; вопросы о репозитории через [DeepWiki](https://deepwiki.com/sipyourdrink-ltd/bernstein) |
| [кому это нужно](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/use-cases.md) | где польза реальна и где Bernstein — неподходящий инструмент |
| [workflow](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/workflow-manifests.md) | декларативные YAML-DAG из узлов agent / command / loop |
| [веб-интерфейс](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/gui/index.md) | браузерный дашборд на том же API, что и TUI (создание и просмотр задач) |
| [состояние узлов кластера](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/cluster-mode.md#worker-health-telemetry) (`bernstein worker`) | Узел приостанавливает приём новых задач, пока свободное место на диске, использование памяти или задержка сети выходят за заданные пределы. |
| [Prometheus и Grafana](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/observability-overview.md#prometheus--grafana-wiring) | Настройте сбор метрик с `/metrics` и импортируйте дашборд, чтобы отслеживать количество обработанных задач в минуту, число активных агентов, длину очереди и расходы. |
| [источники данных](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/datasources.md) | квитанции на read-only запросы плюс драйвер запросов, привязывающий каждый результат к снимку схемы, против которого он получен |
| [каталоги агентов](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/agent-catalogs.md) | направь роли на определения агентов вне встроенных шаблонов — обычный каталог YAML/SKILL.md или дерево в раскладке плагина Claude Code |
| [безопасность](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/security.md) | scorecard, фаззинг, харденинг |
| [архитектура](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/architecture/ARCHITECTURE.md) | как оно устроено внутри |
| [`bernstein compaction log`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/context-compaction.md) | записывает экономию от упреждающего сжатия только после подтверждения нового описания сервером задач |
| [Упоминания проекта](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/mentions.md) | Каталоги, рассылки и цитирования |
| [A2A JSON-RPC](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/a2a-server.md) | включаемый по желанию интерфейс задач A2A 1.0 с сохранением совместимости с 0.3 |

### почему такое название?
<!-- l10n: en="why the name?" hash="sha256:e9839a1c718d" -->

Bernstein назван в честь Леонарда Бернстайна, американского дирижёра и композитора. Оркестратор проекта управляет бригадой AI-агентов так же, как Бернстайн дирижировал Нью-Йоркским филармоническим: каждый вступает вовремя, партитура детерминирована, за результат отвечает дирижёр. Метафора дирижёра описывает возможность Bernstein оркестрировать агентные задачи, результатом которых могут быть код, исследовательские отчёты или датасеты.

Bernstein создавался как детерминированный слой управления, чтобы исключить недетерминированные мержи и непроверяемое состояние при параллельной работе кодовых агентов. Apache-2.0. Релизы и документация: [bernstein.run](https://bernstein.run).

### рекомендуем
<!-- l10n: en="we recommend" hash="sha256:d69a390ecaf2" -->

<a href="https://trace.agentrust-io.com/#gh-light-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-trace-light.svg?v=editorial-2#gh-light-mode-only" width="173" height="20" alt="Bernstein recommends TRACE"></a><a href="https://trace.agentrust-io.com/#gh-dark-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-trace-dark.svg?v=editorial-2#gh-dark-mode-only" width="173" height="20" alt="Bernstein recommends TRACE"></a>
<a href="https://agentrust-io.com/#gh-light-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-agentrust-light.svg?v=editorial-2#gh-light-mode-only" width="191" height="20" alt="Bernstein recommends AgenTrust"></a><a href="https://agentrust-io.com/#gh-dark-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-agentrust-dark.svg?v=editorial-2#gh-dark-mode-only" width="191" height="20" alt="Bernstein recommends AgenTrust"></a>
<a href="https://claude.com/#gh-light-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-claude-light.svg?v=editorial-2#gh-light-mode-only" width="173" height="20" alt="Bernstein recommends Claude"></a><a href="https://claude.com/#gh-dark-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-claude-dark.svg?v=editorial-2#gh-dark-mode-only" width="173" height="20" alt="Bernstein recommends Claude"></a>

### участие, поддержка, лицензия
<!-- l10n: en="contributing, support, license" hash="sha256:cb937af4a6cc" -->

PR приветствуются; сетап и стиль кода — в [CONTRIBUTING.md](https://github.com/sipyourdrink-ltd/bernstein/blob/main/CONTRIBUTING.md). Сообщения о проблемах безопасности идут через [SECURITY.md](https://github.com/sipyourdrink-ltd/bernstein/blob/main/SECURITY.md). Связь: [forte@bernstein.run](mailto:forte@bernstein.run).

Метаданные для цитирования — в [CITATION.cff](https://github.com/sipyourdrink-ltd/bernstein/blob/main/CITATION.cff). Лицензия: [Apache-2.0](https://github.com/sipyourdrink-ltd/bernstein/blob/main/LICENSE); имя проекта покрыто отдельно в [TRADEMARKS.md](https://github.com/sipyourdrink-ltd/bernstein/blob/main/TRADEMARKS.md).

---

[Alex Chernysh](https://alexchernysh.com) &middot; [GitHub](https://github.com/chernistry) &middot; [X](https://x.com/alex_chernysh) &middot; [bernstein.run](https://bernstein.run) &middot; [task notifications](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/notifications.md#role-task-subscriptions-sse)

<!-- mcp-name: io.github.sipyourdrink-ltd/bernstein -->
