# expense-sharing-wallet-serv

RESTful API for group expense management and internal wallet transactions built with Python, FastAPI, PostgreSQL and Redis

## Sinh dữ liệu benchmark

Trỏ `DATABASE_URL` tới cơ sở dữ liệu benchmark và chạy migration trước khi seed.

```sh
python -m alembic upgrade head
python -m cli.seed --count 200000 --seed-base
python -m cli.seed --count 300000 --batch-size 10000
```

`--count` nhận từ 200.000 đến 500.000 khoản chi cho mỗi lần chạy. `--batch-size` mặc định là 5.000. `--seed-base` khởi tạo 20 nhóm benchmark, mỗi nhóm có 5 người dùng và ví tương ứng. Các lần chạy sau có thể dùng lại dữ liệu nền đã tạo. Mỗi lần chạy thêm các khoản chi mới và hai phần chia cho mỗi khoản chi.
