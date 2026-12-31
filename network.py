"""Dựng `Network.json`: mạng lưới đi lại, để app tìm đường theo thời gian thay vì theo số chặng.

  read_timetable   gói GTFS tàu của LTA → lịch tàu gọn, dùng mã ga của app
  build            trạm, lộ trình, ga, lịch tàu, quy tắc → mạng lưới
  check            mạng lưới có dùng được không, gồm cả các chuyến mẫu
  journeys         tìm đường. Đây là bản mẫu để app làm theo, và để chạy các chuyến mẫu

Mọi mốc giờ là số phút từ 00:00 của ngày khai thác, nên chuyến sau nửa đêm có giá trị trên 1440.
"""
import math
import re
from bisect import bisect_left
from collections import Counter, defaultdict
from datetime import date, timedelta
from statistics import median

SCHEMA = 1
DAYS = ("WD", "SAT", "SUN")
# Bốn khung giãn cách của BusServices bắt đầu từ 06:30, 08:31, 17:00 và 19:01. Trước 06:30 dùng khung thứ hai.
BANDS = (390, 511, 1020, 1141)
FREQUENCIES = ("AM_Peak_Freq", "AM_Offpeak_Freq", "PM_Peak_Freq", "PM_Offpeak_Freq")
# Các mã tuyến chạy chung một hệ thống: hai nhánh LRT và ga trung tâm của chúng.
FAMILY = {"PT": "PG", "PE": "PG", "PW": "PG", "ST": "SK", "SE": "SK", "SW": "SK"}
SPEED = (8, 60)  # km/h. Ngoài khoảng này thì coi như giờ của LTA không dùng để suy ra thời gian chạy được.
MIN_LINKED = 0.99


def metres(a, b):
    return math.hypot(a[0] - b[0], (a[1] - b[1]) * math.cos(math.radians(1.35))) * 111_195


def simple(text):
    text = re.sub(r"\([^)]*\)", " ", (text or "").lower())
    return re.sub(r"[^a-z0-9]", "", re.sub(r"\b(mrt|lrt|station|stn)\b", " ", text))


def position(station):
    lat, lon = station["station_Coordinate"].split(",")
    return float(lat), float(lon)


# --------------------------------------------------------------------------- lịch tàu

def _seconds(text):
    match = re.fullmatch(r"\s*(\d{1,2}):(\d\d):(\d\d)\s*", text or "")
    return int(match[1]) * 3600 + int(match[2]) * 60 + int(match[3]) if match else None


def _active_services(package, today):
    """Loại ngày → các service chạy ngày đó. Lấy tập gặp nhiều nhất trong hai tuần, để ngày lễ không làm lệch."""
    def day(text):
        return date(int(text[:4]), int(text[4:6]), int(text[6:8]))
    names = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
    spans = [(r["service_id"], day(r["start_date"]), day(r["end_date"]), [r[n] == "1" for n in names])
             for r in package.get("calendar.txt", [])]
    changes = {(r["service_id"], day(r["date"])): r["exception_type"] == "1" for r in package.get("calendar_dates.txt", [])}

    def services(on):
        active = {s for s, start, end, week in spans if start <= on <= end and week[on.weekday()]}
        for (service, changed), added in changes.items():
            if changed == on:
                (active.add if added else active.discard)(service)
        return frozenset(active)

    last = max([end for _, _, end, _ in spans] + [d for _, d in changes], default=today)
    start, expired = (today, False) if last >= today + timedelta(days=6) else (last - timedelta(days=13), True)
    seen = {name: Counter() for name in DAYS}
    for n in range(14):
        on = start + timedelta(days=n)
        active = services(on)
        if active:
            seen["WD" if on.weekday() < 5 else "SAT" if on.weekday() == 5 else "SUN"][active] += 1
    return {name: set(c.most_common(1)[0][0]) if c else set() for name, c in seen.items()}, expired


