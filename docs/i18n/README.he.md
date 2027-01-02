<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/readme-banner-dark.webp">
  <img alt="Bernstein: An open-source governance layer for AI agents. Chords: Gm9, C13(♭9), Fmaj9/A, F6/9." src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/readme-banner-light.webp" width="820">
</picture>

<br>

> *"To achieve great things, two things are needed: a plan and not quite enough time."* - [attributed to](https://quoteinvestigator.com/2020/08/19/plan-time/) Leonard Bernstein (listen to the maestro [here](https://patefona.com/), completely free)

### שכבת הגברנס בקוד פתוח לסוכני AI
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

> **סטטוס: בטא.** אדם אחד מתחזק את Bernstein. גם עדכון גרסה משני עשוי לשנות ממשקים. מומלץ לקבע את הגרסה שבשימוש. [דיווח על תקלות שחזרו](https://github.com/sipyourdrink-ltd/bernstein/issues).

Bernstein הוא שכבת הגברנס בקוד פתוח לסוכני AI. הוא פועל לפי policy as code: אתה כותב את המדיניות - מי רשאי לעשות מה, מה טעון אישור, מה חייב להירשם - ו-Bernstein אוכף אותה ומפיק רשומה שניתנת לאימות. מתזמן דטרמיניסטי - בלי מודל בלולאת התיאום - מריץ סוכנים במקביל, מסנן את התוצרים בשערים ומתעד כל צעד, כך שאפשר לאמת ריצה בדיעבד, אופליין, מהארטיפקטים בלבד. סוכני CLI לקוד עובדים מהקופסה (Claude Code, Codex, Gemini CLI), ואותה שכבה מנהלת כל עומס סוכני: התוצר יכול להיות diff, דוח מחקר, דאטהסט או חבילת ראיות ביקורת. פרופיל התקנה ל-air-gap כלול. Apache-2.0.

### במבט חטוף
<!-- l10n: en="at a glance" hash="sha256:72692977a163" -->

אפשר להפעיל את המתזמן ולשמור את יומן ההרצה במחשב המקומי.

- **ללא LLM בלולאת התיאום.** המתזמן שכתוב ב־Python קובע אילו משימות מוכנות לפי התוכנית והמצב הנוכחי של המשימות.
- **ראיות של מפתחות חומרה.** מאמתי החזקה של PIV ואישור FIDO2 פועלים ללא רשת ומשתמשים באותו פרוטוקול קבלות, עם אמון מקובע וזמן מפורש. החזקת הטוקן אינה מעלה את רמות האמון של TRACE. [ראיות של מפתחות חומרה](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/hardware-key-evidence.md).
- **ניתן לבדיקה בדיעבד.** אימות השחזור מדווח על אי־ההתאמה הראשונה שנמצאה ביומן. הגדירו `BERNSTEIN_AUDIT=1` כדי לשמור גם יומן ביקורת המשורשר באמצעות HMAC.
- **סביבות עבודה** כברירת מחדל, קבוצת משימות שכוללת כתיבת קוד מקבלת עץ עבודה של Git. קבוצה שעוסקת בתוצרים בלבד מקבלת תיקייה תחת `.sdd/workspaces/`. כשמבטלים עצי עבודה, כל ההפעלות חולקות עותק עבודה משותף. ראו [אפשרויות בידוד](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/architecture/sandbox.md). עותק העבודה נפרד, אך הפקודות עדיין פועלות עם הרשאות המארח.
- **בחירת מתאם** הפקודה `bernstein adapters list` מציגה 55 שמות לבחירה, כולל המעטפת `--prompt`.

הרשימה המלאה נמצאת ב[דף היכולות](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/capabilities.md); [מטריצת התכונות](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/FEATURE_MATRIX.md) מהווה את האינדקס הממצה.

שרת המשימות מאפשר למפעיל לשלוט בקבלת משימות חדשות, תוך שמירת מצב הבקרה גם לאחר הפעלה מחדש; ראו את [המדריך](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/claim-admission.md).

מדיניות המתאמים לפי תפקיד מאפשרת להגדיר רשימת מתאמים מותרת כברירת מחדל לתפקידים שלא צוינו בנפרד; ראו את [המדריך](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/role-adapter-policy.md).

### איך נראית ריצה
<!-- l10n: en="what a run looks like" hash="sha256:09e9d6914342" -->

השלבים, התפקידים והתלויות מפורטים בקובץ [`.bernstein/workflows/audit-evidence-pack.yaml`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/.bernstein/workflows/audit-evidence-pack.yaml). לתצוגה מקדימה של התוכנית הריצו `bernstein workflow run audit-evidence-pack --dry-run` משורש המאגר.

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

בדוגמה זו התפקיד של `assemble-pack` הוא `docs`. השלב `validate` מאפשר רק את התפקידים `qa` ו־`security`, ולכן מסנן התפקידים פוסל את המשימה. [חוזה התוצר](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/artifacts.md) מגדיר את התוצר ואת הבדיקות. דוגמאות נוספות נמצאות בתיקייה [`.bernstein/scenarios/`](https://github.com/sipyourdrink-ltd/bernstein/tree/main/.bernstein/scenarios).

ניסיונות חוזרים שומרים על `dispatch_tier`; בפתיחה מחדש של משימה אפשר לבחור את הרמה במפורש. ראו את [חוזה רמות השיגור](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/task-tier-classification.md#retry-and-reopen).

### התקנה והרצה
<!-- l10n: en="install and run" hash="sha256:2606d7923489" -->

```bash
uv tool install bernstein    # or: pipx install bernstein
bernstein demo               # zero-key local run (4 mock tasks); prints project path & run_id
# Inside the printed demo directory, sign and verify your own receipt offline:
openssl genpkey -algorithm ED25519 -out demo.key && openssl pkey -in demo.key -pubout -out demo.pub
bernstein verify run <run_id> --signing-key-path demo.key
bernstein verify receipt .sdd/runs/<run_id>/run-receipt.json --public-key demo.pub
```

הריצו את המשימה מענף עבודה. Bernstein ממזג שינויים שעברו בדיקה לענף הנוכחי ועוצר הרצות שעשויות למזג שינויים לענף ברירת המחדל. בדקו את השינויים בענף העבודה לפני פתיחת בקשת משיכה.

pipx, pip, brew, dnf, npm ו-Docker מכוסים ב[מדריך ההתקנה](https://docs.bernstein.run/en/latest/getting-started/install/); לחבילה המבודדת יש [מדריך air-gap](https://docs.bernstein.run/en/latest/installation/air-gap/) ייעודי. בדיקות תפעוליות: `doctor --json`, `worktrees list --no-size`, `worktrees sweep`, [doctor](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/doctor.md), [worktrees](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/worktrees.md#task-terminal-lane-sweep), [quarantine](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/declaration-quarantine.md).

[GHCR](https://ghcr.io/sipyourdrink-ltd/bernstein) &middot; [GitHub Codespaces](https://codespaces.new/sipyourdrink-ltd/bernstein?quickstart=1)

<img alt="סוכנים מדומים מתקנים ארבע תקלות שהוכנסו מראש והמפעיל מאמת את אישור ההרצה ללא חיבור לרשת" src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/demo-run/demo.gif" width="820">

ההקלטה, אישור ההרצה והמפתח הציבורי נמצאים בתיקייה [`docs/assets/demo-run/`](https://github.com/sipyourdrink-ltd/bernstein/tree/main/docs/assets/demo-run). הפקודה הבאה מאמתת את ההרצה המוקלטת בעזרת מפתח ההדגמה, ללא חיבור לרשת.

```bash
bernstein verify receipt docs/assets/demo-run/run-receipt.json \
    --public-key docs/assets/demo-run/run-receipt.pub.pem
```

הסקריפט `scripts/record_demo.sh` חותם על האישור, מחבר את קטעי ההדגמה והאימות ומתאים את מהירות הניגון. אימות אישור ששונה עשוי להחזיר `2` (`TAMPER DETECTED`).

שני לוחות הבקרה קוראים נתונים מממשק המשימות. בתצוגת `bernstein live` אפשר לגלול כל עמודה בנפרד.

| ![A two-column terminal dashboard - agents with their live logs on the left, the task board on the right - with a full-width activity feed and a cost line underneath](https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/tui-agents.png) | ![A browser dashboard listing sixty-two tasks with eleven running, one of them opened to its working-tree diff](https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/webui-agents-diffs.png) |
|:---:|:---:|
| `BERNSTEIN_SERVER_URL="<task-server-url>"` `bernstein live` — לוח הבקרה במסוף (צומתי עבודה מרוחקים) | `<task-server-url>/ui/` — לוח הבקרה בדפדפן של שרת המשימות הפעיל, כאשר קובצי הממשק מותקנים. `bernstein gui serve` מפעיל שרת נפרד בתיקיית העבודה הנוכחית. |

ב[טלפון](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/gui/mobile.md#layout-on-a-phone), פתחו את התפריט כדי לעבור בין תצוגות. הקישו על משימה כדי לראות את ההתקדמות שלה, את היומנים או את מסלול הביצוע.

אם השרת דורש אימות, יש להגדיר `BERNSTEIN_AUTH_TOKEN` עבור הטרמינל ולהזין אסימון מורשה במסך הכניסה בדפדפן. [GUI authentication](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/gui/index.md#quickstart).

### הוכחת ריצה
<!-- l10n: en="prove a run" hash="sha256:19086befa83d" -->

דטרמיניזם כאן הוא מאפיין שאתה בודק בעצמך, לא משהו שמקבלים כמובן מאליו. הרץ פעם אחת עם ביקורת מופעלת, ואז אמת את מה שתועד:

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

היומן נכתב בכל ריצה; עמוד השדרה של השושלת פועל תמיד וצובר רשומה עבור כל שלב בעל שושלת, כך שריצה קצרה יכולה להסתיים עם עמוד שדרה תקף וריק. ל-`bernstein audit verify` יש שרשרת לבדיקה רק כאשר הריצה הופעלה עם `BERNSTEIN_AUDIT=1`, הגדרת תאימות מראש או `bernstein run --audit`. הדגל `--audit` שייך ל-`bernstein run`; בצורת `bernstein -g` לעיל, הגדר את משתנה הסביבה.

כשמוגדר מפתח חתימה, Bernstein חותם על [אישור הרצה](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/deterministic-replay.md#signed-run-receipt-one-file-offline-verification) ובו ראש היומן, ראש שרשרת המקור אם קיים וטווח ביקורת אופציונלי. לאימות החתימה ללא רשת השתמשו ב־`--public-key` עם מפתח Ed25519 הציבורי של המפעיל. בלי ציון המפתח נבדקת רק שלמות הנתונים. זיהוי שינוי מחזיר `2`. כדי להוכיח שאין אירועים חסרים דרושה גם חותמת עצמאית על ראש היומן ועל מספר האירועים.

בממשק האינטרנט, פתחו את **Governance** והשתמשו ב-**Verify a receipt** כדי לבדוק קבלת ריצה בשרת. הדפדפן מציג את תוצאת בדיקת השלמות בלבד ואת מקור המפתח. ראו [Governance operator guide](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/governance.md#verifying-a-dropped-receipt).

עבור תוצרים שפורסמו, [חבילת הראיות לסעיף 50](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/compliance.md#article-50-content-credential-evidence-pack) מרכזת את אישורי מקור התוכן שכבר הונפקו עבור טווח תאריכים לפי UTC ומציינת פערים בכיסוי. מבקר יכול לאמת את קובץ ה־ZIP ואת החתימות שלו ללא חיבור לרשת.

אפשר לנסות להפיק [אישור מהימנות](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/eval/reliability.md) בעזרת `bernstein bench run golden-v1 --reliability 3 --stub-signer --out reliability.json`. המתאם המדומה מצליח בכל ניסיון. המדד `pass^3` מציג את שיעור המשימות שהצליחו בכל שלושת הניסיונות, ו־`pass@1` מציג את שיעור המשימות שהצליחו לפחות פעם אחת. לאימות ללא רשת השתמשו ב־`bernstein bench reliability-verify reliability.json`. גם הכינוי `bernstein eval --reliability` דורש `--stub-signer`.

לתוצאות בדיקה קריאות למכונה, השתמשו ב־`bernstein govern audit --format json` או ב־`--format sarif`, וב־`--strict --quiet` כתנאי מעבר ב־CI. ראו [govern audit](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/governance.md#govern-audit-machine-readable-output-and-ci-gates). חבילת הראיות `cosai` כוללת את קטגוריות איומי ה־MCP מהגרסה המקובעת של המסמך מתאריך 2026-01-08, ומציינת את הפערים שנותרו בכיסוי.

הפקודה `bernstein delegation verify RUN` משווה את שרשרת הקבלות לערך הראש הסופי ולמספר שלבי ההאצלה, שנחתמו במניפסט הריצה באמצעות HMAC עם מפתח הביקורת. כך היא מזהה מחיקה של סוף השרשרת, החלפה והארכת השרשרת לאחר סגירת הריצה, לרבות שכתוב ההצהרה ללא המפתח. הסרת ההצהרה משאירה את הריצה לא שלמה (קוד יציאה `3`), והיא לעולם אינה נחשבת תקינה. הבדיקה אינה מזהה שימוש חוזר בתמונת מצב אותנטית ישנה יותר ואינה מגינה מפני גורם כותב המחזיק במפתח הביקורת. ראו את [תהליך אימות ההאצלה](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/delegation-verify.md).

`self-conformance-bench-v1` בודק חמש דרכים לשיבוש חבילת תוצאות של מבחני ביצועים, באמצעות דגימות בקרה חתומות ואימות חוזר ללא חיבור לרשת; ראו [מדריך](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/bench-envelope-conformance.md).

### איך זה עובד
<!-- l10n: en="how it works" hash="sha256:826a5064ea8c" -->

כל יעד מתקדם דרך ארבעה שלבים:

1. **פירוק (Decompose)**. המנהל מחלק את היעד למשימות עם תפקידים, קבצים ותנאי סיום.
2. **הפעלה (Spawn)**. הפעלה שכוללת כתיבת קוד מקבלת בדרך כלל [עץ עבודה של Git](https://git-scm.com/docs/git-worktree). הפעלה לתוצרים בלבד מקבלת תיקייה.
3. **אימות (Verify)**. רכיב הבקרה בודק את התנאים שהוגדרו, למשל הצלחה בבדיקות או קיום הקבצים הנדרשים.
4. **מיזוג (Merge)**. לאחר מעבר בדיקות המיזוג אפשר למזג את השינויים לענף היעד. מדיניות הניסיונות החוזרים קובעת איך לטפל בכישלונות.

בעת יצירת משימת משנה דרך REST, שלחו את [`idempotency_key`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/bare-tasks.md#retry-a-subtask-split). אם התשובה לא התקבלה, השתמשו באותו ערך בניסיון החוזר.

מדוע המתזמן נכתב ב-Python טהור ואילו פשרות נובעות מכך: [מדוע דטרמיניסטי](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/architecture/WHY_DETERMINISTIC.md).

בדיקת `can_spawn()` במנגנון מעקב העלויות מחזירה `False` כאשר ההוצאה המצטברת לאחר התיקון מגיעה לסף העצירה שהוגדר לתקציב או חורגת ממנו, גם אם לא דווח על טוקנים חדשים. לאחר הפעלה מחדש, מוני הטוקנים שנשמרו לבדם אינם מאפשרים לשחזר את העלות המצטברת המדויקת שדווחה קודם לכן עבור שילוב מסוים של סוכן, משימה ומודל.

גם מעקב התקציב בזמן אמת וגם קורא קובצי `.tokens` משתמשים בתעריף הייעודי של `gpt-5.4-mini`.

כאשר רכיב עבודה שרץ בתוך אותו תהליך מסתיים מעצמו, יומן הקריאות למודל מתעד אם הוא הצליח או נכשל ושומר את החלק הזמין מסוף יומן הריצה שלו. [עיון ברשומה של קריאה למודל](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/cost-optimization.md#cost-monitoring).

### פקודות יומיומיות
<!-- l10n: en="everyday commands" hash="sha256:2186c7874f96" -->

```bash
cd your-project
bernstein init                    # set goal in bernstein.yaml unless using --from-plan
bernstein -g "Add rate limiting"  # agents spawn, work in parallel, verify, exit
bernstein live                    # watch progress in the TUI dashboard
bernstein run plan.yaml           # multi-stage plan: skip LLM planning, execute directly
bernstein stop                    # graceful shutdown with drain
```

אם משימה בהרצת SSH מנותקת מסתיימת בקוד יציאה שאינו אפס, המשימה וההרצה נכשלות. קוד היציאה נשמר באישור הביצוע של המשימה, והמשימות הבאות נשארות בהמתנה.

כל ממשק המפעיל (אוטומציית PR, תזמונים, גשרי צ'אט, תהליך autofix ברקע) מפורט ב[פקודות מפעיל](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/commands.md). [`bernstein mcp catalog install`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/mcp-catalog.md) מזהיר כאשר למזהה מנוהל אחר יש אותן הגדרות הפעלה ואותה גרסה.

`bernstein workflow` מריץ גרפי DAG הצהרתיים ב-YAML המורכבים מצומתי סוכן / פקודה / לולאה - עם תמיכה בחידוש עבור ריצות שהופסקו:

```bash
bernstein workflow run idea-to-pr -g "Add JWT auth"   # prints run_id
bernstein workflow resume <run_id> -g "Add JWT auth" # picks up at the first non-completed node
```

פקודות זרימת העבודה הישירות שומרות נקודות שמירה ב־`runs/<run_id>/` יחסית לספריית העבודה הנוכחית. החידוש מאמת את הגיבוב של המניפסט המקורי. אם גיבוב היעד נשמר, יש למסור את הערך המקורי המדויק של `-g`, גם בשימוש ב־`-m`. אפשר להשמיט את `-g` אם היעד המקורי היה ריק, או אם זו הרצה ישנה שאף הנחיית סוכן שנותרה בה אינה יכולה להשתמש ב־`{goal}`. ראה [מניפסטים של זרימת עבודה](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/workflows.md). צומתי ניקוי יכולים להגדיר `always_run: true` כדי לפעול לאחר כשל פקודה או כשל שיגור, מבלי להפוך ריצה שבוטלה להצלחה (שער השלמת סוכן נמצא במעקב ב-[#6639](https://github.com/sipyourdrink-ltd/bernstein/issues/6639)).

לולאת פקודות מתחדשת מנקודת הביקורת האחרונה במסגרת מגבלת האיטרציות המקורית. אם ייתכן שפקודה או בדיקת תנאי כבר בוצעה בלי שתוצאתה נשמרה, החידוש נעצר. אם ייתכן שהלולאה כבר התחילה, גם היעדר נקודת ביקורת עוצר את החידוש. לפני התחלת ריצה חדשה, בדקו את השפעות הפעולה.

`bernstein compliance controls` מציגה את ערכות הבדיקות לכל בקרה ואת המדידה המלאה האחרונה, אם קיימת. [כיסוי הבדיקות](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/compliance/regulator-mapped-packs.md#cli-inspection)

שערי היגיינה של המאגר: `bernstein readme-l10n verify` מכשיל PR שבו קובצי README מתורגמים סטו מהמקור האנגלי (תוך ציון החלק המיושן), ו-`bernstein readme-l10n sync` מצמיד אותם מחדש לאחר עריכה באנגלית. ראה [readme-l10n](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/playbooks/readme-l10n.md).

### סוכנים נתמכים
<!-- l10n: en="supported agents" hash="sha256:a8145514c9c1" -->

Claude Code, Codex CLI, Gemini CLI, GitHub Copilot CLI, Cursor, Aider, Goose, Muse Code, OpenAI Agents SDK, Amp, Cody, Continue, Devin Terminal, Junie, Kilo, Kiro, AWS Q Developer, Ollama, OpenCode, OpenHands, Open Interpreter, gptme, Plandex, AIChat, Letta Code, Qwen ועוד. [אינדקס המתאמים](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/adapters/index.md) כולל פקודות התקנה עבור 30 מהם. הפקודה `bernstein integrations list` מונה את כל 57 האינטגרציות המחוברות מ-`src/bernstein/adapters/registry.py`, מקור האמת היחיד. 55 מהן הן מתאמי סוכנים לבחירה; שתי השורות האחרות הן רכיב הבדיקה `mock` ופרופיל נקודות הקצה `self-hosted-endpoints`. כל כלי אחר עם דגל `--prompt` פועל דרך המעטפת הגנרית. `bernstein adapters list` → `Selectable CLI agent adapter names: 55` (`generic`; `agy` = `antigravity`).

אפשר לשלב מודלים מקומיים ומודלים בענן באותה הרצה. הפקודה `bernstein integrations list --installed` מציגה מתאמים שקובצי ההפעלה שלהם נמצאים ב־`PATH`.

ב־Codex אפשר לבחור מודל שזמין בחשבון שלך באמצעות `--model`. לאחר השלמת משימה ב־Codex, אפשר לשחזר באמצעות Bernstein את מספר הטוקנים מיומן ההפעלה.

ב־Aider, קבצים קיימים שמשימה מציינת ב־`owned_files` נפתחים לעריכה ללא בקשת אישור.

### מעבר לעמוד הראשי
<!-- l10n: en="beyond the front page" hash="sha256:4b28e430895b" -->

כל החומר המעמיק נמצא ב[אתר התיעוד](https://docs.bernstein.run/):

| עמוד | מה הוא מכסה |
|---|---|
| [capabilities](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/capabilities.md) | רשימת היכולות המלאה: מצב שרת MCP, כרטיסי סוכן חתומים, מנועי sandbox, יעדי שמירת ארטיפקטים, מיפוי רגולטורי |
| [Agent Manifest export](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/agent-manifest.md) | `bernstein manifest export-agent` · `composition-only` · `0.2` COSE · `agent-manifest==0.15.0` |
| [`bernstein_create_task`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/bare-tasks.md) | `POST /api/v1/tasks` → `bernstein_claim` → `bernstein_complete` |
| [שרת MCP](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/mcp/server.md) | stdio מקומי ו-Streamable HTTP באירוח המפעיל עבור MCP `2026-07-28` ולקוחות ותיקים; אימות קבלות לקריאה בלבד ב-`mcp.bernstein.run`; שאלות על המאגר דרך [DeepWiki](https://deepwiki.com/sipyourdrink-ltd/bernstein) |
| [who this is for](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/use-cases.md) | היכן נוצר הערך ומתי Bernstein אינו הכלי המתאים |
| [workflows](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/workflow-manifests.md) | גרפי DAG הצהרתיים ב-YAML המורכבים מצומתי סוכן / פקודה / לולאה |
| [web UI](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/gui/index.md) | לוח בקרה בדפדפן המבוסס על אותו API בו משתמש ה-TUI (יצירה וסקירה של משימות) |
| [מצב העובדים באשכול](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/cluster-mode.md#worker-health-telemetry) (`bernstein worker`) | עובד מפסיק לקבל משימות חדשות כאשר נפח הדיסק הפנוי, השימוש בזיכרון או השהיית הרשת חורגים מהספים שהוגדרו. |
| [Prometheus ו-Grafana](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/observability-overview.md#prometheus--grafana-wiring) | יש לאסוף מדדים מ־`/metrics` ולייבא לוח בקרה המציג את מספר המשימות המעובדות בדקה, את הסוכנים הפעילים, את אורך התור ואת העלות. |
| [datasources](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/datasources.md) | קבלות שאילתות לקריאה בלבד ומנהל התקן הקושר כל תוצאה לתמונת הסכמה המתאימה |
| [agent catalogs](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/agent-catalogs.md) | הפנה תפקידים להגדרות סוכנים מחוץ לתבניות המובנות — ספריית YAML/SKILL.md כללית או מבנה תוסף של Claude Code |
| [security](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/security.md) | כרטיס ניקוד, בדיקות עמידות (fuzzing), הקשחה |
| [architecture](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/architecture/ARCHITECTURE.md) | כיצד המערכת פועלת מתחת למכסה המנוע |
| [`bernstein compaction log`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/context-compaction.md) | מתעד חיסכון מכיווץ יזום רק לאחר ששרת המשימות מאשר את התיאור החדש |
| [אזכורים שתועדו](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/mentions.md) | מדריכים, עלונים וציטוטים |
| [A2A JSON-RPC](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/a2a-server.md) | ממשק משימות A2A 1.0 בהפעלה לפי בחירה, עם שמירת תאימות ל־0.3 |

### מדוע השם הזה?
<!-- l10n: en="why the name?" hash="sha256:e9839a1c718d" -->

Bernstein נקרא על שמו של ליאונרד ברנשטיין, המנצח והמלחין האמריקאי. מנגנון התזמור של הפרויקט מנהל צוות של סוכני AI כפי שברנשטיין ניצח על הפילהרמונית של ניו יורק: כל נגן נכנס בזמן, הפרטיטורה דטרמיניסטית, והמנצח אחראי לתוצאה הסופית. מטפורת המנצח מתארת את יכולת התזמור של Bernstein למשימות סוכנים שמפיקות קוד, דוחות מחקר או מערכי נתונים.

Bernstein נוצר כשכבת בקרה דטרמיניסטית למניעת מיזוגים לא דטרמיניסטיים ומצבים לא מאומתים בין סוכני קוד מקבילים. Apache-2.0. גרסאות ותיעוד: [bernstein.run](https://bernstein.run).

### אנחנו ממליצים
<!-- l10n: en="we recommend" hash="sha256:d69a390ecaf2" -->

<a href="https://trace.agentrust-io.com/#gh-light-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-trace-light.svg?v=editorial-2#gh-light-mode-only" width="173" height="20" alt="Bernstein recommends TRACE"></a><a href="https://trace.agentrust-io.com/#gh-dark-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-trace-dark.svg?v=editorial-2#gh-dark-mode-only" width="173" height="20" alt="Bernstein recommends TRACE"></a>
<a href="https://agentrust-io.com/#gh-light-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-agentrust-light.svg?v=editorial-2#gh-light-mode-only" width="191" height="20" alt="Bernstein recommends AgenTrust"></a><a href="https://agentrust-io.com/#gh-dark-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-agentrust-dark.svg?v=editorial-2#gh-dark-mode-only" width="191" height="20" alt="Bernstein recommends AgenTrust"></a>
<a href="https://claude.com/#gh-light-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-claude-light.svg?v=editorial-2#gh-light-mode-only" width="173" height="20" alt="Bernstein recommends Claude"></a><a href="https://claude.com/#gh-dark-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-claude-dark.svg?v=editorial-2#gh-dark-mode-only" width="173" height="20" alt="Bernstein recommends Claude"></a>

### תרומה, תמיכה, רישיון
<!-- l10n: en="contributing, support, license" hash="sha256:cb937af4a6cc" -->

הצעות PR מתקבלות בברכה; [CONTRIBUTING.md](https://github.com/sipyourdrink-ltd/bernstein/blob/main/CONTRIBUTING.md) מפרט הגדרות וסגנון קוד. דיווחי אבטחה יש להעביר דרך [SECURITY.md](https://github.com/sipyourdrink-ltd/bernstein/blob/main/SECURITY.md). יצירת קשר: [forte@bernstein.run](mailto:forte@bernstein.run).

מטא-נתונים לציטוט נמצאים ב-[CITATION.cff](https://github.com/sipyourdrink-ltd/bernstein/blob/main/CITATION.cff). רישיון: [Apache-2.0](https://github.com/sipyourdrink-ltd/bernstein/blob/main/LICENSE); שם הפרויקט מוגן בנפרד ב-[TRADEMARKS.md](https://github.com/sipyourdrink-ltd/bernstein/blob/main/TRADEMARKS.md).

---

[Alex Chernysh](https://alexchernysh.com) &middot; [GitHub](https://github.com/chernistry) &middot; [X](https://x.com/alex_chernysh) &middot; [bernstein.run](https://bernstein.run) &middot; [task notifications](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/notifications.md#role-task-subscriptions-sse)

<!-- mcp-name: io.github.sipyourdrink-ltd/bernstein -->
