#!/usr/bin/env python3
"""Máy chủ giả trên máy tính: đóng vai LTA DataMall và nơi lưu file tĩnh. Không gọi mạng thật.

  python3 mock_server.py --data <thư mục có BusStops.json...> --site <thư mục site/> --port 8765

LTA giả:   http://127.0.0.1:8765/lta     (mỗi trang 500 dòng, cần header AccountKey bất kỳ)
File tĩnh: http://127.0.0.1:8765/site/   (thư mục site/ của công cụ gom)

Tạo lỗi: --fail "BusRoutes:1000:500" trả HTTP 500 cho BusRoutes ở $skip=1000. Dùng được nhiều lần.
"""
import argparse
import io
import json
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

PATHS = {"BusStops": "BusStops.json", "BusRoutes": "BusRoutes.json", "BusServices": "BusServices.json",
         "CarParkAvailabilityv2": "CarPark.json"}


def gtfs(stations):
    text = "stop_id,stop_name,stop_lat,stop_lon\n"
    for row in stations:
        lat, lon = (p.strip() for p in row["station_Coordinate"].split(","))
        text += f'{row["station_Code"]},{row["station_Name"].strip()},{lat},{lon}\n'
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("stops.txt", text)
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
