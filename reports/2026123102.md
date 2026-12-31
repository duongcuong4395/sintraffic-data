# Sửa ga tàu 2026123102

| File | Trước | Sau | Thêm | Bỏ | Đổi |
|---|---|---|---|---|---|
| BusStops.json | 5212 | 5212 | 0 | 0 | 0 |
| BusRoutes.json | 26950 | 26950 | 0 tuyến | 0 tuyến | 0 tuyến |
| BusServices.json | 803 | 803 | 0 | 0 | 0 |
| CarPark.json | 2612 | 2612 | 0 | 0 | 0 |
| TrainStation.json | 205 | 221 | 18 | 2 | 14 |

## Cảnh báo

- 3 chiều tuyến không có lộ trình: 291/2, 293/2, 307/2.
- CarPark.json: bãi không có tọa độ, app sẽ không hiện: C0010, D0030.

## Ga tàu so với LTA

- Bản này chỉ sửa ga tàu, giữ nguyên dữ liệu bus và bãi xe của bản trước. Chưa so lại với GTFS của LTA; lần gom kế tiếp sẽ so.

## TrainStation.json

**Thêm (18):** CC30 Keppel; CC31 Cantonment; CC32 Prince Edward Road; CC33 Marina Bay; CC34 Bayfront; DT37 Sungei Bedok; DT4 Hume; NE18 Punggol Coast; PW2 Teck Lee; TE23 Tanjong Rhu; TE24 Katong Park; TE25 Tanjong Katong; TE26 Marine Parade; TE27 Marine Terrace; TE28 Siglap; TE29 Bayshore; TE30 Bedok South; TE31 Sungei Bedok

**Bỏ (2):** CE1 Bayfront; CE2 Marina Bay

**Đổi (14):**

- BP6 Bukit Panjang: station_Interchange_Type: Standard Transfer → Tap Out To Transfer
- CC29 HarbourFront: station_Interchange_Code: NE1 → NE1-CC30
- CC4 Promenade: station_Interchange_Code: DT15-CC5-CE1 → DT15-CC5
- DT16 Bayfront: station_Interchange_Code: CE1-DT17 → CC34-DT17
- DT3 Hillview: station_Interchange_Code: DT5 → DT4
- DT36 Xilin: station_Interchange_Code:  → DT37
- NE12 Serangoon: station_Coordinate: 1.3509872991067304, 103.8712132554794 → 1.34985399, 103.873987
- NE17 Punggol: station_Interchange_Code: PTC → PTC-NE18
- NE3 Outram Park: station_Interchange_Type:  → Standard Transfer
- NS27 Marina Bay: station_Interchange_Code: TE20-CE2-NS28 → TE20-CC33-NS28
- PW1 Sam Kee: station_Interchange_Code: PW3 → PW2
- STC Sengkang: station_Coordinate: 1.3882018306981252, 103.8866668099532 → 1.39157444, 103.895436; station_Interchange_Type:  → Standard Transfer
- TE20 Marina Bay: station_Interchange_Code: NS27-CE2-TE22 → NS27-CC33-TE22
- TE22 Gardens by the Bay: station_Interchange_Code:  → TE23

