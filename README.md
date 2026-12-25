# Antigravity Setup Pack

Bộ cấu hình **Antigravity** tối ưu sẵn cho Windows — không trùng lặp skill và **tối ưu Customization Token Budget (< 20.000 tokens, 0 excluded)**, gồm **866 skill** (**155** skill cốt lõi nạp thường trực + **711** skill trong `skills-vault/` nạp theo nhu cầu), **72 agent profiles**, **99 workflow commands**, **3 context modes**, **Global Rules**, **MCP Chrome DevTools + Catalog**, và script **`install.ps1`** cài đặt tự động.

---

## Bên trong repo này có gì?

### 1. Rules (`GEMINI.md` & Plugin `AGENTS.md`)
- **`GEMINI.md` (Global Rule):**
  - **Domain-First Routing:** Mặc định ưu tiên skill Lập trình, Kiến trúc, UI/UX, Test/Review, Deploy, Content & Văn phòng; chỉ quét/nạp nhóm Nghiên cứu khoa học khi bài toán thực sự liên quan hoặc được gọi đích danh.
  - **Zero-Miss Skill Discovery & Quy trình 4 pha (ưu tiên trắc nghiệm):** Khi tạo dự án mới / tính năng lớn, lần lượt qua 4 pha: *(1) Chốt kỹ thuật bằng câu hỏi trắc nghiệm* -> *(2) Quét trực tiếp `SKILL.md` trên máy (cả `config\skills`, `config\plugins`, `builtin` và `skills-vault`) và đề xuất **10+ skill** (chia 2 tầng Core + Theo pha)* -> *(3) Chốt trải nghiệm UX/UI bằng câu hỏi trắc nghiệm* -> *(4) Triển khai*. (Task nhỏ được xử lý thẳng.)
  - **On-Demand Library & Engineering Discipline:** Hỗ trợ đọc `contexts/`, `agents/`, `commands/` theo yêu cầu; tích hợp Coding Standards (immutability, validate boundary input), Security Checklist & Conventional Commits.
- **`plugins/antigravity-kit-plugin/rules/AGENTS.md`:**
  - Tự động nhận diện **tiếng Việt tự nhiên** (khẩu ngữ, từ lóng kỹ thuật) để map đúng skill (VD: *"viết code sạch"* -> `clean-code`, *"lập spec"* -> `openspec-propose`, *"làm đẹp UI"* -> `impeccable` / `ui-ux-pro-max`).
  - Giữ phản hồi ngắn gọn, đi thẳng vào giải pháp/code.
- **`plugins/structural-biology/rules/AGENTS.md`:**
  - Ưu tiên dùng interactive sidecar viewer (như Biomolecular Structure Viewer) cho các tác vụ trực quan hóa cấu trúc sinh học.

---

### 2. Kiến trúc 2 tầng Skill (155 Active Core + 711 `skills-vault/`)
Để không bị vượt trần **20.000 tokens** của Antigravity (`excluded`), các skill được chia thông minh làm 2 tầng:
- **Tầng Active thường trực (`skills/` 53 skills + `plugins/` 102 skills = 155 skills):**
  - **Plugins cốt lõi:** `antigravity-kit-plugin` (11), `openspec-plugin` (12), `developer-power-skills` (20 — `docx`, `pdf`, `pptx`, `xlsx`, `bmad-os-review-pr`, `mcp-builder`, `wrangler`, `vercel-react-best-practices`...), `elite-workflows-and-taste` (28 — `impeccable`, `design-taste-frontend`, `qa`, `ship`, `plan-*`...), `chrome-devtools-plugin` (6), `modern-web-guidance-plugin` (2), `social-media-skills` (19), `gdocs`/`gsheets`/`gdrive`/`gslides` (4), plus `firebase`, `flutter`, `google-antigravity-sdk`, `google_maps_platform`.
  - **Standalone Skills cốt lõi (`skills/`):** Python/FastAPI/TS/Prisma/Postgres/Redis/Docker, AI/LLM (`prompt-optimizer`, `prompt-caching-strategy`, `cost-aware-llm-pipeline`, `agent-eval`, `verification-loop`), Frontend/UI/GSAP/Playwright (`gemini-frontend-design`, `nano-banana-parallax`...), Research (`deep-research`, `research-visuals`), Spec/Review/TDD/Security/Git/Vercel.
- **Tầng Kho lưu trữ On-Demand (`skills-vault/` — 383 standalone + 328 plugin skills = 711 skills):**
  - **Design, Media & Cloud:** `figma` (38), `cloudflare` (24), `canva` (12), `invideo` (11), `mobbin` (4), `kling-ai` (3), `android-cli-plugin` (3), `unity` (1).
  - **Nghiên cứu Khoa học:** `scientific-agent-skills` (159), `genomics` (18), `structural-biology` (16), `chemistry` (14), `mass-spectrometry` (13), `scientific-literature` (11), `science-overview` (1).
  - **Ngôn ngữ & Ngách khác (`skills-vault/skills/`):** WordPress (13), Go/Rust/Java/C++/C#/Swift/Kotlin/Laravel/Rails, Homelab, Healthcare, Crypto/Web3, Remotion/Manim...
  - *Vẫn được `GEMINI.md` quét và nạp tự động bất cứ khi nào dự án cần tới!*

---

