# SinTraffic data

Dữ liệu tĩnh về trạm bus, tuyến, lộ trình, bãi xe và ga tàu ở Singapore, được gom hằng tuần cho app SinTraffic.

Contains information from Bus Stops, Bus Routes, Bus Services and Carpark Availability accessed from
[LTA DataMall](https://datamall.lta.gov.sg/) on the date in `site/manifest.json` (`fetchedAt`), which is made available
under the terms of the [Singapore Open Data Licence version 1.0](https://data.gov.sg/open-data-licence).
This project is not affiliated with or endorsed by the Land Transport Authority.
Train station data is compiled by hand.

## Thư mục

| Thư mục | Nội dung |
|---|---|
| `site/` | Phần được đưa lên GitHub Pages: `manifest.json` và 8 bản gần nhất |
| `data/` | Bản mới nhất dạng JSON, mỗi dòng một mục, để xem khác biệt bằng git. Không sửa tay |
| `curated/TrainStation.json` | Bản gốc của ga tàu. **Sửa ga ở đây** |
| `curated/train-overrides.json` | Những chỗ cố ý sửa tay và lý do. Mất một chỗ thì bản mới bị giữ lại |
| `curated/removed-car-parks.json` | Mã các bãi xe đã bỏ hẳn, ví dụ `["A12"]`. LTA thôi báo số chỗ thì công cụ vẫn giữ bãi, chỉ bỏ bãi có trong file này |
| `reports/` | Báo cáo thêm, bỏ, đổi của từng bản |

## Lệnh

Chỉ cần Python 3.9 trở lên.

```
python3 traffic_data.py update --key-file <file ngoài repo>   # gom, kiểm tra, phát hành nếu có thay đổi
python3 traffic_data.py verify                                # kiểm tra bản đang có, không gọi mạng
python3 traffic_data.py rollback <phiên bản>                  # phát hành lại bản cũ với số mới
python3 -m unittest discover -s tests                         # test, không gọi mạng thật
```

Key đọc từ biến môi trường `LTA_ACCOUNT_KEY` hoặc `--key-file`, không bao giờ được in ra. Gặp HTTP 401 hoặc 403 thì công cụ dừng ngay.

## Khi workflow báo lỗi

- **Mã thoát 1:** không lấy được dữ liệu. App vẫn dùng bản cũ. Chờ lần sau, hoặc chạy lại bằng tay.
- **Mã thoát 2:** dữ liệu không đạt kiểm tra. Lý do nằm trong phần Summary của lần chạy. Nếu LTA thật sự bỏ nhiều tuyến hay trạm, chạy lại với `accept_large_change`.