def read_timetable(package, trains, today):
    """Trả về (lịch tàu, ghi chú). Nhận ra tuyến qua tên các ga, không dựa vào cách LTA đặt mã."""
    notes = []
    stops = {r["stop_id"]: r for r in package["stops.txt"]}

    def station_name(stop):
        parent = stops.get(stop.get("parent_station") or "")
        return simple((parent or stop).get("stop_name"))

    codes = defaultdict(dict)
    for row in trains:
        codes[FAMILY.get(row["line_Code"], row["line_Code"])][simple(row["station_Name"])] = row["station_Code"]
    line_names = {FAMILY.get(r["line_Code"], r["line_Code"]): simple(r["line_Name"]) for r in trains}
    known = {name for family in codes.values() for name in family}

    exits = defaultdict(set)
    for stop in stops.values():
        if stop.get("location_type") == "2" and station_name(stop) in known:
            exits[station_name(stop)].add((round(float(stop["stop_lat"]), 6), round(float(stop["stop_lon"]), 6)))

    active, expired = _active_services(package, today)
    if expired:
        notes.append("Lịch tàu của LTA sắp hoặc đã hết hạn, dùng hai tuần cuối của lịch.")
    wanted = set().union(*active.values())
    trips = {r["trip_id"]: r for r in package["trips.txt"] if r["service_id"] in wanted}
    calls = defaultdict(list)
    for r in package["stop_times.txt"]:
        # Tàu dừng nhưng không cho lên lẫn xuống thì khách không dùng được.
        if r["trip_id"] in trips and not (r.get("pickup_type") == "1" and r.get("drop_off_type") == "1"):
            calls[r["trip_id"]].append((int(r["stop_sequence"]), r))

    visited, by_route = {}, defaultdict(set)
    for trip, rows in calls.items():
        path = []
        for _, r in sorted(rows, key=lambda item: item[0]):
            stop = stops.get(r["stop_id"])
            leave, arrive = _seconds(r.get("departure_time")), _seconds(r.get("arrival_time"))
            leave, arrive = leave if leave is not None else arrive, arrive if arrive is not None else leave
            if stop is None or leave is None:
                continue
            name = station_name(stop)
            if path and path[-1][0] == name:
                path[-1] = (name, path[-1][1], leave)  # Đổi sân ga trong cùng một ga, tàu vẫn là một chuyến.
            else:
                path.append((name, arrive, leave))
        visited[trip] = path
        by_route[trips[trip]["route_id"]].update(name for name, _, _ in path)

    labels = {r["route_id"]: " ".join(r.get(f) or "" for f in ("route_id", "route_short_name", "route_long_name", "route_desc"))
              for r in package.get("routes.txt", [])}
    families, unknown = {}, Counter()
    for route, names in by_route.items():
        label = labels.get(route, route)

        def score(family):
            hint = bool(re.search(rf"(?<![A-Za-z]){family}L?(?![A-Za-z])", label)) or line_names[family] in simple(label)
            return len(names & codes[family].keys()), hint, -len(codes[family])
        best = max(sorted(codes), key=score)
        if score(best)[0] * 2 < len(names) or score(best)[0] < 2:
            notes.append(f"Bỏ qua tuyến tàu `{label.strip()}` trong lịch của LTA: không khớp tuyến nào của app.")
            continue
        families[route] = best
        unknown.update(names - codes[best].keys())
    for name in sorted(unknown):
        notes.append(f"Lịch tàu của LTA có ga `{name}` mà app chưa có.")

    groups = defaultdict(lambda: defaultdict(list))
    for trip, path in visited.items():
        family = families.get(trips[trip]["route_id"])
        path = [(codes[family][n], a, d) for n, a, d in path if n in codes[family]] if family else []
        if len(path) < 2:
            continue
        begin = path[0][2]
        offsets = [0] + [(a - begin) / 60 for _, a, _ in path[1:]]
        for name in DAYS:
            if trips[trip]["service_id"] in active[name]:
                groups[family, tuple(c for c, _, _ in path)][name].append((begin / 60, offsets))

    patterns = []
    for (family, path), days in sorted(groups.items()):
        runs = [offsets for name in DAYS for _, offsets in days.get(name, ())]
        minutes = [round(median(column), 1) for column in zip(*runs)]
        for i in range(1, len(minutes)):
            minutes[i] = max(minutes[i], minutes[i - 1])
        patterns.append({"line": family, "stops": list(path), "minutes": minutes,
                         "times": {name: sorted({int(t) for t, _ in days[name]}) for name in DAYS if days.get(name)}})
    return {"exits": {name: sorted(map(list, places)) for name, places in sorted(exits.items())}, "patterns": patterns}, notes