### 4. Thư viện mở rộng (`contexts/`, `agents/`, `commands/`)
*(Được cài vào thư mục mở rộng tại `%USERPROFILE%\.gemini\` để nạp theo yêu cầu, không làm nặng context mặc định.)*
- **`contexts/` (3 chế độ):** `dev.md` (code nhanh), `research.md` (khảo sát/tìm hiểu trước khi sửa), `review.md` (soi lỗi/bảo mật theo mức độ nghiêm trọng).
- **`agents/` (72 profiles):** `architect.md`, `code-architect.md`, `build-error-resolver.md`, `security-reviewer.md`, `database-reviewer.md`, `silent-failure-hunter.md`, `a11y-architect.md`, `performance-optimizer.md`...
- **`commands/` (99 templates):** `project-init.md`, `plan.md`, `build-fix.md`, `code-review.md`, `quality-gate.md`, `orch-add-feature.md`, `orch-fix-defect.md`, `update-docs.md`...

### 5. MCP Server (`mcp_config.json` & `mcp_servers.catalog.json`)
- **`mcp_config.json`:** Cấu hình sẵn **`chrome-devtools`** (`npx.cmd -y chrome-devtools-mcp@latest --autoConnect`) để debug DOM, console, network, performance trực tiếp trên Chrome.
- **`mcp_servers.catalog.json`:** Danh mục 38+ MCP server tham khảo (Context7, GitHub, Cloudflare, Supabase, Playwright...) để copy thêm vào `mcp_config.json` khi cần.

---

## Hướng dẫn sử dụng chi tiết

### 1. Tạo dự án mới & tự động chọn Skill
Chỉ cần mở đoạn chat mới và mô tả mục tiêu + tech stack, Antigravity sẽ tự quét toàn bộ skill trên máy (kể cả skill bạn mới thêm) và đề xuất 3–7 skill sát nhất:
- *"Tôi muốn tạo web bán hàng bằng Next.js + Tailwind, gợi ý skill phù hợp giúp tôi."*
- *"Tôi mới thêm skill X, kiểm tra và áp dụng vào dự án này."*

### 2. Chuyển chế độ làm việc (`contexts/`)
- **Khảo sát trước khi code (`research.md`):** *"Bật chế độ `research` tìm hiểu luồng xử lý của repo này trước, chưa sửa code."*
- **Code tập trung (`dev.md`):** *"Chuyển sang chế độ `dev` để triển khai tính năng này và chạy test kiểm tra."*
- **Soi lỗi & bảo mật (`review.md`):** *"Dùng chế độ `review` kiểm tra giúp tôi file/folder này theo mức độ nghiêm trọng."*

### 3. Gọi vai trò chuyên gia (`agents/`)
Bạn không cần nhớ hết 72 tên profile — chỉ cần nêu vai trò hoặc nhờ tự chọn:
- *"Đóng vai `security-reviewer` và `silent-failure-hunter` để rà lỗ hổng và chỗ nuốt lỗi trong API này."*
- *"Dùng profile `architect` thiết kế cấu trúc hệ thống trước khi code."*
- *"Tìm profile reviewer phù hợp cho FastAPI/Python rồi review codebase này."*

### 4. Chạy mẫu quy trình (`commands/`)
- *"Chạy quy trình `build-fix` để xử lý toàn bộ lỗi build hiện tại."*
- *"Làm theo template `orch-add-feature` để thêm tính năng đăng nhập."*
- *"Chạy `quality-gate` và `security-scan` trước khi commit."*

### 5. Thêm MCP Server khi cần
Mở `mcp_servers.catalog.json`, copy block server muốn dùng (ví dụ `context7`, `github`, `supabase`...) dán vào `%USERPROFILE%\.gemini\config\mcp_config.json`, điền API key nếu server yêu cầu rồi khởi động lại Antigravity.

---

## Hướng dẫn cài đặt trên máy mới (Windows)

### Bước 1: Tải repo về máy
Mở **PowerShell** và chạy:
```powershell
git clone https://github.com/Joseph-Pham08/antigravity-setup.git
cd antigravity-setup
```
*(Nếu máy chưa cài Git, bấm **Code -> Download ZIP** trên GitHub, giải nén rồi mở PowerShell tại thư mục vừa giải nén.)*

### Bước 2: Chạy script cài đặt
```powershell
.\install.ps1
```
> **Nếu Windows báo lỗi chặn script (ExecutionPolicy):** chạy lệnh sau rồi chạy lại `.\install.ps1`:
> ```powershell
> Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
> ```

Script sẽ tự động:
1. Backup cấu hình cũ (nếu có) vào `%USERPROFILE%\.gemini\backup_<thoi-gian>`.
2. Cài `GEMINI.md`, `skills/`, `plugins/` và `mcp_config.json` vào `%USERPROFILE%\.gemini\`.
3. Kiểm tra `Git`, `Python`, `uv`, `Node.js` và hỏi bạn có muốn cài tự động các công cụ còn thiếu qua `winget` không.

### Bước 3: Hoàn tất
- Mở lại **Antigravity** (hoặc mở đoạn chat mới).
- Nếu dùng các plugin cần tài khoản cá nhân (Google Docs/Sheets...), hãy đăng nhập lại trong phần **Plugins Manager**.

---

## Cách cập nhật khi bạn cài thêm skill mới trên máy chính
1. Copy skill mới vào `skills/` (hoặc cập nhật `plugins/`).
2. `git add . && git commit -m "Update skills" && git push`.
3. Trên máy khác chỉ cần `git pull` và chạy lại `.\install.ps1`.
