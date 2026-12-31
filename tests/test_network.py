import copy
import csv
import io
import json
import os
import sys
import tempfile
import threading
import unittest
import zipfile
from datetime import date, datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import mock_server
import network as net
import traffic_data as td

os.environ.pop("GITHUB_STEP_SUMMARY", None)
os.environ.pop("GITHUB_ACTIONS", None)

MONDAY = datetime(2027, 1, 4, tzinfo=timezone.utc)
CURATED = Path(__file__).resolve().parent.parent / "curated"
RULES = json.loads((CURATED / "network-rules.json").read_text(encoding="utf-8"))
KM = 1 / 111.195  # một km tính bằng độ


def station(code, name, line, line_name, east, north=0.0, links=""):
    return {"station_Code": code, "station_Number": int("".join(filter(str.isdigit, code)) or 0), "station_Name": name,
            "line_Code": line, "line_Name": line_name, "station_Color": "Red",
            "station_Coordinate": f"{1.3 + north * KM:.6f}, {103.8 + east * KM:.6f}",
            "station_Interchange_Code": links, "station_Interchange_Type": ""}


def stop(code, east, north=0.0):
    return {"BusStopCode": code, "RoadName": "Road", "Description": f"Stop {code}",
            "Latitude": round(1.3 + north * KM, 6), "Longitude": round(103.8 + east * KM, 6)}


def bus(number, codes, step=1.0, first="0600", last="2350", pace=3, **changes):
    """Tuyến buýt cách trạm `step` km, mỗi chặng `pace` phút theo giờ của chuyến cuối."""
    def at(text, minutes):
        total = (int(text[:2]) * 60 + int(text[2:]) + minutes) % 1440
        return f"{total // 60:02}{total % 60:02}"
    rows = [{"ServiceNo": number, "Operator": "SBST", "Direction": 1, "StopSequence": i + 1, "BusStopCode": code,
             "Distance": i * step, **{f"{d}_FirstBus": at(first, i * pace) for d in net.DAYS},
             **{f"{d}_LastBus": at(last, i * pace) for d in net.DAYS}} for i, code in enumerate(codes)]
    for row in rows:
        row.update(changes)
    return rows


def service(number, frequency="10-10", category="TRUNK"):
    return {"ServiceNo": number, "Operator": "SBST", "Direction": 1, "Category": category, "OriginCode": "",
            "DestinationCode": "", **dict.fromkeys(net.FREQUENCIES, frequency), "LoopDesc": ""}


def dataset():
    """Tuyến tàu A dài 12 km, tuyến B đi lên phía bắc từ Beta. Buýt 1 và 2 gặp nhau ở trạm 10003."""
    return {
        td.STOPS: [stop("10001", 0.2), stop("10002", 1.2, 1), stop("10003", 2.2, 2), stop("10004", 3.2, 3),
                   stop("10005", 4.2, 4), stop("10006", 12.2)],
        td.ROUTES: bus("1", ["10001", "10002", "10003"]) + bus("2", ["10003", "10004", "10005"])
        + bus("9", ["10001", "10006"], step=12, pace=60),
        td.SERVICES: [service("1"), service("2"), service("9")],
        td.CARPARKS: [{"CarParkID": "1", "Area": "", "Development": "Car park", "Location": "1.30 103.83",
                       "AvailableLots": 0, "LotType": "C", "Agency": "HDB"}],
        td.TRAINS: [station("NS1", "Alpha", "NS", "North South Line ", 0, links="NS2"),
                    station("NS2", "Beta", "NS", "North South Line ", 6, links="NS3-EW1"),
                    station("NS3", "Gamma", "NS", "North South Line ", 12),
                    station("EW1", "Beta", "EW", "East West Line", 6, 0.1, links="EW2-NS2"),
                    station("EW2", "Delta", "EW", "East West Line", 6, 5)],
    }