# --------------------------------------------------------------------------- xe buýt

def clock(text):
    """'0530' → 330. LTA dùng '-' khi không chạy."""
    return int(text[:2]) * 60 + int(text[2:]) if re.fullmatch(r"\d{4}", text or "") else None


def _elapsed(rows, field):
    """Số phút từ trạm đầu, suy từ giờ của cùng một chuyến ở từng trạm. Không đáng tin thì trả về None."""
    times = [clock(r[field]) for r in rows]
    if None in times:
        return None
    result = [0]
    for before, after in zip(times, times[1:]):
        result.append(result[-1] + (after - before + 720) % 1440 - 720)
    km = rows[-1]["Distance"] - rows[0]["Distance"]
    rising = all(a <= b for a, b in zip(result, result[1:]))
    return result if rising and result[-1] > 0 and SPEED[0] <= km / result[-1] * 60 <= SPEED[1] else None


def _headways(service, default):
    """Bốn giãn cách, lấy trung bình khoảng LTA ghi. Ô trống thì lấy trung bình các ô còn lại."""
    values = []
    for field in FREQUENCIES:
        numbers = [int(n) for n in re.findall(r"\d+", (service or {}).get(field) or "")]
        values.append(sum(numbers) / len(numbers) if numbers and sum(numbers) else None)
    given = [v for v in values if v]
    return [round(v or (sum(given) / len(given) if given else default), 1) for v in values], bool(given)


def bus_patterns(routes, services, rules):
    """Trả về (kiểu chuyến, thống kê)."""
    about = {(s["ServiceNo"], s["Direction"]): s for s in services}
    groups = defaultdict(list)
    for row in routes:
        groups[row["ServiceNo"], row["Direction"]].append(row)
    result, stats = [], Counter()
    for key, rows in sorted(groups.items()):
        rows.sort(key=lambda r: r["StopSequence"])
        if len(rows) < 2:
            continue
        # Chuyến cuối đi hết tuyến. "Chuyến đầu" ở giữa tuyến thường là một xe khác xuất phát sớm hơn.
        minutes = next(filter(None, (_elapsed(rows, f"{day}_{end}Bus") for end in ("Last", "First") for day in DAYS)), None)
        source = "timetable" if minutes else "distance"
        if not minutes:
            speed = rules["speedKmh"].get((about.get(key) or {}).get("Category"), rules["speedKmh"]["TRUNK"])
            minutes = [round((r["Distance"] - rows[0]["Distance"]) / speed * 60, 1) for r in rows]
            minutes = [max(minutes[:i + 1]) for i in range(len(minutes))]
        headways, known = _headways(about.get(key), rules["defaultHeadwayMinutes"])
        running = []
        for day in DAYS:
            first, last = clock(rows[0][day + "_FirstBus"]), clock(rows[0][day + "_LastBus"])
            if first is None or last is None:
                running.append(None)
                continue
            first += 1440 if first < 180 else 0  # Ngày khai thác bắt đầu lúc 03:00.
            last += 1440 if last < first else 0
            running.append({"times": [first]} if last == first else {"first": first, "last": last, "every": headways})
        if not any(running):
            stats["không có giờ chạy"] += 1
            continue
        stats[source] += 1
        stats["giãn cách mặc định"] += not known and any(r and "every" in r for r in running)
        result.append({"line": key[0], "mode": "bus", "stops": [r["BusStopCode"] for r in rows],
                       "minutes": minutes, "source": source, "service": running})
    return result, stats


