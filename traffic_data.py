#!/usr/bin/env python3
"""Gom, kiểm tra và phát hành dữ liệu giao thông tĩnh cho SinTraffic.

Chỉ dùng thư viện chuẩn của Python (3.9 trở lên). Các lệnh:

  update    gọi LTA DataMall, kiểm tra, so với bản trước, phát hành bản mới nếu có thay đổi
  verify    kiểm tra dữ liệu và bản phát hành đang có, không gọi mạng
  rollback  phát hành lại một bản cũ còn trên site, với số phiên bản mới
  install   chép bản đã phát hành vào app, làm file đóng kèm
  seed      tạo thư mục cho repo dữ liệu từ file đang có trong app

Mã thoát: 0 xong, 1 không lấy được dữ liệu, 2 dữ liệu bị giữ lại vì không đạt kiểm tra.
"""
import argparse
import csv
import hashlib
import io
import json
import math
import os
import re
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import network as net

SCHEMA = 1
DATAMALL = "https://datamall2.mytransport.sg/ltaodataservice"
LICENCE = "https://data.gov.sg/open-data-licence"
MANIFEST_NAME = "TrafficDataManifest.json"
# Khoảng hai tháng nếu tuần nào cũng có bản mới, đủ để kịp phát hiện lỗi và quay lại.
KEPT_VERSIONS = 8
SINGAPORE = timezone(timedelta(hours=8))

STOPS, ROUTES, SERVICES, CARPARKS, TRAINS = (
    "BusStops.json", "BusRoutes.json", "BusServices.json", "CarPark.json", "TrainStation.json")
FILES = (STOPS, ROUTES, SERVICES, CARPARKS, TRAINS)
# Dựng từ các file trên và lịch tàu. Không bắt buộc: dựng không được thì năm file kia vẫn phát hành.
NETWORK = "Network.json"
TIMETABLE = "TrainTimetable.json"
GTFS_FILES = ("stops.txt", "routes.txt", "trips.txt", "stop_times.txt", "calendar.txt", "calendar_dates.txt")

TEXT, NUMBER, INTEGER = (str,), (int, float), (int,)
FIELDS = {
    STOPS: {"BusStopCode": TEXT, "RoadName": TEXT, "Description": TEXT, "Latitude": NUMBER, "Longitude": NUMBER},
    ROUTES: {
        "ServiceNo": TEXT, "Operator": TEXT, "Direction": INTEGER, "StopSequence": INTEGER, "BusStopCode": TEXT,
        "Distance": NUMBER, "WD_FirstBus": TEXT, "WD_LastBus": TEXT, "SAT_FirstBus": TEXT, "SAT_LastBus": TEXT,
        "SUN_FirstBus": TEXT, "SUN_LastBus": TEXT},
    SERVICES: {
        "ServiceNo": TEXT, "Operator": TEXT, "Direction": INTEGER, "Category": TEXT, "OriginCode": TEXT,
        "DestinationCode": TEXT, "AM_Peak_Freq": TEXT, "AM_Offpeak_Freq": TEXT, "PM_Peak_Freq": TEXT,
        "PM_Offpeak_Freq": TEXT, "LoopDesc": TEXT},
    CARPARKS: {
        "CarParkID": TEXT, "Area": TEXT, "Development": TEXT, "Location": TEXT, "AvailableLots": INTEGER,
        "LotType": TEXT, "Agency": TEXT},
    TRAINS: {
        "station_Code": TEXT, "station_Number": INTEGER, "station_Name": TEXT, "line_Code": TEXT, "line_Name": TEXT,
        "station_Color": TEXT, "station_Coordinate": TEXT, "station_Interchange_Code": TEXT},
}
KEYS = {
    STOPS: ("BusStopCode",),
    ROUTES: ("ServiceNo", "Direction", "StopSequence"),
    SERVICES: ("ServiceNo", "Direction"),
    CARPARKS: ("CarParkID", "LotType"),
    TRAINS: ("station_Code",),
}
# Mã dùng để đo phần bị bỏ: một tuyến, một bãi hay một trạm, không phải từng dòng.
ENTITY = {STOPS: "BusStopCode", ROUTES: "ServiceNo", SERVICES: "ServiceNo", CARPARKS: "CarParkID", TRAINS: "station_Code"}

# Gồm cả Johor Bahru: tuyến qua biên giới có trạm ở đó (46239, vĩ độ 1.4955).
BOX = {"lat": (1.15, 1.56), "lon": (103.55, 104.15)}
MAX_DROP = 0.05
MAX_ROUTE_SERVICE_MISMATCH = 0.02
KNOWN_VALUES = {
    (ROUTES, "Operator"): {"GAS", "SBST", "SMRT", "TTS"},
    (SERVICES, "Category"): {"CITY_LINK", "EXPRESS", "FEEDER", "INDUSTRIAL", "TRUNK"},
}


class FetchError(Exception):
    """Không lấy được dữ liệu. Nội dung lỗi không bao giờ chứa key."""


class HeldBack(Exception):
    def __init__(self, problems):
        super().__init__("\n".join(problems))
        self.problems = problems


# --------------------------------------------------------------------------- key và mạng