def package(stations, **changes):
    with zipfile.ZipFile(io.BytesIO(mock_server.gtfs(stations))) as archive:
        tables = {n: list(csv.DictReader(io.StringIO(archive.read(n).decode()))) for n in archive.namelist()}
    tables.update(changes)
    return tables


def built(data=None, rules=RULES):
    data = data or dataset()
    timetable, _ = net.read_timetable(package(data[td.TRAINS]), data[td.TRAINS], MONDAY.date())
    return net.build(data, timetable, rules)[0]


class TimetableTests(unittest.TestCase):
    def read(self, tables, stations=None, today=MONDAY.date()):
        return net.read_timetable(tables, stations or dataset()[td.TRAINS], today)

    def test_platforms_are_matched_to_app_codes_by_line_and_name(self):
        timetable, notes = self.read(package(dataset()[td.TRAINS]))
        self.assertEqual([p["stops"] for p in timetable["patterns"]],
                         [["EW1", "EW2"], ["EW2", "EW1"], ["NS1", "NS2", "NS3"], ["NS3", "NS2", "NS1"]])
        self.assertEqual(notes, [])
        self.assertEqual(len(timetable["exits"]["alpha"]), 2)
        self.assertEqual(timetable["patterns"][2]["times"]["WD"][:2], [330, 336])

    def test_trains_after_midnight_stay_on_the_same_service_day(self):
        timetable, _ = self.read(package(dataset()[td.TRAINS]))
        self.assertEqual(timetable["patterns"][0]["times"]["SUN"][-1], 1464)

    def test_loop_line_and_lrt_branch_keep_every_call_in_order(self):
        stations = [station(f"CC{n}", f"Ring {n}", "CC", "Circle Line", n % 3, n // 3, links="CC4" if n == 6 else "") for n in range(3, 7)]
        stations += [station("STC", "Hub", "ST", "Sengkang LRT", 9, links="SE1-SE3")]
        stations += [station(f"SE{n}", f"Branch {n}", "SE", "Sengkang LRT", 9 + n, 1, links="STC" if n == 3 else "") for n in (1, 2, 3)]
        timetable, _ = self.read(package(stations), stations)
        paths = [p["stops"] for p in timetable["patterns"]]
        self.assertIn(["CC3", "CC4", "CC5", "CC6", "CC4"], paths)
        self.assertIn(["STC", "SE1", "SE2", "SE3", "STC"], paths)

    def test_one_public_holiday_does_not_change_the_weekday_timetable(self):
        tables = package(dataset()[td.TRAINS])
        tables["calendar_dates.txt"] = [{"service_id": "WD", "date": "20270104", "exception_type": "2"},
                                        {"service_id": "PH", "date": "20270104", "exception_type": "1"}]
        tables["trips.txt"] = [t for t in tables["trips.txt"] if t["service_id"] != "PH" or t["trip_id"].endswith("_600")]
        timetable, _ = self.read(tables)
        self.assertGreater(len(timetable["patterns"][0]["times"]["WD"]), 100)
        self.assertEqual(timetable["patterns"][0]["times"]["SUN"], [600])

    def test_expired_calendar_is_used_with_a_note(self):
        timetable, notes = self.read(package(dataset()[td.TRAINS]), today=date(2028, 3, 1))
        self.assertEqual(len(timetable["patterns"]), 4)
        self.assertIn("hết hạn", notes[0])

    def test_calls_without_boarding_and_unknown_lines_are_skipped(self):
        tables = package(dataset()[td.TRAINS])
        for call in tables["stop_times.txt"]:
            call["pickup_type"] = call["drop_off_type"] = "1" if call["stop_id"] == "NS2_A" else "0"
        timetable, notes = self.read(tables, [s for s in dataset()[td.TRAINS] if s["line_Code"] == "NS"])
        self.assertEqual([p["stops"] for p in timetable["patterns"]], [["NS1", "NS3"], ["NS3", "NS1"]])
        self.assertTrue(any("East West Line" in n for n in notes))


class BusTests(unittest.TestCase):
    def pattern(self, rows, about=None):
        patterns, stats = net.bus_patterns(rows, [about or service("1")], RULES)
        return patterns[0], stats

    def test_minutes_come_from_the_last_bus_across_midnight(self):
        pattern, _ = self.pattern(bus("1", ["a", "b", "c", "d"], last="2355"))
        self.assertEqual((pattern["minutes"], pattern["source"]), ([0, 3, 6, 9], "timetable"))
        self.assertEqual(pattern["service"][0], {"first": 360, "last": 1435, "every": [10, 10, 10, 10]})

    def test_last_bus_after_midnight_and_night_service(self):
        self.assertEqual(self.pattern(bus("1", ["a", "b"], last="0030"))[0]["service"][0]["last"], 1470)
        night = self.pattern(bus("1", ["a", "b"], first="0010", last="0110"))[0]["service"][0]
        self.assertEqual((night["first"], night["last"]), (1450, 1510))

    def test_distance_is_used_when_the_times_make_no_sense(self):
        rows = bus("1", ["a", "b", "c"], step=0.9)
        for field in ("FirstBus", "LastBus"):
            for day in net.DAYS:
                rows[1][f"{day}_{field}"] = "0400"
        pattern, _ = self.pattern(rows)
        self.assertEqual((pattern["minutes"], pattern["source"]), ([0, 3, 6], "distance"))

    def test_single_trip_missing_day_and_missing_frequency(self):
        rows = bus("1", ["a", "b"], first="0700", last="0700", SUN_FirstBus="-", SUN_LastBus="-")
        self.assertEqual(self.pattern(rows, service("1", "-"))[0]["service"], [{"times": [420]}, {"times": [420]}, None])
        pattern, stats = self.pattern(bus("1", ["a", "b"]), service("1", "-"))
        self.assertEqual(pattern["service"][0]["every"], [20] * 4)
        self.assertEqual(stats["giãn cách mặc định"], 1)
        mixed = dict(service("1", "08-12"), AM_Peak_Freq="-", PM_Peak_Freq="5")
        self.assertEqual(self.pattern(bus("1", ["a", "b"]), mixed)[0]["service"][0]["every"], [8.3, 10, 5, 10])


class RouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.network = built()
        cls.router = net.Router(cls.network)

    def lines(self, origin, target, **options):
        return [[leg[0] for leg in j["legs"]] for j in self.router.journeys(origin, target, **options)]

    def test_two_buses_are_combined(self):
        self.assertEqual(self.lines("10001", "10005"), [["1", "2"]])

    def test_train_beats_a_slow_direct_bus_between_two_bus_stops(self):
        journey = min(self.router.journeys("10001", "10006"), key=lambda j: j["cost"])
        self.assertEqual([leg[0] for leg in journey["legs"]], ["walk", "NS", "walk"])

    def test_station_is_one_place_and_changing_takes_time(self):
        self.assertEqual([p[0] for p in self.network["places"]], ["Alpha", "Beta", "Delta", "Gamma"])
        self.assertEqual(self.lines("Beta", "Delta"), [["EW"]])
        journey = self.router.journeys("Alpha", "Delta")[-1]
        self.assertEqual([leg[0] for leg in journey["legs"]], ["NS", "walk", "EW"])
        self.assertEqual(journey["walk"], RULES["transferMinutes"])

    def test_time_of_day_decides_the_wait(self):
        pattern = next(p for p in self.network["patterns"] if p["line"] == "1")
        self.assertEqual(self.router.wait(pattern, 0, 0, 300), 60)
        self.assertEqual(self.router.wait(pattern, 0, 0, 600), 5)
        self.assertEqual(self.router.wait(pattern, 0, 0, 1428), 2)
        self.assertIsNone(self.router.wait(pattern, 0, 0, 1431))
        self.assertEqual(self.router.wait(pattern, 1, 0, 1431), 2)
        self.assertEqual(self.lines("10001", "10003", depart=1431), [])

    def test_a_stop_visited_twice_is_not_a_shortcut(self):
        data = dataset()
        data[td.ROUTES] = bus("1", ["10001", "10002", "10003", "10004", "10002", "10005"])
        data[td.SERVICES] = [service("1")]
        router = net.Router(built(data))
        self.assertEqual(router.journeys("10002", "10005")[0]["minutes"], 5 + 3)
        self.assertEqual(router.journeys("10001", "10004")[0]["minutes"], 5 + 9)

    def test_walks_use_station_exits_and_can_be_blocked(self):
        index = {s[0]: i for i, s in enumerate(self.network["stops"])}
        pair = sorted((index["NS1"], index["10001"]))
        walk = next(w for w in self.network["walks"] if w[:2] == pair)
        self.assertGreater(walk[2], RULES["stationAccessMinutes"])
        blocked = built(rules=dict(RULES, blockedWalks=[["10001", "NS1"]]))
        self.assertFalse(any(w[:2] == pair for w in blocked["walks"]))


class CheckTests(unittest.TestCase):
    def problems(self, change=None, data=None, **options):
        data = data or dataset()
        network = built(data)
        if change:
            change(network)
        return " ".join(net.check(network, data, **options)[0])

    def test_good_network_passes(self):
        self.assertEqual(self.problems(samples=[
            {"from": "10001", "to": "10005", "depart": "1000", "minutes": [10, 40], "boardings": 2}]), "")

    def test_bad_networks_are_refused(self):
        far = dataset()
        far[td.STOPS].append(stop("99999", 30))
        cases = {
            "thời gian sai": dict(change=lambda n: n["patterns"][0]["minutes"].reverse()),
            "không khớp với trạm": dict(change=lambda n: n["stops"].pop()),
            "không có chuyến tàu": dict(change=lambda n: n.update(patterns=[p for p in n["patterns"] if p["mode"] == "bus"])),
            "đoạn đi bộ sai": dict(change=lambda n: n["walks"].append([3, 1, 5])),
            "không nối được": dict(data=far),
            "không tìm được đường": dict(samples=[{"from": "10005", "to": "10001", "depart": "1000", "minutes": [1, 9], "boardings": 1}]),
            "chờ 1–2 phút": dict(samples=[{"from": "10001", "to": "10003", "depart": "1000", "minutes": [1, 2], "boardings": 1}]),
        }
        for text, options in cases.items():
            with self.subTest(text):
                self.assertIn(text, self.problems(**options))

    def test_losing_many_lines_is_refused(self):
        previous = built()
        self.assertIn("mất 1 trong 3 tuyến buýt", self.problems(
            lambda n: n.update(patterns=[p for p in n["patterns"] if p["line"] != "9"]), previous=previous))


class PublishTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.repo = Path(folder.name)
        data = dataset()
        self.tables = {"BusStops": data[td.STOPS], "BusRoutes": data[td.ROUTES], "BusServices": data[td.SERVICES],
                       "CarParkAvailabilityv2": data[td.CARPARKS], "TrainStations": data[td.TRAINS]}
        self.failures = {}
        server = mock_server.make_server(self.tables, self.repo / "site", failures=self.failures)
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_address[1]}"
        td.write_json(self.repo / "curated" / td.TRAINS, data[td.TRAINS])
        td.write_json(self.repo / "curated" / "network-rules.json", RULES)
        self.samples = self.repo / "curated" / "sample-trips.json"

    def update(self):
        return td.update(self.repo, td.LTA("not-a-real-key", self.base + "/lta", sleep=lambda _: None), now=MONDAY)

    def network(self):
        blob = td.read_published(self.repo / "site")[1].get(td.NETWORK)
        return json.loads(blob) if blob else None

    def report(self):
        return (self.repo / "reports" / "latest.md").read_text(encoding="utf-8")

    def test_network_is_published_checked_and_stable(self):
        self.assertEqual(self.update(), 2027010401)
        manifest = td.read_published(self.repo / "site")[0]
        self.assertEqual(manifest["files"][-1]["name"], td.NETWORK)
        self.assertEqual(manifest["files"][-1]["rows"], 7)
        self.assertEqual(td.verify(self.repo)[1][0], [])
        self.assertIsNone(self.update())

    def test_new_rules_alone_publish_a_new_version(self):
        self.update()
        td.write_json(self.repo / "curated" / "network-rules.json", dict(RULES, transferMinutes=6))
        self.assertEqual(self.update(), 2027010402)

    def test_saved_timetable_is_used_when_lta_has_none(self):
        self.update()
        self.failures["GTFSScheduleTrain", 0] = 404
        self.tables["BusStops"][0]["Latitude"] += 0.0001
        self.assertEqual(self.update(), 2027010402)
        self.assertIn("lịch tàu đã lưu lần trước", self.report())

    def test_bad_network_never_blocks_the_other_files(self):
        self.update()
        before = self.network()
        td.write_json(self.samples, [{"from": "10001", "to": "10003", "depart": "1000", "minutes": [1, 2], "boardings": 1}])
        self.tables["BusStops"][0]["Description"] = "New name"
        self.assertEqual(self.update(), 2027010402)
        self.assertEqual(self.network(), before)
        self.assertIn("Giữ mạng lưới của bản trước", self.report())
        # Mạng lưới cũ trỏ tới một trạm đã bỏ thì không giữ được nữa.
        self.tables["BusStops"].append(stop("10007", 12.3))
        td.write_json(self.samples, [])
        self.update()
        td.write_json(self.samples, [{"from": "10001", "to": "10003", "depart": "1000", "minutes": [1, 2], "boardings": 1}])
        self.tables["BusStops"].pop()
        original, td.MAX_DROP = td.MAX_DROP, 0.5
        self.addCleanup(setattr, td, "MAX_DROP", original)
        self.assertEqual(self.update(), 2027010404)
        self.assertIsNone(self.network())
        self.assertIn("Bản này không có mạng lưới", self.report())

    def test_first_run_without_a_timetable_publishes_the_rest(self):
        self.failures["GTFSScheduleTrain", 0] = 404
        self.assertEqual(self.update(), 2027010401)
        self.assertIsNone(self.network())
        self.assertIn("chưa có lịch tàu", self.report())

    def test_install_from_web_and_refuses_damaged_or_older_sets(self):
        app = self.repo / "app"
        td.write_json(td.app_path(app, td.STOPS), [])
        self.update()
        _, manifest = td.install(app, self.base + "/site")
        self.assertEqual(manifest["version"], 2027010401)
        for item in manifest["files"]:
            self.assertEqual(td.sha256(td.app_path(app, item["name"]).read_bytes()), item["sha256"])
        self.assertIsNone(td.install(app, str(self.repo / "site"))[1])
        path = self.repo / "site" / "v" / "2027010401" / (td.STOPS + ".deflate")
        path.write_bytes(td.packed(b"[]"))
        with self.assertRaises(td.FetchError):
            td.install(app, str(self.repo / "site"))

    def test_app_and_rollback_handle_both_kinds_of_versions(self):
        app = self.repo / "app"
        td.write_json(td.app_path(app, td.STOPS), [])
        self.failures["GTFSScheduleTrain", 0] = 404
        self.update()
        with self.assertRaises(td.HeldBack):
            td.install(app, self.base + "/site")
        self.failures.clear()
        self.assertEqual(self.update(), 2027010402)
        self.assertIsNotNone(self.network())
        _, manifest = td.install(app, self.base + "/site")
        self.assertEqual([f["name"] for f in manifest["files"]], [*td.FILES, td.NETWORK])
        self.assertEqual(json.loads(td.app_path(app, td.NETWORK).read_text(encoding="utf-8")), self.network())
        td.rollback(self.repo, 2027010401, MONDAY)
        self.assertIsNone(self.network())
        td.rollback(self.repo, 2027010402, MONDAY)
        self.assertIsNotNone(self.network())


if __name__ == "__main__":
    unittest.main()