# --------------------------------------------------------------------------- mạng lưới

def _walks(spots, places, exits, rules):
    """`spots`: (mã, vị trí, địa điểm hoặc None). Trả về [a, b, phút] với a < b."""
    reach, pace = rules["maxWalkMetres"], rules["walkMetresPerMinute"] / rules["detour"]
    access, blocked = rules["stationAccessMinutes"], {frozenset(pair) for pair in rules["blockedWalks"]}
    cell = reach / 111_195
    points, grid = [], defaultdict(list)
    for index, (_, place, station) in enumerate(spots):
        doors = exits.get(simple(places[station][0])) if station is not None else None
        points.append([tuple(p) for p in doors] if doors else [place])
        for point in points[-1]:
            grid[int(point[0] / cell), int(point[1] / cell)].append((index, point))
    best = {}
    for (row, column), items in list(grid.items()):
        near = [item for r in (-1, 0, 1) for c in (-1, 0, 1) for item in grid.get((row + r, column + c), ())]
        for a, first in items:
            for b, second in near:
                if a < b:
                    distance = metres(first, second)
                    if distance <= reach and distance < best.get((a, b), math.inf):
                        best[a, b] = distance
    result = []
    for (a, b), distance in best.items():
        stations = [spots[i][2] for i in (a, b) if spots[i][2] is not None]
        if len(stations) == 2 and stations[0] == stations[1] or frozenset((spots[a][0], spots[b][0])) in blocked:
            continue
        result.append([a, b, max(0.5, round(distance / pace + access * len(stations), 1))])
    members = defaultdict(list)
    for index, (_, _, station) in enumerate(spots):
        if station is not None:
            members[station].append(index)
    for station, group in members.items():
        minutes = rules["transfers"].get(places[station][0], rules["transferMinutes"])
        result += [[a, b, minutes] for a in group for b in group if a < b]
    return sorted(result)


def build(data, timetable, rules):
    """`data`: các file của bộ dữ liệu, đã qua kiểm tra. Trả về (mạng lưới, thống kê)."""
    stops, trains = data["BusStops.json"], data["TrainStation.json"]
    grouped = defaultdict(list)
    for row in trains:
        grouped[row["station_Name"].strip()].append(position(row))
    places = [[name, *(round(sum(axis) / len(axis), 6) for axis in zip(*spots))] for name, spots in sorted(grouped.items())]
    number = {place[0]: i for i, place in enumerate(places)}
    spots = ([(r["station_Code"], position(r), number[r["station_Name"].strip()]) for r in trains]
             + [(r["BusStopCode"], (r["Latitude"], r["Longitude"]), None) for r in stops])
    index = {code: i for i, (code, _, _) in enumerate(spots)}
    buses, stats = bus_patterns(data["BusRoutes.json"], data["BusServices.json"], rules)
    rail = [{"line": p["line"], "mode": "rail", "stops": p["stops"], "minutes": p["minutes"], "source": "timetable",
             "service": [{"times": p["times"][day]} if day in p["times"] else None for day in DAYS]}
            for p in timetable["patterns"] if all(code in index for code in p["stops"])]
    patterns = [dict(p, stops=[index[code] for code in p["stops"]]) for p in rail + buses]
    stats["tàu"] = len(rail)
    return {"schema": SCHEMA, "days": list(DAYS), "bands": list(BANDS), "places": places,
            "stops": [[code] if station is None else [code, station] for code, _, station in spots],
            "patterns": patterns, "walks": _walks(spots, places, timetable["exits"], rules)}, stats


# --------------------------------------------------------------------------- tìm đường

WAIT, WALK, CHANGE = 1.3, 1.6, 4  # Một phút chờ, một phút đi bộ và một lần đổi xe "nặng" bằng mấy phút ngồi trên xe.


