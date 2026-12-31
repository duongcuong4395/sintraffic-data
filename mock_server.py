#!/usr/bin/env python3
"""Máy chủ giả trên máy tính: đóng vai LTA DataMall và nơi lưu file tĩnh. Không gọi mạng thật.

  python3 mock_server.py --data <thư mục có BusStops.json...> --site <thư mục site/> --port 8765

LTA giả:   http://127.0.0.1:8765/lta     (mỗi trang 500 dòng, cần header AccountKey bất kỳ)
File tĩnh: http://127.0.0.1:8765/site/   (thư mục site/ của công cụ gom)

Tạo lỗi: --fail "BusRoutes:1000:500" trả HTTP 500 cho BusRoutes ở $skip=1000. Dùng được nhiều lần.
"""
import argparse
import csv
import io
import json
import math
import zipfile
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

PATHS = {"BusStops": "BusStops.json", "BusRoutes": "BusRoutes.json", "BusServices": "BusServices.json",
         "CarParkAvailabilityv2": "CarPark.json"}


def rail_paths(stations):
    """Mỗi tuyến một đường đi hết tuyến. Nhánh LRT bắt đầu từ ga trung tâm, tuyến vòng thì khép lại."""
    lines = defaultdict(list)
    for row in sorted(stations, key=lambda r: r["station_Number"]):
        lines[row["line_Code"]].append(row)
    paths = []
    for rows in lines.values():
        linked = rows[0]["station_Code"]
        hub = [r for r in stations if r["line_Name"] == rows[0]["line_Name"] and r["line_Code"] != rows[0]["line_Code"]
               and linked in r["station_Interchange_Code"].split("-")] if len(rows) > 1 else []
        path = hub[:1] + rows
        ends = path[-1]["station_Interchange_Code"].split("-")
        path = path + [r for r in path[:-2] if r["station_Code"] in ends][:1]
        if len(path) > 1:
            paths.append(path)
    return paths


def gtfs(stations):
    """Gói GTFS giả cùng dạng với LTA: sân ga thuộc ga, có cửa ra. Giờ tàu là giả: 6 phút một chuyến, 40 km/h."""
    def place(row):
        return [float(p) for p in row["station_Coordinate"].split(",")]
    stops, trips, times = [], [], []
    for row in stations:
        code, name, (lat, lon) = row["station_Code"], row["station_Name"].strip(), place(row)
        stops += [[code, name, lat, lon, 1, ""], [code + "_A", f"{name} (platform A)", lat, lon, 0, code],
                  [code + "_1", "1", lat + 0.0005, lon, 2, code], [code + "_2", "2", lat - 0.0005, lon, 2, code]]
    for number, path in enumerate(rail_paths(stations)):
        for way, rows in enumerate((path, path[::-1])):
            offsets = [0]
            for a, b in zip(rows, rows[1:]):
                (x, y), (u, v) = place(a), place(b)
                offsets.append(offsets[-1] + round(math.hypot(x - u, y - v) * 111_195 * 1.1 / (40 / 3.6)) + 30)
            for start in range(330, 1470, 6):
                for service in ("WD", "WE", "PH"):
                    trip = f"L{number}_{way}_{service}_{start}"
                    trips.append([f"R{number}", service, trip])
                    for order, (row, offset) in enumerate(zip(rows, offsets), 1):
                        clock = start * 60 + offset
                        text = f"{clock // 3600:02}:{clock % 3600 // 60:02}:{clock % 60:02}"
                        times.append([trip, text, text, row["station_Code"] + "_A", order])
    tables = {
        "stops.txt": [["stop_id", "stop_name", "stop_lat", "stop_lon", "location_type", "parent_station"]] + stops,
        "routes.txt": [["route_id", "route_long_name"]]
        + [[f"R{n}", path[-2]["line_Name"].strip()] for n, path in enumerate(rail_paths(stations))],
        "trips.txt": [["route_id", "service_id", "trip_id"]] + trips,
        "stop_times.txt": [["trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence"]] + times,
        "calendar.txt": [
            ["service_id", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday", "start_date", "end_date"],
            ["WD", 1, 1, 1, 1, 1, 0, 0, "20260101", "20271231"], ["WE", 0, 0, 0, 0, 0, 1, 0, "20260101", "20271231"],
            ["PH", 0, 0, 0, 0, 0, 0, 1, "20260101", "20271231"]],
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, rows in tables.items():
            text = io.StringIO()
            csv.writer(text).writerows(rows)
            archive.writestr(name, text.getvalue())
    return buffer.getvalue()


def make_server(tables, site=None, port=0, failures=None, page=500):
    """`tables`: tên API → danh sách dòng, đổi được khi máy chủ đang chạy. `failures`: (API, skip) → mã HTTP."""
    failures = failures if failures is not None else {}

    class Handler(BaseHTTPRequestHandler):
        def reply(self, code, body=b"", kind="application/json"):
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            url = urlsplit(self.path)
            self.server.requests.append(self.path)
            if url.path.startswith("/lta/"):
                return self.lta(url.path[5:], int(parse_qs(url.query).get("$skip", ["0"])[0]))
            if url.path == "/gtfs.zip":
                return self.reply(200, gtfs(tables["TrainStations"]), "application/zip")
            if url.path.startswith("/site/") and site:
                root = Path(site).resolve()
                path = (root / url.path[6:]).resolve()
                if root in path.parents and path.is_file():
                    return self.reply(200, path.read_bytes(), "application/octet-stream")
            self.reply(404)

        def lta(self, name, skip):
            if not self.headers.get("AccountKey"):
                return self.reply(401)
            code = failures.get((name, skip))
            if isinstance(code, list):
                code = code.pop(0) if code else None
            if code:
                return self.reply(code)
            if name == "GTFSScheduleTrain" and "TrainStations" in tables:
                link = f"http://127.0.0.1:{self.server.server_address[1]}/gtfs.zip"
                return self.reply(200, json.dumps({"value": [{"Link": link}]}).encode())
            if name not in tables:
                return self.reply(404)
            self.reply(200, json.dumps({"value": tables[name][skip:skip + page]}).encode())

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.requests = []
    return server


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data", required=True)
    parser.add_argument("--stations", help="TrainStation.json, để giả gói GTFS")
    parser.add_argument("--site")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--fail", action="append", default=[])
    options = parser.parse_args()
    rows = {api: json.loads((Path(options.data) / name).read_text(encoding="utf-8")) for api, name in PATHS.items()}
    if options.stations:
        rows["TrainStations"] = json.loads(Path(options.stations).read_text(encoding="utf-8"))
    broken = {(a, int(s)): int(c) for a, s, c in (f.split(":") for f in options.fail)}
    server = make_server(rows, options.site, options.port, broken)
    print(f"http://127.0.0.1:{options.port}/lta và /site/ (Ctrl+C để dừng)", flush=True)
    server.serve_forever()
