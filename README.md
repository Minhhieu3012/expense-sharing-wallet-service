# expense-sharing-wallet-serv

RESTful API for group expense management and internal wallet transactions built with Python, FastAPI, PostgreSQL and Redis

## Sinh dữ liệu benchmark

Trỏ `DATABASE_URL` tới cơ sở dữ liệu benchmark và chạy migration trước khi seed.

```sh
python -m alembic upgrade head
python -m cli.seed --count 200000 --seed-base
python -m cli.seed --count 300000 --batch-size 10000
```

`--count` nhận từ 200.000 đến 500.000 khoản chi cho mỗi lần chạy. `--batch-size` mặc định là 5.000. `--seed-base` khởi tạo 20 nhóm benchmark, mỗi nhóm có 5 người dùng và ví tương ứng. Các lần chạy sau có thể dùng lại dữ liệu nền đã tạo.

Các khoản chi được phân bổ đều qua 12 tháng UTC đã hoàn tất. Mỗi khoản chi có hai phần chia. Seeder cũng tạo tối đa một thanh toán mẫu cho mỗi nhóm có công nợ, cùng các dòng sổ cái tương ứng. Khi ví người trả thiếu tiền, seeder ghi một dòng nạp tiền trước giao dịch thanh toán.

CLI in tiến độ sau mỗi lô, thời gian đến lúc commit và tổng thời gian sau khi chạy `ANALYZE`.

### Đo API danh sách khoản chi

Khởi động API và chạy lệnh đo với cùng `DATABASE_URL` benchmark.

```sh
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
# Chạy ở terminal khác
python -m cli.benchmark_expenses --base-url http://127.0.0.1:8000 --requests 100 --warmup 10
```

Lệnh chạy `EXPLAIN (ANALYZE, BUFFERS)` cho SQL đếm và lấy trang do service tạo. Hai bộ lọc dùng cùng cửa sổ thời gian (mặc định 180 ngày, đổi bằng `--days`), với và không có điều kiện người trả tiền. Lệnh đo p95 bằng HTTP thật với Bearer token của thành viên benchmark, và trả mã lỗi nếu truy vấn trang thiếu chỉ mục dự kiến, có `Seq Scan` trên bảng `expenses` hoặc p95 từ 100 ms trở lên.

## Epic 5

[Benchmark hiệu năng trên 200.000 khoản chi](docs/05-performance-benchmark.md) ghi lại thời gian seed, kế hoạch truy vấn trước và sau khi dùng chỉ mục, cùng độ trễ API p95.

### Nhập khoản chi từ CSV

Cấu hình `DATABASE_URL` và `REDIS_URL`, sau đó thay UUID nhóm và email minh họa trong [sample_expenses.csv](sample_expenses.csv) bằng dữ liệu đã có trong hệ thống.

```sh
python -m cli.import_expenses sample_expenses.csv --dry-run
python -m cli.import_expenses sample_expenses.csv
```

`--dry-run` đối chiếu thành viên, danh mục và quy tắc chia tiền mà không ghi DB hay xóa cache. CLI dùng người trả tiền làm người tạo khoản chi. Khi nhập thật, mỗi dòng hợp lệ được commit riêng và cache báo cáo của các cặp nhóm/tháng đã thay đổi được xóa cuối lần chạy. CLI trả mã thoát `1` nếu có lỗi. Khi chạy lại, chỉ đưa vào file các dòng chưa được lưu để tránh tạo khoản chi trùng.
