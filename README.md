# Expense Sharing & Wallet Service

API FastAPI giúp một nhóm ghi lại các khoản chi chung, cấn trừ công nợ từng cặp và thanh toán qua ví nội bộ.

**Kiểm thử sau khi tối ưu seeder** · 322/322 test đạt trên PostgreSQL 16 và Redis 7, gồm một test mới kiểm tra rollback khi khóa ngoại không hợp lệ. Độ phủ riêng `app/services` đạt 100% (765/765 câu lệnh).

### Thời gian seed bản v1.0.0

Mỗi lần chạy dùng PostgreSQL `COPY` theo lô 5.000, ghi **200.000 khoản chi và 400.000 phần chia** (600.000 dòng ở hai bảng chính), kèm 20 thanh toán và 60 bút toán.

| Môi trường | Đến commit | Gồm ANALYZE | NFR-07 dưới 30 giây |
| --- | ---: | ---: | --- |
| Docker Compose, PostgreSQL 16 (cài đặt sạch) | 57,40 giây | 57,76 giây | Chưa đạt |
| PostgreSQL 18 cục bộ | 26,39 giây | 26,64 giây | Đạt |

Đây là hai lần đo ở hai môi trường khác nhau. Chưa tách riêng ảnh hưởng của phiên bản PostgreSQL, tải máy và I/O. [Kết quả cài đặt sạch v1.0.0](https://github.com/Minhhieu3012/expense-sharing-wallet-service/releases/tag/v1.0.0)

**Sau v1.0.0**, chế độ `--bulk-validate-fks` trên Docker PostgreSQL 16 đạt **10,21–13,03 giây** gồm cả `ANALYZE` (trung vị 12,07 giây, 3 database trống). [Chi tiết từng lần đo](docs/05-performance-benchmark.md). Chế độ này cần quyền thay đổi bảng và chỉ dành cho database benchmark riêng.

| Kết quả v1.0.0 trên PostgreSQL 18 và Redis 7.4.7 | Giá trị |
| --- | ---: |
| HTTP p95 theo nhóm và ngày, tắt scan qua chỉ mục → planner mặc định | 381,20 → 22,72 ms |
| HTTP p95 khi lọc thêm người trả, cùng phép đo | 391,96 → 31,84 ms |
| SELECT cho mỗi request trả 1 / 20 / 100 khoản chi | 5 / 5 / 5 |
| Unit, integration và functional | 321/321 pass |
| Độ phủ dòng lệnh trong `app/services` | 100% (765/765) |

**5 SELECT cho một request danh sách khoản chi**

1. Hai truy vấn lấy người dùng theo JWT và kiểm tra tư cách thành viên nhóm.
2. Một truy vấn `COUNT` tính tổng số khoản chi để phân trang.
3. Hai truy vấn [eager loading](docs/03-database-schema.md) lấy trang kèm người trả và danh mục bằng `joinedload`, rồi lấy toàn bộ phần chia kèm người dùng bằng `selectinload` kết hợp `joinedload`.

Số SELECT giữ nguyên ở cả ba kích thước trang đã đo với hai bộ lọc. Hai lượt đo HTTP dùng cùng dữ liệu và JWT. Mỗi bộ lọc có 10 lượt khởi động và 100 request đo với 20 khoản chi mỗi trang. [Điều kiện đo và kết quả EXPLAIN](docs/05-performance-benchmark.md)

## 1. Tài liệu dự án

- [Yêu cầu chức năng và quy tắc nghiệp vụ](docs/01-functional-specs.md)
- [Yêu cầu phi chức năng](docs/02-non-functional-requirements.md)
- [Lược đồ PostgreSQL, ràng buộc và chỉ mục](docs/03-database-schema.md)
- [Hợp đồng API, mã lỗi và ví dụ JSON](docs/04-api-contract.md)
- [Kết quả benchmark và cách tái lập](docs/05-performance-benchmark.md)

## 2. Ma trận kỹ thuật Backend

| Bài toán | Kỹ thuật | Cách kiểm chứng |
| --- | --- | --- |
| Xác thực và phân quyền | Argon2id, JWT access/refresh, kiểm tra thành viên và admin | Người ngoài nhóm nhận 403 kể cả khi báo cáo đã được cache |
| Danh mục ít thay đổi | ETag, If-None-Match và Cache-Control | Gửi lại ETag hợp lệ nhận HTTP 304 với body rỗng |
| Chia khoản chi | Decimal, NUMERIC(15,2), EQUAL, EXACT và PERCENTAGE | Tổng phần chia khớp hóa đơn, người tạo nhận phần dư khi chia đều |
| Lọc và phân trang | SQLAlchemy 2, eager loading, chỉ mục B-tree theo nhóm hoặc người trả và ngày | So sánh kế hoạch truy vấn đếm và lấy trang |
| Công nợ từng cặp | SUM và GROUP BY theo nhóm, cấn trừ hai chiều và trừ các lần thanh toán | Chặn xóa thành viên còn nợ hoặc còn khoản phải thu |
| Ví và thanh toán | Transaction ACID, SELECT FOR UPDATE theo thứ tự ID, sổ cái chỉ ghi thêm | Hai bút toán cùng tham chiếu thanh toán, rollback khi ghi sổ lỗi |
| Báo cáo tháng | Redis cache-aside, TTL 900 giây, xóa khóa nhóm/tháng sau commit | Header X-Cache-Status chuyển từ MISS sang HIT và về MISS khi thêm chi phí |
| Nạp dữ liệu | PostgreSQL COPY theo lô, CSV UTF-8 có hỗ trợ BOM | Seeder chạy ANALYZE sau commit, importer báo lỗi và rollback riêng từng dòng |

## 3. Khởi chạy cục bộ

Các lệnh dưới đây dùng PowerShell, Git, Python 3.13 và Docker Desktop có Docker Compose v2. Khởi động Docker Desktop trước khi chạy.

```powershell
git clone https://github.com/Minhhieu3012/expense-sharing-wallet-service.git
Set-Location expense-sharing-wallet-service
py -3.13 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Dán chuỗi vừa sinh vào `JWT_SECRET_KEY` trong `.env`. Các giá trị PostgreSQL mẫu dành cho máy phát triển. Nếu cổng 5432 đang bận, đặt `POSTGRES_PORT=55432` và thay `:5432/` bằng `:55432/` trong `DATABASE_URL`, `TEST_DATABASE_URL` và hai lệnh kết nối database benchmark bên dưới. Khi đổi cổng Redis, cập nhật cả `REDIS_PORT` và `REDIS_URL`.

Để chạy song song với một bản cài khác, chọn các cổng còn trống và đặt `COMPOSE_PROJECT_NAME` riêng trong `.env` trước khi tạo container. Compose sẽ tách container và volume theo tên project.

```powershell
docker compose up -d
docker compose ps
```

Chờ PostgreSQL và Redis chuyển sang `healthy`. Khi khởi tạo volume PostgreSQL lần đầu, Compose tạo `expense_db` và script [init-dbs.sql](docker/postgres/init-dbs.sql) tạo `expense_test_db`. Với volume cũ thiếu DB kiểm thử, chạy `docker compose exec postgres createdb -U postgres expense_test_db` nếu dùng tài khoản mặc định.

```powershell
python -m alembic upgrade head
python -m uvicorn app.main:app --reload
```

Kiểm tra [health](http://127.0.0.1:8000/health) và mở [Swagger UI](http://127.0.0.1:8000/docs). Đăng ký ở `POST /api/v1/auth/register`, đăng nhập ở `POST /api/v1/auth/login`, rồi dán giá trị `access_token` vào **Authorize**. Xem [OpenAPI JSON](http://127.0.0.1:8000/openapi.json) để tra schema.

## 4. CLI và kiểm thử

Mở terminal thứ hai trong thư mục dự án và kích hoạt lại môi trường bằng `.\.venv\Scripts\Activate.ps1`.

### Sinh dữ liệu benchmark

Chọn database dành riêng cho benchmark bằng `DATABASE_URL`, chạy migration và khởi động API với cùng URL trước khi đo. Các lệnh sau tạo database lần đầu với cấu hình Compose mặc định.

```powershell
docker compose exec postgres createdb -U postgres expense_benchmark_db
$env:DATABASE_URL = 'postgresql+psycopg2://postgres:postgres@localhost:5432/expense_benchmark_db'
python -m alembic upgrade head
python -m cli.seed --count 200000 --batch-size 5000 --seed-base --bulk-validate-fks
python -m uvicorn app.main:app --port 8001
```

**Bỏ `--bulk-validate-fks` khi chạy lại trên dữ liệu có sẵn.** Mặc định CLI dùng `COPY` và giữ nguyên khóa ngoại. Cờ này yêu cầu quyền `ALTER TABLE`, khóa độc quyền hai bảng trống `expenses` và `expense_splits`, tạm gỡ 6 khóa ngoại rồi tạo lại và kiểm tra toàn bộ trước khi commit. Nếu kiểm tra thất bại, PostgreSQL rollback cả dữ liệu lẫn thay đổi cấu trúc.

`--count` nhận 200.000–500.000 khoản chi mỗi lần chạy. `--batch-size` mặc định 5.000. `--seed-base` tạo 20 nhóm, mỗi nhóm 5 người và 5 ví. Các lần chạy sau có thể bỏ cờ này để dùng lại dữ liệu nền. Mỗi khoản chi có hai phần chia, ngày chi trải đều qua 12 tháng UTC đã hoàn tất.

Trong terminal khác đã kích hoạt môi trường, đo SQL và HTTP trên cùng database.

```powershell
$env:DATABASE_URL = 'postgresql+psycopg2://postgres:postgres@localhost:5432/expense_benchmark_db'
python -m cli.benchmark_expenses --base-url http://127.0.0.1:8001 --days 180 --warmup 10 --requests 100 --compare-sequential
Remove-Item Env:DATABASE_URL
```

### Nhập CSV

Dùng terminal trỏ tới database ứng dụng. Thay UUID nhóm và email trong [file mẫu](sample_expenses.csv) bằng các thành viên đã đăng ký. Cột `splits_detail` phân tách thành viên bằng dấu chấm phẩy. EQUAL dùng email, EXACT dùng `email:số_tiền`, PERCENTAGE dùng `email:phần_trăm`.

```powershell
python -m cli.import_expenses sample_expenses.csv --dry-run
python -m cli.import_expenses sample_expenses.csv
```

Dry-run kiểm tra quyền, danh mục và phần chia mà không ghi DB hay xóa cache. Khi nhập thật, người trả là người tạo khoản chi. CLI commit từng dòng, báo số dòng và nguyên nhân lỗi, rồi xóa các khóa cache bị ảnh hưởng một lần. Nếu mã thoát là 1, đọc báo cáo và chỉ nhập lại các dòng chưa lưu để tránh trùng.

### Chạy pytest

Dùng `TEST_DATABASE_URL` dành riêng cho kiểm thử. Giữ PostgreSQL và Redis đang chạy. Integration test chạy migration trên DB kiểm thử. [Functional test](tests/functional/test_expense_journey.py) tự mở Uvicorn trên một cổng cục bộ để gửi HTTP từ đăng ký đến tất toán và xóa thành viên.

```powershell
python -m pytest tests/unit tests/integration tests/functional --cov=app/services --cov-report=term-missing --cov-fail-under=80
```

## 5. Đối chiếu kế hoạch truy vấn

Các truy vấn lấy trang dùng khoảng ngày 180 ngày. Bảng ghi thời gian thực thi SQL lấy trang từ `EXPLAIN (ANALYZE, BUFFERS)` trong cùng lần đo với bảng đầu trang.

| Bộ lọc | Seq Scan đối chứng | Index Scan | Chỉ mục |
| --- | ---: | ---: | --- |
| Nhóm và ngày | 76,004 ms | 0,210 ms | `idx_expenses_group_date` |
| Nhóm, người trả và ngày | 66,252 ms | 0,289 ms | `idx_expenses_paid_by_date` |
