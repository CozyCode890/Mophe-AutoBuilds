---
name: manage-app
description: Thêm một ứng dụng vào catalog build, xóa ứng dụng, hoặc đổi repo patch (source) của ứng dụng trong repo Mophe-AutoBuilds. Dùng khi người dùng nói "thêm app", "xóa app", "bỏ app", "đổi repo patch", "đổi source" cho một app như zalo, youtube, telegram.
---

# Quản lý app trong Mophe-AutoBuilds

Mọi thay đổi đi qua `scripts/manage_app.py` (stdlib, không mạng). Không sửa tay từng file: script lo đủ chỗ và giữ
đúng định dạng.

## File script sửa
`patch-config.json`, `arch-config.json`, `apps/<site>/<app>.json`, `patches/<app>-<source>.txt`,
`sources/<source>.json`, bảng "Patch Sources" trong `README.md`.

**Không đụng** `manifest.json`, `obtainium.json`, `pages/public/*`, bảng app trong README: workflow `patch.yml` tự sinh
lại sau khi build. Bản cũ nằm đó tới lần build kế tiếp là bình thường.

## Các lệnh
```powershell
python -I scripts/manage_app.py list
python -I scripts/manage_app.py add <app> --package <pkg> (--repo <owner/repo|URL> | --source <id>) [--name "Tên hiển thị"] [--dry-run]
python -I scripts/manage_app.py remove <app> [--keep-source] [--dry-run]
python -I scripts/manage_app.py set-repo <app> (--repo <owner/repo|URL> | --source <id>) [--keep-source] [--dry-run]
```
- `--repo`: repo GitHub công khai; source id = tên repo (slug), ví dụ `k4z3x0r/kazexor-patches` → `kazexor-patches`.
  Tạo `sources/<id>.json` kèm morphe-cli. `--source`: dùng source đã có trong `sources/`.
- `add`: tạo `apps/{playstore,apkpure,apkcombo,uptodown,aptoide}/<app>.json`, file patch rỗng (áp dụng patch khuyến
  nghị), đăng ký vào patch-config/arch-config (arm64-v8a). Từ chối nếu app hoặc package đã tồn tại.
  Không tạo `apps/apkmirror/` (cần `org`/`name` riêng) hay `apps/direct/`; thêm tay nếu cần.
- `remove`: xóa app khỏi hai config, mọi `apps/*/<app>.json`, `patches/<app>-*.txt`, dòng README; xóa luôn
  `sources/<id>.json` nếu không app nào còn dùng.
- `set-repo`: đổi source của app. Giữ lựa chọn `+`/`-` trong file patch (đổi tên file); nếu file chỉ có comment thì sinh
  lại. Xóa source cũ nếu hết app dùng.
- Mã thoát: `0` xong, `2` từ chối (in lý do), `1` lỗi.

## Quy trình
1. **Kiểm repo patch có release dùng được** (set-repo, add với `--repo`):
   `gh api repos/<owner>/<repo>/releases/latest --jq '.tag_name, (.assets[].name)'` phải có file `.mpp`.
   Không có thì dừng, báo người dùng. Nếu repo không hỗ trợ app/package đó thì build sẽ hỏng; nói rõ là chưa kiểm được.
2. **Chạy `--dry-run`**, đọc kế hoạch (nhất là các dòng `xóa`), rồi chạy thật. `remove` luôn dry-run trước và hỏi
   người dùng xác nhận trước khi chạy thật.
3. `git diff --stat` và `git status` để kiểm; chạy `python -m unittest discover tests` nếu đổi code script.
4. **Dừng ở chỗ sửa file.** Commit, push, chạy workflow `manual-patch.yml`/`patch.yml` là việc hướng ra ngoài: chỉ làm khi
   người dùng bảo. Cần build ngay thì gợi ý `gh workflow run manual-patch.yml` và hỏi trước.

## Lưu ý
- Workflow sẽ tự build bản mới theo source mới ở lần chạy sau (manifest chưa có khóa `app|source|arch` mới). APK của source
  cũ trong release không bị xóa bởi script này (`scripts/remove_orphaned_assets.py` dọn khi chạy pipeline).
- Một repo patch có thể không áp dụng cho package đang có (ví dụ đổi từ bản Zalo này sang bản khác); nếu build đầu
  báo thiếu patch, xem lại log thay vì đổi ngược.
- Tên app: chữ thường, số, dấu gạch (2–40 ký tự); package theo dạng `com.example.app`.