class Router:
    """RAPTOR: vòng n cho biết đi được tới đâu với n lần lên xe."""

    def __init__(self, network):
        self.network = network
        self.codes = [s[0] for s in network["stops"]]
        self.patterns = network["patterns"]
        self.boards = defaultdict(list)
        for p, pattern in enumerate(self.patterns):
            for i, stop in enumerate(pattern["stops"][:-1]):
                self.boards[stop].append((p, i))
        self.walks = defaultdict(list)
        for a, b, minutes in network["walks"]:
            self.walks[a].append((b, minutes))
            self.walks[b].append((a, minutes))
        names = {place[0]: i for i, place in enumerate(network["places"])}
        self.find = defaultdict(list, {code: [i] for i, code in enumerate(self.codes)})
        for name, place in names.items():
            self.find[name] = [i for i, s in enumerate(network["stops"]) if len(s) > 1 and s[1] == place]

    def wait(self, pattern, i, day, now):
        """Số phút chờ ở điểm dừng thứ i. Không còn chuyến thì None."""
        service = pattern["service"][day]
        if not service:
            return None
        ready = now - pattern["minutes"][i]
        if "times" in service:
            following = bisect_left(service["times"], ready)
            return service["times"][following] - ready if following < len(service["times"]) else None
        if ready > service["last"]:
            return None
        if ready < service["first"]:
            return service["first"] - ready
        band = next((b for b in (3, 2, 1, 0) if ready >= BANDS[b]), 1)
        return min(service["every"][band] / 2, service["last"] - ready)

    def journeys(self, origin, target, day="WD", depart=600, rounds=4):
        """Các phương án, mỗi số lần lên xe tối đa một phương án: {minutes, boardings, walk, legs, cost}."""
        day, targets = DAYS.index(day), self.find[target]
        # Nhãn: (chi phí cảm nhận, giờ tới, phút đi bộ, điểm, tên chặng vừa đi, nhãn trước đó).
        reached = {stop: (0, depart, 0, stop, None, None) for stop in self.find[origin]}
        best = dict.fromkeys(reached, 0)
        self._walk(reached, best)
        found = [self._journey(reached, 0, targets, depart)]
        for n in range(1, rounds + 1):
            before, reached, queue = reached, {}, {}
            for stop in before:
                for p, i in self.boards[stop]:
                    queue[p] = min(i, queue.get(p, i))
            goal = min((best[t] for t in targets if t in best), default=math.inf)
            for p, start in queue.items():
                pattern, riding = self.patterns[p], None
                path, minutes = pattern["stops"], pattern["minutes"]
                for i in range(start, len(path)):
                    stop = path[i]
                    if riding:
                        cost = riding[0] + minutes[i]
                        if cost < min(best.get(stop, math.inf), goal):
                            best[stop] = cost
                            reached[stop] = (cost, riding[1] + minutes[i], riding[2], stop, pattern["line"], riding[3])
                    if stop in before and i < len(path) - 1:
                        label = before[stop]
                        wait = self.wait(pattern, i, day, label[1])
                        if wait is not None:
                            # Trừ sẵn phút tới trạm này, để cộng phút của trạm nào cũng ra đúng.
                            cost = label[0] + wait * WAIT + (CHANGE if n > 1 else 0) - minutes[i]
                            if not riding or cost < riding[0]:
                                riding = (cost, label[1] + wait - minutes[i], label[2], label)
            if not reached:
                break
            self._walk(reached, best)
            found.append(self._journey(reached, n, targets, depart))
        return [j for j in found if j]

    def _walk(self, reached, best):
        for stop, label in list(reached.items()):
            for other, minutes in self.walks[stop]:
                cost = label[0] + minutes * WALK
                if cost < best.get(other, math.inf):
                    best[other] = cost
                    reached[other] = (cost, label[1] + minutes, label[2] + minutes, other, "walk", label)

    def _journey(self, reached, boardings, targets, depart):
        label = min((reached[t] for t in targets if t in reached), key=lambda item: item[0], default=None)
        if not label:
            return None
        cost, arrive, walked, legs = *label[:3], []
        while label[5]:
            legs.append((label[4], self.codes[label[5][3]], self.codes[label[3]]))
            label = label[5]
        return {"minutes": round(arrive - depart), "boardings": boardings, "walk": round(walked),
                "cost": round(cost, 1), "legs": legs[::-1]}


