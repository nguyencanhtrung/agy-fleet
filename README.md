# agy-fleet

Công cụ điều phối nhiều container `agy` (Antigravity CLI) cô lập cho từng tài khoản Google AI Pro, tương thích sẵn với quy trình **Orchestrator (Herdr)**, **`llmyard`** và **`llmtop`**.

## Kiến trúc & Nguyên tắc

- **1 Slot = 1 Container + 1 State độc lập:** Mỗi slot dùng một volume `agy-home-<slot>` và thư mục `~/.agy-fleet/<fleet-id>/slots/<slot>/antigravity-cli` riêng để lưu phiên đăng nhập (`agy login --no-browser`). Không dùng chung hay xoay vòng OAuth token giữa các slot.
- **Mode Orchestrator (mặc định trên máy dev):** Gắn chính xác 1 `git worktree` (`:rw`), file con trỏ `.git` của worktree (`:ro`) và `.git` gốc (`:ro`, kèm `GIT_OPTIONAL_LOCKS=0`). Container sửa code trực tiếp trên worktree nhưng không thể sửa metadata Git cục bộ (`commit`, `gc`, `pack-refs`), và việc không mount SSH key / Git credential từ host giúp ngăn container push trực tiếp. *(Giới hạn đã biết: thư mục con `subdir/.git` tự tạo bên trong cây `:rw` không nằm trong phạm vi bảo vệ này — nên bật `safe.directory` hoặc kiểm tra untracked files trước khi chạy git ở thư mục con).*
- **Mode Standalone (VPS/server):** Gắn volume `/work` riêng và clone repo theo `--repo` / `--branch` (yêu cầu SSH key hoặc credential Git phù hợp để truy cập remote).
- **Tích hợp `llmyard`:** Mount `~/.llmyard` dạng `:ro` và `~/.llmyard/state` dạng `:rw` theo đúng đường dẫn host.
- **Tích hợp `llmtop`:** Lệnh `agy-fleet sync-llmtop` copy tăng dần `brain/<uuid>/.system_generated/logs/transcript.jsonl` từ từng slot về `~/.gemini/antigravity-cli/brain/` (không chạm tới token hay `conversation_summaries.db`), sau đó chạy `llmtop scan` nếu `llmtop` có trong `PATH`.
- **Cô lập theo fleet:** Compose project, container, Docker volume (được gắn prefix theo project `agy-fleet-<hash>`) và state trên host đều được tách theo từng file `fleet.toml`.
- **Hỗ trợ Docker Engine & Kiri:** Đổi `docker_context = "kiri"` trong `fleet.toml` nếu chạy qua Kiri.

> **Lưu ý TOS:** Chỉ sử dụng binary `agy` chính thức không chỉnh sửa và tự đăng nhập thủ công qua `agy-fleet login <slot>`. Không dùng chung Google One Family Group nếu muốn tách pool quota giữa các tài khoản.

## Yêu cầu

- Python >= 3.11 (chỉ dùng thư viện chuẩn, không cần `pip install`)
- Docker Engine + Docker Compose v2 (hoặc Kiri context)
- Binary `agy` cài sẵn trên host (mặc định `~/.local/bin/agy`)

## Triển khai nhanh trên server mới

```bash
git clone git@github.com:nguyencanhtrung/agy-fleet.git
cd agy-fleet
cp fleet.example.toml fleet.toml
# Chỉnh sửa [slots.*] trong fleet.toml

./agy-fleet init
./agy-fleet up

# Đăng nhập thủ công cho từng tài khoản (mỗi tài khoản một profile trình duyệt)
./agy-fleet login a1
./agy-fleet login a2
```

## Luồng dùng hàng ngày với Orchestrator / Herdr

```bash
# 1. Gán worktree cho từng slot (tự mount worktree :rw và .git gốc :ro)
./agy-fleet assign a1 ~/worktrees/my-repo/feat-issue-1
./agy-fleet assign a2 ~/worktrees/my-repo/feat-issue-2

# 2. Chạy Coder / Reviewer trong các Herdr pane
./agy-fleet run a1 -- --model gemini-4-hydrogen-medium --mode accept-edits
./agy-fleet run a2 -- --model gemini-4-hydrogen-medium --mode plan

# 3. Kiểm tra quota & đồng bộ thống kê llmtop
./agy-fleet usage
./agy-fleet sync-llmtop

# 4. Tháo worktree sau khi merge PR
./agy-fleet unassign a1
```

## Danh sách lệnh

| Lệnh | Mô tả |
|---|---|
| `init` | Kiểm tra Docker/Compose/Python, build image `agy-base`, tạo thư mục state, sinh `compose.yaml` |
| `build [--no-cache]` | Build lại image `agy-base` |
| `up [slot]` / `down [slot]` | Khởi động / dừng tất cả hoặc 1 slot |
| `login <slot>` / `logout <slot>` | Đăng nhập (`--no-browser`) hoặc đăng xuất thủ công trong slot |
| `assign <slot> <worktree>` | Gắn worktree host (`:rw` + `.git:ro`) và recreate container |
| `assign <slot> --repo <r> [--branch <b>]` | Chạy chế độ standalone clone trong container |
| `unassign <slot>` | Tháo worktree/repo khỏi slot |
| `run <slot> [-- <agy-args...>]` | Chạy `agy` trong container (tự xử lý TTY / non-TTY) |
| `shell <slot>` | Mở bash shell trong container tại `working_dir` |
| `status [--json]` | Xem trạng thái container, đăng nhập, worktree và `llmyard` |
| `usage [slot]` | Chạy `agy usage` trên 1 hoặc tất cả slot |
| `sync-llmtop [--no-scan]` | Đồng bộ transcript của mọi slot sang `llmtop` |
| `rm <slot> [--purge] [--yes]` | Gỡ container (kèm xóa volume & state nếu có `--purge`) |
| `doctor` | Kiểm tra môi trường, binary, quyền thư mục state và worktree |
