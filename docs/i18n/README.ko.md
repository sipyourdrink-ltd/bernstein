<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/readme-banner-dark.webp">
  <img alt="Bernstein: An open-source governance layer for AI agents. Chords: Gm9, C13(♭9), Fmaj9/A, F6/9." src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/readme-banner-light.webp" width="820">
</picture>

<br>

> *"To achieve great things, two things are needed: a plan and not quite enough time."* - [attributed to](https://quoteinvestigator.com/2020/08/19/plan-time/) Leonard Bernstein (listen to the maestro [here](https://patefona.com/), completely free)

### AI 에이전트를 위한 오픈소스 거버넌스 레이어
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

> **상태: 베타.** 한 사람이 Bernstein을 유지 관리합니다. 마이너 버전에서도 인터페이스가 바뀔 수 있으므로 사용하는 버전을 고정하세요. [회귀 문제 신고](https://github.com/sipyourdrink-ltd/bernstein/issues).

Bernstein은 AI 에이전트를 위한 오픈소스 거버넌스 레이어입니다. policy as code로 동작합니다. 누가 무엇을 해도 되는지, 무엇에 승인이 필요한지, 무엇을 기록해야 하는지를 정책으로 작성하면 Bernstein이 이를 적용하고 검증 가능한 기록을 만듭니다. 결정론적 스케줄러 - 조정 루프에 모델이 없음 - 가 에이전트를 병렬로 돌리고, 산출물을 게이트로 검사하고, 모든 단계를 기록합니다. 그래서 실행은 사후에, 오프라인으로, 아티팩트만으로 검증할 수 있습니다. CLI 코딩 에이전트는 바로 동작하고(Claude Code, Codex, Gemini CLI), 같은 레이어가 모든 에이전트 워크로드를 거버닝합니다: 결과물은 diff일 수도, 리서치 보고서일 수도, 데이터셋일 수도, 감사 증적 패키지일 수도 있습니다. 에어갭 설치 프로파일 포함. Apache-2.0.

### 한눈에 보기
<!-- l10n: en="at a glance" hash="sha256:72692977a163" -->

스케줄러를 로컬에서 실행하고 기록도 로컬에 보관할 수 있습니다.

- **협조 루프에 LLM이 없다.** Python 스케줄러가 계획과 현재 작업 상태에 따라 시작할 수 있는 작업을 결정합니다.
- **하드웨어 키 증거.** 오프라인 PIV 보관 및 FIDO2 승인 검증기는 신뢰 대상을 고정하고 시간을 명시하며 같은 영수증 프로토콜을 사용합니다. 토큰 보관은 TRACE 신뢰 수준을 높이지 않습니다. [하드웨어 키 증거](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/hardware-key-evidence.md).
- **사후에 검증할 수 있다.** 재생 검증은 저널에서 처음 발견한 불일치를 보고합니다. `BERNSTEIN_AUDIT=1` 를 설정하면 HMAC으로 연결된 감사 로그도 기록합니다.
- **세션 작업 공간** 기본적으로 코딩 작업이 있는 묶음에는 Git 작업 트리를, 산출물만 있는 묶음에는 `.sdd/workspaces/` 아래의 디렉터리를 할당합니다. 작업 트리를 끄면 세션들이 같은 체크아웃을 공유합니다. [샌드박스 옵션](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/architecture/sandbox.md)을 참조하세요. 체크아웃은 분리되지만 명령은 여전히 호스트 권한으로 실행됩니다.
- **어댑터 선택** `bernstein adapters list` 는 `--prompt` 래퍼를 포함해 선택할 수 있는 이름 55개를 보여 줍니다.

전체 목록은 [기능 페이지](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/capabilities.md)에, 전수 색인은 [기능 매트릭스](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/FEATURE_MATRIX.md)에 있다.

작업 서버는 새 작업 할당에 대해 운영자가 제어하고 상태가 유지되는 게이트를 지원합니다. [안내서](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/claim-admission.md).

역할별 어댑터 정책에서는 개별적으로 지정하지 않은 역할에 기본 허용 목록을 선택적으로 설정할 수 있습니다. [안내서](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/role-adapter-policy.md)를 참고하세요.

### 실행은 이렇게 생겼다
<!-- l10n: en="what a run looks like" hash="sha256:09e9d6914342" -->

단계, 역할, 의존 관계는 [`.bernstein/workflows/audit-evidence-pack.yaml`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/.bernstein/workflows/audit-evidence-pack.yaml) 에 있습니다. 저장소 루트에서 `bernstein workflow run audit-evidence-pack --dry-run` 로 계획을 미리 보세요.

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

이 예시에서 `assemble-pack` 의 역할은 `docs` 입니다. `validate` 단계는 `qa` 와 `security` 만 허용하므로 역할 필터를 적용하면 이 작업이 제외됩니다. [산출물 계약](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/artifacts.md)은 결과물과 검사 항목을 지정합니다. 다른 예시는 [`.bernstein/scenarios/`](https://github.com/sipyourdrink-ltd/bernstein/tree/main/.bernstein/scenarios) 에 있습니다.

재시도는 `dispatch_tier`를 유지하며, 작업을 다시 열 때 계층을 명시적으로 선택할 수 있습니다. [디스패치 계층 계약](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/task-tier-classification.md#retry-and-reopen)을 참조하세요.

### 설치 및 실행
<!-- l10n: en="install and run" hash="sha256:2606d7923489" -->

```bash
uv tool install bernstein    # or: pipx install bernstein
bernstein demo               # zero-key local run (4 mock tasks); prints project path & run_id
# Inside the printed demo directory, sign and verify your own receipt offline:
openssl genpkey -algorithm ED25519 -out demo.key && openssl pkey -in demo.key -pubout -out demo.pub
bernstein verify run <run_id> --signing-key-path demo.key
bernstein verify receipt .sdd/runs/<run_id>/run-receipt.json --public-key demo.pub
```

작업 브랜치에서 실행하세요. Bernstein은 검증을 마친 변경 사항을 현재 브랜치에 병합합니다. 기본 브랜치에서는 변경 사항을 병합하는 실행을 시작할 수 없습니다. 풀 리퀘스트를 열기 전에 작업 브랜치에서 변경 사항을 검토하세요.

pipx, pip, brew, dnf, npm, Docker는 [설치 가이드](https://docs.bernstein.run/en/latest/getting-started/install/)를 보라. 에어갭 환경용 wheelhouse는 별도의 [에어갭 가이드](https://docs.bernstein.run/en/latest/installation/air-gap/)가 있다. 운영 점검: `doctor --json`, `worktrees list --no-size`, `worktrees sweep`, [doctor](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/doctor.md), [worktrees](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/worktrees.md#task-terminal-lane-sweep), [quarantine](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/declaration-quarantine.md).

[GHCR](https://ghcr.io/sipyourdrink-ltd/bernstein) &middot; [GitHub Codespaces](https://codespaces.new/sipyourdrink-ltd/bernstein?quickstart=1)

<img alt="모의 에이전트가 미리 심어 둔 오류 네 개를 수정하고 운영자가 데모 영수증을 오프라인으로 검증합니다" src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/demo-run/demo.gif" width="820">

녹화 영상과 영수증, 공개 키는 [`docs/assets/demo-run/`](https://github.com/sipyourdrink-ltd/bernstein/tree/main/docs/assets/demo-run) 에 있습니다. 다음 명령은 데모 키로 녹화된 실행을 오프라인에서 검증합니다.

```bash
bernstein verify receipt docs/assets/demo-run/run-receipt.json \
    --public-key docs/assets/demo-run/run-receipt.pub.pem
```

`scripts/record_demo.sh` 는 영수증에 서명하고 데모와 검증 영상을 이어 붙여 재생 속도를 조정합니다. 변경된 영수증을 검증할 때 `2` (`TAMPER DETECTED`) 가 반환될 수 있습니다.

두 대시보드 모두 작업 API를 읽습니다. `bernstein live` 에서는 두 열을 따로 스크롤할 수 있습니다.

| ![A two-column terminal dashboard - agents with their live logs on the left, the task board on the right - with a full-width activity feed and a cost line underneath](https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/tui-agents.png) | ![A browser dashboard listing sixty-two tasks with eleven running, one of them opened to its working-tree diff](https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/webui-agents-diffs.png) |
|:---:|:---:|
| `BERNSTEIN_SERVER_URL="<task-server-url>"` `bernstein live` — 터미널 대시보드 (원격 워커 노드) | `<task-server-url>/ui/` — GUI 파일이 설치된 경우 실행 중인 작업 서버의 브라우저 대시보드. `bernstein gui serve`는 현재 작업 공간에서 별도 서버를 시작한다. |

[휴대폰](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/gui/mobile.md#layout-on-a-phone)에서는 메뉴를 열어 화면을 전환합니다. 작업을 탭하면 진행 상황, 로그 또는 실행 추적을 확인할 수 있습니다.

인증이 필요한 서버에서는 터미널용 `BERNSTEIN_AUTH_TOKEN`을 설정하고 브라우저 로그인 화면에 승인된 토큰을 입력한다. [GUI authentication](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/gui/index.md#quickstart).

### 실행을 증명하기
<!-- l10n: en="prove a run" hash="sha256:19086befa83d" -->

여기서 결정성은 믿는 것이 아니라 확인하는 것이다. 감사를 켜고 한 번 실행한 뒤, 기록된 내용을 검증하라:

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

저널은 실행마다 기록된다. 리니지 스파인은 항상 켜져 있고 리니지를 가진 단계마다 항목이 늘어나므로, 짧은 실행은 유효하지만 비어 있는 스파인으로 끝날 수 있다. `bernstein audit verify`가 검사할 체인을 갖는 것은 실행이 `BERNSTEIN_AUDIT=1`, 컴플라이언스 프리셋, 또는 `bernstein run --audit`으로 시작된 경우뿐이다. `--audit` 플래그는 `bernstein run`의 것이므로, 위의 `bernstein -g` 형태에서는 환경 변수를 설정하라.

서명 키가 있으면 Bernstein은 저널 헤드, 계보가 있을 때 그 헤드, 선택적 감사 범위를 담은 [실행 영수증](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/deterministic-replay.md#signed-run-receipt-one-file-offline-verification)에 서명합니다. `--public-key` 로 운영자의 Ed25519 공개 키를 지정해 서명을 오프라인에서 검증하세요. 키를 지정하지 않으면 무결성만 검사합니다. 변조를 감지하면 `2` 를 반환합니다. 기록에 누락이 없음을 증명하려면 저널 헤드와 이벤트 수에 대한 독립적인 봉인도 필요합니다.

웹 UI에서 **Governance**를 열고 **Verify a receipt**를 사용해 서버에서 실행 영수증을 확인합니다. 브라우저에는 무결성만 확인한 결과와 키의 출처가 표시됩니다. [Governance operator guide](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/governance.md#verifying-a-dropped-receipt)를 참고하세요.

공개된 산출물의 경우 [제50조 증거 패키지](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/compliance.md#article-50-content-credential-evidence-pack)는 지정한 UTC 날짜 범위에 해당하는 기존 발급 콘텐츠 자격 증명을 모으고 증거가 빠진 부분을 알려준다. 감사자는 ZIP 파일과 그 서명을 오프라인으로 검증할 수 있다.

`bernstein bench run golden-v1 --reliability 3 --stub-signer --out reliability.json` 로 [신뢰성 영수증](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/eval/reliability.md)을 만들어 보세요. 모의 어댑터는 모든 시도에서 성공합니다. `pass^3` 은 세 번 모두 성공한 작업의 비율을, `pass@1` 는 한 번 이상 성공한 작업의 비율을 표시합니다. `bernstein bench reliability-verify reliability.json` 로 오프라인 검증을 수행하세요. 별칭 `bernstein eval --reliability` 에도 `--stub-signer` 가 필요합니다.

기계가 읽을 수 있는 검사 결과에는 `bernstein govern audit --format json` 또는 `--format sarif`를, CI 통과 여부 판단에는 `--strict --quiet`를 사용하세요. 자세한 내용: [govern audit](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/governance.md#govern-audit-machine-readable-output-and-ci-gates). `cosai` 증거 팩은 2026-01-08 문서의 고정된 버전에 따른 MCP 위협 분류를 포함하고, 아직 다루지 못하는 범위를 명시합니다.

`bernstein delegation verify RUN`은 감사 키를 사용한 HMAC으로 실행 매니페스트에 봉인된 최종 헤드 및 홉 수와 영수증 체인을 비교하여 꼬리 삭제, 대체, 종료 후 체인 확장을 탐지합니다. 키 없이 선언을 다시 쓰는 행위도 탐지합니다. 선언을 제거하면 실행은 미완료 상태(종료 코드 `3`)로 남으며, 유효한 것으로 판정되지 않습니다. 이전의 진본 스냅샷을 재사용하는 것은 탐지하지 못하며, 감사 키를 가진 작성자로부터 보호하지도 못합니다. [위임 검증 절차](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/delegation-verify.md)를 참조하세요.

`self-conformance-bench-v1`은 서명된 대조 자료와 오프라인 재실행으로 벤치마크 결과 묶음의 변조 사례 다섯 가지를 측정합니다. [안내](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/bench-envelope-conformance.md)를 참고하세요.

### 동작 방식
<!-- l10n: en="how it works" hash="sha256:826a5064ea8c" -->

목표는 네 단계를 거친다:

1. **분해한다**. 관리자는 목표를 작업으로 나누고 역할, 파일, 완료 기준을 정합니다.
2. **띄운다**. 코딩 세션에는 보통 [Git 작업 트리](https://git-scm.com/docs/git-worktree)를, 산출물 전용 세션에는 디렉터리를 할당합니다.
3. **검증한다**. 검사기는 테스트 통과나 필수 파일 유무 등 설정된 조건을 확인합니다.
4. **머지한다**. 병합 검사를 통과한 변경 사항은 대상 브랜치에 반영할 수 있습니다. 실패한 작업은 재시도 정책에 따라 처리합니다.

REST로 하위 작업을 만들 때 [`idempotency_key`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/bare-tasks.md#retry-a-subtask-split)를 보내고, 응답을 받지 못해 다시 시도할 때는 같은 값을 사용하세요.

스케줄러가 순수 Python인 이유와 그 대가로 포기한 것은 [왜 결정론적인가](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/architecture/WHY_DETERMINISTIC.md)에 있다.

정정된 누적 지출이 설정된 예산 중단 임계값에 도달하거나 이를 초과하면 새 토큰 사용량이 보고되지 않았더라도 비용 추적기의 `can_spawn()` 검사는 `False`를 반환합니다. 재시작 후에는 저장된 토큰 수만으로 특정 에이전트, 작업, 모델 조합에 대해 이전에 보고된 정확한 누적 비용을 복원할 수 없습니다.

실시간 예산 추적기와 `.tokens` 파일 판독기는 모두 `gpt-5.4-mini` 전용 요금을 적용합니다.

같은 프로세스 안에서 실행되는 워커가 스스로 종료되면 모델 호출 원장은 워커의 성공 또는 실패 여부를 기록하고 확보할 수 있는 로그의 끝부분을 보관합니다. [모델 호출 기록 확인](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/cost-optimization.md#cost-monitoring).

### 일상적인 명령
<!-- l10n: en="everyday commands" hash="sha256:2186c7874f96" -->

```bash
cd your-project
bernstein init                    # set goal in bernstein.yaml unless using --from-plan
bernstein -g "Add rate limiting"  # agents spawn, work in parallel, verify, exit
bernstein live                    # watch progress in the TUI dashboard
bernstein run plan.yaml           # multi-stage plan: skip LLM planning, execute directly
bernstein stop                    # graceful shutdown with drain
```

분리된 SSH 실행에서 작업이 0이 아닌 종료 코드로 끝나면 해당 작업과 실행이 모두 실패합니다. 작업 영수증에 종료 코드가 기록되고 후속 작업은 대기 상태로 남습니다.

PR 자동화, 스케줄, 채팅 브리지, autofix 데몬을 포함한 오퍼레이터 기능 전체는 [오퍼레이터 명령](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/commands.md)에 있다. [`bernstein mcp catalog install`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/mcp-catalog.md) 다른 관리 ID의 실행 설정과 버전이 같으면 경고합니다.

`bernstein workflow`는 에이전트 / 커맨드 / 루프 노드로 이루어진 선언적 YAML DAG를 실행하며, 중단된 실행의 재개도 지원한다:

```bash
bernstein workflow run idea-to-pr -g "Add JWT auth"   # prints run_id
bernstein workflow resume <run_id> -g "Add JWT auth" # picks up at the first non-completed node
```

워크플로를 직접 실행하는 CLI 명령은 현재 작업 디렉터리를 기준으로 `runs/<run_id>/`에 체크포인트를 저장합니다. 재개할 때는 원래 매니페스트의 다이제스트를 검증합니다. 목표 다이제스트가 기록되어 있으면 `-m`을 사용할 때도 처음 지정한 `-g` 값을 그대로 전달하세요. 원래 목표가 비어 있었거나 이전 실행에서 남은 에이전트 프롬프트가 모두 `{goal}`을 사용할 수 없는 경우에는 `-g`를 생략할 수 있습니다. [워크플로 매니페스트](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/workflows.md)를 참고하세요. 정리 노드는 `always_run: true`를 설정하여 커맨드 또는 디스패치 실패 이후에도 실행할 수 있으며, 중단된 실행을 성공으로 바꾸지 않는다(에이전트 완료 게이팅은 [#6639](https://github.com/sipyourdrink-ltd/bernstein/issues/6639)에서 추적 중이다).

명령 루프는 원래 반복 횟수 제한을 유지하면서 마지막 체크포인트부터 재개됩니다. 명령이 실행되었거나 조건이 평가되었을 가능성이 있는데 결과가 저장되지 않았다면 재개가 중단됩니다. 루프가 이미 시작되었을 가능성이 있다면 체크포인트가 누락된 경우에도 재개가 중단됩니다. 새 실행을 시작하기 전에 어떤 영향이 있었는지 확인하세요.

`bernstein compliance controls` 명령은 각 통제 항목의 벤치마크 모음과 가장 최근에 완료된 측정 결과가 있으면 그 결과를 표시합니다. [벤치마크 범위](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/compliance/regulator-mapped-packs.md#cli-inspection)

리포지터리 위생 게이트: `bernstein readme-l10n verify`는 번역된 README가 영어 원문에서 벗어난 PR을 오래된 섹션 이름과 함께 실패시킨다. `bernstein readme-l10n sync`는 영어를 편집한 뒤 다시 묶는다. [readme-l10n](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/playbooks/readme-l10n.md)을 보라.

### 지원하는 에이전트
<!-- l10n: en="supported agents" hash="sha256:a8145514c9c1" -->

Claude Code, Codex CLI, Gemini CLI, GitHub Copilot CLI, Cursor, Aider, Goose, Muse Code, OpenAI Agents SDK, Amp, Cody, Continue, Devin Terminal, Junie, Kilo, Kiro, AWS Q Developer, Ollama, OpenCode, OpenHands, Open Interpreter, gptme, Plandex, AIChat, Letta Code, Qwen 외 다수. [어댑터 색인](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/adapters/index.md)에는 그중 30개의 설치 명령이 있다. `bernstein integrations list`는 `src/bernstein/adapters/registry.py`에서 배선된 통합 57건 전부를 나열한다. 이 파일이 무엇이 해결되는지에 대한 유일한 출처다. 그중 55건은 선택 가능한 에이전트 어댑터이고, 나머지 두 줄은 `mock` 테스트 스텁과 `self-hosted-endpoints` 엔드포인트 프로파일이다. `--prompt` 플래그를 가진 그 밖의 것들은 범용 래퍼로 동작한다. `bernstein adapters list` → `Selectable CLI agent adapter names: 55` (`generic`; `agy` = `antigravity`).

한 실행에서 로컬 모델과 클라우드 모델을 함께 쓰세요. `bernstein integrations list --installed` 는 `PATH` 에 실행 파일이 있는 어댑터를 나열합니다.

Codex에서는 `--model`로 계정에서 사용할 수 있는 모델을 선택하세요. Codex 작업이 완료되면 Bernstein은 세션 로그에서 토큰 수를 가져올 수 있습니다.

Aider에서는 작업이 `owned_files`에 선언한 기존 파일이 확인 없이 편집용으로 열립니다.

### 표지 너머
<!-- l10n: en="beyond the front page" hash="sha256:4b28e430895b" -->

깊이 들어가는 내용은 모두 [문서 사이트](https://docs.bernstein.run/)에 있다:

| 페이지 | 다루는 내용 |
|---|---|
| [기능](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/capabilities.md) | 전체 기능 목록: MCP 서버 모드, 서명된 에이전트 카드, 샌드박스 백엔드, 아티팩트 싱크, 규제 대응 매핑 |
| [Agent Manifest export](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/agent-manifest.md) | `bernstein manifest export-agent` · `composition-only` · `0.2` COSE · `agent-manifest==0.15.0` |
| [`bernstein_create_task`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/bare-tasks.md) | `POST /api/v1/tasks` → `bernstein_claim` → `bernstein_complete` |
| [MCP 서버](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/mcp/server.md) | MCP `2026-07-28` 및 기존 클라이언트용 로컬 stdio와 운영자가 호스팅하는 Streamable HTTP; `mcp.bernstein.run`의 읽기 전용 영수증 검증; 저장소 질문은 [DeepWiki](https://deepwiki.com/sipyourdrink-ltd/bernstein) 이용 |
| [누구를 위한 것인가](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/use-cases.md) | 가치가 나오는 지점과 Bernstein이 맞지 않는 경우 |
| [워크플로](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/workflow-manifests.md) | 에이전트 / 커맨드 / 루프 노드로 이루어진 선언적 YAML DAG |
| [웹 UI](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/gui/index.md) | TUI와 같은 API 위에서 도는 브라우저 대시보드 (작업 생성 및 검토) |
| [클러스터 워커 상태](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/cluster-mode.md#worker-health-telemetry) (`bernstein worker`) | 디스크 여유 공간, 메모리 사용률 또는 네트워크 지연 시간이 설정 범위를 벗어나면 워커는 새 작업을 가져오지 않습니다. |
| [Prometheus와 Grafana](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/observability-overview.md#prometheus--grafana-wiring) | `/metrics`에서 메트릭을 수집하고 분당 작업 처리량, 활성 에이전트, 대기열 길이 및 비용을 보여 주는 대시보드를 가져옵니다. |
| [데이터 소스](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/datasources.md) | 읽기 전용 쿼리 영수증, 그리고 각 결과를 유도된 스키마 스냅숏에 묶는 쿼리 드라이버 |
| [에이전트 카탈로그](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/agent-catalogs.md) | 내장 템플릿 밖의 에이전트 정의를 역할이 가리키게 한다. 범용 YAML/SKILL.md 디렉터리, 또는 Claude Code 플러그인 레이아웃 트리 |
| [보안](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/security.md) | 스코어카드, 퍼징, 하드닝 |
| [아키텍처](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/architecture/ARCHITECTURE.md) | 내부 동작 |
| [`bernstein compaction log`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/context-compaction.md) | 작업 서버가 새 설명을 확인한 뒤에만 선제적 압축의 절감량을 기록합니다 |
| [프로젝트 언급 기록](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/mentions.md) | 디렉터리, 뉴스레터, 인용 |
| [A2A JSON-RPC](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/a2a-server.md) | 명시적으로 활성화하는 A2A 1.0 작업 인터페이스, 0.3 호환성 유지 |

### 이름의 유래
<!-- l10n: en="why the name?" hash="sha256:e9839a1c718d" -->

Bernstein이라는 이름은 미국의 지휘자이자 작곡가인 레너드 번스타인에서 왔다. 이 프로젝트의 오케스트레이터가 AI 에이전트 무리를 통제하는 방식이 번스타인이 뉴욕 필하모닉을 지휘한 방식과 같기 때문이다. 연주자는 각자의 신호에 들어오고, 악보는 결정론적이며, 지휘자는 결과에 책임을 진다. 지휘자 비유는 코드, 연구 보고서 또는 데이터셋을 생성하는 에이전트 작업을 오케스트레이션하는 Bernstein의 기능을 설명한다.

Bernstein은 병렬 코딩 에이전트에서 발생하는 비결정적 병합과 미검증 상태를 방지하기 위한 결정론적 하네스로 시작되었습니다. Apache-2.0. 릴리스 및 문서: [bernstein.run](https://bernstein.run).

### 추천
<!-- l10n: en="we recommend" hash="sha256:d69a390ecaf2" -->

<a href="https://trace.agentrust-io.com/#gh-light-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-trace-light.svg?v=editorial-2#gh-light-mode-only" width="173" height="20" alt="Bernstein recommends TRACE"></a><a href="https://trace.agentrust-io.com/#gh-dark-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-trace-dark.svg?v=editorial-2#gh-dark-mode-only" width="173" height="20" alt="Bernstein recommends TRACE"></a>
<a href="https://agentrust-io.com/#gh-light-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-agentrust-light.svg?v=editorial-2#gh-light-mode-only" width="191" height="20" alt="Bernstein recommends AgenTrust"></a><a href="https://agentrust-io.com/#gh-dark-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-agentrust-dark.svg?v=editorial-2#gh-dark-mode-only" width="191" height="20" alt="Bernstein recommends AgenTrust"></a>
<a href="https://claude.com/#gh-light-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-claude-light.svg?v=editorial-2#gh-light-mode-only" width="173" height="20" alt="Bernstein recommends Claude"></a><a href="https://claude.com/#gh-dark-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-claude-dark.svg?v=editorial-2#gh-dark-mode-only" width="173" height="20" alt="Bernstein recommends Claude"></a>

### 기여, 지원, 라이선스
<!-- l10n: en="contributing, support, license" hash="sha256:cb937af4a6cc" -->

PR을 환영한다. 셋업과 코드 스타일은 [CONTRIBUTING.md](https://github.com/sipyourdrink-ltd/bernstein/blob/main/CONTRIBUTING.md)에 있다. 보안 신고는 [SECURITY.md](https://github.com/sipyourdrink-ltd/bernstein/blob/main/SECURITY.md)의 절차를 따르라. 연락처: [forte@bernstein.run](mailto:forte@bernstein.run).

인용용 메타데이터는 [CITATION.cff](https://github.com/sipyourdrink-ltd/bernstein/blob/main/CITATION.cff)에 있다. 라이선스: [Apache-2.0](https://github.com/sipyourdrink-ltd/bernstein/blob/main/LICENSE). 프로젝트 이름은 [TRADEMARKS.md](https://github.com/sipyourdrink-ltd/bernstein/blob/main/TRADEMARKS.md)에서 따로 다룬다.

---

[Alex Chernysh](https://alexchernysh.com) &middot; [GitHub](https://github.com/chernistry) &middot; [X](https://x.com/alex_chernysh) &middot; [bernstein.run](https://bernstein.run) &middot; [task notifications](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/notifications.md#role-task-subscriptions-sse)

<!-- mcp-name: io.github.sipyourdrink-ltd/bernstein -->