def describe(journey):
    legs = " → ".join(f"đi bộ {b}" if name == "walk" else f"{name} {a}–{b}" for name, a, b in journey["legs"])
    return f"{journey['minutes']} phút, {journey['boardings']} lần lên xe, đi bộ {journey['walk']} phút: {legs}"


# --------------------------------------------------------------------------- kiểm tra

def check(network, data, samples=(), previous=None, max_drop=0.05):
    """Trả về (lỗi, ghi chú). Có lỗi thì không dùng mạng lưới này."""
    errors, notes = [], []
    codes = [s[0] for s in network["stops"]]
    known = {r["BusStopCode"] for r in data["BusStops.json"]} | {r["station_Code"] for r in data["TrainStation.json"]}
    if set(codes) != known or len(codes) != len(known):
        errors.append("danh sách điểm dừng không khớp với trạm và ga của bộ dữ liệu.")
    broken = [p["line"] for p in network["patterns"]
              if len(p["stops"]) < 2 or len(p["stops"]) != len(p["minutes"]) or p["minutes"][0] != 0
              or any(a > b for a, b in zip(p["minutes"], p["minutes"][1:])) or not any(p["service"])
              or not all(0 <= s < len(codes) for s in p["stops"])]
    if broken:
        errors.append(f"{len(broken)} kiểu chuyến có thứ tự hoặc thời gian sai, ví dụ {broken[0]}.")
    if any(not a < b < len(codes) or minutes <= 0 for a, b, minutes in network["walks"]):
        errors.append("có đoạn đi bộ sai.")
    if errors:
        return errors, notes

    served = {stop for p in network["patterns"] if p["mode"] == "rail" for stop in p["stops"]}
    unserved = [s[0] for i, s in enumerate(network["stops"]) if len(s) > 1 and i not in served]
    if unserved:
        message = f"{len(unserved)} ga không có chuyến tàu nào: {', '.join(unserved[:10])}."
        (errors if len(unserved) > max_drop * len(data["TrainStation.json"]) else notes).append(message)
    if previous:
        for mode in ("bus", "rail"):
            old, new = ({p["line"] for p in n["patterns"] if p["mode"] == mode} for n in (previous, network))
            if len(old - new) > max_drop * len(old):
                errors.append(f"mất {len(old - new)} trong {len(old)} tuyến {'buýt' if mode == 'bus' else 'tàu'}.")

    # Mọi điểm dừng phải nối được với nhau, không kể chiều đi.
    parent = list(range(len(codes)))

    def root(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    for p in network["patterns"]:
        for stop in p["stops"]:
            parent[root(stop)] = root(p["stops"][0])
    for a, b, _ in network["walks"]:
        parent[root(a)] = root(b)
    main, size = Counter(map(root, range(len(codes)))).most_common(1)[0]
    alone = [codes[i] for i in range(len(codes)) if root(i) != main]
    if size < MIN_LINKED * len(codes):
        errors.append(f"{len(alone)} điểm dừng không nối được với phần còn lại, ví dụ {', '.join(alone[:5])}.")
    elif alone:
        notes.append(f"{len(alone)} điểm dừng không có chuyến nào và không ở gần điểm nào khác: {', '.join(alone[:10])}.")

    router = Router(network) if samples else None
    for sample in samples:
        title = f"chuyến mẫu {sample['from']} → {sample['to']}"
        options = router.journeys(sample["from"], sample["to"], sample.get("day", "WD"), clock(sample["depart"]))
        if not options:
            errors.append(f"{title}: không tìm được đường.")
            continue
        quickest = min(options, key=lambda j: j["cost"])
        low, high = sample["minutes"]
        if not low <= quickest["minutes"] <= high or quickest["boardings"] > sample["boardings"]:
            errors.append(f"{title}: chờ {low}–{high} phút, tối đa {sample['boardings']} lần lên xe, "
                          f"nhưng nhận {describe(quickest)}.")
    return errors, notes
