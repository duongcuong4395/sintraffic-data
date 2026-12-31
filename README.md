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
| `curated/network-rules.json` | Quy tắc dựng `Network.json`: tốc độ đi bộ, thời gian đổi tuyến, đoạn đi bộ bị chặn |
| `curated/sample-trips.json` | Các chuyến mẫu. Mạng lưới mới cho kết quả ngoài khoảng ghi ở đây thì không được dùng |
| `data/TrainTimetable.json` | Lịch tàu gọn, đọc từ GTFS của LTA. Dùng lại khi lần sau không tải được |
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

## Network.json

Mạng lưới để tìm đường, do `network.py` dựng từ năm file kia và lịch tàu `GTFSScheduleTrain` của LTA. Không bắt buộc: dựng không đạt thì năm file kia vẫn phát hành, mạng lưới giữ bản trước, và lý do nằm trong mục "Mạng lưới đi lại" của báo cáo.

| Phần | Nội dung |
|---|---|
| `days` | Thứ tự loại ngày trong `service`: ngày thường, thứ Bảy, Chủ nhật và ngày lễ |
| `bands` | Phút bắt đầu của bốn khung giãn cách. Trước khung đầu thì dùng khung thứ hai |
| `places` | `[tên, vĩ độ, kinh độ]`. Các mã ga cùng tên là một địa điểm |
| `stops` | `[mã ga, số thứ tự địa điểm]` hoặc `[mã trạm buýt]`. Tên và tọa độ nằm ở `TrainStation.json`, `BusStops.json` |
| `patterns` | Một tuyến theo một chiều: `stops` là số thứ tự trong danh sách trên, `minutes` là số phút từ điểm đầu |
| `patterns[].service` | Theo từng loại ngày: `null`, `{"times"}` là giờ xuất phát, hoặc `{"first", "last", "every"}` |
| `walks` | `[a, b, phút]`, đi được cả hai chiều, gồm cả đổi tuyến trong ga |

Giờ là số phút từ 00:00 của ngày khai thác, chuyến sau nửa đêm lớn hơn 1440. Một điểm dừng có thể xuất hiện hai lần trong một `pattern`, nên phải dùng vị trí trong chuyến chứ không dùng mã. `Router` trong `network.py` là bản mẫu của cách tìm đường.

Ghi thời gian đổi tuyến riêng cho một ga: `"transfers": {"Marina Bay": 6}`. Chặn đoạn đi bộ không đi được: `"blockedWalks": [["01012", "EW13"]]`.

## Khi workflow báo lỗi

- **Mã thoát 1:** không lấy được dữ liệu. App vẫn dùng bản cũ. Chờ lần sau, hoặc chạy lại bằng tay.
- **Mã thoát 2:** dữ liệu không đạt kiểm tra. Lý do nằm trong phần Summary của lần chạy. Nếu LTA thật sự bỏ nhiều tuyến hay trạm, chạy lại với `accept_large_change`.
