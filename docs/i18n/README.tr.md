<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/readme-banner-dark.webp">
  <img alt="Bernstein: An open-source governance layer for AI agents. Chords: Gm9, C13(♭9), Fmaj9/A, F6/9." src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/readme-banner-light.webp" width="820">
</picture>

<br>

> *"To achieve great things, two things are needed: a plan and not quite enough time."* - [attributed to](https://quoteinvestigator.com/2020/08/19/plan-time/) Leonard Bernstein (listen to the maestro [here](https://patefona.com/), completely free)

### AI ajanları için açık kaynak governance katmanı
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

> **Durum: beta.** Bernstein’ın bakımını bir kişi üstleniyor. Küçük sürümlerde arayüzler değişebilir. Kullandığınız sürümü sabitleyin. [Gerileme bildirin](https://github.com/sipyourdrink-ltd/bernstein/issues).

Bernstein, AI ajanları için açık kaynak governance katmanıdır. policy as code üzerinde çalışır: politikayı sen yazarsın - kim neyi yapabilir, ne onay ister, ne kayıt altına alınmalı - Bernstein da bunu uygular ve doğrulanabilir kaydı üretir. Deterministik bir zamanlayıcı - koordinasyon döngüsünde model yok - ajanları paralel çalıştırır, ürettiklerini kapılardan geçirir ve her adımı kaydeder; böylece bir çalıştırma sonradan, çevrimdışı, yalnızca artefaktlardan doğrulanabilir. CLI kod ajanları kutudan çıktığı gibi çalışır (Claude Code, Codex, Gemini CLI), ve aynı katman her ajan iş yükünü governe eder: çıktı bir diff, bir araştırma raporu, bir veri kümesi ya da bir denetim kanıt paketi olabilir. Air-gap kurulum profili dahildir. Apache-2.0.

### bir bakışta
<!-- l10n: en="at a glance" hash="sha256:72692977a163" -->

Zamanlayıcıyı yerel olarak çalıştırabilir, çalıştırma kaydını bilgisayarınızda tutabilirsiniz.

- **Koordinasyon döngüsünde LLM yok.** Python zamanlayıcısı, plan ve görevlerin güncel durumuna göre hazır görevleri belirler.
- **Donanım anahtarı kanıtları.** Çevrimdışı PIV muhafaza ve FIDO2 onay doğrulayıcıları, sabitlenmiş güven ve açık zaman ile aynı makbuz protokolünü kullanır. Token muhafazası TRACE güven seviyelerini yükseltmez. [Donanım anahtarı kanıtları](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/hardware-key-evidence.md).
- **Sonradan doğrulanabilir.** Yeniden oynatma doğrulaması günlükteki ilk uyuşmazlığı bildirir. Ayrıca HMAC zincirli bir denetim günlüğü için `BERNSTEIN_AUDIT=1` ayarını kullanın.
- **Oturum çalışma alanları** Varsayılan olarak kodlama görevleri içeren gruba Git çalışma ağacı, yalnızca çıktı üreten gruba `.sdd/workspaces/` altında bir dizin verilir. Çalışma ağaçları kapatıldığında oturumlar aynı çalışma kopyasını paylaşır. [Yalıtım seçenekleri](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/architecture/sandbox.md). Çalışma kopyası ayrıdır, ancak komutlar ana makinenin izinleriyle çalışmaya devam eder.
- **Bağdaştırıcı seçimi** `bernstein adapters list`, `--prompt` sarmalayıcısı dahil seçilebilir 55 adı listeler.

Tam liste [yetenekler sayfasında](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/capabilities.md) yer alır; [özellik matrisi](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/FEATURE_MATRIX.md) kapsamlı dizindir.

Görev sunucusu, yeni görevlerin alınması için durumu kalıcı olarak saklanan, operatör denetimli bir kapıyı destekler; [kılavuza](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/claim-admission.md) bakın.

Rol bağdaştırıcısı ilkesi, ayrı ayrı belirtilmeyen roller için isteğe bağlı bir varsayılan izin listesi destekler; [kılavuza](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/role-adapter-policy.md) bakın.

### bir çalıştırma nasıl görünür
<!-- l10n: en="what a run looks like" hash="sha256:09e9d6914342" -->

Aşamalar, roller ve bağımlılıklar [`.bernstein/workflows/audit-evidence-pack.yaml`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/.bernstein/workflows/audit-evidence-pack.yaml) dosyasındadır. Planı depo kökünden `bernstein workflow run audit-evidence-pack --dry-run` ile önizleyin.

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

Bu örnekte `assemble-pack` görevinin rolü `docs` olarak tanımlıdır. `validate` aşaması yalnızca `qa` ve `security` rollerine izin verdiğinden rol filtresi bu görevi dışlar. [Çıktı sözleşmesi](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/artifacts.md) sonucu ve denetimleri tanımlar. Diğer örnekler [`.bernstein/scenarios/`](https://github.com/sipyourdrink-ltd/bernstein/tree/main/.bernstein/scenarios) dizinindedir.

Yeniden denemeler `dispatch_tier` değerini korur; görev yeniden açılırken seviye açıkça seçilebilir. [Dağıtım seviyesi sözleşmesine](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/task-tier-classification.md#retry-and-reopen) bakın.

### kurulum ve çalıştırma
<!-- l10n: en="install and run" hash="sha256:2606d7923489" -->

```bash
uv tool install bernstein    # or: pipx install bernstein
bernstein demo               # zero-key local run (4 mock tasks); prints project path & run_id
# Inside the printed demo directory, sign and verify your own receipt offline:
openssl genpkey -algorithm ED25519 -out demo.key && openssl pkey -in demo.key -pubout -out demo.pub
bernstein verify run <run_id> --signing-key-path demo.key
bernstein verify receipt .sdd/runs/<run_id>/run-receipt.json --public-key demo.pub
```

Görevi bir çalışma dalından başlatın. Bernstein doğrulanan değişiklikleri geçerli dalla birleştirir. Varsayılan daldayken değişiklikleri birleştirebilecek çalıştırmaları durdurur. Bir çekme isteği açmadan önce değişiklikleri çalışma dalında inceleyin.

pipx, pip, brew, dnf, npm ve Docker [kurulum kılavuzunda](https://docs.bernstein.run/en/latest/getting-started/install/) ele alınmıştır; yalıtılmış paket kendi [air-gap kılavuzuna](https://docs.bernstein.run/en/latest/installation/air-gap/) sahiptir. İşletim kontrolleri: `doctor --json`, `worktrees list --no-size`, `worktrees sweep`, [doctor](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/doctor.md), [worktrees](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/worktrees.md#task-terminal-lane-sweep), [quarantine](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/declaration-quarantine.md).

[GHCR](https://ghcr.io/sipyourdrink-ltd/bernstein) &middot; [GitHub Codespaces](https://codespaces.new/sipyourdrink-ltd/bernstein?quickstart=1)

<img alt="Benzetimli ajanlar eklenen dört hatayı düzeltir ve operatör makbuzu çevrimdışı doğrular" src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/demo-run/demo.gif" width="820">

Kayıt, makbuz ve açık anahtar [`docs/assets/demo-run/`](https://github.com/sipyourdrink-ltd/bernstein/tree/main/docs/assets/demo-run) dizinindedir. Bu komut, kaydedilmiş çalıştırmayı demo anahtarıyla çevrimdışı doğrular.

```bash
bernstein verify receipt docs/assets/demo-run/run-receipt.json \
    --public-key docs/assets/demo-run/run-receipt.pub.pem
```

`scripts/record_demo.sh` makbuzu imzalar, demo ve doğrulama kayıtlarını birleştirir ve oynatma hızını ayarlar. Değiştirilmiş bir makbuzun doğrulaması `2` (`TAMPER DETECTED`) döndürebilir.

İki panel de görev API’sini okur. `bernstein live` içinde sütunlar ayrı ayrı kaydırılabilir.

| ![A two-column terminal dashboard - agents with their live logs on the left, the task board on the right - with a full-width activity feed and a cost line underneath](https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/tui-agents.png) | ![A browser dashboard listing sixty-two tasks with eleven running, one of them opened to its working-tree diff](https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/webui-agents-diffs.png) |
|:---:|:---:|
| `BERNSTEIN_SERVER_URL="<task-server-url>"` `bernstein live` — terminal kontrol paneli (uzak çalışan düğümleri) | `<task-server-url>/ui/` — GUI dosyaları kuruluysa çalışan görev sunucusunun tarayıcı kontrol paneli. `bernstein gui serve` geçerli çalışma alanında bağımsız bir sunucu başlatır. |

[Telefonda](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/gui/mobile.md#layout-on-a-phone) görünümü değiştirmek için menüyü açın. İlerlemeyi, günlükleri veya yürütme izini görmek için göreve dokunun.

Sunucu kimlik doğrulaması gerektiriyorsa terminal için `BERNSTEIN_AUTH_TOKEN` ayarlayın ve tarayıcının giriş ekranına yetkili bir token girin. [GUI authentication](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/gui/index.md#quickstart).

### bir çalıştırmayı kanıtlayın
<!-- l10n: en="prove a run" hash="sha256:19086befa83d" -->

Buradaki determinizm, inanca dayalı kabul ettiğiniz bir şey değil, bizzat kontrol ettiğiniz bir şeydir. Denetim etkinleştirilmiş olarak bir kez çalıştırın, ardından kaydedilenleri doğrulayın:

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

Günlük her çalıştırmada yazılır; soy kütüğü omurgası her zaman açıktır ve soy kütüğü taşıyan her adım için bir girdi kazanır, böylece kısa bir çalıştırma geçerli, boş bir omurga ile tamamlanabilir. `bernstein audit verify`, yalnızca çalıştırma `BERNSTEIN_AUDIT=1`, bir uyumluluk ön ayarı veya `bernstein run --audit` ile başlatıldığında kontrol edilecek bir zincire sahiptir. `--audit` bayrağı `bernstein run` komutuna aittir; yukarıdaki `bernstein -g` biçiminde ortam değişkenini ayarlayın.

İmzalama anahtarı verildiğinde Bernstein günlük başını, varsa köken zincirinin başını ve isteğe bağlı denetim aralığını içeren bir [çalıştırma makbuzu](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/deterministic-replay.md#signed-run-receipt-one-file-offline-verification) imzalar. İmzayı çevrimdışı doğrulamak için `--public-key` ile operatörün Ed25519 açık anahtarını kullanın. Bu anahtar belirtilmezse yalnızca bütünlük denetlenir. Değişiklik saptanırsa komut `2` döndürür. Eksiksizliği kanıtlamak için günlük başı ve olay sayısı ayrıca bağımsız bir mühürle korunmalıdır.

Web arayüzünde **Governance** bölümünü açın ve çalıştırma makbuzunu sunucuda denetlemek için **Verify a receipt** seçeneğini kullanın. Tarayıcı yalnızca bütünlük denetiminin sonucunu ve anahtarın kaynağını gösterir. Bkz. [Governance operator guide](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/governance.md#verifying-a-dropped-receipt).

Yayımlanmış çıktılar için [50. madde kanıt paketi](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/compliance.md#article-50-content-credential-evidence-pack), UTC tarih aralığına karşılık gelen ve daha önce düzenlenmiş içerik kökeni belgelerini toplar, kapsamdaki eksikleri bildirir. Denetçi, ZIP arşivini ve arşivin imzalarını çevrimdışı doğrulayabilir.

`bernstein bench run golden-v1 --reliability 3 --stub-signer --out reliability.json` ile bir [güvenilirlik makbuzu](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/eval/reliability.md) deneyin. Benzetimli bağdaştırıcı her denemeyi geçer. `pass^3` üç denemeyi de geçen görevlerin oranını, `pass@1` en az birini geçenlerin oranını gösterir. Çevrimdışı doğrulama için `bernstein bench reliability-verify reliability.json` kullanın. `bernstein eval --reliability` takma adı da `--stub-signer` gerektirir.

Makine tarafından okunabilir denetim sonuçları için `bernstein govern audit --format json` veya `--format sarif`, CI geçiş koşulu için `--strict --quiet` kullanın. Bkz. [govern audit](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/governance.md#govern-audit-machine-readable-output-and-ci-gates). `cosai` kanıt paketi, 2026-01-08 tarihli belgenin sabitlenmiş sürümündeki MCP tehdit sınıflarını içerir ve kalan kapsam boşluklarını belirtir.

`bernstein delegation verify RUN`, makbuz zincirini çalıştırma manifestinde denetim anahtarıyla HMAC kullanılarak mühürlenmiş son başlık ve atlama sayısıyla karşılaştırır. Böylece kuyruğun silinmesini, değiştirmeyi ve kapanış sonrası zincirin uzatılmasını, bildirimin anahtar olmadan yeniden yazılması dahil, tespit eder. Bildirimin kaldırılması çalıştırmayı eksik bırakır (çıkış kodu `3`); çalıştırma hiçbir zaman geçerli sayılmaz. Bu denetim, eski ve özgün bir anlık görüntünün yeniden kullanılmasını tespit etmez ve denetim anahtarını elinde tutan bir yazara karşı koruma sağlamaz. Bkz. [yetki devri doğrulama iş akışı](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/delegation-verify.md).

`self-conformance-bench-v1`, imzalı kontrol örnekleri ve çevrimdışı yeniden oynatma ile kıyaslama paketine müdahaleye yönelik beş testi ölçer; [kılavuza](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/bench-envelope-conformance.md) bakın.

### nasıl çalışır
<!-- l10n: en="how it works" hash="sha256:826a5064ea8c" -->

Her hedef dört aşamadan geçer:

1. **Ayrıştırma (Decompose)**. Yönetici hedefi rolleri, dosyaları ve tamamlanma koşulları olan görevlere ayırır.
2. **Başlatma (Spawn)**. Kodlama oturumu genellikle bir [Git çalışma ağacı](https://git-scm.com/docs/git-worktree) alır. Yalnızca çıktı üreten oturum bir dizin alır.
3. **Doğrulama (Verify)**. Denetleyici testlerin geçmesi veya gerekli dosyaların bulunması gibi yapılandırılmış koşulları kontrol eder.
4. **Birleştirme (Merge)**. Birleştirme kontrollerinden sonra değişiklikler hedef dala alınabilir. Başarısız görevler için yeniden deneme ilkesi uygulanır.

REST üzerinden bir alt görev oluştururken [`idempotency_key`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/bare-tasks.md#retry-a-subtask-split) gönderin. Yanıt kaybolursa aynı değerle yeniden deneyin.

Zamanlayıcının neden saf Python olduğu ve bunun getirdiği ödünleşimler: [neden deterministik](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/architecture/WHY_DETERMINISTIC.md).

Düzeltilmiş toplam harcama bütçe için belirlenen durdurma eşiğine ulaştığında veya bu eşiği aştığında, yeni token bildirilmemiş olsa bile maliyet izleyicisinin `can_spawn()` denetimi `False` döndürür. Yeniden başlatıldıktan sonra, belirli bir ajan, görev ve model birleşimi için daha önce bildirilen kesin toplam maliyet yalnızca kayıtlı token sayılarından çıkarılamaz.

Hem anlık bütçe takibi hem de `.tokens` okuyucusu `gpt-5.4-mini` modeline özel tarifeyi kullanır.

Aynı süreç içinde çalışan bir işçi kendiliğinden sonlandığında model çağrısı defteri, işçinin başarılı mı yoksa başarısız mı olduğunu kaydeder ve günlüğünün erişilebilir son bölümünü saklar. [Bir model çağrısı kaydını inceleyin](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/cost-optimization.md#cost-monitoring).

### günlük komutlar
<!-- l10n: en="everyday commands" hash="sha256:2186c7874f96" -->

```bash
cd your-project
bernstein init                    # set goal in bernstein.yaml unless using --from-plan
bernstein -g "Add rate limiting"  # agents spawn, work in parallel, verify, exit
bernstein live                    # watch progress in the TUI dashboard
bernstein run plan.yaml           # multi-stage plan: skip LLM planning, execute directly
bernstein stop                    # graceful shutdown with drain
```

Bağlantısı terminalden ayrılmış bir SSH çalıştırmasındaki görev sıfırdan farklı bir çıkış koduyla sonlanırsa hem görev hem de çalıştırma başarısız olur. Çıkış kodu görev makbuzuna kaydedilir ve sonraki görevler beklemede kalır.

Operatör arayüzünün tamamı (PR otomasyonu, zamanlamalar, sohbet köprüleri, autofix arka plan programı) [operatör komutları](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/commands.md) sayfasındadır. [`bernstein mcp catalog install`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/mcp-catalog.md) başka bir yönetilen ID aynı başlatma ayarlarına ve sürüme sahipse uyarır.

`bernstein workflow`, ajan, komut ve döngü düğümlerinden oluşan bildirimsel YAML DAG'larını çalıştırır - kesintiye uğramış çalıştırmalar için devam ettirme desteğiyle:

```bash
bernstein workflow run idea-to-pr -g "Add JWT auth"   # prints run_id
bernstein workflow resume <run_id> -g "Add JWT auth" # picks up at the first non-completed node
```

Doğrudan workflow komutları kontrol noktalarını geçerli çalışma dizinine göre `runs/<run_id>/` altında kaydeder. Sürdürme sırasında özgün manifestin özeti doğrulanır. Hedef özeti kayıtlıysa `-m` ile birlikte kullanıldığında da özgün `-g` değerini aynen verin. Özgün hedef boşsa veya eski bir çalıştırmada kalan ajan istemlerinin hiçbiri `{goal}` kullanamıyorsa `-g` seçeneğini atlayabilirsiniz. Bkz. [workflow manifestleri](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/workflows.md). Temizleme düğümleri, bir komut veya dağıtım hatasından sonra yarıda kesilen bir çalıştırmayı başarıya dönüştürmeden çalışmak üzere `always_run: true` ayarlayabilir (ajan tamamlama kapı kontrolü [#6639](https://github.com/sipyourdrink-ltd/bernstein/issues/6639) içinde takip edilmektedir).

Komut döngüsü, ilk yineleme sınırını koruyarak son kontrol noktasından devam eder. Sonucu kaydedilmeden bir komut çalıştırılmış veya bir koşul değerlendirilmiş olabilirse devam işlemi durur. Döngü zaten başlamış olabilecekse eksik bir kontrol noktası da devam işlemini durdurur. Yeni bir çalıştırma başlatmadan önce işlemin etkilerini inceleyin.

`bernstein compliance controls` her kontrol için test takımlarını ve varsa son tam ölçümü gösterir. [Karşılaştırma testlerinin kapsamı](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/compliance/regulator-mapped-packs.md#cli-inspection)

Depo hijyen kapıları: `bernstein readme-l10n verify`, çevrilmiş README'leri İngilizce kaynaktan sapan bir PR'ı başarısız kılar (güncelliğini yitirmiş bölümü adlandırarak); `bernstein readme-l10n sync`, İngilizce düzenlemelerden sonra bunları yeniden bağlar. Bkz. [readme-l10n](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/playbooks/readme-l10n.md).

### desteklenen ajanlar
<!-- l10n: en="supported agents" hash="sha256:a8145514c9c1" -->

Claude Code, Codex CLI, Gemini CLI, GitHub Copilot CLI, Cursor, Aider, Goose, Muse Code, OpenAI Agents SDK, Amp, Cody, Continue, Devin Terminal, Junie, Kilo, Kiro, AWS Q Developer, Ollama, OpenCode, OpenHands, Open Interpreter, gptme, Plandex, AIChat, Letta Code, Qwen ve daha fazlası. [Adaptör dizini](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/adapters/index.md) bunlardan 30'u için kurulum komutlarını içerir. `bernstein integrations list`, neyin çözümlendiğine dair tek doğruluk kaynağı olan `src/bernstein/adapters/registry.py` dosyasındaki 57 bağlı entegrasyonun tamamını listeler. Bunların 55'u seçilebilir ajan adaptörleridir; diğer iki satır ise test taslağı `mock` ve uç nokta profili `self-hosted-endpoints`tir. `--prompt` bayrağına sahip diğer her şey genel sarmalayıcı aracılığıyla çalışır. `bernstein adapters list` → `Selectable CLI agent adapter names: 55` (`generic`; `agy` = `antigravity`).

Yerel ve bulut modellerini aynı çalıştırmada kullanın. `bernstein integrations list --installed`, çalıştırılabilir dosyaları `PATH` üzerinde bulunan bağdaştırıcıları listeler.

Codex kullanırken hesabınızda kullanılabilen bir modeli `--model` ile seçin. Codex görevi tamamlandığında Bernstein, oturum günlüğünden token sayılarını alabilir.

Aider kullanırken, bir görevin `owned_files` içinde belirttiği mevcut dosyalar onay istenmeden düzenlenmek üzere açılır.

### ön sayfanın ötesinde
<!-- l10n: en="beyond the front page" hash="sha256:4b28e430895b" -->

Daha derinlemesine tüm konular [belgelendirme sitesinde](https://docs.bernstein.run/) yer alır:

| sayfa | kapsamı |
|---|---|
| [capabilities](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/capabilities.md) | tam yetenek listesi: MCP sunucu modu, imzalı ajan kartları, sandbox arka uçları, yapıt havuzları, düzenleyici eşlemeler |
| [Agent Manifest export](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/agent-manifest.md) | `bernstein manifest export-agent` · `composition-only` · `0.2` COSE · `agent-manifest==0.15.0` |
| [`bernstein_create_task`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/bare-tasks.md) | `POST /api/v1/tasks` → `bernstein_claim` → `bernstein_complete` |
| [MCP sunucusu](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/mcp/server.md) | MCP `2026-07-28` ve eski istemciler için yerel stdio ve operatörün barındırdığı Streamable HTTP; `mcp.bernstein.run` üzerinden salt okunur makbuz doğrulama; depo soruları için [DeepWiki](https://deepwiki.com/sipyourdrink-ltd/bernstein) |
| [who this is for](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/use-cases.md) | değerin nerede oluştuğu ve Bernstein'ın nerede yanlış araç olduğu |
| [workflows](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/workflow-manifests.md) | ajan / komut / döngü düğümlerinden oluşan bildirimsel YAML DAG'ları |
| [web UI](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/gui/index.md) | TUI'nin kullandığı API üzerinde çalışan tarayıcı kontrol paneli (görev oluşturma ve inceleme) |
| [küme çalışanlarının durumu](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/cluster-mode.md#worker-health-telemetry) (`bernstein worker`) | Boş disk alanı, bellek kullanımı veya ağ gecikmesi belirlenen sınırların dışındayken çalışanlar yeni görev almaz. |
| [Prometheus ve Grafana](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/observability-overview.md#prometheus--grafana-wiring) | `/metrics` üzerinden metrikleri toplayın ve dakikada işlenen görev sayısını, etkin ajanları, kuyruk uzunluğunu ve maliyeti gösteren panoyu içe aktarın. |
| [datasources](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/datasources.md) | salt okunur sorgu makbuzları ve her sonucu türetildiği şema anlık görüntüsüne bağlayan sorgu sürücüsü |
| [agent catalogs](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/agent-catalogs.md) | rolleri yerleşik şablonların dışındaki ajan tanımlarına yönlendirin — genel bir YAML/SKILL.md dizini veya Claude Code eklenti düzeni |
| [security](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/security.md) | puan kartı, bulanık test (fuzzing), güvenlik sıkılaştırma |
| [architecture](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/architecture/ARCHITECTURE.md) | sistemin iç mekanizması ve çalışma prensibi |
| [`bernstein compaction log`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/context-compaction.md) | proaktif sıkıştırma tasarrufunu yalnızca görev sunucusu yeni açıklamayı onayladıktan sonra kaydeder |
| [İzlenen atıflar](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/mentions.md) | Dizinler, bültenler ve alıntılar |
| [A2A JSON-RPC](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/a2a-server.md) | isteğe bağlı etkinleştirilen A2A 1.0 görev arayüzü; 0.3 uyumluluğu korunur |

### neden bu isim?
<!-- l10n: en="why the name?" hash="sha256:e9839a1c718d" -->

Bernstein, adını Amerikalı orkestra şefi ve besteci Leonard Bernstein'dan almıştır. Projenin orkestratörü, AI ajanlarından oluşan bir ekibi, Bernstein'ın New York Filarmoni Orkestrası'nı yönettiği gibi yönetir: her müzisyen tam zamanında girer, partisyon deterministiktir, sonuçtan orkestra şefi sorumludur. Orkestra şefi benzetmesi, Bernstein’ın kod, araştırma raporları veya veri kümeleri üreten ajan görevlerini orkestre etme yeteneğini anlatır.

Bernstein, paralel çalışan kodlama ajanları arasında deterministik olmayan birleştirmeleri ve doğrulanmamış durumları önlemek için deterministik bir katman olarak başladı. Apache-2.0. Sürümler ve belgeler: [bernstein.run](https://bernstein.run).

### önerdiklerimiz
<!-- l10n: en="we recommend" hash="sha256:d69a390ecaf2" -->

<a href="https://trace.agentrust-io.com/#gh-light-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-trace-light.svg?v=editorial-2#gh-light-mode-only" width="173" height="20" alt="Bernstein recommends TRACE"></a><a href="https://trace.agentrust-io.com/#gh-dark-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-trace-dark.svg?v=editorial-2#gh-dark-mode-only" width="173" height="20" alt="Bernstein recommends TRACE"></a>
<a href="https://agentrust-io.com/#gh-light-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-agentrust-light.svg?v=editorial-2#gh-light-mode-only" width="191" height="20" alt="Bernstein recommends AgenTrust"></a><a href="https://agentrust-io.com/#gh-dark-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-agentrust-dark.svg?v=editorial-2#gh-dark-mode-only" width="191" height="20" alt="Bernstein recommends AgenTrust"></a>
<a href="https://claude.com/#gh-light-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-claude-light.svg?v=editorial-2#gh-light-mode-only" width="173" height="20" alt="Bernstein recommends Claude"></a><a href="https://claude.com/#gh-dark-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-claude-dark.svg?v=editorial-2#gh-dark-mode-only" width="173" height="20" alt="Bernstein recommends Claude"></a>

### katkıda bulunma, destek, lisans
<!-- l10n: en="contributing, support, license" hash="sha256:cb937af4a6cc" -->

PR'lar memnuniyetle karşılanır; [CONTRIBUTING.md](https://github.com/sipyourdrink-ltd/bernstein/blob/main/CONTRIBUTING.md) kurulum ve kod stilini içerir. Güvenlik bildirimleri [SECURITY.md](https://github.com/sipyourdrink-ltd/bernstein/blob/main/SECURITY.md) üzerinden yapılır. İletişim: [forte@bernstein.run](mailto:forte@bernstein.run).

Atıf meta verileri [CITATION.cff](https://github.com/sipyourdrink-ltd/bernstein/blob/main/CITATION.cff) dosyasındadır. Lisans: [Apache-2.0](https://github.com/sipyourdrink-ltd/bernstein/blob/main/LICENSE); proje adı [TRADEMARKS.md](https://github.com/sipyourdrink-ltd/bernstein/blob/main/TRADEMARKS.md) dosyasında ayrıca ele alınmıştır.

---

[Alex Chernysh](https://alexchernysh.com) &middot; [GitHub](https://github.com/chernistry) &middot; [X](https://x.com/alex_chernysh) &middot; [bernstein.run](https://bernstein.run) &middot; [task notifications](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/notifications.md#role-task-subscriptions-sse)

<!-- mcp-name: io.github.sipyourdrink-ltd/bernstein -->
