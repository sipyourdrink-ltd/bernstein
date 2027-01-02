<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/readme-banner-dark.webp">
  <img alt="Bernstein: An open-source governance layer for AI agents. Chords: Gm9, C13(♭9), Fmaj9/A, F6/9." src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/readme-banner-light.webp" width="820">
</picture>

<br>

> *"To achieve great things, two things are needed: a plan and not quite enough time."* - [attributed to](https://quoteinvestigator.com/2020/08/19/plan-time/) Leonard Bernstein (listen to the maestro [here](https://patefona.com/), completely free)

### طبقة الحوكمة مفتوحة المصدر لوكلاء الذكاء الاصطناعي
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

> **الحالة: تجريبي (beta).** يتولى شخص واحد صيانة Bernstein. قد تتغير الواجهات في الإصدارات الفرعية. ثبّت رقم الإصدار الذي تعتمد عليه. [أبلغ عن تراجع في الأداء أو الوظائف](https://github.com/sipyourdrink-ltd/bernstein/issues).

Bernstein هو طبقة الحوكمة مفتوحة المصدر لوكلاء الذكاء الاصطناعي. يعمل بمبدأ policy as code: أنت تكتب السياسة - من يمكنه فعل ماذا، وما الذي يحتاج موافقة، وما الذي يجب تسجيله - ويفرضها Bernstein وينتج السجل القابل للتحقق. مجدوِل حتمي - لا نموذج في حلقة التنسيق - يشغّل الوكلاء بالتوازي، ويفحص ما ينتجونه عبر بوابات، ويسجّل كل خطوة، بحيث يمكن التحقق من التشغيل لاحقًا، دون اتصال، من المخرجات وحدها. وكلاء البرمجة عبر سطر الأوامر يعملون فورًا (Claude Code, Codex, Gemini CLI)، والطبقة نفسها تحكم أي حمل وكيلي: يمكن أن يكون الناتج diff أو تقرير بحث أو مجموعة بيانات أو حزمة أدلة تدقيق. ملف تعريف تثبيت air-gap مضمّن. Apache-2.0.

### لمحة سريعة
<!-- l10n: en="at a glance" hash="sha256:72692977a163" -->

يمكنك تشغيل المجدول والاحتفاظ بسجل التشغيل محليًا.

- **لا وجود لنماذج LLM في حلقة التنسيق.** يحدد المجدول المكتوب بلغة Python المهام الجاهزة وفق الخطة والحالة الراهنة للمهام.
- **أدلة مفاتيح الأجهزة.** تستخدم أدوات التحقق دون اتصال لحيازة PIV وموافقة FIDO2 بروتوكول الإيصالات نفسه، مع ثقة مثبتة ووقت صريح. لا ترفع حيازة الرمز مستويات ثقة TRACE. [أدلة مفاتيح الأجهزة](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/hardware-key-evidence.md).
- **قابل للتحقق بعد التنفيذ.** يبلّغ التحقق من إعادة التشغيل عن أول اختلاف يجده في السجل. اضبط `BERNSTEIN_AUDIT=1` لتسجيل سجل تدقيق إضافي مرتبط بسلسلة HMAC.
- **مساحات عمل الجلسات** تحصل الدفعة التي تضم مهام برمجية افتراضيًا على شجرة عمل Git. وتحصل الدفعة المخصصة للمخرجات فقط على مجلد ضمن `.sdd/workspaces/`. عند تعطيل أشجار العمل تتشارك الجلسات نسخة العمل. راجع [خيارات العزل](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/architecture/sandbox.md). نسخة العمل منفصلة، لكن الأوامر لا تزال تعمل بصلاحيات المضيف.
- **اختيار المحوّل** يعرض `bernstein adapters list` قائمة تضم 55 اسمًا متاحًا للاختيار، بما فيها الغلاف `--prompt`.

القائمة الكاملة متوفرة في [صفحة الإمكانيات](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/capabilities.md)؛ و[مصفوفة الميزات](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/FEATURE_MATRIX.md) هي الفهرس الشامل.

يدعم خادم المهام بوابة يتحكم فيها المشغّل وتحتفظ بحالتها لتولي المهام الجديدة؛ راجع [الدليل](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/claim-admission.md).

تدعم سياسة المهايئات حسب الدور قائمة سماح افتراضية اختيارية للأدوار غير المدرجة؛ راجع [الدليل](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/role-adapter-policy.md).

### كيف يبدو التشغيل
<!-- l10n: en="what a run looks like" hash="sha256:09e9d6914342" -->

راجع المراحل والأدوار والتبعيات في [`.bernstein/workflows/audit-evidence-pack.yaml`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/.bernstein/workflows/audit-evidence-pack.yaml). عاين الخطة من جذر المستودع باستخدام `bernstein workflow run audit-evidence-pack --dry-run`.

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

في هذا المقتطف، دور `assemble-pack` هو `docs`. لا تسمح مرحلة `validate` إلا بالدورين `qa` و`security`، لذا يستبعد مرشّح الأدوار هذه المهمة. يحدد [عقد المخرجات](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/artifacts.md) الناتج والفحوص المطلوبة. تجد أمثلة أخرى في [`.bernstein/scenarios/`](https://github.com/sipyourdrink-ltd/bernstein/tree/main/.bernstein/scenarios).

تحافظ المحاولات المتكررة على `dispatch_tier`؛ ويمكن اختيار المستوى صراحةً عند إعادة فتح المهمة. راجع [عقد مستويات التنفيذ](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/task-tier-classification.md#retry-and-reopen).

### التثبيت والتشغيل
<!-- l10n: en="install and run" hash="sha256:2606d7923489" -->

```bash
uv tool install bernstein    # or: pipx install bernstein
bernstein demo               # zero-key local run (4 mock tasks); prints project path & run_id
# Inside the printed demo directory, sign and verify your own receipt offline:
openssl genpkey -algorithm ED25519 -out demo.key && openssl pkey -in demo.key -pubout -out demo.pub
bernstein verify run <run_id> --signing-key-path demo.key
bernstein verify receipt .sdd/runs/<run_id>/run-receipt.json --public-key demo.pub
```

شغّل المهمة من فرع عمل. يدمج Bernstein التغييرات التي اجتازت الفحوص في الفرع الحالي، ويوقف التشغيل الذي يسمح بالدمج إذا كنت على الفرع الافتراضي. راجع التغييرات في فرع العمل قبل فتح طلب سحب.

تمت تغطية pipx وpip وbrew وdnf وnpm وDocker في [دليل التثبيت](https://docs.bernstein.run/en/latest/getting-started/install/)؛ وحزمة التثبيت المعزولة لها [دليل air-gap](https://docs.bernstein.run/en/latest/installation/air-gap/) الخاص بها. فحوص التشغيل: `doctor --json`, `worktrees list --no-size`, `worktrees sweep`, [doctor](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/doctor.md), [worktrees](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/worktrees.md#task-terminal-lane-sweep), [quarantine](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/declaration-quarantine.md).

[GHCR](https://ghcr.io/sipyourdrink-ltd/bernstein) &middot; [GitHub Codespaces](https://codespaces.new/sipyourdrink-ltd/bernstein?quickstart=1)

<img alt="يُصلح وكلاء المحاكاة أربعة أخطاء أُضيفت مسبقًا ثم يتحقق المشغّل من إيصال العرض دون اتصال" src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/demo-run/demo.gif" width="820">

تجد التسجيل والإيصال والمفتاح العام في [`docs/assets/demo-run/`](https://github.com/sipyourdrink-ltd/bernstein/tree/main/docs/assets/demo-run). يتحقق هذا الأمر من التشغيل المسجّل دون اتصال باستخدام مفتاح العرض.

```bash
bernstein verify receipt docs/assets/demo-run/run-receipt.json \
    --public-key docs/assets/demo-run/run-receipt.pub.pem
```

يوقّع `scripts/record_demo.sh` الإيصال ويجمع مقطعي العرض والتحقق ويضبط سرعة التشغيل. قد يُرجع التحقق من إيصال معدّل `2` (`TAMPER DETECTED`).

تقرأ اللوحتان البيانات من واجهة المهام. يمكنك تمرير كل عمود على حدة في `bernstein live`.

| ![A two-column terminal dashboard - agents with their live logs on the left, the task board on the right - with a full-width activity feed and a cost line underneath](https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/tui-agents.png) | ![A browser dashboard listing sixty-two tasks with eleven running, one of them opened to its working-tree diff](https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/webui-agents-diffs.png) |
|:---:|:---:|
| `BERNSTEIN_SERVER_URL="<task-server-url>"` `bernstein live` — لوحة معلومات الطرفية (عُقد العمال البعيدة) | `<task-server-url>/ui/` — لوحة متصفح خادم المهام الجاري عند تثبيت ملفات الواجهة. `bernstein gui serve` يبدأ خادماً مستقلاً في مساحة العمل الحالية. |

على [الهاتف](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/gui/mobile.md#layout-on-a-phone)، افتح القائمة للتنقل بين الشاشات. اضغط على مهمة للاطلاع على تقدمها أو سجلاتها أو مسار تنفيذها.

إذا كان الخادم يتطلب المصادقة، فاضبط `BERNSTEIN_AUTH_TOKEN` للطرفية وأدخل رمزاً مخولاً في شاشة تسجيل الدخول بالمتصفح. [GUI authentication](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/gui/index.md#quickstart).

### إثبات عملية تشغيل
<!-- l10n: en="prove a run" hash="sha256:19086befa83d" -->

الحتمية هنا شيء يمكنك التحقق منه بنفسك، وليست أمراً تسلم به دون دليل. قم بالتشغيل مرة واحدة مع تمكين التدقيق، ثم تحقق مما تم تسجيله:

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

يتم كتابة السجل في كل تشغيل؛ عمود النسب الفقري يعمل دائماً ويكتسب إدخالاً لكل خطوة ذات نسب، لذا يمكن أن ينتهي التشغيل القصير بعمود فقري صالح وفارغ. يمتلك `bernstein audit verify` سلسلة للتحقق منها فقط عند بدء التشغيل بـ `BERNSTEIN_AUDIT=1` أو إعداد مسبق للامتثال أو `bernstein run --audit`. ينتمي الخيار `--audit` إلى `bernstein run`؛ في صيغة `bernstein -g` أعلاه، قم بتعيين متغير البيئة.

عند توفر مفتاح توقيع يوقّع Bernstein [إيصال تشغيل](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/deterministic-replay.md#signed-run-receipt-one-file-offline-verification) يضم رأس السجل ورأس سلسلة المنشأ عند وجودها ونطاق تدقيق اختياريًا. استخدم `--public-key` مع مفتاح المشغّل العام من نوع Ed25519 للتحقق من التوقيع دون اتصال. من دون تحديد المفتاح يقتصر الفحص على سلامة البيانات. عند اكتشاف تلاعب يُرجع الأمر `2`. ويتطلب إثبات اكتمال السجل أيضًا ختمًا مستقلًا لرأس السجل وعدد الأحداث.

في واجهة الويب، افتح **Governance** واستخدم **Verify a receipt** للتحقق من إيصال التشغيل عبر الخادم. يعرض المتصفح نتيجة التحقق من السلامة فقط ومصدر المفتاح. راجع [Governance operator guide](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/governance.md#verifying-a-dropped-receipt).

بالنسبة إلى المخرجات المنشورة، تجمع [حزمة أدلة المادة 50](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/compliance.md#article-50-content-credential-evidence-pack) بيانات اعتماد المحتوى التي صدرت مسبقًا ضمن نطاق تواريخ بالتوقيت العالمي المنسق (UTC)، وتبيّن الثغرات في التغطية. ويمكن للمدقق التحقق من ملف ZIP وتوقيعاته دون اتصال بالإنترنت.

جرّب إنشاء [إيصال موثوقية](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/eval/reliability.md) باستخدام `bernstein bench run golden-v1 --reliability 3 --stub-signer --out reliability.json`. ينجح المحوّل الوهمي في كل محاولة. يعرض `pass^3` نسبة المهام الناجحة في المحاولات الثلاث و`pass@1` نسبة المهام الناجحة مرة واحدة على الأقل. تحقّق دون اتصال باستخدام `bernstein bench reliability-verify reliability.json`. يتطلب الاسم البديل `bernstein eval --reliability` أيضًا `--stub-signer`.

استخدم `bernstein govern audit --format json` أو `--format sarif` للحصول على نتائج فحص قابلة للقراءة آليًا، و`--strict --quiet` لتحديد اجتياز الفحص في CI. راجع [govern audit](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/governance.md#govern-audit-machine-readable-output-and-ci-gates). تتضمن حزمة أدلة `cosai` فئات تهديدات MCP من النسخة المثبتة من الورقة المؤرخة في 2026-01-08، وتوضح الفجوات المتبقية في التغطية.

`bernstein delegation verify RUN` يقارن سلسلة الإيصالات بالقيمة النهائية لرأس السلسلة وعدد خطوات التفويض المختومين في بيان التشغيل باستخدام HMAC بمفتاح التدقيق، فيكشف حذف ذيل السلسلة والاستبدال والإضافة بعد الإغلاق، بما في ذلك إعادة كتابة الإعلان دون امتلاك المفتاح. إزالة الإعلان تترك التشغيل غير مكتمل (رمز الخروج `3`)، ولا يُعدّ صالحًا أبدًا. لا يكشف هذا إعادة تشغيل لقطة أصلية أقدم، ولا يحمي من كاتب يمتلك مفتاح التدقيق. راجع [سير عمل التحقق من التفويض](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/delegation-verify.md).

يقيس `self-conformance-bench-v1` خمسة اختبارات لكشف العبث بحزمة نتائج القياس، باستخدام عينات ضابطة موقّعة وإعادة تشغيل دون اتصال؛ راجع [الدليل](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/bench-envelope-conformance.md).

### كيف يعمل
<!-- l10n: en="how it works" hash="sha256:826a5064ea8c" -->

يمر كل هدف عبر أربع مراحل:

1. **التفكيك (Decompose)**. يقسم المدير الهدف إلى مهام لكل منها أدوار وملفات وشروط إنجاز.
2. **التشغيل (Spawn)**. تحصل جلسة البرمجة عادة على [شجرة عمل Git](https://git-scm.com/docs/git-worktree). وتحصل جلسة المخرجات فقط على مجلد.
3. **التحقق (Verify)**. يفحص المدقق الشروط المضبوطة مثل نجاح الاختبارات أو وجود الملفات المطلوبة.
4. **الدمج (Merge)**. يمكن دمج التغييرات في الفرع المستهدف بعد اجتياز فحوص الدمج. تحدد سياسة إعادة المحاولة كيفية التعامل مع المهام الفاشلة.

عند إنشاء مهمة فرعية عبر REST، أرسل [`idempotency_key`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/bare-tasks.md#retry-a-subtask-split). إذا لم يصلك الرد، فاستخدم القيمة نفسها عند إعادة المحاولة.

لماذا تم بناء المجدول بلغة Python الخالصة، وما المقايضات المترتبة على ذلك: [لماذا الحتمية](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/architecture/WHY_DETERMINISTIC.md).

يُرجع فحص `can_spawn()` في متتبّع التكاليف القيمة `False` عندما يبلغ الإنفاق التراكمي بعد التصحيح عتبة الإيقاف المحددة للميزانية أو يتجاوزها، حتى لو لم يُبلَّغ عن أي رموز جديدة. بعد إعادة التشغيل، لا تكفي أعداد الرموز المحفوظة وحدها لاستعادة التكلفة التراكمية الدقيقة التي سبق الإبلاغ عنها لمجموعة محددة من الوكيل والمهمة والنموذج.

يستخدم كل من متتبّع الميزانية المباشر وقارئ `.tokens` التعرفة الخاصة بالنموذج `gpt-5.4-mini`.

عندما ينتهي عامل يعمل داخل العملية من تلقاء نفسه، يسجّل سجل استدعاءات النماذج ما إذا كان العامل قد نجح أم فشل، ويحتفظ بالجزء المتاح من نهاية سجله. [فحص سجل استدعاء نموذج](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/cost-optimization.md#cost-monitoring).

### أوامر الاستخدام اليومي
<!-- l10n: en="everyday commands" hash="sha256:2186c7874f96" -->

```bash
cd your-project
bernstein init                    # set goal in bernstein.yaml unless using --from-plan
bernstein -g "Add rate limiting"  # agents spawn, work in parallel, verify, exit
bernstein live                    # watch progress in the TUI dashboard
bernstein run plan.yaml           # multi-stage plan: skip LLM planning, execute directly
bernstein stop                    # graceful shutdown with drain
```

إذا انتهت مهمة في تشغيل SSH منفصل برمز خروج غير صفري، تفشل المهمة ويفشل التشغيل. يسجّل إيصال المهمة رمز الخروج وتظل المهام اللاحقة قيد الانتظار.

واجهة المشغل الكاملة (أتمتة طلبات السحب PR، الجداول الزمنية، جسور المحادثة، برنامج الإصلاح التلقائي autofix) مفصلة في [أوامر المشغل](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/commands.md). [`bernstein mcp catalog install`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/mcp-catalog.md) يحذر إذا كان لمعرّف مُدار آخر إعدادات التشغيل والإصدار نفسيهما.

يقوم `bernstein workflow` بتشغيل مخططات DAG تعريفية بصيغة YAML من عقد الوكيل / الأمر / الحلقة - مع دعم الاستئناف للتشغيلات المتوقفة:

```bash
bernstein workflow run idea-to-pr -g "Add JWT auth"   # prints run_id
bernstein workflow resume <run_id> -g "Add JWT auth" # picks up at the first non-completed node
```

تحفظ أوامر سير العمل المباشرة نقاط التحقق في `runs/<run_id>/` نسبةً إلى دليل العمل الحالي. يتحقق الاستئناف من بصمة البيان الأصلي. إذا كانت بصمة الهدف مسجّلة، فمرّر قيمة `-g` الأصلية كما هي، حتى مع `-m`. يمكنك حذف `-g` إذا كان الهدف الأصلي فارغًا، أو عند استئناف تشغيل قديم لا يمكن لأي مطالبة متبقية لوكيل فيه استخدام `{goal}`. انظر [بيانات سير العمل](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/workflows.md). يمكن لعقد التنظيف تعيين `always_run: true` للتنفيذ بعد فشل أمر أو فشل إرسال دون تحويل تشغيل مُجهَض إلى نجاح (يتم تتبّع بوابة اكتمال الوكيل في [#6639](https://github.com/sipyourdrink-ltd/bernstein/issues/6639)).

تُستأنف حلقة الأوامر من آخر نقطة تحقق ضمن حدّ التكرارات الأصلي. إذا احتُمل أن يكون أمرٌ أو اختبار شرطٍ قد نُفّذ من دون حفظ نتيجته، يتوقف الاستئناف. يتوقف الاستئناف أيضًا عند غياب نقطة تحقق إذا كان من المحتمل أن تكون الحلقة قد بدأت بالفعل. راجع آثار التنفيذ قبل بدء تشغيل جديد.

`bernstein compliance controls` تعرض مجموعات الاختبار لكل ضابط وآخر قياس مكتمل إن وُجد. [تغطية الاختبارات](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/compliance/regulator-mapped-packs.md#cli-inspection)

بوابات سلامة المستودع: يفشل `bernstein readme-l10n verify` أي طلب سحب تباعدت ملفات README المترجمة فيه عن الأصل الإنجليزي (مع تسمية القسم القديم)، بينما يعيد `bernstein readme-l10n sync` ربطها بعد التعديل الإنجليزي. انظر [readme-l10n](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/playbooks/readme-l10n.md).

### الوكلاء المدعومون
<!-- l10n: en="supported agents" hash="sha256:a8145514c9c1" -->

Claude Code وCodex CLI وGemini CLI وGitHub Copilot CLI وCursor وAider وGoose وMuse Code وOpenAI Agents SDK وAmp وCody وContinue وDevin Terminal وJunie وKilo وKiro وAWS Q Developer وOllama وOpenCode وOpenHands وOpen Interpreter وgptme وPlandex وAIChat وLetta Code وQwen وغيرهم. يحتوي [فهرس المحولات](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/adapters/index.md) على أوامر تثبيت لـ 30 منهم. تسرد `bernstein integrations list` جميع عمليات التكامل الـ 57 المتصلة من `src/bernstein/adapters/registry.py`، المصدر الوحيد للحقيقة. 55 منها عبارة عن محولات وكلاء قابلة للاختيار؛ والسطران الآخران هما نموذج الاختبار `mock` وملف تعريف نقطة النهاية `self-hosted-endpoints`. أي أداة أخرى تدعم خيار `--prompt` تعمل من خلال الغلاف العام. `bernstein adapters list` → `Selectable CLI agent adapter names: 55` (`generic`; `agy` = `antigravity`).

اجمع بين النماذج المحلية والسحابية في تشغيل واحد. يعرض `bernstein integrations list --installed` المحوّلات التي توجد ملفاتها التنفيذية في `PATH`.

مع Codex، استخدم `--model` لاختيار نموذج متاح لحسابك. بعد اكتمال مهمة Codex، يستطيع Bernstein استعادة أعداد رموز الإدخال والإخراج من سجل الجلسة.

مع Aider، تُفتح الملفات الموجودة التي تذكرها المهمة في `owned_files` للتحرير دون طلب تأكيد.

### ما وراء الصفحة الرئيسية
<!-- l10n: en="beyond the front page" hash="sha256:4b28e430895b" -->

كل التفاصيل المعمقة متوفرة على [موقع التوثيق](https://docs.bernstein.run/):

| الصفحة | ما تغطيه |
|---|---|
| [capabilities](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/capabilities.md) | قائمة الإمكانيات الكاملة: وضع خادم MCP، بطاقات الوكلاء الموقعة، خلفيات الحماية، مصارف النواتج، التوافق التنظيمي |
| [Agent Manifest export](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/agent-manifest.md) | `bernstein manifest export-agent` · `composition-only` · `0.2` COSE · `agent-manifest==0.15.0` |
| [`bernstein_create_task`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/bare-tasks.md) | `POST /api/v1/tasks` → `bernstein_claim` → `bernstein_complete` |
| [خادم MCP](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/mcp/server.md) | stdio محلي وStreamable HTTP يستضيفه المشغّل لـ MCP `2026-07-28` والعملاء القدامى؛ التحقق من الإيصالات للقراءة فقط عبر `mcp.bernstein.run`؛ أسئلة المستودع عبر [DeepWiki](https://deepwiki.com/sipyourdrink-ltd/bernstein) |
| [who this is for](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/use-cases.md) | أين تكمن القيمة ومتى يكون Bernstein أداة غير مناسبة |
| [workflows](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/workflow-manifests.md) | مخططات DAG تعريفية بصيغة YAML من عقد الوكيل / الأمر / الحلقة |
| [web UI](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/gui/index.md) | لوحة تحكم في المتصفح تعتمد على نفس API المستخدم في TUI (إنشاء المهام ومراجعتها) |
| [صحة العُقد العاملة](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/cluster-mode.md#worker-health-telemetry) (`bernstein worker`) | تتوقف العقدة عن طلب مهام جديدة إذا تجاوز استخدام الذاكرة أو زمن استجابة الشبكة الحد المسموح أو انخفضت مساحة القرص عن الحد الأدنى. |
| [Prometheus وGrafana](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/observability-overview.md#prometheus--grafana-wiring) | اجمع المقاييس من `/metrics` واستورد لوحة تحكم تعرض عدد المهام المُعالجة في الدقيقة والوكلاء النشطين وطول قائمة الانتظار والتكلفة. |
| [datasources](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/datasources.md) | إيصالات استعلام للقراءة فقط، ومشغل استعلام يربط كل نتيجة بلقطة المخطط المقابلة |
| [agent catalogs](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/agent-catalogs.md) | توجيه الأدوار إلى تعريفات وكلاء خارج القوالب المضمنة — دليل YAML/SKILL.md عام أو هيكل إضافات Claude Code |
| [security](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/security.md) | بطاقة التقييم الأمني، واختبار العشوائية (fuzzing)، والتحصين |
| [architecture](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/architecture/ARCHITECTURE.md) | كيف يعمل النظام من الداخل |
| [`bernstein compaction log`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/context-compaction.md) | يسجل وفورات الضغط الاستباقي فقط بعد تأكيد خادم المهام للوصف الجديد |
| [إشارات إلى المشروع](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/mentions.md) | أدلة ونشرات واقتباسات |
| [A2A JSON-RPC](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/a2a-server.md) | واجهة مهام A2A 1.0 تُفعّل اختياريًا مع الحفاظ على التوافق مع 0.3 |

### لماذا هذا الاسم؟
<!-- l10n: en="why the name?" hash="sha256:e9839a1c718d" -->

سمي Bernstein تيمناً بـ Leonard Bernstein، قائد الأوركسترا والملحن الأمريكي. ينسّق مُنسِّق المشروع فريقاً من وكلاء الذكاء الاصطناعي بنفس الطريقة التي قاد بها برنشتاين أوركسترا نيويورك الفيلهارمونية: كل عازف يدخل في وقته المحدد، النوتة الموسيقية حتمية، وقائد الأوركسترا مسؤول عن النتيجة. تصف استعارة قائد الأوركسترا قدرة Bernstein على تنسيق مهام الوكلاء التي تنتج شيفرة أو تقارير بحثية أو مجموعات بيانات.

بدأ Bernstein كطبقة حتمية لمنع الدمج غير الحتمي والحالات غير الموثقة عند تشغيل وكلاء البرمجة بالتوازي. Apache-2.0. الإصدارات والوثائق: [bernstein.run](https://bernstein.run).

### نوصي بـ
<!-- l10n: en="we recommend" hash="sha256:d69a390ecaf2" -->

<a href="https://trace.agentrust-io.com/#gh-light-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-trace-light.svg?v=editorial-2#gh-light-mode-only" width="173" height="20" alt="Bernstein recommends TRACE"></a><a href="https://trace.agentrust-io.com/#gh-dark-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-trace-dark.svg?v=editorial-2#gh-dark-mode-only" width="173" height="20" alt="Bernstein recommends TRACE"></a>
<a href="https://agentrust-io.com/#gh-light-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-agentrust-light.svg?v=editorial-2#gh-light-mode-only" width="191" height="20" alt="Bernstein recommends AgenTrust"></a><a href="https://agentrust-io.com/#gh-dark-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-agentrust-dark.svg?v=editorial-2#gh-dark-mode-only" width="191" height="20" alt="Bernstein recommends AgenTrust"></a>
<a href="https://claude.com/#gh-light-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-claude-light.svg?v=editorial-2#gh-light-mode-only" width="173" height="20" alt="Bernstein recommends Claude"></a><a href="https://claude.com/#gh-dark-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-claude-dark.svg?v=editorial-2#gh-dark-mode-only" width="173" height="20" alt="Bernstein recommends Claude"></a>

### المساهمة، الدعم، الترخيص
<!-- l10n: en="contributing, support, license" hash="sha256:cb937af4a6cc" -->

نرحب بطلبات السحب (PRs)؛ يحتوي [CONTRIBUTING.md](https://github.com/sipyourdrink-ltd/bernstein/blob/main/CONTRIBUTING.md) على إرشادات الإعداد ونمط الكود. يتم تقديم بلاغات الأمان عبر [SECURITY.md](https://github.com/sipyourdrink-ltd/bernstein/blob/main/SECURITY.md). التواصل: [forte@bernstein.run](mailto:forte@bernstein.run).

البيانات الوصفية للاقتباس موجودة في [CITATION.cff](https://github.com/sipyourdrink-ltd/bernstein/blob/main/CITATION.cff). الترخيص: [Apache-2.0](https://github.com/sipyourdrink-ltd/bernstein/blob/main/LICENSE)؛ واسم المشروع محمي بشكل منفصل في [TRADEMARKS.md](https://github.com/sipyourdrink-ltd/bernstein/blob/main/TRADEMARKS.md).

---

[Alex Chernysh](https://alexchernysh.com) &middot; [GitHub](https://github.com/chernistry) &middot; [X](https://x.com/alex_chernysh) &middot; [bernstein.run](https://bernstein.run) &middot; [task notifications](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/notifications.md#role-task-subscriptions-sse)

<!-- mcp-name: io.github.sipyourdrink-ltd/bernstein -->
