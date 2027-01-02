<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/readme-banner-dark.webp">
  <img alt="Bernstein: An open-source governance layer for AI agents. Chords: Gm9, C13(♭9), Fmaj9/A, F6/9." src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/readme-banner-light.webp" width="820">
</picture>

<br>

> *"To achieve great things, two things are needed: a plan and not quite enough time."* - [attributed to](https://quoteinvestigator.com/2020/08/19/plan-time/) Leonard Bernstein (listen to the maestro [here](https://patefona.com/), completely free)

### tầng governance mã nguồn mở cho AI agent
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

> **Trạng thái: beta.** Một người duy trì Bernstein. Bản phát hành nhỏ có thể thay đổi giao diện. Hãy cố định phiên bản bạn dùng. [Báo lỗi hồi quy](https://github.com/sipyourdrink-ltd/bernstein/issues).

Bernstein là tầng governance mã nguồn mở cho AI agent. Nó chạy trên policy as code: bạn viết chính sách - ai được làm gì, cái gì cần phê duyệt, cái gì phải được ghi lại - và Bernstein thực thi chính sách đó và tạo ra bản ghi có thể xác minh. Bộ lập lịch tất định - không có model trong vòng lặp điều phối - chạy các agent song song, chặn kiểm những gì chúng tạo ra qua các gate và ghi lại từng bước, nên một lần chạy có thể được xác minh về sau, offline, chỉ từ các artefact. Các CLI coding agent chạy được ngay (Claude Code, Codex, Gemini CLI), và cùng tầng đó governe mọi workload agent: sản phẩm có thể là một diff, một báo cáo nghiên cứu, một dataset hay một gói bằng chứng kiểm toán. Kèm sẵn hồ sơ cài đặt air-gap. Apache-2.0.

### tổng quan nhanh
<!-- l10n: en="at a glance" hash="sha256:72692977a163" -->

Bạn có thể chạy bộ lập lịch và lưu nhật ký ngay trên máy.

- **Không có LLM trong vòng lặp điều phối.** Bộ lập lịch Python dựa vào kế hoạch và trạng thái hiện tại để xác định tác vụ nào đã sẵn sàng.
- **Bằng chứng khóa phần cứng.** Bộ xác minh ngoại tuyến về lưu giữ PIV và phê duyệt FIDO2 dùng chung giao thức biên nhận, với nguồn tin cậy được ghim và thời gian rõ ràng. Việc giữ token không nâng mức tin cậy TRACE. [Bằng chứng khóa phần cứng](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/hardware-key-evidence.md).
- **Có thể kiểm tra lại sau khi thực thi.** Việc xác minh phát lại báo điểm khác biệt đầu tiên tìm thấy trong nhật ký. Đặt `BERNSTEIN_AUDIT=1` để ghi thêm nhật ký kiểm toán liên kết bằng HMAC.
- **Không gian làm việc** Theo mặc định, một nhóm có tác vụ lập trình được cấp cây làm việc Git. Nhóm chỉ tạo sản phẩm được cấp thư mục trong `.sdd/workspaces/`. Khi tắt cây làm việc, các phiên dùng chung bản sao. Xem [tùy chọn cách ly](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/architecture/sandbox.md). Bản sao làm việc được tách riêng, nhưng các lệnh vẫn chạy với quyền của máy chủ.
- **Chọn bộ điều hợp** `bernstein adapters list` liệt kê 55 tên có thể chọn, bao gồm trình bao `--prompt`.

Danh sách đầy đủ có tại [trang năng lực](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/capabilities.md); [ma trận tính năng](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/FEATURE_MATRIX.md) là bảng mục lục toàn diện.

Máy chủ tác vụ hỗ trợ cổng nhận tác vụ mới do người vận hành kiểm soát và lưu giữ trạng thái; xem [hướng dẫn](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/claim-admission.md).

Chính sách bộ điều hợp theo vai trò hỗ trợ danh sách cho phép mặc định tùy chọn cho các vai trò không được liệt kê riêng; xem [hướng dẫn](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/role-adapter-policy.md).

### một lần chạy trông như thế nào
<!-- l10n: en="what a run looks like" hash="sha256:09e9d6914342" -->

Xem các giai đoạn, vai trò và quan hệ phụ thuộc trong [`.bernstein/workflows/audit-evidence-pack.yaml`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/.bernstein/workflows/audit-evidence-pack.yaml). Từ thư mục gốc của kho mã, xem trước kế hoạch bằng `bernstein workflow run audit-evidence-pack --dry-run`.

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

Trong đoạn này, `assemble-pack` có vai trò `docs`. Giai đoạn `validate` chỉ cho phép `qa` và `security` nên bộ lọc vai trò loại tác vụ này. [Hợp đồng sản phẩm](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/artifacts.md) xác định đầu ra và các bước kiểm tra. Xem thêm ví dụ trong [`.bernstein/scenarios/`](https://github.com/sipyourdrink-ltd/bernstein/tree/main/.bernstein/scenarios).

Các lần thử lại giữ nguyên `dispatch_tier`; khi mở lại tác vụ, có thể chọn cấp một cách tường minh. Xem [hợp đồng cấp điều phối](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/task-tier-classification.md#retry-and-reopen).

### cài đặt và chạy
<!-- l10n: en="install and run" hash="sha256:2606d7923489" -->

```bash
uv tool install bernstein    # or: pipx install bernstein
bernstein demo               # zero-key local run (4 mock tasks); prints project path & run_id
# Inside the printed demo directory, sign and verify your own receipt offline:
openssl genpkey -algorithm ED25519 -out demo.key && openssl pkey -in demo.key -pubout -out demo.pub
bernstein verify run <run_id> --signing-key-path demo.key
bernstein verify receipt .sdd/runs/<run_id>/run-receipt.json --public-key demo.pub
```

Chạy tác vụ từ một nhánh làm việc. Bernstein hợp nhất các thay đổi đã được kiểm tra vào nhánh hiện tại và dừng những lượt chạy có thể hợp nhất thay đổi vào nhánh mặc định. Hãy xem lại thay đổi trên nhánh làm việc trước khi mở yêu cầu hợp nhất.

pipx, pip, brew, dnf, npm và Docker được trình bày trong [hướng dẫn cài đặt](https://docs.bernstein.run/en/latest/getting-started/install/); gói cài đặt cách ly mạng có [hướng dẫn air-gap](https://docs.bernstein.run/en/latest/installation/air-gap/) riêng. Kiểm tra vận hành: `doctor --json`, `worktrees list --no-size`, `worktrees sweep`, [doctor](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/doctor.md), [worktrees](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/worktrees.md#task-terminal-lane-sweep), [quarantine](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/declaration-quarantine.md).

[GHCR](https://ghcr.io/sipyourdrink-ltd/bernstein) &middot; [GitHub Codespaces](https://codespaces.new/sipyourdrink-ltd/bernstein?quickstart=1)

<img alt="Các tác tử mô phỏng sửa bốn lỗi được cài sẵn rồi người vận hành xác minh biên nhận ngoại tuyến" src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/demo-run/demo.gif" width="820">

Bản ghi hình, biên nhận và khóa công khai nằm trong [`docs/assets/demo-run/`](https://github.com/sipyourdrink-ltd/bernstein/tree/main/docs/assets/demo-run). Lệnh này dùng khóa minh họa để xác minh ngoại tuyến lần chạy đã ghi.

```bash
bernstein verify receipt docs/assets/demo-run/run-receipt.json \
    --public-key docs/assets/demo-run/run-receipt.pub.pem
```

`scripts/record_demo.sh` ký biên nhận, ghép đoạn minh họa với đoạn xác minh và điều chỉnh tốc độ phát. Khi kiểm tra biên nhận đã sửa, lệnh có thể trả về `2` (`TAMPER DETECTED`).

Cả hai bảng điều khiển đều đọc API tác vụ. Trong `bernstein live`, bạn có thể cuộn từng cột độc lập.

| ![A two-column terminal dashboard - agents with their live logs on the left, the task board on the right - with a full-width activity feed and a cost line underneath](https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/tui-agents.png) | ![A browser dashboard listing sixty-two tasks with eleven running, one of them opened to its working-tree diff](https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/docs/assets/webui-agents-diffs.png) |
|:---:|:---:|
| `BERNSTEIN_SERVER_URL="<task-server-url>"` `bernstein live` — bảng điều khiển terminal (nút xử lý từ xa) | `<task-server-url>/ui/` — bảng điều khiển trình duyệt của máy chủ tác vụ đang chạy khi đã cài các tệp GUI. `bernstein gui serve` khởi động máy chủ riêng trong không gian làm việc hiện tại. |

Trên [điện thoại](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/gui/mobile.md#layout-on-a-phone), mở trình đơn để chuyển chế độ xem. Chạm vào một tác vụ để xem tiến độ, nhật ký hoặc dấu vết thực thi.

Nếu máy chủ yêu cầu xác thực, hãy đặt `BERNSTEIN_AUTH_TOKEN` cho terminal và nhập token được cấp quyền trên màn hình đăng nhập của trình duyệt. [GUI authentication](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/gui/index.md#quickstart).

### chứng minh một phiên chạy
<!-- l10n: en="prove a run" hash="sha256:19086befa83d" -->

Tính tất định ở đây là điều bạn có thể tự kiểm chứng, không phải điều bạn chấp nhận dựa trên niềm tin. Chạy một lần với tính năng kiểm toán được bật, sau đó xác minh những gì đã ghi lại:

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

Nhật ký được ghi lại ở mọi phiên chạy; trục nguồn gốc luôn hoạt động và bổ sung một mục cho mỗi bước mang nguồn gốc, do đó một phiên chạy ngắn có thể kết thúc với trục rỗng nhưng hợp lệ. `bernstein audit verify` chỉ có chuỗi để kiểm tra khi phiên chạy được bắt đầu với `BERNSTEIN_AUDIT=1`, cấu hình tuân thủ hoặc `bernstein run --audit`. Cờ `--audit` thuộc về `bernstein run`; với dạng `bernstein -g` ở trên, hãy thiết lập biến môi trường.

Khi có khóa ký, Bernstein ký [biên nhận lần chạy](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/deterministic-replay.md#signed-run-receipt-one-file-offline-verification) chứa giá trị cuối nhật ký, giá trị cuối chuỗi nguồn gốc nếu có và phạm vi kiểm toán tùy chọn. Dùng `--public-key` với khóa công khai Ed25519 của người vận hành để xác minh chữ ký ngoại tuyến. Nếu không chỉ định khóa, lệnh chỉ kiểm tra tính toàn vẹn. Khi phát hiện sửa đổi, lệnh trả về `2`. Để chứng minh không thiếu dữ liệu, cần thêm dấu niêm phong độc lập cho giá trị cuối nhật ký và số sự kiện.

Trong giao diện web, mở **Governance** và dùng **Verify a receipt** để kiểm tra biên lai phiên chạy trên máy chủ. Trình duyệt hiển thị kết quả chỉ kiểm tra tính toàn vẹn và nguồn của khóa. Xem [Governance operator guide](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/governance.md#verifying-a-dropped-receipt).

Đối với các sản phẩm đã công bố, [gói bằng chứng cho Điều 50](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/compliance.md#article-50-content-credential-evidence-pack) thu thập các chứng thư nguồn gốc nội dung đã được cấp cho khoảng ngày đã chọn theo UTC và chỉ ra những chỗ còn thiếu bằng chứng. Kiểm toán viên có thể xác minh tệp ZIP và các chữ ký của tệp khi ngoại tuyến.

Thử tạo [biên nhận độ tin cậy](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/eval/reliability.md) bằng `bernstein bench run golden-v1 --reliability 3 --stub-signer --out reliability.json`. Bộ điều hợp mô phỏng luôn thành công. `pass^3` cho biết tỷ lệ tác vụ thành công cả ba lần, còn `pass@1` cho biết tỷ lệ tác vụ thành công ít nhất một lần. Xác minh ngoại tuyến bằng `bernstein bench reliability-verify reliability.json`. Bí danh `bernstein eval --reliability` cũng yêu cầu `--stub-signer`.

Dùng `bernstein govern audit --format json` hoặc `--format sarif` để xuất kết quả kiểm tra cho máy đọc, và `--strict --quiet` làm điều kiện vượt qua CI. Xem [govern audit](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/governance.md#govern-audit-machine-readable-output-and-ci-gates). Gói bằng chứng `cosai` bao gồm các lớp mối đe dọa MCP từ phiên bản được cố định của tài liệu ngày 2026-01-08 và nêu rõ những khoảng trống còn lại trong phạm vi bao phủ.

`bernstein delegation verify RUN` so sánh chuỗi biên nhận với đầu chuỗi cuối cùng và số bước chuyển đã được niêm phong trong bản kê khai lần chạy bằng HMAC với khóa kiểm toán, qua đó phát hiện việc xóa phần đuôi, thay thế và nối dài chuỗi sau khi đóng, kể cả việc viết lại khai báo mà không có khóa. Xóa khai báo sẽ khiến lần chạy ở trạng thái chưa hoàn tất (mã thoát `3`), không bao giờ được coi là hợp lệ. Cơ chế này không phát hiện việc sử dụng lại một bản chụp xác thực cũ hơn và không bảo vệ trước người ghi nắm giữ khóa kiểm toán. Xem [quy trình xác minh ủy quyền](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/delegation-verify.md).

`self-conformance-bench-v1` đo năm phép thử can thiệp vào gói kết quả benchmark, dùng mẫu đối chứng có chữ ký và phát lại ngoại tuyến; xem [hướng dẫn](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/bench-envelope-conformance.md).

### cơ chế hoạt động
<!-- l10n: en="how it works" hash="sha256:826a5064ea8c" -->

Mỗi mục tiêu trải qua bốn giai đoạn:

1. **Phân rã (Decompose)**. Trình quản lý chia mục tiêu thành các tác vụ có vai trò, tệp và tiêu chí hoàn thành.
2. **Khởi tạo (Spawn)**. Phiên lập trình thường được cấp một [cây làm việc Git](https://git-scm.com/docs/git-worktree). Phiên chỉ tạo sản phẩm được cấp một thư mục.
3. **Kiểm định (Verify)**. Trình kiểm tra xét các điều kiện đã cấu hình, như vượt qua kiểm thử hoặc có đủ tệp bắt buộc.
4. **Hợp nhất (Merge)**. Sau khi qua các bước kiểm tra hợp nhất, thay đổi có thể vào nhánh đích. Chính sách thử lại quy định cách xử lý tác vụ thất bại.

Khi tạo tác vụ con qua REST, hãy gửi [`idempotency_key`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/bare-tasks.md#retry-a-subtask-split). Nếu không nhận được phản hồi, hãy dùng lại giá trị đó khi thử lại.

Lý do bộ lập lịch được xây dựng bằng Python thuần túy và các đánh đổi đi kèm: [tại sao tất định](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/architecture/WHY_DETERMINISTIC.md).

Phép kiểm tra `can_spawn()` của bộ theo dõi chi phí trả về `False` khi tổng chi phí lũy kế sau điều chỉnh đạt hoặc vượt ngưỡng dừng đã đặt cho ngân sách, ngay cả khi không có token mới nào được báo cáo. Sau khi khởi động lại, chỉ dựa vào số token đã lưu thì không thể khôi phục chính xác chi phí lũy kế đã được báo cáo trước đó cho một tổ hợp tác nhân, tác vụ và mô hình cụ thể.

Cả trình theo dõi ngân sách theo thời gian thực và trình đọc `.tokens` đều dùng mức giá riêng của `gpt-5.4-mini`.

Khi một worker chạy trong cùng tiến trình tự kết thúc, sổ ghi các lần gọi mô hình ghi lại việc worker thành công hay thất bại và lưu phần cuối còn có thể đọc được của nhật ký. [Xem bản ghi của một lần gọi mô hình](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/cost-optimization.md#cost-monitoring).

### lệnh thông dụng
<!-- l10n: en="everyday commands" hash="sha256:2186c7874f96" -->

```bash
cd your-project
bernstein init                    # set goal in bernstein.yaml unless using --from-plan
bernstein -g "Add rate limiting"  # agents spawn, work in parallel, verify, exit
bernstein live                    # watch progress in the TUI dashboard
bernstein run plan.yaml           # multi-stage plan: skip LLM planning, execute directly
bernstein stop                    # graceful shutdown with drain
```

Nếu một tác vụ trong lượt chạy SSH tách khỏi thiết bị đầu cuối kết thúc với mã thoát khác 0, cả tác vụ và lượt chạy đều thất bại. Biên nhận của tác vụ ghi lại mã thoát và các tác vụ tiếp theo vẫn ở trạng thái chờ.

Toàn bộ tập lệnh điều hành (tự động hóa PR, lịch trình, cầu nối trò chuyện, tiến trình nền autofix) có tại [lệnh điều hành](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/commands.md). [`bernstein mcp catalog install`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/mcp-catalog.md) cảnh báo nếu một ID được quản lý khác có cùng cấu hình khởi chạy và phiên bản.

`bernstein workflow` chạy các DAG YAML khai báo gồm các nút tác tử, lệnh và vòng lặp — với khả năng tiếp tục cho các phiên chạy bị gián đoạn:

```bash
bernstein workflow run idea-to-pr -g "Add JWT auth"   # prints run_id
bernstein workflow resume <run_id> -g "Add JWT auth" # picks up at the first non-completed node
```

Các lệnh workflow trực tiếp lưu điểm kiểm tra trong `runs/<run_id>/` tính từ thư mục làm việc hiện tại. Khi tiếp tục, hệ thống xác thực giá trị băm của manifest ban đầu. Nếu đã lưu giá trị băm của mục tiêu, hãy nhập chính xác giá trị `-g` ban đầu, kể cả khi dùng `-m`. Bạn có thể bỏ `-g` nếu mục tiêu ban đầu để trống hoặc nếu không lời nhắc nào còn lại của tác nhân trong một lượt chạy cũ có thể dùng `{goal}`. Xem [manifest của workflow](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/workflows.md). Các nút dọn dẹp có thể đặt `always_run: true` để thực thi sau khi xảy ra lỗi lệnh hoặc lỗi điều phối mà không biến một phiên chạy bị hủy thành thành công (cơ chế kiểm soát hoàn tất tác tử đang được theo dõi tại [#6639](https://github.com/sipyourdrink-ltd/bernstein/issues/6639)).

Vòng lặp lệnh tiếp tục từ điểm kiểm tra cuối cùng và giữ nguyên giới hạn số lần lặp ban đầu. Nếu một lệnh có thể đã chạy hoặc một điều kiện có thể đã được kiểm tra mà kết quả chưa được lưu, quá trình tiếp tục sẽ dừng lại. Quá trình khôi phục cũng dừng nếu thiếu điểm kiểm tra và vòng lặp có thể đã bắt đầu. Hãy kiểm tra tác động trước khi bắt đầu lượt chạy mới.

`bernstein compliance controls` hiển thị các bộ kiểm thử cho từng biện pháp kiểm soát và phép đo đầy đủ gần nhất nếu có. [Phạm vi kiểm thử](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/compliance/regulator-mapped-packs.md#cli-inspection)

Cổng kiểm soát chất lượng kho lưu trữ: `bernstein readme-l10n verify` sẽ báo lỗi PR nếu các bản dịch README lệch khỏi bản gốc tiếng Anh (chỉ rõ phần lỗi thời), `bernstein readme-l10n sync` liên kết lại chúng sau khi chỉnh sửa tiếng Anh. Xem [readme-l10n](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/playbooks/readme-l10n.md).

### các tác tử được hỗ trợ
<!-- l10n: en="supported agents" hash="sha256:a8145514c9c1" -->

Claude Code, Codex CLI, Gemini CLI, GitHub Copilot CLI, Cursor, Aider, Goose, Muse Code, OpenAI Agents SDK, Amp, Cody, Continue, Devin Terminal, Junie, Kilo, Kiro, AWS Q Developer, Ollama, OpenCode, OpenHands, Open Interpreter, gptme, Plandex, AIChat, Letta Code, Qwen và nhiều tác tử khác. [Mục lục bộ điều hợp](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/adapters/index.md) cung cấp lệnh cài đặt cho 30 tác tử trong số đó. `bernstein integrations list` liệt kê toàn bộ 57 tích hợp sẵn có từ `src/bernstein/adapters/registry.py`, nguồn thông tin chuẩn xác duy nhất. 55 trong số đó là bộ điều hợp tác tử có thể lựa chọn; hai dòng còn lại là stub kiểm thử `mock` và hồ sơ điểm cuối `self-hosted-endpoints`. Mọi công cụ khác có gắn cờ `--prompt` đều hoạt động qua lớp bọc tổng quát. `bernstein adapters list` → `Selectable CLI agent adapter names: 55` (`generic`; `agy` = `antigravity`).

Kết hợp mô hình cục bộ và đám mây trong một lần chạy. `bernstein integrations list --installed` liệt kê các bộ điều hợp có tệp thực thi trong `PATH`.

Khi dùng Codex, hãy dùng `--model` để chọn mô hình có sẵn cho tài khoản của bạn. Sau khi tác vụ Codex hoàn tất, Bernstein có thể lấy số lượng token từ nhật ký phiên.

Khi dùng Aider, các tệp hiện có mà một tác vụ khai báo trong `owned_files` được mở để chỉnh sửa mà không cần xác nhận.

### xa hơn trang nhất
<!-- l10n: en="beyond the front page" hash="sha256:4b28e430895b" -->

Mọi tài liệu chuyên sâu đều có tại [trang tài liệu](https://docs.bernstein.run/):

| trang | nội dung bao quát |
|---|---|
| [capabilities](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/reference/capabilities.md) | toàn bộ danh mục năng lực: chế độ MCP server, thẻ tác tử có chữ ký, sandbox backends, nơi lưu tạo tác, ánh xạ tuân thủ quy định |
| [Agent Manifest export](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/agent-manifest.md) | `bernstein manifest export-agent` · `composition-only` · `0.2` COSE · `agent-manifest==0.15.0` |
| [`bernstein_create_task`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/bare-tasks.md) | `POST /api/v1/tasks` → `bernstein_claim` → `bernstein_complete` |
| [máy chủ MCP](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/mcp/server.md) | stdio cục bộ và Streamable HTTP do người vận hành lưu trữ cho MCP `2026-07-28` cùng máy khách cũ; xác minh biên nhận chỉ đọc tại `mcp.bernstein.run`; hỏi về kho mã qua [DeepWiki](https://deepwiki.com/sipyourdrink-ltd/bernstein) |
| [who this is for](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/use-cases.md) | nơi giá trị được phát huy và trường hợp Bernstein không phải là công cụ phù hợp |
| [workflows](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/workflow-manifests.md) | các DAG YAML khai báo gồm các nút tác tử / lệnh / vòng lặp |
| [web UI](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/gui/index.md) | bảng điều khiển trình duyệt chạy trên cùng API mà TUI sử dụng (tạo và xem xét tác vụ) |
| [tình trạng nút xử lý](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/cluster-mode.md#worker-health-telemetry) (`bernstein worker`) | Nút tạm ngừng nhận tác vụ mới khi dung lượng đĩa trống, mức sử dụng bộ nhớ hoặc độ trễ mạng nằm ngoài ngưỡng đã đặt. |
| [Prometheus và Grafana](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/observability-overview.md#prometheus--grafana-wiring) | Thu thập số liệu từ `/metrics` và nhập bảng điều khiển hiển thị số tác vụ được xử lý mỗi phút, các tác nhân đang hoạt động, độ dài hàng đợi và chi phí. |
| [datasources](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/datasources.md) | biên lai truy vấn chỉ đọc cùng trình điều khiển truy vấn liên kết từng kết quả với ảnh chụp nhanh lược đồ tương ứng |
| [agent catalogs](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/agent-catalogs.md) | trỏ vai trò tới định nghĩa tác tử ngoài các mẫu dựng sẵn — thư mục YAML/SKILL.md tổng quát hoặc cấu trúc plugin Claude Code |
| [security](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/security.md) | bảng điểm đánh giá, kiểm thử ngẫu nhiên (fuzzing), tăng cường bảo mật |
| [architecture](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/architecture/ARCHITECTURE.md) | nguyên lý hoạt động chi tiết bên trong |
| [`bernstein compaction log`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/context-compaction.md) | chỉ ghi nhận mức tiết kiệm từ việc nén chủ động sau khi máy chủ tác vụ xác nhận mô tả mới |
| [Nguồn nhắc đến dự án](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/mentions.md) | Danh mục, bản tin và trích dẫn |
| [A2A JSON-RPC](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/a2a-server.md) | giao diện tác vụ A2A 1.0 được bật tùy chọn, giữ khả năng tương thích với 0.3 |

### nguồn gốc tên gọi?
<!-- l10n: en="why the name?" hash="sha256:e9839a1c718d" -->

Bernstein được đặt theo tên của Leonard Bernstein, nhạc trưởng và nhà soạn nhạc người Mỹ. Bộ điều phối của dự án quản trị một đội ngũ tác tử AI giống như cách Bernstein chỉ huy Dàn nhạc giao hưởng New York: mỗi nhạc công vào đúng nhịp, bản tổng phổ mang tính tất định, nhạc trưởng chịu trách nhiệm về kết quả cuối cùng. Ẩn dụ nhạc trưởng mô tả khả năng điều phối của Bernstein đối với các tác vụ của tác tử tạo ra mã, báo cáo nghiên cứu hoặc tập dữ liệu.

Bernstein ra đời như một lớp điều phối tất định nhằm ngăn các bản hợp nhất thiếu tất định và trạng thái chưa kiểm chứng giữa các tác tử lập trình song song. Apache-2.0. Bản phát hành và tài liệu: [bernstein.run](https://bernstein.run).

### chúng tôi đề xuất
<!-- l10n: en="we recommend" hash="sha256:d69a390ecaf2" -->

<a href="https://trace.agentrust-io.com/#gh-light-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-trace-light.svg?v=editorial-2#gh-light-mode-only" width="173" height="20" alt="Bernstein recommends TRACE"></a><a href="https://trace.agentrust-io.com/#gh-dark-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-trace-dark.svg?v=editorial-2#gh-dark-mode-only" width="173" height="20" alt="Bernstein recommends TRACE"></a>
<a href="https://agentrust-io.com/#gh-light-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-agentrust-light.svg?v=editorial-2#gh-light-mode-only" width="191" height="20" alt="Bernstein recommends AgenTrust"></a><a href="https://agentrust-io.com/#gh-dark-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-agentrust-dark.svg?v=editorial-2#gh-dark-mode-only" width="191" height="20" alt="Bernstein recommends AgenTrust"></a>
<a href="https://claude.com/#gh-light-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-claude-light.svg?v=editorial-2#gh-light-mode-only" width="173" height="20" alt="Bernstein recommends Claude"></a><a href="https://claude.com/#gh-dark-mode-only"><img src="https://raw.githubusercontent.com/sipyourdrink-ltd/bernstein/main/assets/brand/recommendations/bernstein-recommends-claude-dark.svg?v=editorial-2#gh-dark-mode-only" width="173" height="20" alt="Bernstein recommends Claude"></a>

### đóng góp, hỗ trợ, giấy phép
<!-- l10n: en="contributing, support, license" hash="sha256:cb937af4a6cc" -->

Các đóng góp qua PR luôn được hoan nghênh; [CONTRIBUTING.md](https://github.com/sipyourdrink-ltd/bernstein/blob/main/CONTRIBUTING.md) cung cấp hướng dẫn cài đặt và quy chuẩn mã nguồn. Báo cáo bảo mật được gửi qua [SECURITY.md](https://github.com/sipyourdrink-ltd/bernstein/blob/main/SECURITY.md). Liên hệ: [forte@bernstein.run](mailto:forte@bernstein.run).

Siêu dữ liệu trích dẫn nằm tại [CITATION.cff](https://github.com/sipyourdrink-ltd/bernstein/blob/main/CITATION.cff). Giấy phép: [Apache-2.0](https://github.com/sipyourdrink-ltd/bernstein/blob/main/LICENSE); tên dự án được bảo hộ riêng trong [TRADEMARKS.md](https://github.com/sipyourdrink-ltd/bernstein/blob/main/TRADEMARKS.md).

---

[Alex Chernysh](https://alexchernysh.com) &middot; [GitHub](https://github.com/chernistry) &middot; [X](https://x.com/alex_chernysh) &middot; [bernstein.run](https://bernstein.run) &middot; [task notifications](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/operations/notifications.md#role-task-subscriptions-sse)

<!-- mcp-name: io.github.sipyourdrink-ltd/bernstein -->
