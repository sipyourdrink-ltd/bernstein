<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/readme-banner-dark.webp">
  <img alt="Bernstein: An open-source governance layer for AI agents. Chords: Gm9, C13(♭9), Fmaj9/A, F6/9." src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/readme-banner-light.webp" width="820">
</picture>

<br>

> *"To achieve great things, two things are needed: a plan and not quite enough time."* - [attributed to](https://quoteinvestigator.com/2020/08/19/plan-time/) Leonard Bernstein (listen to the maestro [here](https://patefona.com/), completely free)

### AI एजेंटों के लिए ओपन-सोर्स गवर्नेंस लेयर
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

> **स्थिति: beta।** Bernstein का रखरखाव एक व्यक्ति करता है। छोटे रिलीज़ में भी इंटरफ़ेस बदल सकते हैं। इस्तेमाल किए जाने वाले संस्करण को पिन करें। [दोबारा आई समस्या की रिपोर्ट करें](https://github.com/sipyourdrink-ltd/bernstein/issues)।

Bernstein AI एजेंटों के लिए ओपन-सोर्स गवर्नेंस लेयर है। यह policy as code पर चलता है: आप नीति लिखते हैं - कौन क्या कर सकता है, किसे स्वीकृति चाहिए, क्या दर्ज होना चाहिए - और Bernstein इसे लागू करता है और सत्यापन-योग्य रिकॉर्ड बनाता है। एक डिटर्मिनिस्टिक शेड्यूलर - कोऑर्डिनेशन लूप में कोई मॉडल नहीं - एजेंटों को समानांतर चलाता है, उनके आउटपुट को गेट से जाँचता है और हर कदम रिकॉर्ड करता है, इसलिए रन को बाद में, ऑफ़लाइन, केवल आर्टिफ़ैक्ट्स से सत्यापित किया जा सकता है। CLI कोडिंग एजेंट सीधे काम करते हैं (Claude Code, Codex, Gemini CLI), और यही लेयर किसी भी एजेंट वर्कलोड को गवर्न करती है: डिलिवरेबल एक diff, रिसर्च रिपोर्ट, डेटासेट या ऑडिट एविडेंस पैक हो सकता है। Air-gap इंस्टॉल प्रोफ़ाइल शामिल। Apache-2.0.

### एक नज़र में
<!-- l10n: en="at a glance" hash="sha256:72692977a163" -->

आप शेड्यूलर स्थानीय मशीन पर चला सकते हैं और रन का रिकॉर्ड वहीं रख सकते हैं।

- **कोऑर्डिनेशन लूप में कोई LLM नहीं।** Python शेड्यूलर योजना और कामों की मौजूदा स्थिति के आधार पर तय करता है कि कौन से काम तैयार हैं।
- **हार्डवेयर कुंजी का साक्ष्य.** ऑफ़लाइन PIV अभिरक्षा और FIDO2 अनुमोदन सत्यापक, निश्चित भरोसे और स्पष्ट समय के साथ एक ही रसीद प्रोटोकॉल साझा करते हैं। टोकन की अभिरक्षा TRACE के भरोसा स्तर नहीं बढ़ाती। [हार्डवेयर कुंजी का साक्ष्य](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/hardware-key-evidence.md).
- **बाद में जाँचा जा सकता है।** रीप्ले की जाँच जर्नल में मिलने वाला पहला अंतर बताती है। HMAC से जुड़ा ऑडिट लॉग भी रखने के लिए `BERNSTEIN_AUDIT=1` सेट करें।
- **सत्र के कार्यक्षेत्र** डिफ़ॉल्ट रूप से कोडिंग वाले बैच को Git वर्कट्री मिलता है। केवल आर्टिफ़ैक्ट वाले बैच को `.sdd/workspaces/` में एक डायरेक्टरी मिलती है। वर्कट्री बंद करने पर सत्र एक ही चेकआउट साझा करते हैं। [सैंडबॉक्स के विकल्प](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/architecture/sandbox.md) देखें। चेकआउट अलग होता है, लेकिन कमांड अब भी होस्ट की अनुमतियों से चलते हैं।
- **एडाप्टर चुनना** `bernstein adapters list` में `--prompt` रैपर सहित 55 नामों की सूची मिलती है।

पूरी सूची [कैपेबिलिटी पेज](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/capabilities.md) पर है; [फ़ीचर मैट्रिक्स](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/FEATURE_MATRIX.md) संपूर्ण अनुक्रमणिका है।

टास्क सर्वर नए टास्क लेने के लिए ऑपरेटर द्वारा नियंत्रित ऐसा गेट देता है जिसकी स्थिति सहेजी जाती है; [मार्गदर्शिका](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/claim-admission.md).

भूमिका-अडैप्टर नीति में सूचीबद्ध न की गई भूमिकाओं के लिए वैकल्पिक डिफ़ॉल्ट अनुमति सूची तय की जा सकती है; [मार्गदर्शिका](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/role-adapter-policy.md) देखें।

### एक रन कैसा दिखता है
<!-- l10n: en="what a run looks like" hash="sha256:09e9d6914342" -->

चरण, भूमिकाएँ और निर्भरताएँ [`.bernstein/workflows/audit-evidence-pack.yaml`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/.bernstein/workflows/audit-evidence-pack.yaml) में देखें। रिपॉज़िटरी की रूट डायरेक्टरी से `bernstein workflow run audit-evidence-pack --dry-run` चलाकर योजना का पूर्वावलोकन करें।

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

इस अंश में `assemble-pack` की भूमिका `docs` है। `validate` चरण केवल `qa` और `security` की अनुमति देता है, इसलिए भूमिका फ़िल्टर इस काम को बाहर रखता है। [आर्टिफ़ैक्ट अनुबंध](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/artifacts.md) में आउटपुट और उसकी जाँच तय होती है। अन्य उदाहरण [`.bernstein/scenarios/`](https://github.com/sipyourdrink-ltd/bernstein/tree/main/.bernstein/scenarios) में हैं।

दोबारा प्रयास में `dispatch_tier` बना रहता है; कार्य को फिर से खोलते समय स्तर स्पष्ट रूप से चुना जा सकता है। [डिस्पैच स्तर का अनुबंध](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/task-tier-classification.md#retry-and-reopen) देखें।

### इंस्टॉल करें और चलाएँ
<!-- l10n: en="install and run" hash="sha256:2606d7923489" -->

```bash
uv tool install bernstein    # or: pipx install bernstein
bernstein demo               # zero-key local run (4 mock tasks); prints project path & run_id
# Inside the printed demo directory, sign and verify your own receipt offline:
openssl genpkey -algorithm ED25519 -out demo.key && openssl pkey -in demo.key -pubout -out demo.pub
bernstein verify run <run_id> --signing-key-path demo.key
bernstein verify receipt .sdd/runs/<run_id>/run-receipt.json --public-key demo.pub
```

कार्य को एक अलग वर्किंग ब्रांच से चलाएँ। Bernstein जाँचे गए बदलावों को मौजूदा ब्रांच में मर्ज करता है। डिफ़ॉल्ट ब्रांच पर वह ऐसे रन रोक देता है जो बदलाव मर्ज कर सकते हैं। पुल रिक्वेस्ट खोलने से पहले वर्किंग ब्रांच में बदलावों की समीक्षा करें।

pipx, pip, brew, dnf, npm और Docker [इंस्टॉल गाइड](https://docs.bernstein.run/en/latest/getting-started/install/) में हैं; एयर-गैप्ड wheelhouse की अपनी अलग [एयर-गैप गाइड](https://docs.bernstein.run/en/latest/installation/air-gap/) है। संचालन जाँच: `doctor --json`, `worktrees list --no-size`, `worktrees sweep`, [doctor](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/doctor.md), [worktrees](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/worktrees.md#task-terminal-lane-sweep), [quarantine](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/declaration-quarantine.md).

[GHCR](https://ghcr.io/sipyourdrink-ltd/bernstein) &middot; [GitHub Codespaces](https://codespaces.new/sipyourdrink-ltd/bernstein?quickstart=1)

<img alt="सिमुलेट किए गए एजेंट पहले से डाली गई चार त्रुटियाँ ठीक करते हैं और ऑपरेटर डेमो की रसीद ऑफ़लाइन जाँचता है" src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/demo-run/demo.gif" width="820">

रिकॉर्डिंग, रसीद और सार्वजनिक कुंजी [`docs/assets/demo-run/`](https://github.com/sipyourdrink-ltd/bernstein/tree/main/docs/assets/demo-run) में हैं। यह कमांड डेमो कुंजी से रिकॉर्ड किए गए रन की ऑफ़लाइन जाँच करती है।

```bash
bernstein verify receipt docs/assets/demo-run/run-receipt.json \
    --public-key docs/assets/demo-run/run-receipt.pub.pem
```

`scripts/record_demo.sh` रसीद पर हस्ताक्षर करता है, डेमो और जाँच की रिकॉर्डिंग जोड़ता है और प्लेबैक की गति बदलता है। बदली हुई रसीद की जाँच में `2` (`TAMPER DETECTED`) मिल सकता है।

दोनों डैशबोर्ड टास्क API से डेटा पढ़ते हैं। `bernstein live` में दोनों कॉलम अलग-अलग स्क्रॉल कर सकते हैं।

| ![A two-column terminal dashboard - agents with their live logs on the left, the task board on the right - with a full-width activity feed and a cost line underneath](https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/tui-agents.png) | ![A browser dashboard listing sixty-two tasks with eleven running, one of them opened to its working-tree diff](https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/webui-agents-diffs.png) |
|:---:|:---:|
| `BERNSTEIN_SERVER_URL="<task-server-url>"` `bernstein live` — टर्मिनल डैशबोर्ड (दूरस्थ वर्कर नोड) | `<task-server-url>/ui/` — GUI फ़ाइलें स्थापित होने पर चालू टास्क सर्वर का ब्राउज़र डैशबोर्ड. `bernstein gui serve` मौजूदा वर्कस्पेस में अलग सर्वर शुरू करता है. |

[फ़ोन पर](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/gui/mobile.md#layout-on-a-phone) व्यू बदलने के लिए मेन्यू खोलें। किसी टास्क की प्रगति, लॉग या ट्रेस देखने के लिए उस पर टैप करें।

सर्वर पर प्रमाणीकरण चालू हो तो टर्मिनल के लिए `BERNSTEIN_AUTH_TOKEN` सेट करें और ब्राउज़र की लॉगिन स्क्रीन पर अधिकृत टोकन डालें। [GUI authentication](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/gui/index.md#quickstart).

### रन को साबित कीजिए
<!-- l10n: en="prove a run" hash="sha256:19086befa83d" -->

यहाँ डिटर्मिनिज़्म भरोसे की चीज़ नहीं, जाँचने की चीज़ है। ऑडिट चालू करके एक बार चलाइए, फिर जो दर्ज हुआ उसे सत्यापित कीजिए:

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

जर्नल हर रन पर लिखा जाता है; लीनिएज स्पाइन हमेशा चालू रहती है और हर लीनिएज-वाहक स्टेप पर एक एंट्री पाती है, इसलिए कोई छोटा रन वैध लेकिन ख़ाली स्पाइन के साथ भी ख़त्म हो सकता है। `bernstein audit verify` के पास जाँचने को चेन तभी होती है जब रन `BERNSTEIN_AUDIT=1`, किसी कम्प्लायंस प्रीसेट, या `bernstein run --audit` के साथ शुरू हुआ हो। `--audit` फ़्लैग `bernstein run` का है; ऊपर वाले `bernstein -g` रूप में एनवायरनमेंट वेरिएबल सेट कीजिए।

हस्ताक्षर कुंजी सेट होने पर Bernstein [रन की रसीद](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/deterministic-replay.md#signed-run-receipt-one-file-offline-verification) पर हस्ताक्षर करता है। इसमें जर्नल का हेड, उपलब्ध होने पर स्रोत शृंखला का हेड और ऑडिट की वैकल्पिक सीमा होती है। हस्ताक्षर ऑफ़लाइन जाँचने के लिए `--public-key` के साथ ऑपरेटर की सार्वजनिक Ed25519 कुंजी दें। कुंजी निर्दिष्ट किए बिना केवल डेटा की अखंडता जाँची जाती है। छेड़छाड़ मिलने पर कमांड `2` लौटाती है। पूरा रिकॉर्ड साबित करने के लिए जर्नल के हेड और घटनाओं की संख्या पर स्वतंत्र मुहर भी चाहिए।

वेब इंटरफ़ेस में **Governance** खोलें और सर्वर पर रन रसीद जाँचने के लिए **Verify a receipt** का उपयोग करें। ब्राउज़र केवल अखंडता जाँच का परिणाम और कुंजी का स्रोत दिखाता है। देखें [Governance operator guide](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/governance.md#verifying-a-dropped-receipt)।

प्रकाशित आर्टिफ़ैक्ट के लिए [अनुच्छेद 50 का साक्ष्य पैक](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/compliance.md#article-50-content-credential-evidence-pack) UTC की चुनी हुई तारीख़ों के दायरे में पहले से जारी सामग्री के मूल-स्रोत संबंधी प्रमाणपत्र इकट्ठा करता है और बताता है कि कहाँ साक्ष्य उपलब्ध नहीं हैं। ऑडिटर ZIP फ़ाइल और उसके हस्ताक्षरों का ऑफ़लाइन सत्यापन कर सकता है।

`bernstein bench run golden-v1 --reliability 3 --stub-signer --out reliability.json` से [विश्वसनीयता की रसीद](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/eval/reliability.md) बनाकर देखें। मॉक एडाप्टर हर प्रयास में सफल होता है। `pass^3` तीनों प्रयासों में सफल कामों का अनुपात बताता है और `pass@1` कम से कम एक बार सफल कामों का अनुपात। `bernstein bench reliability-verify reliability.json` से ऑफ़लाइन जाँचें। वैकल्पिक कमांड `bernstein eval --reliability` के लिए भी `--stub-signer` ज़रूरी है।

मशीन द्वारा पढ़े जा सकने वाले जाँच परिणामों के लिए `bernstein govern audit --format json` या `--format sarif` और CI में पास या फ़ेल तय करने के लिए `--strict --quiet` इस्तेमाल करें। देखें: [govern audit](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/governance.md#govern-audit-machine-readable-output-and-ci-gates). `cosai` साक्ष्य पैक में 2026-01-08 के दस्तावेज़ के निश्चित संस्करण से MCP खतरों की श्रेणियाँ शामिल हैं और कवरेज में बची कमियाँ बताई गई हैं।

`bernstein delegation verify RUN` रसीदों की शृंखला की तुलना अंतिम हेड और हॉप की संख्या से करता है, जिन्हें रन मैनिफेस्ट में ऑडिट कुंजी वाले HMAC से सील किया गया है। इससे शृंखला का अंतिम हिस्सा हटाना, प्रतिस्थापन और रन बंद होने के बाद शृंखला बढ़ाना पकड़ा जाता है, जिसमें कुंजी के बिना घोषणा को दोबारा लिखना भी शामिल है। घोषणा हटाने पर रन अधूरा रहता है (एग्ज़िट कोड `3`), उसे कभी वैध नहीं माना जाता। यह किसी पुराने प्रामाणिक स्नैपशॉट के दोबारा इस्तेमाल का पता नहीं लगाता और ऑडिट कुंजी रखने वाले लेखक से सुरक्षा नहीं देता। देखें [डेलिगेशन सत्यापन कार्यप्रवाह](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/delegation-verify.md)।

`self-conformance-bench-v1` हस्ताक्षरित नियंत्रण नमूनों और ऑफ़लाइन रीप्ले से बेंचमार्क बंडल में छेड़छाड़ की पाँच जाँचें मापता है; [मार्गदर्शिका](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/bench-envelope-conformance.md) देखें।

### यह काम कैसे करता है
<!-- l10n: en="how it works" hash="sha256:826a5064ea8c" -->

हर लक्ष्य चार चरणों से गुज़रता है:

1. **विघटन।** प्रबंधक लक्ष्य को कामों में बाँटता है और भूमिकाएँ, फ़ाइलें और पूरा होने की शर्तें तय करता है।
2. **स्पॉन।** कोडिंग सत्र को आम तौर पर [Git वर्कट्री](https://git-scm.com/docs/git-worktree) मिलता है। केवल आर्टिफ़ैक्ट वाले सत्र को एक डायरेक्टरी मिलती है।
3. **सत्यापन।** जाँचकर्ता तय शर्तों की पुष्टि करता है, जैसे टेस्ट पास होना या ज़रूरी फ़ाइलें मौजूद होना।
4. **मर्ज।** मर्ज की जाँच पास होने पर बदलाव लक्ष्य ब्रांच में जा सकते हैं। दोबारा प्रयास करने की नीति तय करती है कि विफल कामों का क्या होगा।

REST से उपकार्य बनाते समय [`idempotency_key`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/bare-tasks.md#retry-a-subtask-split) भेजें। अगर जवाब न मिले, तो दोबारा कोशिश करते समय वही मान इस्तेमाल करें।

शेड्यूलर सादा Python क्यों है, और इसके बदले क्या छोड़ा गया: [क्यों डिटर्मिनिस्टिक](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/architecture/WHY_DETERMINISTIC.md)।

अगर सुधार के बाद कुल खर्च बजट के लिए तय रोक सीमा तक पहुँच जाता है या उससे ऊपर चला जाता है, तो खर्च का हिसाब रखने वाले मॉड्यूल की `can_spawn()` जाँच `False` लौटाती है, भले ही किसी नए टोकन की सूचना न मिली हो। रीस्टार्ट के बाद सिर्फ़ सहेजी गई टोकन गिनती से किसी ख़ास एजेंट, कार्य और मॉडल के संयोजन के लिए पहले बताई गई सटीक संचयी लागत का पता नहीं लगाया जा सकता।

लाइव बजट ट्रैकर और `.tokens` रीडर दोनों `gpt-5.4-mini` की अपनी दर का इस्तेमाल करते हैं।

उसी प्रोसेस में चल रहा कोई वर्कर जब अपने आप समाप्त होता है, तो मॉडल कॉल का रजिस्टर दर्ज करता है कि वह सफल हुआ या विफल, और उसके लॉग का उपलब्ध अंतिम हिस्सा सहेजता है। [मॉडल कॉल का रिकॉर्ड देखें](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/cost-optimization.md#cost-monitoring)।

### रोज़मर्रा के कमांड
<!-- l10n: en="everyday commands" hash="sha256:2186c7874f96" -->

```bash
cd your-project
bernstein init                    # set goal in bernstein.yaml unless using --from-plan
bernstein -g "Add rate limiting"  # agents spawn, work in parallel, verify, exit
bernstein live                    # watch progress in the TUI dashboard
bernstein run plan.yaml           # multi-stage plan: skip LLM planning, execute directly
bernstein stop                    # graceful shutdown with drain
```

अगर अलग से चल रहे SSH रन में कोई टास्क शून्य के अलावा किसी और एग्ज़िट कोड के साथ समाप्त होता है, तो टास्क और रन दोनों विफल हो जाते हैं। एग्ज़िट कोड टास्क की रसीद में दर्ज होता है और बाद के टास्क लंबित रहते हैं।

पूरा ऑपरेटर सरफ़ेस (PR ऑटोमेशन, शेड्यूल, चैट ब्रिज, autofix डीमन) [ऑपरेटर कमांड](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/commands.md) में है। [`bernstein mcp catalog install`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/mcp-catalog.md) किसी दूसरे प्रबंधित ID की लॉन्च सेटिंग और संस्करण समान होने पर चेतावनी देता है.

`bernstein workflow` एजेंट, कमांड और लूप नोड्स के घोषणात्मक YAML DAG चलाता है - अधूरे रह गए रन को दोबारा शुरू करने के समर्थन के साथ:

```bash
bernstein workflow run idea-to-pr -g "Add JWT auth"   # prints run_id
bernstein workflow resume <run_id> -g "Add JWT auth" # picks up at the first non-completed node
```

वर्कफ़्लो CLI के सीधे कमांड मौजूदा कार्य डायरेक्टरी के अंदर `runs/<run_id>/` में चेकपॉइंट रखते हैं। रन फिर शुरू करते समय मूल मैनिफ़ेस्ट के डाइजेस्ट की जाँच होती है। अगर लक्ष्य का डाइजेस्ट दर्ज है, तो `-g` का मूल मान हूबहू दें, भले ही आप `-m` का उपयोग करें। अगर मूल लक्ष्य खाली था या किसी पुराने रन का कोई भी शेष एजेंट प्रॉम्प्ट `{goal}` का उपयोग नहीं कर सकता, तो आप `-g` छोड़ सकते हैं। देखिए [वर्कफ़्लो मैनिफ़ेस्ट](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/workflows.md)। क्लीनअप नोड्स किसी कमांड या डिस्पैच विफलता के बाद निष्पादित होने के लिए `always_run: true` सेट कर सकते हैं, बिना किसी निरस्त किए गए रन को सफलता में बदले (एजेंट पूर्णता गेटिंग को [#6639](https://github.com/sipyourdrink-ltd/bernstein/issues/6639) में ट्रैक किया जा रहा है)।

कमांड लूप अपने आखिरी चेकपॉइंट से आगे बढ़ता है और दोहराव की मूल सीमा बनी रहती है। अगर कोई कमांड चल चुकी हो सकती है या किसी शर्त की जाँच हो चुकी हो सकती है, लेकिन परिणाम सहेजा नहीं गया है, तो रन फिर से शुरू करने की प्रक्रिया रुक जाती है। अगर लूप पहले ही शुरू हो चुका हो सकता है, तो चेकपॉइंट गुम होने पर भी रन फिर से शुरू करने की प्रक्रिया रुक जाती है। नया रन शुरू करने से पहले उसके प्रभावों की जाँच करें।

`bernstein compliance controls` हर नियंत्रण के लिए परीक्षण समूह और उपलब्ध होने पर नवीनतम पूर्ण माप दिखाता है। [बेंचमार्क कवरेज](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/compliance/regulator-mapped-packs.md#cli-inspection)

रिपॉज़िटरी हाइजीन गेट: `bernstein readme-l10n verify` उस PR को फ़ेल करता है जिसके अनूदित README अंग्रेज़ी स्रोत से भटक गए हों (और बासी सेक्शन का नाम बताता है), `bernstein readme-l10n sync` अंग्रेज़ी में बदलाव के बाद उन्हें दोबारा बाँध देता है। देखिए [readme-l10n](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/playbooks/readme-l10n.md)।

### समर्थित एजेंट
<!-- l10n: en="supported agents" hash="sha256:a8145514c9c1" -->

Claude Code, Codex CLI, Gemini CLI, GitHub Copilot CLI, Cursor, Aider, Goose, Muse Code, OpenAI Agents SDK, Amp, Cody, Continue, Devin Terminal, Junie, Kilo, Kiro, AWS Q Developer, Ollama, OpenCode, OpenHands, Open Interpreter, gptme, Plandex, AIChat, Letta Code, Qwen और भी कई। [अडैप्टर इंडेक्स](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/adapters/index.md) उनमें से 30 के इंस्टॉल कमांड रखता है। `bernstein integrations list` `src/bernstein/adapters/registry.py` से जुड़े हुए सभी 57 इंटीग्रेशन गिनाता है — क्या रिज़ॉल्व होता है, इसका यही इकलौता स्रोत है। उनमें 55 चुनने-योग्य एजेंट अडैप्टर हैं; बाक़ी दो पंक्तियाँ `mock` टेस्ट स्टब और `self-hosted-endpoints` एंडपॉइंट प्रोफ़ाइल हैं। `--prompt` फ़्लैग वाली बाक़ी कोई भी चीज़ जेनेरिक रैपर से चलती है। `bernstein adapters list` → `Selectable CLI agent adapter names: 55` (`generic`; `agy` = `antigravity`).

एक ही रन में स्थानीय और क्लाउड मॉडल इस्तेमाल करें। `bernstein integrations list --installed` उन एडाप्टरों की सूची देता है जिनकी एक्ज़ीक्यूटेबल फ़ाइलें `PATH` में मिलती हैं।

Codex के साथ अपने खाते में उपलब्ध मॉडल चुनने के लिए `--model` का उपयोग करें। Codex का काम पूरा होने पर Bernstein सत्र के लॉग से टोकन की संख्या प्राप्त कर सकता है।

Aider के साथ, कोई कार्य `owned_files` में जिन मौजूदा फ़ाइलों का नाम देता है, वे बिना पुष्टि माँगे संपादन के लिए खुलती हैं।

### पहले पन्ने से आगे
<!-- l10n: en="beyond the front page" hash="sha256:4b28e430895b" -->

गहराई की हर चीज़ [डॉक्स साइट](https://docs.bernstein.run/) पर रहती है:

| पेज | इसमें क्या है |
|---|---|
| [कैपेबिलिटी](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/capabilities.md) | पूरी कैपेबिलिटी सूची: MCP सर्वर मोड, हस्ताक्षरित एजेंट कार्ड, सैंडबॉक्स बैकएंड, आर्टिफ़ैक्ट सिंक, नियामक मैपिंग |
| [Agent Manifest export](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/agent-manifest.md) | `bernstein manifest export-agent` · `composition-only` · `0.2` COSE · `agent-manifest==0.15.0` |
| [`bernstein_create_task`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/bare-tasks.md) | `POST /api/v1/tasks` → `bernstein_claim` → `bernstein_complete` |
| [MCP सर्वर](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/mcp/server.md) | MCP `2026-07-28` और पुराने क्लाइंट के लिए स्थानीय stdio तथा ऑपरेटर द्वारा होस्ट किया गया Streamable HTTP; `mcp.bernstein.run` पर केवल-पठन रसीद सत्यापन; रिपॉज़िटरी के प्रश्नों के लिए [DeepWiki](https://deepwiki.com/sipyourdrink-ltd/bernstein) |
| [यह किसके लिए है](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/use-cases.md) | कहाँ इसका मूल्य बनता है, और कहाँ Bernstein ग़लत औज़ार है |
| [वर्कफ़्लो](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/workflow-manifests.md) | एजेंट / कमांड / लूप नोड्स के घोषणात्मक YAML DAG |
| [वेब UI](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/gui/index.md) | उसी API पर चलने वाला ब्राउज़र डैशबोर्ड जिस पर TUI चलता है (कार्य बनाना और उनकी समीक्षा करना) |
| [क्लस्टर वर्कर की स्थिति](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/cluster-mode.md#worker-health-telemetry) (`bernstein worker`) | खाली डिस्क स्थान, मेमोरी उपयोग या नेटवर्क विलंब तय सीमा से बाहर होने पर वर्कर नए कार्य लेना रोक देता है। |
| [Prometheus और Grafana](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/observability-overview.md#prometheus--grafana-wiring) | `/metrics` से मेट्रिक इकट्ठा करें और प्रति मिनट संसाधित कार्यों की संख्या, सक्रिय एजेंट, कतार की लंबाई और लागत देखने के लिए डैशबोर्ड आयात करें। |
| [डेटासोर्स](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/datasources.md) | केवल-पढ़ने वाली क्वेरी रसीदें, और एक क्वेरी ड्राइवर जो हर नतीजे को उस स्कीमा स्नैपशॉट से बाँधता है जिससे वह निकला |
| [एजेंट कैटलॉग](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/agent-catalogs.md) | भूमिकाओं को बिल्ट-इन टेम्पलेट्स के बाहर की एजेंट परिभाषाओं पर लगाइए — एक सामान्य YAML/SKILL.md डायरेक्टरी, या Claude Code प्लगइन-लेआउट ट्री |
| [सुरक्षा](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/security.md) | स्कोरकार्ड, फ़ज़िंग, हार्डनिंग |
| [आर्किटेक्चर](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/architecture/ARCHITECTURE.md) | अंदर यह कैसे काम करता है |
| [`bernstein compaction log`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/context-compaction.md) | कार्य सर्वर द्वारा नया विवरण स्वीकार किए जाने के बाद ही सक्रिय संपीड़न की बचत दर्ज करता है |
| [दर्ज उल्लेख](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/mentions.md) | डायरेक्टरी, न्यूज़लेटर और उद्धरण |
| [A2A JSON-RPC](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/a2a-server.md) | वैकल्पिक A2A 1.0 कार्य इंटरफ़ेस, 0.3 संगतता बरकरार |

### यह नाम क्यों?
<!-- l10n: en="why the name?" hash="sha256:e9839a1c718d" -->

Bernstein का नाम अमेरिकी कंडक्टर और संगीतकार लियोनार्ड बर्नस्टीन पर रखा गया है। इस प्रोजेक्ट का ऑर्केस्ट्रेटर AI एजेंटों की टोली को ठीक वैसे नियंत्रित करता है जैसे बर्नस्टीन न्यूयॉर्क फ़िलहार्मोनिक को संचालित करते थे: हर वादक अपने संकेत पर, स्कोर डिटर्मिनिस्टिक, और कंडक्टर नतीजे के लिए जवाबदेह। कंडक्टर का यह रूपक कोड, शोध रिपोर्ट या डेटासेट बनाने वाले एजेंट कार्यों को ऑर्केस्ट्रेट करने की Bernstein की क्षमता बताता है।

Bernstein की शुरुआत समानांतर कोडिंग एजेंटों में अनिश्चित मर्ज और असत्यापित स्थिति को रोकने के लिए एक नियतात्मक हार्नेस के रूप में हुई थी। Apache-2.0। रिलीज़ और दस्तावेज़: [bernstein.run](https://bernstein.run)।

### हमारी सिफ़ारिशें
<!-- l10n: en="we recommend" hash="sha256:d69a390ecaf2" -->

<a href="https://trace.agentrust-io.com/#gh-light-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-trace-light.svg?v=editorial-2#gh-light-mode-only" width="173" height="20" alt="Bernstein recommends TRACE"></a><a href="https://trace.agentrust-io.com/#gh-dark-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-trace-dark.svg?v=editorial-2#gh-dark-mode-only" width="173" height="20" alt="Bernstein recommends TRACE"></a>
<a href="https://agentrust-io.com/#gh-light-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-agentrust-light.svg?v=editorial-2#gh-light-mode-only" width="191" height="20" alt="Bernstein recommends AgenTrust"></a><a href="https://agentrust-io.com/#gh-dark-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-agentrust-dark.svg?v=editorial-2#gh-dark-mode-only" width="191" height="20" alt="Bernstein recommends AgenTrust"></a>
<a href="https://claude.com/#gh-light-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-claude-light.svg?v=editorial-2#gh-light-mode-only" width="173" height="20" alt="Bernstein recommends Claude"></a><a href="https://claude.com/#gh-dark-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-claude-dark.svg?v=editorial-2#gh-dark-mode-only" width="173" height="20" alt="Bernstein recommends Claude"></a>

### योगदान, सहायता, लाइसेंस
<!-- l10n: en="contributing, support, license" hash="sha256:cb937af4a6cc" -->

PR का स्वागत है; सेटअप और कोड स्टाइल [CONTRIBUTING.md](https://github.com/sipyourdrink-ltd/bernstein/blob/main/CONTRIBUTING.md) में हैं। सुरक्षा रिपोर्ट [SECURITY.md](https://github.com/sipyourdrink-ltd/bernstein/blob/main/SECURITY.md) के रास्ते जाती हैं। संपर्क: [forte@bernstein.run](mailto:forte@bernstein.run)।

उद्धरण के लिए मेटाडेटा [CITATION.cff](https://github.com/sipyourdrink-ltd/bernstein/blob/main/CITATION.cff) में है। लाइसेंस: [Apache-2.0](https://github.com/sipyourdrink-ltd/bernstein/blob/main/LICENSE); प्रोजेक्ट के नाम को अलग से [TRADEMARKS.md](https://github.com/sipyourdrink-ltd/bernstein/blob/main/TRADEMARKS.md) में देखा गया है।

---

[Alex Chernysh](https://alexchernysh.com) &middot; [GitHub](https://github.com/chernistry) &middot; [X](https://x.com/alex_chernysh) &middot; [bernstein.run](https://bernstein.run) &middot; [task notifications](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/notifications.md#role-task-subscriptions-sse)

<!-- mcp-name: io.github.sipyourdrink-ltd/bernstein -->