def read_key(key_file=None, environ=os.environ):
    """Đọc key từ biến môi trường LTA_ACCOUNT_KEY, hoặc file nằm ngoài repo."""
    key = environ.get("LTA_ACCOUNT_KEY", "").strip()
    if not key and key_file:
        path = Path(key_file).expanduser().resolve()
        if any((parent / ".git").exists() for parent in path.parents):
            raise FetchError("File chứa key phải nằm ngoài mọi repo git.")
        text = path.read_text(encoding="utf-8")
        match = re.search(r"^\s*LTA_ACCOUNT_KEY\s*=\s*(\S+)", text, re.M)
        key = match.group(1) if match else text.strip()
    if not key:
        raise FetchError("Chưa có key: đặt LTA_ACCOUNT_KEY hoặc dùng --key-file.")
    if len(key.split()) != 1:
        raise FetchError("Không tìm thấy dòng LTA_ACCOUNT_KEY trong file key.")
    return key


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Không đi theo chuyển hướng, để key không bị gửi sang máy chủ khác."""
    def redirect_request(self, *args, **kwargs):
        return None


def _checked_url(url):
    parts = urllib.parse.urlsplit(url)
    if parts.scheme == "https" or (parts.scheme == "http" and parts.hostname == "127.0.0.1"):
        return url
    raise FetchError("Chỉ nhận địa chỉ https.")


def _find_link(value):
    """Tài liệu LTA chỉ nói có trường `Link`, không nói nó nằm ở tầng nào của phản hồi."""
    if isinstance(value, dict):
        for name, item in value.items():
            if name.lower() == "link" and isinstance(item, str) and item:
                return item
    for item in value.values() if isinstance(value, dict) else value if isinstance(value, list) else ():
        link = _find_link(item)
        if link:
            return link
    return None


def _shape(value):
    """Chỉ tên trường và kiểu, không có giá trị: link tải có chữ ký tạm."""
    if isinstance(value, dict):
        return "{" + ", ".join(f"{name}: {_shape(item)}" for name, item in list(value.items())[:10]) + "}"
    if isinstance(value, list):
        return f"[{_shape(value[0])}]" if value else "[rỗng]"
    return "chuỗi rỗng" if value == "" else type(value).__name__


class LTA:
    def __init__(self, key, base=DATAMALL, delay=0.5, retries=3, sleep=time.sleep):
        self._key = key
        self.base = _checked_url(base).rstrip("/")
        self.delay = delay
        self.retries = retries
        self.sleep = sleep
        self.calls = 0
        self._opener = urllib.request.build_opener(_NoRedirect)

    def get(self, path, **query):
        url = self.base + "/" + path
        if query:
            url += "?" + urllib.parse.urlencode(query, safe="$")
        for attempt in range(self.retries + 1):
            if self.calls:
                self.sleep(self.delay)
            self.calls += 1
            wait = 2 ** (attempt + 1)
            try:
                request = urllib.request.Request(url, headers={
                    "AccountKey": self._key, "accept": "application/json", "User-Agent": "traffic-data-tool/1"})
                with self._opener.open(request, timeout=30) as response:
                    return json.loads(response.read())
            except urllib.error.HTTPError as error:
                error.close()
                # 401, 403: key sai hoặc bị chặn. Gọi tiếp chỉ làm tình hình xấu hơn.
                if error.code != 429 and error.code < 500:
                    raise FetchError(f"{path}: HTTP {error.code}, đã dừng sau {self.calls} lượt gọi.") from None
                reason = f"HTTP {error.code}"
                retry_after = error.headers.get("Retry-After", "")
                if retry_after.isdigit():
                    wait = min(int(retry_after), 120)
            except (urllib.error.URLError, OSError, ValueError) as error:
                reason = type(error).__name__
            if attempt < self.retries:
                self.sleep(wait)
        raise FetchError(f"{path}: {reason}, đã thử {self.retries + 1} lần.")

    def rows(self, path):
        """Lấy đủ các trang. Cỡ trang lấy theo trang đầu, vì LTA nói con số 500 có thể đổi."""
        rows, page_size = [], None
        while True:
            page = self.get(path, **({"$skip": len(rows)} if rows else {})).get("value")
            if not isinstance(page, list):
                raise FetchError(f"{path}: phản hồi không có danh sách `value`.")
            rows += page
            page_size = page_size or len(page)
            if not page or len(page) < page_size:
                return rows
            if len(rows) > 200_000:
                raise FetchError(f"{path}: quá nhiều dòng, có thể `$skip` không còn tác dụng.")

    def train_package(self):
        """Các bảng trong gói GTFS Schedule (Train). Link tải có chữ ký tạm nên không được in ra."""
        answer = self.get("GTFSScheduleTrain")
        link = _find_link(answer)
        if not link:
            raise FetchError(f"GTFSScheduleTrain: không có link tải. Phản hồi có dạng {_shape(answer)}.")
        try:
            with urllib.request.urlopen(_checked_url(link), timeout=60) as response:
                data = response.read(50_000_001)
            tables = {}
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                for path in archive.namelist():
                    name = path.split("/")[-1]
                    if name in GTFS_FILES:
                        if archive.getinfo(path).file_size > 200_000_000:
                            raise ValueError
                        with archive.open(path) as file:
                            tables[name] = list(csv.DictReader(io.TextIOWrapper(file, "utf-8-sig", newline="")))
            if "stops.txt" not in tables:
                raise ValueError
        except (OSError, ValueError, zipfile.BadZipFile) as error:
            raise FetchError(f"GTFSScheduleTrain: không đọc được gói tải về ({type(error).__name__}).") from None
        return tables


# --------------------------------------------------------------------------- chuẩn hóa

def key_of(name, row):
    return tuple(row.get(field) for field in KEYS[name])


def normalised(name, rows):
    """Giữ đúng các trường app cần, thứ tự cố định, để hai bản giống nhau thì file cũng giống nhau."""
    fields = list(FIELDS[name]) + (["station_Interchange_Type"] if name == TRAINS else [])
    result = []
    for row in rows:
        if not isinstance(row, dict):
            raise HeldBack([f"{name}: có dòng không phải là object."])
        clean = {field: row[field] for field in fields if field in row}
        if name == CARPARKS:
            clean["AvailableLots"] = 0  # Số chỗ là dữ liệu tức thời, app luôn lấy trực tiếp từ LTA.
        result.append(clean)
    if name != TRAINS:
        result.sort(key=lambda row: tuple((isinstance(v, str), v if v is not None else 0) for v in key_of(name, row)))
    return result


def merged_carparks(rows, previous, removed=()):
    """API chỉ báo bãi đang có số chỗ. Bãi vắng mặt thường vẫn còn ngoài đời, nên giữ vị trí cũ.
    Chỉ bỏ bãi có tên trong `curated/removed-car-parks.json`. Trả về thêm danh sách bãi vắng mặt."""
    unique = {}
    for row in rows:
        unique.setdefault(key_of(CARPARKS, row), row)
    rows = list(unique.values())
    present = {row["CarParkID"] for row in rows}
    places = {row["CarParkID"]: row["Location"] for row in previous if row["Location"].strip()}
    for row in rows:
        if isinstance(row.get("Location"), str) and not row["Location"].strip():
            row["Location"] = places.get(row["CarParkID"], row["Location"])
    kept = [row for row in previous if row["CarParkID"] not in present and row["CarParkID"] not in removed]
    return (normalised(CARPARKS, [row for row in rows if row["CarParkID"] not in removed] + kept),
            sorted({row["CarParkID"] for row in kept}))


def dumps(rows):
    """Mỗi dòng dữ liệu một dòng chữ: git diff đọc được, và mọi nơi dùng cùng một chuỗi byte."""
    return ("[\n" + ",\n".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) for r in rows) + "\n]\n").encode()


# --------------------------------------------------------------------------- kiểm tra

def _in_box(lat, lon):
    return BOX["lat"][0] <= lat <= BOX["lat"][1] and BOX["lon"][0] <= lon <= BOX["lon"][1]


def _pair(text, separator):
    parts = [p.strip() for p in text.split(separator) if p.strip()]
    try:
        return (float(parts[0]), float(parts[1])) if len(parts) == 2 else None
    except ValueError:
        return None


def _some(values):
    values = sorted(map(str, values))
    return ", ".join(values[:10]) + (f" và {len(values) - 10} mục khác" if len(values) > 10 else "")


def metres(a, b):
    return math.hypot((a[0] - b[0]) * 111_320, (a[1] - b[1]) * 111_320)


def validate(data, previous=None, overrides=(), accept_large_change=False):
    """Trả về (lỗi, cảnh báo). Có lỗi thì không phát hành."""
    errors, warnings = [], []
    for name in FILES:
        rows = data.get(name) or []
        if not rows:
            errors.append(f"{name}: rỗng.")
            continue
        bad = [i for i, row in enumerate(rows) for field, types in FIELDS[name].items()
               if not isinstance(row.get(field), types) or isinstance(row.get(field), bool)]
        if bad:
            errors.append(f"{name}: {len(set(bad))} dòng thiếu trường hoặc sai kiểu, dòng đầu tiên là {bad[0]}.")
            continue
        repeated = [k for k, n in Counter(key_of(name, r) for r in rows).items() if n > 1]
        if repeated:
            errors.append(f"{name}: {len(repeated)} khóa bị trùng: {_some(repeated)}.")
        if previous and previous.get(name):
            old, new = previous[name], rows
            lost_rows = 1 - len(new) / len(old)
            old_ids, new_ids = ({r[ENTITY[name]] for r in d} for d in (old, new))
            lost_ids = len(old_ids - new_ids) / len(old_ids)
            if max(lost_rows, lost_ids) > MAX_DROP:
                message = (f"{name}: từ {len(old)} còn {len(new)} dòng, mất {len(old_ids - new_ids)} "
                           f"trong {len(old_ids)} mã (ngưỡng {MAX_DROP:.0%}).")
                (warnings if accept_large_change else errors).append(message)
    if errors:
        return errors, warnings

    stops = {row["BusStopCode"] for row in data[STOPS]}
    outside = [r["BusStopCode"] for r in data[STOPS] if not _in_box(r["Latitude"], r["Longitude"])]
    if outside:
        errors.append(f"{STOPS}: tọa độ nằm ngoài vùng Singapore và Johor Bahru: {_some(outside)}.")
    unknown = {row["BusStopCode"] for row in data[ROUTES]} - stops
    if unknown:
        errors.append(f"{ROUTES}: mã trạm không có trong {STOPS}: {_some(unknown)}.")

    with_route = {(r["ServiceNo"], r["Direction"]) for r in data[ROUTES]}
    services = {(r["ServiceNo"], r["Direction"]) for r in data[SERVICES]}
    for label, gap in (("có lộ trình nhưng không có trong " + SERVICES, with_route - services),
                       ("không có lộ trình", services - with_route)):
        if gap:
            message = f"{len(gap)} chiều tuyến {label}: {_some(f'{s}/{d}' for s, d in gap)}."
            too_many = len(gap) > MAX_ROUTE_SERVICE_MISMATCH * len(services)
            (errors if too_many else warnings).append(message)

    for row in data[CARPARKS]:
        place = _pair(row["Location"], " ")
        if place and not _in_box(*place):
            errors.append(f"{CARPARKS}: bãi {row['CarParkID']} có tọa độ ngoài vùng.")
    no_place = {r["CarParkID"] for r in data[CARPARKS] if not _pair(r["Location"], " ")}
    if len(no_place) > MAX_DROP * len({r["CarParkID"] for r in data[CARPARKS]}):
        errors.append(f"{CARPARKS}: {len(no_place)} bãi không có tọa độ.")
    elif no_place:
        warnings.append(f"{CARPARKS}: bãi không có tọa độ, app sẽ không hiện: {_some(no_place)}.")

    for (name, field), known in KNOWN_VALUES.items():
        new = {row[field] for row in data[name]} - known
        if new:
            warnings.append(f"{name}: `{field}` có giá trị mới: {_some(new)}. App vẫn đọc được.")
    train_errors, train_warnings = validate_trains(data[TRAINS], overrides)
    return errors + train_errors, warnings + train_warnings


def validate_trains(trains, overrides):
    errors, warnings = [], []
    places = {row["station_Code"]: _pair(row["station_Coordinate"], ",") for row in trains}
    names = {row["station_Code"]: row["station_Name"].strip() for row in trains}
    outside = [code for code, place in places.items() if not place or not _in_box(*place)]
    if outside:
        return [f"{TRAINS}: tọa độ sai hoặc ngoài vùng: {_some(outside)}."], warnings
    for row in trains:
        for other in filter(None, row["station_Interchange_Code"].split("-")):
            code = row["station_Code"]
            if other not in places:
                warnings.append(f"{TRAINS}: `{code}` nối tới `{other}` nhưng không có ga này.")
            elif code < other and names[code] == names[other] and metres(places[code], places[other]) > 500:
                warnings.append(f"{TRAINS}: `{code}` và `{other}` cùng là {names[code]} nhưng cách nhau "
                                f"{metres(places[code], places[other]):.0f} m.")
    rows = {row["station_Code"]: row for row in trains}
    for item in overrides:
        row = rows.get(item["station"])
        if not row or row.get(item["field"]) != item["value"]:
            errors.append(f"{TRAINS}: chỗ sửa tay `{item['station']}.{item['field']}` đã bị mất. Lý do sửa: {item['reason']}")
    return errors, warnings


def compare_trains(trains, official, overrides):
    """So ga của app với GTFS của LTA. Chỉ báo cáo, không tự sửa."""
    def simple(text):
        text = re.sub(r"\([^)]*\)", " ", text.lower())
        return re.sub(r"[^a-z0-9]", "", re.sub(r"\b(mrt|lrt|station|stn)\b", " ", text))
    skipped = {item["station"] for item in overrides if item["field"] == "station_Coordinate"}
    by_code, by_name = {}, defaultdict(list)
    for stop in official:
        try:
            place = (float(stop["stop_lat"]), float(stop["stop_lon"]))
        except (KeyError, TypeError, ValueError):
            continue
        # Gói của LTA kê cả cửa ra vào, tên là "1" hay "A". Chỉ lấy ga và sân ga.
        if stop.get("location_type") in ("2", "3", "4") or len(simple(stop.get("stop_name") or "")) < 3:
            continue
        for code in re.findall(r"\b[A-Z]{2,3}\d{0,2}\b", " ".join(stop.get(f) or "" for f in ("stop_code", "stop_id"))):
            by_code.setdefault(code, place)
        by_name[simple(stop.get("stop_name") or "")].append((stop.get("stop_name"), place))
    by_name.pop("", None)
    if not by_name:
        return ["GTFS của LTA không có ga nào đọc được, chưa so được ga tàu."]
    notes, mine = [], set()
    for row in trains:
        code, name = row["station_Code"], simple(row["station_Name"])
        mine.add(name)
        place = _pair(row["station_Coordinate"], ",")
        choices = [by_code[code]] if code in by_code else [p for _, p in by_name.get(name, [])]
        if not choices:
            notes.append(f"`{code}` {row['station_Name'].strip()}: không thấy trong GTFS của LTA.")
        elif code not in skipped and min(metres(place, p) for p in choices) > 300:
            nearest = min(choices, key=lambda p: metres(place, p))
            notes.append(f"`{code}` {row['station_Name'].strip()}: lệch {metres(place, nearest):.0f} m so với LTA "
                         f"({nearest[0]}, {nearest[1]}).")
    for name in sorted(by_name.keys() - mine):
        notes.append(f"LTA có ga `{by_name[name][0][0]}`, app chưa có.")
    return notes


# --------------------------------------------------------------------------- báo cáo khác biệt

def difference(old, new):
    """Thêm, bỏ, đổi của từng file; riêng lộ trình thì tính theo tuyến."""
    result = {}
    for name in FILES:
        if name == ROUTES:
            def grouped(rows):
                groups = defaultdict(list)
                for row in rows:
                    groups[row["ServiceNo"]].append(row)
                return {k: sorted(v, key=lambda r: (r["Direction"], r["StopSequence"])) for k, v in groups.items()}
            before, after = grouped(old.get(name, [])), grouped(new[name])
        else:
            before, after = ({key_of(name, r): r for r in d} for d in (old.get(name, []), new[name]))
        result[name] = {
            "added": sorted(after.keys() - before.keys()),
            "removed": sorted(before.keys() - after.keys()),
            "changed": sorted(k for k in after.keys() & before.keys() if after[k] != before[k]),
            "before": before, "after": after}
    return result


def has_changes(diff):
    return any(d[kind] for d in diff.values() for kind in ("added", "removed", "changed"))


def report(diff, old, new, errors, warnings, notes, title, network_notes=()):
    lines = [f"# {title}", ""]
    if errors:
        lines += ["## Bị giữ lại, chưa phát hành", ""] + [f"- {e}" for e in errors] + [""]
    lines += ["| File | Trước | Sau | Thêm | Bỏ | Đổi |", "|---|---|---|---|---|---|"]
    for name, d in diff.items():
        unit = " tuyến" if name == ROUTES else ""
        lines.append(f"| {name} | {len(old.get(name, []))} | {len(new[name])} | "
                     f"{len(d['added'])}{unit} | {len(d['removed'])}{unit} | {len(d['changed'])}{unit} |")
    lines.append("")
    for heading, items in (("Cảnh báo", warnings), ("Mạng lưới đi lại", network_notes), ("Ga tàu so với LTA", notes)):
        if items:
            lines += [f"## {heading}", ""] + [f"- {i}" for i in items] + [""]

    def label(name, key, rows):
        text = key if isinstance(key, str) else "/".join(map(str, key))
        if name == ROUTES:
            return text
        row = rows[key]
        return f"{text} {row.get('Description') or row.get('Development') or row.get('station_Name') or ''}".strip()

    for name, d in diff.items():
        if not any(d[k] for k in ("added", "removed", "changed")):
            continue
        lines += [f"## {name}", ""]
        for kind, heading, rows in (("added", "Thêm", d["after"]), ("removed", "Bỏ", d["before"])):
            if d[kind]:
                shown = [label(name, k, rows) for k in d[kind][:200]]
                more = f" … và {len(d[kind]) - 200} mục khác" if len(d[kind]) > 200 else ""
                lines += [f"**{heading} ({len(d[kind])}):** " + "; ".join(shown) + more, ""]
        if d["changed"]:
            lines += [f"**Đổi ({len(d['changed'])}):**", ""]
            for key in d["changed"][:200]:
                before, after = d["before"][key], d["after"][key]
                if name == ROUTES:
                    def path(rows):
                        return [(r["Direction"], r["BusStopCode"]) for r in rows]
                    lost, gained = set(path(before)) - set(path(after)), set(path(after)) - set(path(before))
                    if lost or gained:
                        what = "; ".join(filter(None, [
                            gained and "thêm trạm " + _some({c for _, c in gained}),
                            lost and "bỏ trạm " + _some({c for _, c in lost})]))
                    else:
                        what = "đổi thứ tự trạm" if path(before) != path(after) else "đổi giờ, quãng đường hoặc nhà xe"
                else:
                    what = "; ".join(f"{f}: {before.get(f)} → {after.get(f)}" for f in after if before.get(f) != after.get(f))
                lines.append(f"- {label(name, key, d['after'])}: {what}")
            if len(d["changed"]) > 200:
                lines.append(f"- … và {len(d['changed']) - 200} mục khác")
            lines.append("")
    return "\n".join(lines)


# --------------------------------------------------------------------------- phát hành

def sha256(data):
    return hashlib.sha256(data).hexdigest()


def packed(data):
    """DEFLATE không có header, đúng định dạng `NSData.decompressed(using: .zlib)` đọc được."""
    packer = zlib.compressobj(9, zlib.DEFLATED, -15)
    return packer.compress(data) + packer.flush()


def make_manifest(version, fetched_at, blobs):
    return {
        "schema": SCHEMA, "version": version, "fetchedAt": fetched_at,
        "source": "LTA DataMall", "licence": LICENCE,
        "files": [{"name": name, "rows": _rows(blobs[name]), "bytes": len(blobs[name]), "sha256": sha256(blobs[name])}
                  for name in FILES + (NETWORK,) if name in blobs]}


def _rows(blob):
    value = json.loads(blob)
    return len(value["patterns"] if isinstance(value, dict) else value)


def write_atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_bytes(data)
    os.replace(temporary, path)


def write_json(path, value):
    write_atomic(path, (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=False) + "\n").encode())


def read_json(path, default=None):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def next_version(current, now):
    """Dạng yyyymmddNN, luôn lớn hơn bản đang có."""
    return max(int(now.strftime("%Y%m%d")) * 100 + 1, current + 1)


def publish(repo, blobs, version, fetched_at):
    """Ghi các file của phiên bản trước, manifest sau cùng: manifest không bao giờ trỏ tới file chưa có."""
    site = repo / "site"
    for name, blob in blobs.items():
        write_atomic(site / "v" / str(version) / (name + ".deflate"), packed(blob))
    manifest = make_manifest(version, fetched_at, blobs)
    write_json(site / "v" / str(version) / "manifest.json", manifest)
    write_json(site / "manifest.json", manifest)
    versions = sorted((int(p.name) for p in (site / "v").iterdir() if p.name.isdigit()), reverse=True)
    for old in versions[KEPT_VERSIONS:]:
        shutil.rmtree(site / "v" / str(old))
    return manifest


def read_published(site, version=None):
    """Đọc lại một bản đã phát hành và kiểm tra mã băm của từng file."""
    manifest = read_json(site / "manifest.json" if version is None else site / "v" / str(version) / "manifest.json")
    if not manifest:
        kept = sorted(p.name for p in (site / "v").glob("[0-9]*"))
        raise FetchError("Không có bản phát hành này trên site. Còn giữ: " + (", ".join(kept) or "không có bản nào") + ".")
    if sorted(item["name"] for item in manifest["files"] if item["name"] != NETWORK) != sorted(FILES):
        raise FetchError("Bản phát hành thiếu file hoặc có file lạ.")
    blobs = {}
    for item in manifest["files"]:
        path = site / "v" / str(manifest["version"]) / (item["name"] + ".deflate")
        try:
            data = zlib.decompress(path.read_bytes(), -15)
        except (OSError, zlib.error):
            raise FetchError(f"{item['name']}: thiếu file hoặc file hỏng.") from None
        if sha256(data) != item["sha256"]:
            raise FetchError(f"{item['name']}: sai mã băm.")
        blobs[item["name"]] = data
    return manifest, blobs


def dumps_network(network):
    """Mỗi kiểu chuyến một dòng, các phần còn lại mỗi phần một dòng."""
    def text(value):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    parts = [f'"{key}":' + ("[\n" + ",\n".join(map(text, value)) + "\n]" if key == "patterns" else text(value))
             for key, value in network.items()]
    return ("{\n" + ",\n".join(parts) + "\n}\n").encode()


def make_network(repo, data, package, previous, now):
    """Trả về (mạng lưới, lịch tàu, ghi chú). Dựng không đạt thì giữ mạng lưới trước nếu nó vẫn khớp trạm và ga."""
    curated = repo / "curated"
    rules = read_json(curated / "network-rules.json")
    if not rules:
        return None, None, ["Chưa dựng: thiếu `curated/network-rules.json`."]
    samples = read_json(curated / "sample-trips.json", [])
    notes, attempts, errors = [], [], []
    saved = read_json(repo / "data" / TIMETABLE)
    if package:
        try:
            timetable, found = net.read_timetable(package, data[TRAINS], now.astimezone(SINGAPORE).date())
            notes += found
            attempts.append((timetable, "lịch tàu mới của LTA"))
        except (KeyError, ValueError, TypeError, AttributeError) as error:
            notes.append(f"Không đọc được lịch tàu của LTA ({type(error).__name__}: {error}).")
    if saved and saved not in [t for t, _ in attempts]:
        attempts.append((saved, "lịch tàu đã lưu lần trước"))
    if not attempts:
        errors.append("chưa có lịch tàu")
    for timetable, label in attempts:
        network, stats = net.build(data, timetable, rules)
        problems, found = net.check(network, data, samples, previous)
        if not problems:
            summary = ", ".join(f"{name} {count}" for name, count in sorted(stats.items()) if count)
            return network, timetable, notes + [f"Dùng {label}. Kiểu chuyến: {summary}. Đoạn đi bộ: {len(network['walks'])}."] + found
        errors += [f"Với {label}: {p}" for p in problems]
    notes += [f"**Chưa đạt.** {e}" for e in errors]
    known = {r["BusStopCode"] for r in data[STOPS]} | {r["station_Code"] for r in data[TRAINS]}
    if previous and {s[0] for s in previous["stops"]} <= known:
        return previous, None, notes + ["Giữ mạng lưới của bản trước."]
    return None, None, notes + ["Bản này không có mạng lưới."]


def write_report(repo, text):
    write_atomic(repo / "reports" / "latest.md", (text + "\n").encode())
    write_summary(text)


def write_summary(text):
    """Trang Summary của lần chạy trên GitHub. Chạy trên máy thì không làm gì."""
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as file:
            file.write(text[:900_000] + "\n")


def update(repo, client, accept_large_change=False, now=None):
    now = now or datetime.now(timezone.utc)
    stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    status = read_json(repo / "data" / "status.json", {})
    overrides = read_json(repo / "curated" / "train-overrides.json", [])
    published = read_json(repo / "site" / "manifest.json", {"version": 0})
    # So với bản đã phát hành, không so với data/: lần chạy trước có thể đã dừng giữa chừng.
    old = ({name: json.loads(blob) for name, blob in read_published(repo / "site")[1].items()}
           if published["version"] else {name: [] for name in FILES})
    old_network = old.pop(NETWORK, None)

    raw = {name: client.rows(path) for name, path in
           ((STOPS, "BusStops"), (SERVICES, "BusServices"), (ROUTES, "BusRoutes"), (CARPARKS, "CarParkAvailabilityv2"))}
    new = {name: normalised(name, rows) for name, rows in raw.items()}
    new[TRAINS] = normalised(TRAINS, read_json(repo / "curated" / TRAINS, []))
    known_missing = status.get("missingCarParks")
    missing, lost = [], 0
    if new[CARPARKS] and all(isinstance(r.get("CarParkID"), str) for r in new[CARPARKS]):
        # So với những bãi LTA trả về lần trước, không so với cả danh sách đã bù bãi cũ.
        # Lần gom đầu tiên chưa có gì để so: file đóng kèm gồm nhiều bãi mà LTA đã thôi báo số chỗ.
        if known_missing is not None:
            seen = {r["CarParkID"] for r in new[CARPARKS]}
            before = {r["CarParkID"] for r in old[CARPARKS]} - set(known_missing)
            lost = len(before - seen) / len(before) if before else 0
        removed = set(read_json(repo / "curated" / "removed-car-parks.json", []))
        new[CARPARKS], missing = merged_carparks(new[CARPARKS], old[CARPARKS], removed)

    errors, warnings = validate(new, old, overrides, accept_large_change)
    if lost > MAX_DROP:
        message = f"{CARPARKS}: LTA không trả về {lost:.0%} số bãi của lần trước."
        (warnings if accept_large_change else errors).append(message)
    if missing:
        warnings.append(f"{CARPARKS}: LTA không báo {len(missing)} bãi, vẫn giữ vị trí cũ.")
    try:
        package = client.train_package()
        notes = compare_trains(new[TRAINS], package["stops.txt"], overrides)
    except FetchError as error:
        package, notes = None, [f"Chưa so được: {error}"]

    try:
        diff = difference(old, new)
    except (KeyError, TypeError):
        raise HeldBack(errors) from None
    network, timetable, network_notes = (None, None, []) if errors else make_network(repo, new, package, old_network, now)
    text = report(diff, old, new, errors, warnings, notes, f"Dữ liệu giao thông {stamp}", network_notes)
    write_report(repo, text)
    if errors:
        raise HeldBack(errors)

    changed = has_changes(diff) or network != old_network or not published["version"]
    version = published["version"]
    if changed:
        blobs = {name: dumps(new[name]) for name in FILES}
        if network:
            blobs[NETWORK] = dumps_network(network)
        version = next_version(published["version"], now)
        for name in FILES[:-1]:
            write_atomic(repo / "data" / name, blobs[name])
        publish(repo, blobs, version, stamp)
        write_atomic(repo / "reports" / f"{version}.md", (text + "\n").encode())
    if timetable:
        write_atomic(repo / "data" / TIMETABLE, dumps_network(timetable))
    if network_notes and not timetable:
        warn(f"{NETWORK}: " + " ".join(network_notes))
    write_json(repo / "data" / "status.json", {
        "checkedAt": stamp, "version": version, "calls": client.calls, "missingCarParks": missing})
    return version if changed else None


def verify(repo):
    manifest, blobs = read_published(repo / "site")
    data = {name: json.loads(blob) for name, blob in blobs.items()}
    errors, warnings = validate(data, overrides=read_json(repo / "curated" / "train-overrides.json", []))
    if NETWORK in data and not errors:
        problems, notes = net.check(data[NETWORK], data, read_json(repo / "curated" / "sample-trips.json", []))
        errors += [f"{NETWORK}: {p}" for p in problems]
        warnings += [f"{NETWORK}: {n}" for n in notes]
    elif NETWORK not in data:
        warnings.append(f"Bản này chưa có {NETWORK}.")
    return manifest, (errors, warnings)


def rollback(repo, version, now=None):
    """App chỉ nhận phiên bản lớn hơn, nên bản cũ được phát hành lại với số mới."""
    now = now or datetime.now(timezone.utc)
    current = read_json(repo / "site" / "manifest.json", {"version": 0})["version"]
    old, blobs = read_published(repo / "site", version)
    new = next_version(current, now)
    publish(repo, blobs, new, old["fetchedAt"])
    for name in FILES[:-1]:
        write_atomic(repo / "data" / name, blobs[name])
    write_atomic(repo / "curated" / TRAINS, blobs[TRAINS])
    return new


# --------------------------------------------------------------------------- app

def app_path(app, name):
    folder = "Apps/Traffic/Train/Domain/Repositories" if name == TRAINS else "Resources/Traffic"
    return app / folder / name


def fetch_site(base):
    """Tải một site đã phát hành về thư mục tạm, để `install` dùng được cả địa chỉ web."""
    folder = Path(tempfile.mkdtemp())

    def grab(path):
        try:
            with urllib.request.urlopen(_checked_url(base.rstrip("/") + "/" + path), timeout=60) as response:
                write_atomic(folder / path, response.read())
        except OSError as error:
            raise FetchError(f"Không tải được {path} ({type(error).__name__}).") from None
    grab("manifest.json")
    version = int(read_json(folder / "manifest.json")["version"])
    for item in read_json(folder / "manifest.json")["files"]:
        if item["name"] in FILES + (NETWORK,):
            grab(f"v/{version}/{item['name']}.deflate")
    return folder


def install(app, source):
    if not app_path(app, STOPS).exists():
        raise FetchError("Không thấy Resources/Traffic/BusStops.json trong thư mục app.")
    site = fetch_site(source) if "://" in source else Path(source)
    manifest, blobs = read_published(site)
    errors, _ = validate({name: json.loads(blob) for name, blob in blobs.items()})
    if errors:
        raise HeldBack(errors)
    current = read_json(app / "Resources/Traffic" / MANIFEST_NAME, {"version": 0})["version"]
    if manifest["version"] <= current:
        return current, None
    for name in FILES:
        write_atomic(app_path(app, name), blobs[name])
    # App chưa đọc mạng lưới, nên chưa đóng kèm và không kể trong manifest của app.
    manifest["files"] = [item for item in manifest["files"] if item["name"] in FILES]
    write_json(app / "Resources/Traffic" / MANIFEST_NAME, manifest)
    return current, manifest


def seed(app, out):
    """Tạo thư mục cho repo dữ liệu. Bản đầu tiên chính là dữ liệu đang đóng kèm trong app."""
    if out.exists() and any(out.iterdir()):
        raise FetchError("Thư mục đích phải chưa có hoặc đang rỗng.")
    here = Path(__file__).resolve().parent
    shutil.copytree(here, out, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store"))
    manifest = read_json(app / "Resources/Traffic" / MANIFEST_NAME)
    if not manifest:
        raise FetchError("App chưa có TrafficDataManifest.json.")
    data = {name: normalised(name, read_json(app_path(app, name), [])) for name in FILES}
    data[CARPARKS], _ = merged_carparks(data[CARPARKS], [])
    errors, _ = validate(data, overrides=read_json(out / "curated" / "train-overrides.json", []))
    if errors:
        raise HeldBack(errors)
    blobs = {name: dumps(data[name]) for name in FILES}
    for name in FILES[:-1]:
        write_atomic(out / "data" / name, blobs[name])
    write_atomic(out / "curated" / TRAINS, blobs[TRAINS])
    publish(out, blobs, manifest["version"], manifest["fetchedAt"])


def warn(message):
    if os.environ.get("GITHUB_ACTIONS"):
        print("::warning::" + message.replace("%", "%25").replace("\n", "%0A"))


def fail(message, code):
    print(message, file=sys.stderr)
    if os.environ.get("GITHUB_ACTIONS"):
        # Hiện lý do ngay trên trang của lần chạy, khỏi phải mở log.
        print("::error::" + message.replace("%", "%25").replace("\n", "%0A"))
    return code


def main(arguments=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    here = str(Path(__file__).resolve().parent)

    command = commands.add_parser("update")
    command.add_argument("--repo", default=here)
    command.add_argument("--key-file", help="file ngoài repo có dòng LTA_ACCOUNT_KEY = ...")
    command.add_argument("--base-url", default=DATAMALL)
    command.add_argument("--delay", type=float, default=0.5, help="số giây nghỉ giữa hai lượt gọi")
    command.add_argument("--accept-large-change", action="store_true", help="đã xem báo cáo và chấp nhận mức giảm lớn")
    command = commands.add_parser("verify")
    command.add_argument("--repo", default=here)
    command = commands.add_parser("rollback")
    command.add_argument("version", type=int)
    command.add_argument("--repo", default=here)
    command = commands.add_parser("install")
    command.add_argument("source", help="thư mục site/ hoặc địa chỉ https của site")
    command.add_argument("--app", required=True, help="thư mục có Resources/ và Apps/")
    command = commands.add_parser("seed")
    command.add_argument("--app", required=True)
    command.add_argument("--out", required=True)
    options = parser.parse_args(arguments)

    try:
        if options.command == "update":
            client = LTA(read_key(options.key_file), options.base_url, options.delay)
            version = update(Path(options.repo), client, options.accept_large_change)
            print(f"Đã phát hành bản {version}." if version else "Dữ liệu không đổi.", f"Số lượt gọi: {client.calls}.")
        elif options.command == "verify":
            manifest, (errors, warnings) = verify(Path(options.repo))
            print(f"Bản {manifest['version']}, dữ liệu ngày {manifest['fetchedAt']}.")
            print("\n".join("Cảnh báo: " + w for w in warnings))
            if errors:
                raise HeldBack(errors)
        elif options.command == "rollback":
            print(f"Đã phát hành lại bản {options.version} với số {rollback(Path(options.repo), options.version)}.")
        elif options.command == "install":
            current, manifest = install(Path(options.app), options.source)
            print(f"File đóng kèm: {current} → {manifest['version']}." if manifest else f"App đã có bản {current}, không đổi gì.")
        else:
            seed(Path(options.app), Path(options.out))
            print(f"Đã tạo {options.out}.")
    except FetchError as error:
        write_summary(f"# Không lấy được dữ liệu\n\n{error}")
        return fail(f"Lỗi: {error}", 1)
    except HeldBack as error:
        return fail("Bị giữ lại, chưa phát hành:\n" + "\n".join(f"- {p}" for p in error.problems), 2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
