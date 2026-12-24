# Benchmark API danh sách khoản chi

## Seeder trên Docker Compose PostgreSQL 16 sau v1.0.0

Mỗi lượt dùng một database riêng vừa chạy `alembic upgrade head`, với lệnh sau.

```sh
python -m cli.seed --count 200000 --batch-size 5000 --seed-base --bulk-validate-fks
```

| Lượt | Đến commit | Gồm ANALYZE |
| --- | ---: | ---: |
| 1 | 9,96 s | 10,21 s |
| 2 | 12,75 s | 13,03 s |
| 3 | 11,77 s | 12,07 s |

CLI đo từ lúc bắt đầu seed, gồm tạo dữ liệu nền, 200.000 khoản chi, 400.000 phần chia, 20 thanh toán và 60 bút toán. Thời gian khởi động Docker và chạy migration nằm ngoài phép đo. Cả ba lượt đều có đúng hai phần chia trên mỗi khoản chi và tổng khớp đến từng xu. Sau commit, định nghĩa 6 khóa ngoại đã xác thực và 7 chỉ mục của hai bảng trùng với database đối chứng.

Bản v1.0.0 đã dùng `COPY` và mất 57,40 s đến commit trên Docker PostgreSQL 16 (57,76 s gồm `ANALYZE`). Bản mới chuẩn bị trước một lô trong khi ghi lô hiện tại và dùng hai truy vấn tổng hợp để tính công nợ cho 20 nhóm. Cờ tùy chọn chỉ dành cho database benchmark trống, cho phép tạo lại và xác thực các khóa ngoại theo lô trong cùng transaction. Kết quả phụ thuộc tải máy và I/O.

## Lần đo E5-T2 qua HTTP

Trên PostgreSQL 18 cục bộ, lô 5.000 dòng, CLI ghi 200.000 khoản chi, 400.000 phần chia, 20 thanh toán và 60 bút toán trong 26,39 giây. Tổng thời gian sau ANALYZE là 26,64 giây.

| Bộ lọc | p95 đối chứng | p95 mặc định | SQL lấy trang đối chứng → mặc định |
| --- | ---: | ---: | ---: |
| Nhóm và ngày | 381,20 ms | 22,72 ms | 76,004 → 0,210 ms |
| Nhóm, người trả và ngày | 391,96 ms | 31,84 ms | 66,252 → 0,289 ms |

Lượt này dùng Uvicorn cục bộ, cùng JWT và cửa sổ 180 ngày, 10 request khởi động và 100 request đo tuần tự mỗi cấu hình. Khi đo đối chứng, trình đo gắn sự kiện SQLAlchemy `begin` vào engine của API thử nghiệm để chạy `SET LOCAL` tắt `enable_indexscan`, `enable_indexonlyscan` và `enable_bitmapscan` trong từng transaction. Thao tác này ảnh hưởng cả truy vấn xác thực và quan hệ liên quan. Lượt mặc định tháo sự kiện đó. Một phần phép đo chạy cùng lúc với pytest trên database riêng.

Ở cấu hình mặc định, sự kiện `before_cursor_execute` đếm 5 SELECT cho mỗi request lấy 1, 20 hoặc 100 dòng ở cả hai bộ lọc. Trình đo xác nhận số phần tử trả về khớp từng giới hạn. Các bảng được truy vấn chính lần lượt là `users`, `group_members`, `expenses` (đếm), `expenses` (lấy trang) và `expense_splits`.

## Lần đo E4-T2 bằng CLI

### Tái lập phép đo

Chạy trên một PostgreSQL 18 cục bộ với database `expense_benchmark_db` ban đầu trống. Cấu hình `DATABASE_URL` của cả CLI và API trỏ tới database này.

```sh
python -m alembic upgrade head
python -m cli.seed --count 200000 --batch-size 5000 --seed-base
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
# Terminal thứ hai
python -m cli.benchmark_expenses --base-url http://127.0.0.1:8000 --days 180 --warmup 10 --requests 100 --compare-sequential
```

Seeder dùng PostgreSQL `COPY`, chia lô tối đa 5.000 dòng và chạy `ANALYZE` sau khi commit. Cả hai bộ lọc dùng cùng khoảng 180 ngày. Mỗi bộ lọc có 10 request khởi động và 100 request HTTP được đo, với 20 khoản chi mỗi trang.

### Kết quả

Seeder đã commit **200.000 khoản chi**, **400.000 phần chia**, 20 thanh toán và 60 dòng sổ cái trong **39,61 giây**. Tổng thời gian đến khi `ANALYZE` hoàn tất là **40,00 giây**. Bộ nhớ vật lý đỉnh của tiến trình Python là **130,0 MiB**. Lần đo này vượt mục tiêu seed dưới 30 giây.

`--compare-sequential` chạy `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)` trên cùng SQL đếm và lấy trang mà service sử dụng. Lượt trước dùng `SET LOCAL` để tắt index scan, index-only scan và bitmap scan trong transaction đo. Lượt sau sử dụng cấu hình mặc định của PostgreSQL. Các phép đo HTTP p95 dùng cấu hình mặc định.

### Trích kết quả EXPLAIN

```text
Group + date
  Baseline (index scans disabled for EXPLAIN):
  count: 173.608 ms; shared buffers hit=4096, read=0; Seq Scan on expenses
  page: 67.169 ms; shared buffers hit=4131, read=0; Seq Scan on expenses
  After (default planner):
  count: 7.101 ms; shared buffers hit=2931, read=0; Bitmap Index Scan on idx_expenses_group_date
  page: 0.307 ms; shared buffers hit=44, read=0; Index Scan on idx_expenses_group_date, Index Scan on pk_users, Index Scan on pk_categories

Group + payer + date
  Baseline (index scans disabled for EXPLAIN):
  count: 61.617 ms; shared buffers hit=4096, read=0; Seq Scan on expenses
  page: 72.450 ms; shared buffers hit=4131, read=0; Seq Scan on expenses
  After (default planner):
  count: 2.021 ms; shared buffers hit=921, read=0; Bitmap Index Scan on idx_expenses_paid_by_date
  page: 0.227 ms; shared buffers hit=28, read=0; Index Scan on idx_expenses_paid_by_date
```

### Độ trễ API

| Bộ lọc của `GET /api/v1/groups/{group_id}/expenses` | p95 | Mục tiêu |
| --- | ---: | ---: |
| Nhóm và khoảng ngày | 36,92 ms | < 100 ms |
| Nhóm, người trả tiền và khoảng ngày | 25,19 ms | < 100 ms |
